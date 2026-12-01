import json

import pytest

from trackio import cli
from trackio.sqlite_storage import SQLiteStorage


@pytest.fixture
def logged_run(temp_dir):
    SQLiteStorage.bulk_log(
        "cli_get",
        "run",
        [{"loss": float(i)} for i in range(5)],
        steps=list(range(5)),
    )


def _run_cli(monkeypatch, capsys, *args):
    monkeypatch.setattr("sys.argv", ["trackio", *args])
    cli.main()
    return json.loads(capsys.readouterr().out)


def test_get_snapshot_accepts_step_zero(logged_run, monkeypatch, capsys):
    result = _run_cli(
        monkeypatch,
        capsys,
        *["get", "snapshot", "--project", "cli_get", "--run", "run"],
        *["--step", "0", "--json"],
    )

    assert result["step"] == 0
    assert [entry["step"] for entry in result["metrics"]["loss"]] == [0]


def test_get_snapshot_accepts_around_zero(logged_run, monkeypatch, capsys):
    result = _run_cli(
        monkeypatch,
        capsys,
        *["get", "snapshot", "--project", "cli_get", "--run", "run"],
        *["--around", "0", "--window", "1", "--json"],
    )

    assert [entry["step"] for entry in result["metrics"]["loss"]] == [0, 1]


def test_get_snapshot_requires_a_selector(logged_run, monkeypatch, capsys):
    monkeypatch.setattr(
        "sys.argv",
        ["trackio", "get", "snapshot", "--project", "cli_get", "--run", "run"],
    )

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code != 0
    assert "Provide --step" in capsys.readouterr().err


class _InProcessSpace:
    """Answers remote.predict() by binding arguments the way the HTTP API does."""

    def predict(self, *args, api_name, **kwargs):
        from trackio import server
        from trackio.asgi_app import _invoke_handler

        handler = getattr(server, api_name.lstrip("/"))
        return _invoke_handler(handler, None, args=list(args), kwargs=kwargs)


def test_get_snapshot_from_space_reaches_the_right_parameters(
    logged_run, monkeypatch, capsys
):
    monkeypatch.setattr(cli, "_get_remote", lambda args: _InProcessSpace())

    result = _run_cli(
        monkeypatch,
        capsys,
        *["get", "snapshot", "--project", "cli_get", "--run", "run"],
        *["--around", "2", "--window", "1", "--space", "user/space", "--json"],
    )

    assert [entry["step"] for entry in result["metrics"]["loss"]] == [1, 2, 3]


@pytest.fixture
def logged_alerts(temp_dir):
    SQLiteStorage.bulk_alert(
        "cli_get",
        "run",
        ["early warn", "late warn", "late error"],
        [None, None, None],
        ["warn", "warn", "error"],
        [0, 1, 2],
        timestamps=[
            "2025-06-01T08:00:00+00:00",
            "2025-06-01T20:00:00+00:00",
            "2025-06-01T20:30:00+00:00",
        ],
    )


@pytest.mark.parametrize("command", ["list", "get"])
@pytest.mark.parametrize("space", [[], ["--space", "user/space"]])
def test_alerts_filter_by_level_and_since(
    logged_alerts, monkeypatch, capsys, command, space
):
    monkeypatch.setattr(
        cli, "_get_remote", lambda args: _InProcessSpace() if space else None
    )

    by_level = _run_cli(
        monkeypatch,
        capsys,
        *[command, "alerts", "--project", "cli_get", "--run", "run"],
        *["--level", "error", "--json", *space],
    )
    by_since = _run_cli(
        monkeypatch,
        capsys,
        *[command, "alerts", "--project", "cli_get", "--run", "run"],
        *["--since", "2025-06-01T20:15:00Z", "--json", *space],
    )

    assert [alert["title"] for alert in by_level["alerts"]] == ["late error"]
    assert [alert["title"] for alert in by_since["alerts"]] == ["late error"]


@pytest.mark.parametrize(
    "since",
    [
        "2025-06-01 12:00:00",
        "2025-06-01T12:00:00",
        "2025-06-01T12:00:00Z",
        "2025-06-01T14:00:00+02:00",
        "2025-06-01T21:30:00+02:00",
    ],
)
def test_get_alerts_since_compares_times_not_strings(logged_alerts, since):
    alerts = SQLiteStorage.get_alerts("cli_get", since=since)

    assert [alert["title"] for alert in alerts] == ["late error", "late warn"]


@pytest.mark.parametrize(
    "command",
    [
        ["get", "snapshot", "--project", "cli_get", "--run", "run", "--at-time"],
        ["get", "metric", "--project", "cli_get", "--run", "run"]
        + ["--metric", "loss", "--at-time"],
        ["list", "alerts", "--project", "cli_get", "--since"],
        ["get", "alerts", "--project", "cli_get", "--since"],
    ],
)
@pytest.mark.parametrize(
    "timestamp", ["2025-06-01T12:00:00+0000", "20250601T120000Z", "1748779200", "now"]
)
def test_unreadable_timestamps_are_rejected(
    logged_run, monkeypatch, capsys, command, timestamp
):
    monkeypatch.setattr("sys.argv", ["trackio", *command, timestamp])

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code != 0
    assert "ISO 8601" in capsys.readouterr().err
