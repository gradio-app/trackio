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


def test_legacy_parquet_without_metadata_imports(storage):
    db_path = SQLiteStorage.init_db("proj")
    base = {"run_id": "run", "run_name": "run", "log_id": None, "space_id": None}
    legacy_rows = [
        {**base, "id": 1, "timestamp": "t0", "step": 0, "loss": 0.5, "acc": None},
        {**base, "id": 2, "timestamp": "t1", "step": 1, "loss": None, "acc": 0.9},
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
