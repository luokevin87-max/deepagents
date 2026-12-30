"""Contracts for the `examples/workflow-platform` CI wiring.

The example (backend plus its `web/` frontend) is not a released `libs/`
package, so `ci.yml` runs it as plain jobs: `_test.yml`'s caller set is pinned
to exactly the `libs/` packages by `test_every_discovered_package_is_wired_into_ci`,
and the example has no release-please component. These tests pin the four
jobs' shape and gating, the `changes` job outputs and filters, and the
`CI Success` gate coverage for both example packages.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[4]
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"

BACKEND = "workflow-platform"
WEB = "workflow-platform-web"
PACKAGE_KEYS = (BACKEND, WEB)
# Mirrors `examples/workflow-platform/pyproject.toml`'s
# `requires-python = ">=3.11,<4.0"`; change both together.
BACKEND_MATRIX = ["3.11", "3.12", "3.13", "3.14"]
CHECKOUT_PIN = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
SETUP_NODE_PIN = "actions/setup-node@949feb2413d6458794dcd2491c4babbbce0c15c1"
GATE_STEP = "🎉 All Checks Passed"


def _load_workflow() -> dict[str, Any]:
    """Load `ci.yml` while normalizing PyYAML's YAML 1.1 `on` key."""
    workflow = yaml.safe_load(CI_WORKFLOW.read_text())
    workflow["on"] = workflow.pop(True, workflow.get("on"))
    return workflow


def _find_step(job: dict[str, Any], *, name: str) -> dict[str, Any]:
    """Return one named step of a job."""
    matches = [step for step in job["steps"] if step.get("name") == name]
    assert len(matches) == 1, f"expected one {name!r} step, found {len(matches)}"
    return matches[0]


def _gate_step(workflow: dict[str, Any]) -> dict[str, Any]:
    """Return the `CI Success` aggregation step."""
    return _find_step(workflow["jobs"]["ci_success"], name=GATE_STEP)


def _changes_filters(workflow: dict[str, Any]) -> dict[str, list[str]]:
    """Return the parsed `changes` job path filters."""
    step = _find_step(workflow["jobs"]["changes"], name="🔍 Check for changes")
    return yaml.safe_load(step["with"]["filters"])


@pytest.mark.parametrize("package", PACKAGE_KEYS)
@pytest.mark.parametrize("prefix", ["lint", "test"])
def test_jobs_gate_on_their_changes_output(package: str, prefix: str) -> None:
    """Each of the four jobs runs only on its filter match, or on push."""
    job = _load_workflow()["jobs"][f"{prefix}-{package}"]
    assert job["needs"] == "changes"
    assert job["if"] == (
        f"needs.changes.outputs.{package} == 'true' || github.event_name == 'push'"
    )


def test_backend_lint_job_calls_the_shared_lint_workflow() -> None:
    """The backend lint job reuses `_lint.yml` for the example directory."""
    job = _load_workflow()["jobs"]["lint-workflow-platform"]
    assert job["uses"] == "./.github/workflows/_lint.yml"
    assert job["with"] == {
        "working-directory": "examples/workflow-platform",
        "python-version": "3.12",
    }


def test_backend_test_job_is_a_plain_matrix_job() -> None:
    """The example cannot go through `_test.yml`; it gets a plain job."""
    job = _load_workflow()["jobs"]["test-workflow-platform"]
    assert "uses" not in job
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == 20
    assert job["permissions"] == {"contents": "read"}
    assert job["env"]["UV_FROZEN"] == "true"
    assert job["strategy"]["fail-fast"] is False
    assert job["strategy"]["matrix"]["python-version"] == BACKEND_MATRIX


def test_no_reusable_test_workflow_job_targets_the_example() -> None:
    """`_test.yml` callers stay pinned to the `libs/` packages.

    `test_every_discovered_package_is_wired_into_ci` requires the caller set
    to equal the `libs/**/pyproject.toml` directories exactly; pointing one at
    the example would break it.
    """
    jobs = _load_workflow()["jobs"].values()
    callers = {
        job["with"]["working-directory"]
        for job in jobs
        if isinstance(job, dict) and str(job.get("uses", "")).endswith("_test.yml")
    }
    assert not any(directory.startswith("examples/") for directory in callers)


def test_backend_test_job_installs_and_verifies_a_clean_tree() -> None:
    """The job syncs the test group, runs the package Makefile, checks git."""
    job = _load_workflow()["jobs"]["test-workflow-platform"]
    assert job["defaults"]["run"]["working-directory"] == (
        "examples/workflow-platform"
    )
    setups = [
        step
        for step in job["steps"]
        if step.get("uses") == "./.github/actions/uv_setup"
    ]
    assert len(setups) == 1
    assert setups[0]["with"] == {
        "python-version": "${{ matrix.python-version }}",
        "cache-suffix": "test-workflow-platform",
        "working-directory": "examples/workflow-platform",
    }
    runs = [step.get("run", "") for step in job["steps"]]
    assert any("uv sync --group test" in run for run in runs)
    assert any(
        'make test COV_ARGS= PYTEST_EXTRA="-q"' in run for run in runs
    )
    assert any("nothing to commit, working tree clean" in run for run in runs)


@pytest.mark.parametrize(
    ("job_name", "script"),
    [
        ("lint-workflow-platform-web", "npm run typecheck"),
        ("test-workflow-platform-web", "npm run test:unit && npm run build"),
    ],
)
def test_web_jobs_pin_actions_and_run_their_scripts(
    job_name: str, script: str
) -> None:
    """Both web jobs pin their actions and run the package's npm scripts."""
    job = _load_workflow()["jobs"][job_name]
    assert job["defaults"]["run"]["working-directory"] == (
        "examples/workflow-platform/web"
    )
    uses = [str(step.get("uses", "")) for step in job["steps"]]
    assert CHECKOUT_PIN in uses
    assert SETUP_NODE_PIN in uses
    node_steps = [
        step
        for step in job["steps"]
        if str(step.get("uses", "")).startswith("actions/setup-node@")
    ]
    assert len(node_steps) == 1
    assert node_steps[0]["with"]["node-version"] == "24"
    runs = " ".join(step.get("run", "") for step in job["steps"])
    assert "npm ci" in runs
    assert script in runs


@pytest.mark.parametrize("package", PACKAGE_KEYS)
def test_changes_job_exposes_each_example_package(package: str) -> None:
    """The `changes` job maps each example package to its filter output."""
    outputs = _load_workflow()["jobs"]["changes"]["outputs"]
    # The closing `}}` lives in a non-f string: an f-string would escape it
    # down to a single `}`.
    expected = (
        "${{ steps.curated-apply.outputs.only != 'true' && "
        f"steps.filter.outputs.{package} == 'true' "
        "}}"
    )
    assert outputs[package] == expected


def test_changes_filters_cover_both_example_packages() -> None:
    """Path filters pin which changes trigger the example jobs.

    The backend filter intentionally also matches `web/` (negation patterns
    are forbidden in this file), so a web-only change also runs the backend
    lint/test jobs.
    """
    filters = _changes_filters(_load_workflow())
    assert filters[BACKEND] == [
        "examples/workflow-platform/**",
        "libs/deepagents/**",
        "libs/partners/quickjs/**",
        ".github/workflows/ci.yml",
        ".github/workflows/_lint.yml",
        ".github/actions/**",
    ]
    assert filters[WEB] == [
        "examples/workflow-platform/web/**",
        ".github/workflows/ci.yml",
        ".github/actions/**",
    ]
    patterns = [pattern for values in filters.values() for pattern in values]
    assert not any(pattern.startswith("!") for pattern in patterns)


def test_ci_success_gates_on_both_example_packages() -> None:
    """The gate needs the four jobs and both packages in its list."""
    workflow = _load_workflow()
    needs = workflow["jobs"]["ci_success"]["needs"]
    packages_line = next(
        line.strip()
        for line in _gate_step(workflow)["run"].splitlines()
        if line.strip().startswith("packages =")
    )
    packages = packages_line.split('"')[1].split()
    for package in PACKAGE_KEYS:
        assert package in packages
        for prefix in ("lint", "test"):
            assert f"{prefix}-{package}" in needs


def _run_gate(
    tmp_path: Path, workflow: dict[str, Any], selection: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run the real gate step with every needed job succeeding."""
    needs = {
        name: {"result": "success"}
        for name in workflow["jobs"]["ci_success"]["needs"]
    }
    return subprocess.run(
        ["bash", "-c", _gate_step(workflow)["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "EVENT_NAME": "pull_request",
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
        timeout=10,
    )


def test_gate_fails_closed_when_an_example_selection_is_missing(
    tmp_path: Path,
) -> None:
    """A dropped `changes` output must fail the gate, not silently skip jobs."""
    workflow = _load_workflow()
    selection = {
        **{
            name.removeprefix("lint-"): "true"
            for name in workflow["jobs"]
            if name.startswith("lint-")
        },
        "talon-src": "true",
        "release-scripts": "true",
    }
    del selection[BACKEND]
    completed = _run_gate(tmp_path, workflow, selection)
    assert completed.returncode == 1
    assert f"Invalid selection: {BACKEND}=" in completed.stderr
