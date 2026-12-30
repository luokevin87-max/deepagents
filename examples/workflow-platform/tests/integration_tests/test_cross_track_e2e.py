"""Headless Playwright E2E gate for Ticket 21 cross-track chains.

Runs `tests/e2e/cross_track_e2e_child.py` with the current `.venv` interpreter (no
`-I` and no custom PYTHONPATH bootstrap) in a separate process group so pytest's
socket restrictions do not apply. When `WORKFLOW_PLATFORM_REQUIRE_E2E=1`, any
missing prerequisite, browser launch failure, timeout, or assertion failure is a
hard test failure (never skipped). Default runs skip cleanly if playwright/node
prerequisites are absent.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHILD_SCRIPT = ROOT / "tests" / "e2e" / "cross_track_e2e_child.py"
SKIP_CODE = 42


def _prereq_missing_reason() -> str | None:
    if importlib.util.find_spec("playwright") is None:
        return "playwright package is not installed in the current environment"
    if not shutil.which("npm") or not shutil.which("node"):
        return "npm/node is not installed"
    return None


def _process_group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_cross_track_headless_e2e_fixed_and_dynamic_chains() -> None:
    required = os.environ.get("WORKFLOW_PLATFORM_REQUIRE_E2E") == "1"
    missing_reason = _prereq_missing_reason()
    if missing_reason and not required:
        pytest.skip(missing_reason)

    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["WORKFLOW_PLATFORM_REQUIRE_E2E"] = "1" if required else "0"
    proc = subprocess.Popen(  # noqa: S603 - fixed local interpreter and script path
        [sys.executable, str(CHILD_SCRIPT)],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        try:
            stdout, _ = proc.communicate(timeout=540)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            stdout, _ = proc.communicate(timeout=30)
            pytest.fail(f"cross-track E2E child timed out after 540s; tail output:\n{(stdout or '')[-12000:]}")
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        for _ in range(40):
            if not _process_group_exists(proc.pid):
                break
            time.sleep(0.05)

    assert not _process_group_exists(proc.pid), "E2E child process group still has leftover processes"
    output = stdout or ""
    if proc.returncode == SKIP_CODE and not required:
        pytest.skip(f"E2E prerequisites unavailable in child process: {output[-2000:]}")
    assert proc.returncode == 0, f"cross-track E2E failed (exit={proc.returncode}):\n{output[-12000:]}"
    summary_lines = [line for line in output.splitlines() if line.startswith("E2E_SUMMARY: ")]
    assert summary_lines, f"missing E2E summary marker:\n{output[-4000:]}"
    summary = json.loads(summary_lines[-1][len("E2E_SUMMARY: ") :])
    artifact_dir = Path(summary["screenshots_dir"])
    assert artifact_dir.is_dir(), f"artifact dir missing: {artifact_dir}"
    for shot in ("chain1_fixed_succeeded.png", "chain2_dynamic_succeeded.png"):
        shot_path = artifact_dir / shot
        assert shot_path.is_file() and shot_path.stat().st_size > 0, f"missing screenshot {shot_path}"
