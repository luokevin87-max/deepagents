"""Environment-gated live D3 load baseline test (real uvicorn + Postgres).

Enable explicitly with `WORKFLOW_RUN_LOAD_BASELINE=1`. Uses only `workflow_load_test`
and a temporary output JSON unless overridden by `WORKFLOW_LOAD_DSN`.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
from pathlib import Path

import pytest
from psycopg.conninfo import conninfo_to_dict


def _load_run_baseline() -> object:
    """Load `run_baseline` from `scripts/load_baseline.py` by file path (cwd/sys.path independent)."""
    script = Path(__file__).resolve().parents[2] / "scripts" / "load_baseline.py"
    spec = importlib.util.spec_from_file_location("wf_load_baseline_script", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.run_baseline


_DSN = os.environ.get("WORKFLOW_LOAD_DSN", "postgresql://postgres:postgres@127.0.0.1:55432/workflow_load_test")
_ENABLED = os.environ.get("WORKFLOW_RUN_LOAD_BASELINE") == "1"


@pytest.mark.skipif(not _ENABLED, reason="set WORKFLOW_RUN_LOAD_BASELINE=1 to run the real D3 load baseline")
def test_d3_load_baseline_live_thresholds(tmp_path: Path) -> None:
    """Run the real 20+20 benchmark and assert thresholds, zero errors, and no 409 conflicts."""
    assert conninfo_to_dict(_DSN).get("dbname") == "workflow_load_test"
    run_baseline = _load_run_baseline()
    report = asyncio.run(
        run_baseline(
            dsn=_DSN,
            out_path=tmp_path / "d3-load-baseline.json",
            running_count=20,
            pending_count=20,
            sse_runs=40,
            warmup_seconds=2.0,
            window_seconds=10.0,
            put_concurrency=10,
            get_concurrency=5,
        )
    )
    assert report["pass"] is True
    assert report["mid_window_state_ok"] is True
    put = report["api"]["draft_save_put"]
    get = report["api"]["pending_interrupts_get"]
    assert put["error_rate"] == 0.0 and get["error_rate"] == 0.0
    assert report["api"]["http_status_counts"].get("409", 0) == 0
    assert put["sample_count"] > 0 and get["sample_count"] > 0
    assert put["p95_ms"] <= 500 and get["p95_ms"] <= 500
    assert report["sse"]["p95_ms"] <= 1000 and report["sse"]["sample_count"] >= 40
