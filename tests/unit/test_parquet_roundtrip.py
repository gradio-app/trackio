import os
from contextlib import contextmanager
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from trackio.sqlite_storage import SQLiteStorage


def _export_and_restart(project="proj"):
    db_path = SQLiteStorage.get_project_db_path(project)
    SQLiteStorage._export_project_to_parquet(db_path)
    os.unlink(db_path)
    SQLiteStorage.import_from_parquet()


def test_mixed_type_metric_round_trips(temp_dir):
    SQLiteStorage.log(project="proj", run="run", metrics={"lr": 0.1, "loss": 1.0})
    SQLiteStorage.log(project="proj", run="run", metrics={"lr": "auto", "loss": 0.5})
    SQLiteStorage.log(project="proj", run="run", metrics={"lr": [1, "a"]})
    before = SQLiteStorage.get_logs("proj", "run")

    _export_and_restart()

    after = SQLiteStorage.get_logs("proj", "run")
    assert after == before
    assert [row.get("lr") for row in after] == [0.1, "auto", [1, "a"]]


def test_colliding_sparse_and_null_keys_round_trip(temp_dir):
    SQLiteStorage.bulk_log(
        "proj",
        "run",
        [{"id": 7, "run_name": "mine", "note": None}, {"loss": 0.5}, {"acc": 0.9}],
        config={"run_name": "mine", "nullable": None},
    )
    logs = SQLiteStorage.get_logs("proj", "run")
    config = SQLiteStorage.get_run_config("proj", "run")

    _export_and_restart()

    assert SQLiteStorage.get_runs("proj") == ["run"]
    assert SQLiteStorage.get_logs("proj", "run") == logs
    assert SQLiteStorage.get_run_config("proj", "run") == config


def test_deleted_run_does_not_come_back(temp_dir):
    SQLiteStorage.bulk_log("proj", "only", [{"loss": 1.0}], config={"lr": 0.1})
    db_path = SQLiteStorage.get_project_db_path("proj")
    SQLiteStorage._export_project_to_parquet(db_path)
    assert pq.read_metadata(db_path.with_suffix(".parquet")).num_rows == 1

    SQLiteStorage.delete_run("proj", "only", run_id="only")
    _export_and_restart()

    assert SQLiteStorage.get_runs("proj") == []
    assert SQLiteStorage.get_run_config("proj", "only") is None


def _log_wide_sparse_project(rows=100, width=40):
    metrics = []
    for i in range(rows):
        row = {f"m{i % width}": float(i)}
        if i % 3 == 0:
            row["explicit_null"] = None
        if i % 10 == 0:
            row["mixed"] = "text" if i % 20 else [i, "a"]
        metrics.append(row)
    SQLiteStorage.bulk_log("proj", "run", metrics, steps=list(range(rows)))
    SQLiteStorage.bulk_log_system(
        "proj", "run", [{f"gpu{i % 7}": float(i)} for i in range(rows)]
    )
    return metrics


def test_wide_sparse_import_streams_bounded_sparse_batches(temp_dir, monkeypatch):
    batch_rows = 16
    metrics = _log_wide_sparse_project()
    logs = SQLiteStorage.get_logs("proj", "run")
    system_logs = SQLiteStorage.get_system_logs("proj", "run")
    assert "explicit_null" in logs[0] and logs[0]["explicit_null"] is None
    assert "explicit_null" not in logs[1]

    events = []
    open_parquet = SQLiteStorage._open_flattened_parquet
    convert_batch = SQLiteStorage._rows_to_sql_table_rows

    @contextmanager
    def spy_open(parquet_path, table, batch_size=None):
        def read(row_batches):
            for rows in row_batches:
                events.append(("read", parquet_path.name, len(rows)))
                yield rows

        with open_parquet(parquet_path, table, batch_size) as (row_batches, metadata):
            yield read(row_batches), metadata

    def spy_convert(rows, table, metadata=None):
        absent_cells = sum(
            value is None
            for row in rows
            for key, value in row.items()
            if key not in SQLiteStorage._PARQUET_STRUCTURAL_COLUMNS[table]
        )
        events.append(("convert", table, len(rows), absent_cells))
        return convert_batch(rows, table, metadata)

    monkeypatch.setattr(SQLiteStorage, "_PARQUET_IMPORT_BATCH_ROWS", batch_rows)
    monkeypatch.setattr(
        SQLiteStorage, "_open_flattened_parquet", staticmethod(spy_open)
    )
    monkeypatch.setattr(
        SQLiteStorage, "_rows_to_sql_table_rows", staticmethod(spy_convert)
    )

    _export_and_restart()

    assert SQLiteStorage.get_logs("proj", "run") == logs
    assert SQLiteStorage.get_system_logs("proj", "run") == system_logs

    metric_events = [
        event for event in events if event[1] in ("proj.parquet", "metrics")
    ]
    expected_sizes = [batch_rows] * (len(metrics) // batch_rows) + [
        len(metrics) % batch_rows
    ]
    assert len(expected_sizes) > 1
    assert [event[0] for event in metric_events] == ["read", "convert"] * len(
        expected_sizes
    )
    assert [event[2] for event in metric_events] == [
        size for size in expected_sizes for _ in range(2)
    ]
    assert all(event[3] == 0 for event in events if event[0] == "convert")
    assert max(event[2] for event in events) <= batch_rows


def test_failed_batched_import_keeps_existing_rows(temp_dir, monkeypatch):
    _log_wide_sparse_project()
    db_path = SQLiteStorage.get_project_db_path("proj")
    SQLiteStorage._export_project_to_parquet(db_path)
    SQLiteStorage.bulk_log("proj", "run", [{"only_in_db": 1.0}], steps=[1000])
    logs = SQLiteStorage.get_logs("proj", "run")
    assert logs[-1]["only_in_db"] == 1.0

    calls = []
    convert_batch = SQLiteStorage._rows_to_sql_table_rows

    def failing_convert(rows, table, metadata=None):
        calls.append(table)
        if len(calls) == 3:
            raise RuntimeError("boom")
        return convert_batch(rows, table, metadata)

    monkeypatch.setattr(SQLiteStorage, "_PARQUET_IMPORT_BATCH_ROWS", 16)
    monkeypatch.setattr(
        SQLiteStorage, "_rows_to_sql_table_rows", staticmethod(failing_convert)
    )

    with pytest.raises(RuntimeError, match="boom"):
        SQLiteStorage.import_from_parquet()

    assert calls == ["metrics"] * 3
    assert SQLiteStorage.get_logs("proj", "run") == logs


def test_import_reads_metadata_and_batches_from_one_open_file(temp_dir, monkeypatch):
    _log_wide_sparse_project()
    logs = SQLiteStorage.get_logs("proj", "run")
    system_logs = SQLiteStorage.get_system_logs("proj", "run")
    db_path = SQLiteStorage.get_project_db_path("proj")
    SQLiteStorage._export_project_to_parquet(db_path)
    parquet_path = db_path.with_suffix(".parquet")

    opened = []
    parquet_file_cls = pq.ParquetFile

    class CountingParquetFile(parquet_file_cls):
        def __init__(self, source, *args, **kwargs):
            opened.append(Path(source))
            super().__init__(source, *args, **kwargs)

    def fail_read_schema(*args, **kwargs):
        raise AssertionError("schema must come from the open ParquetFile")

    monkeypatch.setattr(pq, "ParquetFile", CountingParquetFile)
    monkeypatch.setattr(pq, "read_schema", fail_read_schema)

    SQLiteStorage.import_from_parquet()

    assert parquet_path in opened
    assert len(opened) == len(set(opened))
    assert SQLiteStorage.get_logs("proj", "run") == logs
    assert SQLiteStorage.get_system_logs("proj", "run") == system_logs
