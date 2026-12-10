from trackio.run import Run
from trackio.sqlite_storage import SQLiteStorage

DESTINATION = "https://server.example"


def test_pending_logs_carry_the_run_config(temp_dir):
    for run, config in [("a", {"lr": 0.001}), ("b", None)]:
        SQLiteStorage.bulk_log(
            "project",
            run,
            [{"loss": 1.0}],
            log_ids=[f"{run}-0"],
            config=config,
            space_id=DESTINATION,
            run_id=run,
        )
    pending = SQLiteStorage.get_pending_logs("project")
    configs = {entry["log_id"]: entry["config"] for entry in pending["logs"]}
    assert configs == {"a-0": {"lr": 0.001}, "b-0": None}


def test_pending_alerts_are_kept_per_destination_until_cleared(temp_dir):
    for remote in ("https://other.example", DESTINATION):
        SQLiteStorage.bulk_alert(
            "project", remote, ["t"], [None], ["warn"], [0], space_id=remote
        )
    pending = SQLiteStorage.get_pending_alerts("project", space_id=DESTINATION)
    assert [alert["run"] for alert in pending["alerts"]] == [DESTINATION]

    SQLiteStorage.clear_pending_alerts("project", pending["ids"])
    assert not SQLiteStorage.has_pending_data("project", space_id=DESTINATION)
    assert SQLiteStorage.has_pending_data("project", space_id="https://other.example")
    assert len(SQLiteStorage.get_alerts("project")) == 2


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
