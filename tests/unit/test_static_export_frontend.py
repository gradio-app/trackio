import json
import shutil
import subprocess
from pathlib import Path

import pytest

from trackio.sqlite_storage import SQLiteStorage

FRONTEND_DIR = Path(__file__).resolve().parents[2] / "trackio" / "frontend"
PROBE = Path(__file__).with_name("static_reader_probe.mjs")

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None
    or not (FRONTEND_DIR / "node_modules" / "hyparquet").exists(),
    reason="needs node and the frontend's installed dependencies",
)


def _read_with_static_frontend(export_dir, run):
    completed = subprocess.run(
        ["node", str(PROBE), str(FRONTEND_DIR), str(export_dir), run],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def test_static_frontend_reads_mixed_type_and_colliding_metrics(temp_dir, tmp_path):
    SQLiteStorage.bulk_log(
        "proj",
        "run",
        [
            {"lr": 0.1, "loss": 1.0, "run_id": 3.5},
            {"lr": "auto", "loss": 0.5, "note": None},
            {"lr": 0.2, "acc": 0.9},
        ],
        config={"run_name": "mine", "nullable": None, "depth": [1, "a"]},
    )

    SQLiteStorage.export_for_static_space("proj", tmp_path / "out")
    result = _read_with_static_frontend(tmp_path / "out", "run")

    assert sorted(result["metrics"]) == ["acc", "loss", "lr", "run_id"]
    scalar_logs = [
        {key: value for key, value in row.items() if key != "timestamp"}
        for row in result["scalarLogs"]
    ]
    assert scalar_logs == [
        {"lr": 0.1, "loss": 1.0, "run_id": 3.5, "step": 0},
        {"loss": 0.5, "step": 1},
        {"lr": 0.2, "acc": 0.9, "step": 2},
    ]
    assert [row.get("lr") for row in result["logs"]] == [0.1, "auto", 0.2]
    assert result["configs"] == {"run": {"run_name": "mine", "depth": [1, "a"]}}
