"""Read and write project workflow scripts under `.deepagents/workflows`.

Workflow scripts are project assets: one `<name>.js` file per workflow in the
project's `.deepagents/workflows` directory. This module owns path and naming
rules so the CLI commands and the dynamic-workflow tests agree on what a valid
workflow name and location are. It stays standard-library only; script
validation lives in `langchain_quickjs`.
"""

from __future__ import annotations

import os
import re
import tempfile
from contextlib import suppress
from pathlib import Path

WORKFLOWS_DIRNAME = "workflows"
"""Directory under `.deepagents/` that holds workflow scripts."""

WORKFLOW_SUFFIX = ".js"
"""File extension of workflow scripts."""

WORKFLOW_RUNNER_GRAPH_ID = "workflow_runner"
"""Registered graph id that executes workflow scripts in background runs."""

_MAX_NAME_LENGTH = 64
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class WorkflowStoreError(ValueError):
    """Raised when a workflow name, path, or file is invalid."""


def validate_workflow_name(name: str) -> str:
    """Validate and normalize a workflow name.

    Args:
        name: Candidate workflow name (the file stem).

    Returns:
        The stripped workflow name.

    Raises:
        WorkflowStoreError: If the name is empty, too long, or contains
            characters that could escape the workflows directory.
    """
    candidate = name.strip()
    if not candidate:
        msg = "workflow name must not be empty"
        raise WorkflowStoreError(msg)
    if len(candidate) > _MAX_NAME_LENGTH or not _NAME_RE.fullmatch(candidate):
        msg = (
            f"invalid workflow name {name!r}: use lowercase letters, digits, "
            f"'-' or '_' starting with a letter or digit (max {_MAX_NAME_LENGTH} chars)"
        )
        raise WorkflowStoreError(msg)
    return candidate


def workflows_dir(project_root: Path) -> Path:
    """Return the `.deepagents/workflows` directory for a project root.

    Args:
        project_root: Project root directory.

    Returns:
        Path to the workflows directory (which may not exist yet).
    """
    return Path(project_root) / ".deepagents" / WORKFLOWS_DIRNAME


def workflow_path(project_root: Path, name: str) -> Path:
    """Return the script path for a workflow name.

    Args:
        project_root: Project root directory.
        name: Workflow name; validated before building the path.

    Returns:
        Path to `<project_root>/.deepagents/workflows/<name>.js`.
    """
    normalized = validate_workflow_name(name)
    return workflows_dir(project_root) / f"{normalized}{WORKFLOW_SUFFIX}"


def list_workflows(project_root: Path) -> list[str]:
    """List workflow names stored in the project.

    Args:
        project_root: Project root directory.

    Returns:
        Sorted workflow names whose file names pass validation. A missing
        directory yields an empty list.
    """
    directory = workflows_dir(project_root)
    if not directory.is_dir():
        return []
    names: list[str] = []
    for entry in directory.iterdir():
        if not entry.is_file() or entry.suffix != WORKFLOW_SUFFIX:
            continue
        if len(entry.stem) <= _MAX_NAME_LENGTH and _NAME_RE.fullmatch(entry.stem):
            names.append(entry.stem)
    return sorted(names)


def read_workflow(project_root: Path, name: str) -> str:
    """Read a workflow script from the project.

    Args:
        project_root: Project root directory.
        name: Workflow name.

    Returns:
        The script text.

    Raises:
        WorkflowStoreError: If the name is invalid or the file cannot be read.
    """
    path = workflow_path(project_root, name)
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        msg = f"workflow {name!r} not found at {path}"
        raise WorkflowStoreError(msg) from exc
    except OSError as exc:
        msg = f"could not read workflow {name!r} at {path}: {exc}"
        raise WorkflowStoreError(msg) from exc


def write_workflow(project_root: Path, name: str, script: str) -> Path:
    """Atomically write a workflow script into the project.

    Args:
        project_root: Project root directory.
        name: Workflow name.
        script: Full JavaScript workflow script text.

    Returns:
        The path written.

    Raises:
        WorkflowStoreError: If the name is invalid or the file cannot be
            written.
    """
    path = workflow_path(project_root, name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, script)
    except OSError as exc:
        msg = f"could not write workflow {name!r} at {path}: {exc}"
        raise WorkflowStoreError(msg) from exc
    return path


def _atomic_write(path: Path, content: str) -> None:
    """Write `content` to `path` via a temporary file and `os.replace`."""
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        Path(tmp_name).replace(path)
    except BaseException:
        with suppress(OSError):
            Path(tmp_name).unlink()
        raise
