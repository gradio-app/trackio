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
    """Answers remote.predict() by calling the Space's handler, as the API does."""

    def predict(self, *args, api_name, **kwargs):
        from trackio import server

        return getattr(server, api_name.lstrip("/"))(*args, **kwargs)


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
