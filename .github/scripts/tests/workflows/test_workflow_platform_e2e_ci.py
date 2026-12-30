"""Contracts for the `e2e-workflow-platform` job and its CI Success gate wiring."""

from __future__ import annotations

import json
import os
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[4]
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
JOB = "e2e-workflow-platform"
CHECKOUT_PIN = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
SETUP_NODE_PIN = "actions/setup-node@949feb2413d6458794dcd2491c4babbbce0c15c1"


def _load_workflow() -> dict[str, Any]:
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    workflow["on"] = workflow.pop(True, workflow.get("on"))
    return workflow


def _gate_step(workflow: dict[str, Any]) -> dict[str, Any]:
    matches = [step for step in workflow["jobs"]["ci_success"]["steps"] if step.get("name") == "🎉 All Checks Passed"]
    assert len(matches) == 1
    return matches[0]


def test_e2e_job_is_plain_gated_job_with_postgres_service() -> None:
    workflow = _load_workflow()
    assert JOB in workflow["jobs"]
    assert not JOB.startswith(("test-", "lint-"))
    job = workflow["jobs"][JOB]
    assert "uses" not in job
    assert job["needs"] == "changes"
    assert job["if"] == "needs.changes.outputs.workflow-platform == 'true' || github.event_name == 'push'"
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == 20
    assert job["permissions"] == {"contents": "read"}
    assert job["env"]["UV_FROZEN"] == "true"
    assert job["defaults"]["run"]["working-directory"] == "examples/workflow-platform"

    pg = job["services"]["postgres"]
    assert pg["image"] == "postgres:16-alpine"
    assert pg["env"]["POSTGRES_USER"] == "postgres"
    assert pg["env"]["POSTGRES_PASSWORD"] == "postgres"
    assert pg["env"]["POSTGRES_DB"] == "workflow_t21"
    assert "5432:5432" in [str(p) for p in pg["ports"]]
    assert "pg_isready" in pg["options"]


def test_e2e_job_steps_pin_actions_install_browsers_and_require_e2e() -> None:
    job = _load_workflow()["jobs"][JOB]
    uses = [str(s.get("uses", "")) for s in job["steps"]]
    assert CHECKOUT_PIN in uses and SETUP_NODE_PIN in uses

    uv_steps = [s for s in job["steps"] if s.get("uses") == "./.github/actions/uv_setup"]
    assert len(uv_steps) == 1
    assert uv_steps[0]["with"] == {
        "python-version": "3.12",
        "cache-suffix": JOB,
        "working-directory": "examples/workflow-platform",
    }

    npm_steps = [s for s in job["steps"] if s.get("run") == "npm ci"]
    assert len(npm_steps) == 1
    assert npm_steps[0]["working-directory"] == "examples/workflow-platform/web"
    node_step = next(s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/setup-node@"))
    assert node_step["with"]["node-version"] == "24"

    runs = " ".join(str(s.get("run", "")) for s in job["steps"])
    assert "uv sync --group test" in runs
    assert "uv run --no-sync playwright install --with-deps chromium" in runs
    assert "WORKFLOW_PLATFORM_REQUIRE_E2E=1" in runs
    assert "tests/integration_tests/test_cross_track_e2e.py" in runs
    assert "tests/integration_tests/test_cross_track_pg_live.py" in runs
    assert "postgresql://postgres:postgres@127.0.0.1:5432/workflow_t21" in runs
    assert "workflow_t22" in runs and "CREATE DATABASE workflow_t22" in runs
    for t22_test in (
        "tests/integration_tests/test_audit_postgres_live.py",
        "tests/integration_tests/test_recovery_postgres_live.py",
        "tests/integration_tests/test_compose_runtime_live.py",
        "tests/integration_tests/test_postgres_atomic_leases_live.py",
    ):
        assert t22_test in runs
    assert any("nothing to commit, working tree clean" in str(s.get("run", "")) for s in job["steps"])


def test_e2e_job_runs_t22_pg_tests_against_t22_database() -> None:
    job = _load_workflow()["jobs"][JOB]
    create_steps = [s for s in job["steps"] if "CREATE DATABASE workflow_t22" in str(s.get("run", ""))]
    assert len(create_steps) == 1
    assert "pg_database" in create_steps[0]["run"]
    assert "postgresql://postgres:postgres@127.0.0.1:5432/postgres" in create_steps[0]["run"]

    expected_files = {
        "tests/integration_tests/test_audit_postgres_live.py",
        "tests/integration_tests/test_recovery_postgres_live.py",
        "tests/integration_tests/test_compose_runtime_live.py",
        "tests/integration_tests/test_postgres_atomic_leases_live.py",
    }
    pg_steps = [
        s
        for s in job["steps"]
        if "test_audit_postgres_live.py" in str(s.get("run", "")) and "workflow_t22" in str(s.get("run", ""))
    ]
    assert len(pg_steps) == 1
    cmd = str(pg_steps[0]["run"])
    assert "pytest -q -p no:xdist" in cmd
    for filename in expected_files:
        assert filename in cmd
    assert "test_cross_track_pg_live.py" not in cmd
    assert "test_cross_track_e2e.py" not in cmd


def test_e2e_job_includes_agent_platform_pg_and_e2e_steps_before_clean_check() -> None:
    job = _load_workflow()["jobs"][JOB]
    steps = job["steps"]
    names = [str(s.get("name")) for s in steps]
    clean_idx = names.index("🧹 Verify Clean Working Directory")
    assert clean_idx == len(steps) - 1

    pg_steps = [s for s in steps if s.get("name") == "Run Agent Platform PG Live Tests"]
    assert len(pg_steps) == 1
    pg_run = str(pg_steps[0]["run"])
    assert "WORKFLOW_PLATFORM_TEST_PG_DSN=postgresql://postgres:postgres@127.0.0.1:5432/workflow_t22" in pg_run
    assert "pytest -q -p no:xdist tests/integration_tests/" in pg_run
    assert "--disable-socket" not in pg_run
    for key in ("agent_platform_smoke_live", "agent_runtime_pg_live", "agent_registry_pg_live"):
        assert key in pg_run

    e2e_steps = [s for s in steps if s.get("name") == "Run Agent Platform E2E"]
    assert len(e2e_steps) == 1
    e2e_run = str(e2e_steps[0]["run"])
    assert "WORKFLOW_PLATFORM_REQUIRE_E2E=1" in e2e_run
    assert "pytest -q -p no:xdist tests/integration_tests/" in e2e_run
    assert "--disable-socket" not in e2e_run
    assert "agent_platform_e2e" in e2e_run and "agent_e2e_smoke" in e2e_run

    assert names.index("Run Agent Platform PG Live Tests") < clean_idx
    assert names.index("Run Agent Platform E2E") < clean_idx


def test_playwright_is_in_platform_test_group_and_lock() -> None:
    pkg_dir = ROOT / "examples" / "workflow-platform"
    pyproject = tomllib.loads((pkg_dir / "pyproject.toml").read_text(encoding="utf-8"))
    deps = pyproject["dependency-groups"]["test"]
    assert any(d.startswith("playwright") for d in deps), deps
    lock_text = (pkg_dir / "uv.lock").read_text(encoding="utf-8")
    assert 'name = "playwright"' in lock_text and 'name = "greenlet"' in lock_text


def _run_gate(workflow: dict[str, Any], *, event: str, wf_selected: str, e2e_result: str, omit_e2e: bool = False) -> subprocess.CompletedProcess[str]:
    needs = {name: {"result": "success"} for name in workflow["jobs"]["ci_success"]["needs"]}
    if omit_e2e:
        needs.pop(JOB, None)
    else:
        needs[JOB] = {"result": e2e_result}
    selection = {
        **{name.removeprefix("lint-"): "true" for name in workflow["jobs"] if name.startswith("lint-")},
        "workflow-platform": wf_selected,
        "talon-src": "true",
        "release-scripts": "true",
    }
    return subprocess.run(  # noqa: S603 - executing repository CI gate shell step
        ["bash", "-c", _gate_step(workflow)["run"]],
        cwd=ROOT,
        env={
            **os.environ,
            "EVENT_NAME": event,
            "REPO": "",
            "CHANGES_RESULT": "success",
            "LOCKFILES_RESULT": "success",
            "HYGIENE_RESULT": "success",
            "CURATED_APPLY_ONLY": "false",
            "CURATED_APPLY_PARENT_CONCLUSION": "success",
            "NEEDS": json.dumps(needs),
            "SELECTION": json.dumps(selection),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )


@pytest.mark.parametrize(
    ("event", "wf_selected", "e2e_result", "omit_e2e", "passes"),
    [
        ("pull_request", "false", "skipped", False, True),
        ("pull_request", "true", "success", False, True),
        ("pull_request", "true", "skipped", False, False),
        ("pull_request", "false", "failure", False, False),
        ("push", "false", "skipped", False, False),
        ("push", "false", "success", False, True),
        ("pull_request", "true", "success", True, False),
    ],
)
def test_ci_success_gate_handles_e2e_selection_and_skips(
    event: str, wf_selected: str, e2e_result: str, omit_e2e: bool, passes: bool
) -> None:
    workflow = _load_workflow()
    assert JOB in workflow["jobs"]["ci_success"]["needs"]
    completed = _run_gate(workflow, event=event, wf_selected=wf_selected, e2e_result=e2e_result, omit_e2e=omit_e2e)
    assert (completed.returncode == 0) is passes, completed.stdout + completed.stderr


def test_makefile_has_test_e2e_target() -> None:
    makefile = (ROOT / "examples" / "workflow-platform" / "Makefile").read_text(encoding="utf-8")
    assert "\ntest-e2e:" in makefile
    assert "WORKFLOW_PLATFORM_REQUIRE_E2E=1" in makefile
    assert "tests/integration_tests/test_cross_track_e2e.py" in makefile
    assert not (ROOT / "examples" / "workflow-platform" / "tests" / "unit_tests" / "test_cross_track_e2e.py").exists()
