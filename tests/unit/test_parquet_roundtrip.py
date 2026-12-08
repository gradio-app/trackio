import os

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from trackio.sqlite_storage import SQLiteStorage


@pytest.fixture
def storage(temp_dir, monkeypatch):
    monkeypatch.setattr(SQLiteStorage, "_dataset_import_attempted", True)
    return temp_dir


def _restart(*projects):
    for project in projects:
        os.unlink(SQLiteStorage.get_project_db_path(project))
    SQLiteStorage.import_from_parquet()


def test_mixed_type_metric_round_trips(storage):
    SQLiteStorage.log(project="proj", run="run", metrics={"lr": 0.1, "loss": 1.0})
    SQLiteStorage.log(project="proj", run="run", metrics={"lr": "auto", "loss": 0.5})
    SQLiteStorage.log(project="proj", run="run", metrics={"lr": [1, "a"]})
    before = SQLiteStorage.get_logs("proj", "run")

    SQLiteStorage.export_to_parquet()

    table = pq.read_table(
        SQLiteStorage.get_project_db_path("proj").with_suffix(".parquet")
    )
    assert table.schema.field("loss").type == pa.float64()
    _restart("proj")
    after = SQLiteStorage.get_logs("proj", "run")
    assert after == before
    assert [row.get("lr") for row in after] == [0.1, "auto", [1, "a"]]


def test_mixed_type_metric_static_export(storage, tmp_path):
    SQLiteStorage.log(project="proj", run="run", metrics={"lr": 0.1})
    SQLiteStorage.log(project="proj", run="run", metrics={"lr": "auto"})

    SQLiteStorage.export_for_static_space("proj", tmp_path / "out")

    rows = pq.read_table(tmp_path / "out" / "metrics.parquet").to_pylist()
    assert [row["lr"] for row in rows] == ["0.1", '"auto"']


def test_failing_project_does_not_block_other_projects(storage, monkeypatch):
    SQLiteStorage.log(project="bad", run="run", metrics={"a": 1})
    SQLiteStorage.log(project="good", run="run", metrics={"b": 2})
    export_project = SQLiteStorage._export_project_to_parquet

    def flaky_export(db_path):
        if db_path.stem == "bad":
            raise RuntimeError("boom")
        export_project(db_path)

    monkeypatch.setattr(
        SQLiteStorage, "_export_project_to_parquet", staticmethod(flaky_export)
    )

    with pytest.warns(UserWarning, match="could not export project 'bad'"):
        SQLiteStorage.export_to_parquet()

    good_db = SQLiteStorage.get_project_db_path("good")
    assert good_db.with_suffix(".parquet").exists()
    assert not SQLiteStorage.get_project_db_path("bad").with_suffix(".parquet").exists()


def test_keys_colliding_with_columns_round_trip(storage):
    colliding = {
        "id": 7,
        "run_id": "user-run-id",
        "run_name": "user-run-name",
        "log_id": "user-log-id",
        "space_id": "user-space-id",
        "metrics": 3,
        "__trackio_key__id": 9,
    }
    SQLiteStorage.log(project="proj", run="run", metrics=colliding)
    SQLiteStorage.log(project="proj", run="run", metrics={"loss": 0.5})
    before = SQLiteStorage.get_logs("proj", "run")
    assert before[0]["run_name"] == "user-run-name"

    SQLiteStorage.export_to_parquet()
    _restart("proj")

    assert SQLiteStorage.get_runs("proj") == ["run"]
    assert SQLiteStorage.get_logs("proj", "run") == before


def test_sparse_metrics_stay_absent(storage):
    SQLiteStorage.log(project="proj", run="run", metrics={"loss": 0.5})
    SQLiteStorage.log(project="proj", run="run", metrics={"acc": 0.9})
    SQLiteStorage.log(project="proj", run="run", metrics={"loss": float("nan")})
    before = SQLiteStorage.get_logs("proj", "run")
    assert "acc" not in before[0]

    SQLiteStorage.export_to_parquet()
    _restart("proj")

    after = SQLiteStorage.get_logs("proj", "run")
    assert [sorted(row) for row in after] == [sorted(row) for row in before]
    assert after[0] == before[0]
    assert after[1] == before[1]
    assert after[2]["loss"] != after[2]["loss"]


def test_config_keys_round_trip(storage):
    SQLiteStorage.bulk_log(
        "proj", "run1", [{"loss": 1.0}], config={"run_name": "mine", "lr": 0.1}
    )
    SQLiteStorage.bulk_log(
        "proj", "run2", [{"loss": 2.0}], config={"lr": "auto", "depth": 3}
    )
    before = {
        run: SQLiteStorage.get_run_config("proj", run) for run in ("run1", "run2")
    }
    assert before["run1"]["run_name"] == "mine"

    SQLiteStorage.export_to_parquet()
    _restart("proj")

    after = {run: SQLiteStorage.get_run_config("proj", run) for run in ("run1", "run2")}
    assert after == before
    assert "depth" not in after["run1"]


def test_legacy_parquet_without_metadata_imports(storage):
    db_path = SQLiteStorage.init_db("proj")
    legacy_rows = [
        {
            "id": 1,
            "run_id": "run",
            "timestamp": "2026-01-01T00:00:00+00:00",
            "run_name": "run",
            "step": 0,
            "log_id": None,
            "space_id": None,
            "loss": 0.5,
            "acc": None,
        },
        {
            "id": 2,
            "run_id": "run",
            "timestamp": "2026-01-01T00:00:01+00:00",
            "run_name": "run",
            "step": 1,
            "log_id": None,
            "space_id": None,
            "loss": None,
            "acc": 0.9,
        },
    ]
    pq.write_table(pa.Table.from_pylist(legacy_rows), db_path.with_suffix(".parquet"))

    _restart("proj")

    logs = SQLiteStorage.get_logs("proj", "run")
    assert [(row["step"], row.get("loss"), row.get("acc")) for row in logs] == [
        (0, 0.5, None),
        (1, None, 0.9),
    ]
    assert "acc" not in logs[0]
    assert "loss" not in logs[1]


def test_legacy_parquet_with_json_blob_column_imports(storage):
    db_path = SQLiteStorage.init_db("proj")
    legacy_rows = [
        {
            "id": 1,
            "run_id": "run",
            "timestamp": "2026-01-01T00:00:00+00:00",
            "run_name": "run",
            "step": 0,
            "metrics": '{"loss": 0.5}',
        }
    ]
    pq.write_table(pa.Table.from_pylist(legacy_rows), db_path.with_suffix(".parquet"))

    _restart("proj")

    logs = SQLiteStorage.get_logs("proj", "run")
    assert len(logs) == 1
    assert logs[0]["loss"] == 0.5


def test_deleted_run_does_not_come_back(storage):
    SQLiteStorage.bulk_log("proj", "only", [{"loss": 1.0}], config={"lr": 0.1})
    SQLiteStorage.log(project="other", run="kept", metrics={"loss": 2.0})
    SQLiteStorage.export_to_parquet()
    parquet_path = SQLiteStorage.get_project_db_path("proj").with_suffix(".parquet")
    configs_path = parquet_path.with_name("proj_configs.parquet")
    assert pq.read_metadata(parquet_path).num_rows == 1
    assert pq.read_metadata(configs_path).num_rows == 1

    SQLiteStorage.delete_run("proj", "only", run_id="only")
    SQLiteStorage.export_to_parquet()

    assert pq.read_metadata(parquet_path).num_rows == 0
    assert pq.read_metadata(configs_path).num_rows == 0
    assert "loss" in pq.read_schema(parquet_path).names
    _restart("proj", "other")
    assert SQLiteStorage.get_runs("proj") == []
    assert SQLiteStorage.get_run_config("proj", "only") is None
    assert SQLiteStorage.get_runs("other") == ["kept"]


def test_empty_table_without_previous_export_writes_nothing(storage):
    db_path = SQLiteStorage.init_db("proj")

    SQLiteStorage.export_to_parquet()

    assert not db_path.with_suffix(".parquet").exists()


def test_unreadable_table_keeps_previous_export(storage, monkeypatch):
    SQLiteStorage.log(project="proj", run="run", metrics={"loss": 1.0})
    SQLiteStorage.export_to_parquet()
    parquet_path = SQLiteStorage.get_project_db_path("proj").with_suffix(".parquet")
    SQLiteStorage.log(project="proj", run="run", metrics={"loss": 0.5})
    monkeypatch.setattr(
        SQLiteStorage, "_try_read_table_rows", staticmethod(lambda *_: None)
    )

    SQLiteStorage.export_to_parquet()

    assert pq.read_metadata(parquet_path).num_rows == 1


def test_explicit_null_values_round_trip(storage):
    SQLiteStorage.bulk_log(
        "proj",
        "run1",
        [{"loss": 1.0, "note": None}, {"acc": 0.9}, {"loss": None, "acc": None}],
        config={"nullable": None, "control": 7},
    )
    SQLiteStorage.bulk_log("proj", "run2", [{"loss": 2.0}], config={"depth": 3})
    logs_before = SQLiteStorage.get_logs("proj", "run1")
    configs_before = {
        run: SQLiteStorage.get_run_config("proj", run) for run in ("run1", "run2")
    }
    assert logs_before[0]["note"] is None
    assert configs_before["run1"]["nullable"] is None

    SQLiteStorage.export_to_parquet()
    _restart("proj")

    logs_after = SQLiteStorage.get_logs("proj", "run1")
    configs_after = {
        run: SQLiteStorage.get_run_config("proj", run) for run in ("run1", "run2")
    }
    assert logs_after == logs_before
    assert "note" not in logs_after[1]
    assert configs_after == configs_before
    assert "nullable" not in configs_after["run2"]
    assert "depth" not in configs_after["run1"]


def test_null_keys_column_only_written_when_needed(storage):
    SQLiteStorage.log(project="plain", run="run", metrics={"loss": 0.5})
    SQLiteStorage.log(project="plain", run="run", metrics={"acc": 0.9})
    SQLiteStorage.log(
        project="nulls",
        run="run",
        metrics={"loss": None, "__trackio_null_keys__": 1},
    )
    before = SQLiteStorage.get_logs("nulls", "run")

    SQLiteStorage.export_to_parquet()

    plain = pq.read_schema(
        SQLiteStorage.get_project_db_path("plain").with_suffix(".parquet")
    )
    assert plain.names == [
        "id",
        "run_id",
        "timestamp",
        "run_name",
        "step",
        "log_id",
        "space_id",
        "loss",
        "acc",
    ]
    _restart("nulls")
    assert SQLiteStorage.get_logs("nulls", "run") == before
