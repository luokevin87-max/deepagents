"""Unit tests for the project workflow store."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from deepagents_code import workflow_store

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize("name", ["audit", "audit-api", "invoice_check", "a1"])
def test_validate_workflow_name_accepts_valid_names(name: str) -> None:
    assert workflow_store.validate_workflow_name(name) == name


@pytest.mark.parametrize(
    "name",
    ["", "   ", "../evil", "a/b", "UPPER", "has space", ".hidden", "a.b", "x" * 65],
)
def test_validate_workflow_name_rejects_invalid_names(name: str) -> None:
    with pytest.raises(workflow_store.WorkflowStoreError):
        workflow_store.validate_workflow_name(name)


def test_workflow_path_is_inside_workflows_dir(tmp_path: Path) -> None:
    path = workflow_store.workflow_path(tmp_path, "audit")

    assert path == tmp_path / ".deepagents" / "workflows" / "audit.js"


def test_workflow_path_rejects_traversal(tmp_path: Path) -> None:
    with pytest.raises(workflow_store.WorkflowStoreError):
        workflow_store.workflow_path(tmp_path, "../escape")


def test_write_then_read_roundtrip(tmp_path: Path) -> None:
    script = "const meta = { name: 'audit', phases: ['scan'] };\nreturn 1;\n"

    path = workflow_store.write_workflow(tmp_path, "audit", script)

    assert path.read_text(encoding="utf-8") == script
    assert workflow_store.read_workflow(tmp_path, "audit") == script
    leftovers = list(path.parent.glob("*.tmp"))
    assert leftovers == []


def test_write_overwrites_existing_workflow(tmp_path: Path) -> None:
    workflow_store.write_workflow(tmp_path, "audit", "first")
    workflow_store.write_workflow(tmp_path, "audit", "second")

    assert workflow_store.read_workflow(tmp_path, "audit") == "second"


def test_read_missing_workflow_raises(tmp_path: Path) -> None:
    with pytest.raises(workflow_store.WorkflowStoreError, match="not found"):
        workflow_store.read_workflow(tmp_path, "missing")


def test_list_workflows_returns_sorted_valid_names(tmp_path: Path) -> None:
    directory = workflow_store.workflows_dir(tmp_path)
    directory.mkdir(parents=True)
    (directory / "zeta.js").write_text("", encoding="utf-8")
    (directory / "alpha.js").write_text("", encoding="utf-8")
    (directory / "notes.txt").write_text("", encoding="utf-8")
    (directory / "Bad Name.js").write_text("", encoding="utf-8")
    (directory / "nested").mkdir()

    assert workflow_store.list_workflows(tmp_path) == ["alpha", "zeta"]


def test_list_workflows_missing_dir_returns_empty(tmp_path: Path) -> None:
    assert workflow_store.list_workflows(tmp_path) == []


def test_write_rejects_invalid_name_without_creating_files(tmp_path: Path) -> None:
    with pytest.raises(workflow_store.WorkflowStoreError):
        workflow_store.write_workflow(tmp_path, "../evil", "x")

    assert not (tmp_path / ".deepagents").exists()
