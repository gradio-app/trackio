from datetime import datetime

import pytest

from trackio.imports import import_tf_events
from trackio.sqlite_storage import SQLiteStorage


def test_import_tf_events_keeps_wall_time_as_iso_utc(temp_dir, tmp_path):
    pytest.importorskip("tbparse")
    tensorboardX = pytest.importorskip("tensorboardX")
    writer = tensorboardX.SummaryWriter(str(tmp_path / "events" / "run"))
    for step, wall_time in enumerate([1_750_000_000.0, 1_750_000_005.5]):
        writer.add_scalar("loss", 1.0 / (step + 1), step, walltime=wall_time)
    writer.close()

    import_tf_events(tmp_path / "events", project="tb_import")

    rows = SQLiteStorage.get_metric_values("tb_import", "run", "loss")
    assert [row["timestamp"] for row in rows] == [
        "2025-06-15T15:06:40+00:00",
        "2025-06-15T15:06:45.500000+00:00",
    ]
    assert all(datetime.fromisoformat(row["timestamp"]).tzinfo for row in rows)
    window = SQLiteStorage.get_metric_values(
        "tb_import", "run", "loss", at_time="2025-06-15T15:06:45Z", window=1
    )
    assert [row["step"] for row in window] == [1]
