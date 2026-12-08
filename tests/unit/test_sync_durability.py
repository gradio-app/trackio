import sqlite3
import time
from pathlib import Path
from unittest.mock import MagicMock

import httpx2
import pytest
from starlette.testclient import TestClient

from trackio import remote_client, server, sqlite_storage
from trackio._batching import _PendingBatch
from trackio.asgi_app import create_trackio_starlette_app
from trackio.exceptions import TrackioUnavailableError
from trackio.run import Run
from trackio.sqlite_storage import SQLiteStorage

DESTINATION = "https://server.example"

SERVER_WRITES = {
    "bulk_log": (
        "logs",
        {"project": "p", "run": "r", "metrics": {"loss": 1.0}, "step": 0},
        lambda: len(SQLiteStorage.get_logs("p", "r")),
    ),
    "bulk_log_system": (
        "logs",
        {
            "project": "p",
            "run": "r",
            "metrics": {"cpu": 1.0},
            "timestamp": "2026-01-01T00:00:00+00:00",
        },
        lambda: len(SQLiteStorage.get_system_logs("p", "r")),
    ),
    "bulk_alert": (
        "alerts",
        {
            "project": "p",
            "run": "r",
            "title": "t",
            "level": "warn",
            "timestamp": "2026-01-01T00:00:00+00:00",
        },
        lambda: len(SQLiteStorage.get_alerts("p")),
    ),
}


@pytest.fixture
def open_server(temp_dir, monkeypatch):
    monkeypatch.setattr(server, "assert_can_write_metrics", lambda request, token: None)


def fail_first(monkeypatch, kind, error, times):
    real = getattr(SQLiteStorage, kind)
    remaining = {"count": times}

    def flaky(**kwargs):
        if remaining["count"]:
            remaining["count"] -= 1
            raise error
        return real(**kwargs)

    monkeypatch.setattr(SQLiteStorage, kind, flaky)


def make_remote_run(client, name="r"):
    return Run(
        url=DESTINATION,
        project="project",
        client=client,
        name=name,
        server_base_url=DESTINATION,
        existing_runs=[],
        initial_last_step=-1,
    )


def calls_to(client, api_name):
    return [
        call.kwargs
        for call in client.predict.call_args_list
        if call.kwargs.get("api_name") == api_name
    ]


@pytest.mark.parametrize("kind", list(SERVER_WRITES))
@pytest.mark.parametrize(
    "message",
    ["database is locked", "disk I/O error", "attempt to write a readonly database"],
)
def test_unwritable_database_is_a_retryable_503_not_an_acknowledgement(
    open_server, monkeypatch, kind, message
):
    parameter, entry, stored = SERVER_WRITES[kind]
    fail_first(monkeypatch, kind, sqlite3.OperationalError(message), times=1)
    client = TestClient(create_trackio_starlette_app([], {kind: getattr(server, kind)}))
    body = {"kwargs": {parameter: [entry], "hf_token": None}}

    refused = client.post(f"/api/{kind}", json=body)
    assert refused.status_code == 503
    assert message in refused.json()["error"]
    assert stored() == 0

    assert client.post(f"/api/{kind}", json=body).status_code == 200
    assert stored() == 1


@pytest.mark.parametrize("kind", list(SERVER_WRITES))
def test_permanent_sqlite_error_fails_the_request(open_server, monkeypatch, kind):
    parameter, entry, stored = SERVER_WRITES[kind]
    fail_first(monkeypatch, kind, sqlite3.OperationalError("no such table: x"), times=1)
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        getattr(server, kind)(None, **{parameter: [entry]}, hf_token=None)
    assert stored() == 0


def test_server_keeps_no_acknowledged_batches_in_memory():
    assert not hasattr(server, "_write_queue")
    assert not hasattr(server, "_flush_loop")


def test_one_locked_project_does_not_delay_another(open_server, monkeypatch):
    real = SQLiteStorage.bulk_log

    def locked_a(**kwargs):
        if kwargs["project"] == "a":
            raise sqlite3.OperationalError("database is locked")
        return real(**kwargs)

    monkeypatch.setattr(SQLiteStorage, "bulk_log", locked_a)
    entry = SERVER_WRITES["bulk_log"][1]
    with pytest.raises(TrackioUnavailableError):
        server.bulk_log(None, logs=[{**entry, "project": "a"}], hf_token=None)
    server.bulk_log(None, logs=[{**entry, "project": "b"}], hf_token=None)
    assert len(SQLiteStorage.get_logs("b", "r")) == 1


def test_client_keeps_and_replays_a_batch_the_server_refused(temp_dir, monkeypatch):
    server_dir = Path(temp_dir) / "server"
    client_dir = Path(temp_dir)
    monkeypatch.setattr(server, "assert_can_write_metrics", lambda request, token: None)
    http = TestClient(create_trackio_starlette_app([], {"bulk_log": server.bulk_log}))
    locked = {"now": True}
    real = SQLiteStorage.bulk_log

    def server_write(**kwargs):
        if locked["now"]:
            raise sqlite3.OperationalError("database is locked")
        return real(**kwargs)

    def use_dir(path):
        for name in ("trackio.sqlite_storage", "trackio.utils"):
            monkeypatch.setattr(f"{name}.TRACKIO_DIR", path)

    def predict(api_name, **kwargs):
        use_dir(server_dir)
        monkeypatch.setattr(SQLiteStorage, "bulk_log", server_write)
        try:
            response = http.post(f"/api{api_name}", json={"kwargs": kwargs})
        finally:
            monkeypatch.setattr(SQLiteStorage, "bulk_log", real)
            use_dir(client_dir)
        remote_client._raise_for_status_with_server_error(response)

    client = MagicMock()
    client.predict.side_effect = predict
    run = make_remote_run(client)
    try:
        batch = _PendingBatch(
            [
                {
                    "project": "project",
                    "run": run.name,
                    "run_id": run.id,
                    "metrics": {"loss": 1.0},
                    "step": 0,
                    "config": {"lr": 0.001},
                    "log_id": "log-1",
                }
            ],
            "/bulk_log",
            "logs",
            run._persist_logs_locally,
        )
        assert not batch.send(client, None)
        assert SQLiteStorage.has_pending_data("project", space_id=DESTINATION)

        locked["now"] = False
        assert run._flush_local_buffer()
        assert not SQLiteStorage.has_pending_data("project")
        assert run._flush_local_buffer()
    finally:
        run.finish()
    use_dir(server_dir)
    assert [row["loss"] for row in SQLiteStorage.get_logs("project", run.name)] == [1.0]
    assert SQLiteStorage.get_run_config("project", run.name) == {"lr": 0.001}


@pytest.mark.parametrize("status, transient", [(400, False), (500, True)])
def test_http_client_surfaces_server_error_text(monkeypatch, status, transient):
    monkeypatch.setattr(
        remote_client.httpx2,
        "post",
        lambda url, **kwargs: httpx2.Response(
            status,
            json={"error": "Invalid sha256 digest: 'ref'"},
            request=httpx2.Request("POST", url),
        ),
    )
    client = remote_client._TrackioHTTPClient("http://127.0.0.1:9")
    with pytest.raises(httpx2.HTTPStatusError) as raised:
        client.predict(api_name="/artifact_log")
    assert "Invalid sha256 digest: 'ref'" in str(raised.value)
    assert str(status) in str(raised.value)
    assert remote_client.is_transient_remote_error(raised.value) is transient


def test_http_client_keeps_plain_status_error_without_error_body(monkeypatch):
    monkeypatch.setattr(
        remote_client.httpx2,
        "post",
        lambda url, **kwargs: httpx2.Response(
            502, text="<html>Bad Gateway</html>", request=httpx2.Request("POST", url)
        ),
    )
    client = remote_client._TrackioHTTPClient("http://127.0.0.1:9")
    with pytest.raises(httpx2.HTTPStatusError, match="502 Bad Gateway"):
        client.predict(api_name="/bulk_log")


def test_artifact_reference_upgrade_hint_fires_on_http_400(temp_dir, monkeypatch):
    monkeypatch.setattr(
        remote_client.httpx2,
        "post",
        lambda url, **kwargs: httpx2.Response(
            400,
            json={"error": "Invalid sha256 digest: 'ref'"},
            request=httpx2.Request("POST", url),
        ),
    )
    run = make_remote_run(remote_client._TrackioHTTPClient("http://127.0.0.1:9"))
    try:
        with pytest.raises(RuntimeError, match="upgrade trackio"):
            run._artifact_log_with_retry(
                manifest=[{"path": "data", "digest": "ref", "ref": "s3://bucket/data"}]
            )
    finally:
        run._client = MagicMock()
        run.finish()


def test_clearing_more_pending_rows_than_sqlite_variable_limit(temp_dir):
    count = 33_000
    SQLiteStorage.bulk_log(
        "project",
        "r",
        [{"loss": 1.0}] * count,
        steps=list(range(count)),
        log_ids=[f"log-{i}" for i in range(count)],
        space_id=DESTINATION,
    )
    pending = SQLiteStorage.get_pending_logs("project")
    assert len(pending["ids"]) == count
    SQLiteStorage.clear_pending_logs("project", pending["ids"])
    assert SQLiteStorage.get_pending_logs("project") is None
    assert len(SQLiteStorage.get_logs("project", "r", max_points=None)) == count


def test_clearing_more_pending_uploads_than_sqlite_variable_limit(temp_dir):
    count = 33_000
    db_path = SQLiteStorage.init_db("project")
    with SQLiteStorage._get_connection(db_path) as conn:
        conn.executemany(
            "INSERT INTO pending_uploads "
            "(space_id, run_name, step, file_path, relative_path, created_at) "
            "VALUES (?, 'r', ?, ?, NULL, '2026-01-01T00:00:00+00:00')",
            [(DESTINATION, i, f"/missing/{i}.png") for i in range(count)],
        )
        conn.commit()
    pending = SQLiteStorage.get_pending_uploads("project")
    assert len(pending["ids"]) == count
    SQLiteStorage.clear_pending_uploads("project", pending["ids"])
    assert SQLiteStorage.get_pending_uploads("project") is None


def test_replayed_batch_carries_run_config(temp_dir):
    client = MagicMock()
    run = make_remote_run(client)
    try:
        for run_id, config in [("a", {"lr": 0.001, "epochs": 10}), ("b", None)]:
            SQLiteStorage.bulk_log(
                "project",
                run_id,
                [{"loss": 1.0}, {"loss": 0.5}],
                steps=[0, 1],
                log_ids=[f"{run_id}-0", f"{run_id}-1"],
                config=config,
                space_id=DESTINATION,
                run_id=run_id,
            )
        assert run._flush_local_buffer()
        (call,) = calls_to(client, "/bulk_log")
        configs = {entry["log_id"]: entry["config"] for entry in call["logs"]}
        assert configs == {
            "a-0": {"lr": 0.001, "epochs": 10},
            "a-1": None,
            "b-0": None,
            "b-1": None,
        }
    finally:
        run.finish()


def test_config_replay_reads_only_pending_runs_configs(temp_dir, monkeypatch):
    SQLiteStorage.bulk_log(
        "project",
        "r",
        [{"loss": 1.0}],
        steps=[0],
        log_ids=["log-1"],
        config={"lr": 0.001},
        space_id=DESTINATION,
        run_id="pending",
    )
    for i in range(50):
        SQLiteStorage.bulk_log(
            "project", f"old-{i}", [{"loss": 1.0}], config={"i": i}, run_id=f"old-{i}"
        )
    decoded = []
    real = sqlite_storage.deserialize_values

    def counting(value):
        decoded.append(value)
        return real(value)

    monkeypatch.setattr(sqlite_storage, "deserialize_values", counting)
    pending = SQLiteStorage.get_pending_logs("project")
    assert [entry["config"] for entry in pending["logs"]] == [{"lr": 0.001}]
    assert decoded == [{"lr": 0.001}, {"loss": 1.0}]


def test_config_replay_on_database_without_run_ids(temp_dir):
    db_path = SQLiteStorage.get_project_db_path("project")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,
            run_name TEXT NOT NULL, step INTEGER NOT NULL, metrics TEXT NOT NULL,
            log_id TEXT, space_id TEXT
        );
        CREATE TABLE configs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_name TEXT NOT NULL,
            config TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(run_name)
        );
        INSERT INTO metrics (timestamp, run_name, step, metrics, log_id, space_id)
        VALUES ('2026-01-01T00:00:00+00:00', 'r', 0, '{"loss": 1.0}', 'log-1',
                'https://server.example');
        INSERT INTO configs (run_name, config, created_at)
        VALUES ('r', '{"lr": 0.001}', 't'), ('other', '{"lr": 9}', 't');
        """
    )
    conn.commit()
    conn.close()
    pending = SQLiteStorage.get_pending_logs("project")
    assert [(e["run"], e["config"]) for e in pending["logs"]] == [("r", {"lr": 0.001})]


def test_failed_remote_alert_is_buffered_and_replayed_once(temp_dir):
    down = MagicMock()
    down.predict.side_effect = ConnectionError("server down")
    run = make_remote_run(down)
    run.alert("loss diverged", text="nan", step=3)
    deadline = time.monotonic() + 10
    while not SQLiteStorage.has_pending_data("project", space_id=DESTINATION):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    run._sender_abandoned.set()
    run._client_thread.join(timeout=10)
    with pytest.warns(UserWarning):
        run.finish()
    alert_id = calls_to(down, "/bulk_alert")[0]["alerts"][0]["alert_id"]
    assert SQLiteStorage.has_pending_data("project", space_id=DESTINATION)
    assert not SQLiteStorage.has_pending_data("project", space_id="https://other")

    client = MagicMock()
    retry = make_remote_run(client, name="r2")
    try:
        assert retry._flush_local_buffer()
        (replayed,) = calls_to(client, "/bulk_alert")
        (alert,) = replayed["alerts"]
        assert alert["alert_id"] == alert_id
        assert (alert["run"], alert["run_id"]) == (run.name, run.id)
        assert (alert["title"], alert["text"]) == ("loss diverged", "nan")
        assert (alert["level"], alert["step"]) == ("warn", 3)
        assert not SQLiteStorage.has_pending_data("project")
        assert retry._flush_local_buffer()
        assert len(calls_to(client, "/bulk_alert")) == 1
        assert len(SQLiteStorage.get_alerts("project")) == 1
    finally:
        retry.finish()


def test_alert_replay_only_delivers_current_destination(temp_dir):
    for remote in ("https://server-a.example", DESTINATION):
        SQLiteStorage.bulk_alert(
            "project", remote, ["t"], [None], ["warn"], [0], space_id=remote
        )
    client = MagicMock()
    run = make_remote_run(client)
    try:
        assert run._flush_local_buffer()
        (call,) = calls_to(client, "/bulk_alert")
        assert [alert["run"] for alert in call["alerts"]] == [DESTINATION]
        pending = SQLiteStorage.get_pending_alerts("project")
        assert [alert["run"] for alert in pending["alerts"]] == [
            "https://server-a.example"
        ]
    finally:
        run.finish()


def test_local_alerts_are_not_marked_pending(temp_dir):
    run = Run(
        url=None,
        project="project",
        client=None,
        name="r",
        existing_runs=[],
        initial_last_step=-1,
    )
    run.alert("local alert")
    run.finish()
    assert len(SQLiteStorage.get_alerts("project")) == 1
    assert not SQLiteStorage.has_pending_data("project")


def test_alerts_table_from_older_version_gains_pending_state(temp_dir):
    db_path = SQLiteStorage.init_db("project")
    with SQLiteStorage._get_connection(db_path) as conn:
        conn.execute("DROP TABLE alerts")
        conn.execute(
            """
            CREATE TABLE alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                run_name TEXT NOT NULL,
                title TEXT NOT NULL,
                text TEXT,
                level TEXT NOT NULL DEFAULT 'warn',
                step INTEGER,
                alert_id TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO alerts (run_id, timestamp, run_name, title, alert_id) "
            "VALUES ('r', '2026-01-01T00:00:00+00:00', 'r', 'old', 'old-id')"
        )
        conn.commit()
    assert not SQLiteStorage.has_pending_data("project")
    SQLiteStorage.bulk_alert(
        "project",
        "r",
        ["old", "new"],
        [None, None],
        ["warn", "warn"],
        [0, 1],
        alert_ids=["old-id", "new-id"],
        space_id=DESTINATION,
    )
    assert [a["title"] for a in SQLiteStorage.get_alerts("project")] == ["new", "old"]
    pending = SQLiteStorage.get_pending_alerts("project", space_id=DESTINATION)
    assert [alert["alert_id"] for alert in pending["alerts"]] == ["new-id"]


def test_move_run_keeps_alert_pending_state(temp_dir):
    SQLiteStorage.bulk_log("source", "r", [{"loss": 1.0}], run_id="rid")
    SQLiteStorage.bulk_alert(
        "source",
        "r",
        ["t"],
        [None],
        ["warn"],
        [0],
        alert_ids=["alert-1"],
        run_id="rid",
        space_id=DESTINATION,
    )
    assert SQLiteStorage.move_run("source", "r", "target", run_id="rid")
    pending = SQLiteStorage.get_pending_alerts("target", space_id=DESTINATION)
    assert [alert["alert_id"] for alert in pending["alerts"]] == ["alert-1"]
    assert not SQLiteStorage.has_pending_data("source")
