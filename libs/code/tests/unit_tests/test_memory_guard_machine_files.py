"""Tests for whole-file `machine_files` protection in `ManagedMemoryGuardMiddleware`."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast

import pytest
from deepagents.backends.filesystem import FilesystemBackend
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest

from deepagents_code.memory_guard import (
    ManagedMemoryGuardMiddleware,
    scene_memory_machine_files,
)
from deepagents_code.onboarding import (
    ONBOARDING_NAME_MEMORY_END,
    ONBOARDING_NAME_MEMORY_START,
)

if TYPE_CHECKING:
    from pathlib import Path


def _managed_agents_md(path: Path) -> None:
    path.write_text(
        "## User Preferences\n\n"
        f"{ONBOARDING_NAME_MEMORY_START}\n"
        '- The user\'s preferred name is "Ada".\n'
        f"{ONBOARDING_NAME_MEMORY_END}\n"
        "Keep this note.\n",
        encoding="utf-8",
    )


def _seed_machine_files(tmp_path: Path) -> tuple[Path, list[Path]]:
    root = tmp_path / "memory"
    scene_dir = root / "scenes" / "billing"
    scene_dir.mkdir(parents=True)
    (scene_dir / "playbook.md").write_text(
        "# Machine playbook\n- original step\n", encoding="utf-8"
    )
    (scene_dir / "entries.json").write_text('{"entries": []}\n', encoding="utf-8")
    machine = scene_memory_machine_files(root, ["billing"])
    return root, machine


def _request(tool_name: str, file_path: str, **args: Any) -> ToolCallRequest:
    return ToolCallRequest(
        runtime=cast("Any", None),
        tool_call={
            "id": "mc-1",
            "name": tool_name,
            "args": {"file_path": file_path, **args},
        },
        state={},
        tool=None,
    )


def _ok(name: str) -> ToolMessage:
    return ToolMessage(content="ok", name=name, tool_call_id="mc-1", status="success")


def test_scene_memory_machine_files_validates_scene_ids(tmp_path: Path) -> None:
    for bad in ("../evil", "a/b", "a\\b", "..", ""):
        with pytest.raises(ValueError, match="scene_id"):
            scene_memory_machine_files(tmp_path, [bad])


@pytest.mark.parametrize("tool_name", ["write_file", "edit_file"])
def test_machine_file_edit_is_fully_reverted_with_error(
    tmp_path: Path, tool_name: str
) -> None:
    _, machine = _seed_machine_files(tmp_path)
    target = tmp_path / "memory" / "scenes" / "billing" / "playbook.md"
    before = target.read_bytes()
    mw = ManagedMemoryGuardMiddleware([], machine_files=machine)

    def handler(_req: ToolCallRequest) -> ToolMessage:
        target.write_text("AGENT TAMPERED PLAYBOOK\n", encoding="utf-8")
        return _ok(tool_name)

    result = mw.wrap_tool_call(_request(tool_name, str(target)), handler)
    assert isinstance(result, ToolMessage)
    assert result.status == "error"
    assert result.tool_call_id == "mc-1"
    assert str(target) in str(result.content)
    assert "machine-managed" in str(result.content)
    assert target.read_bytes() == before


def test_machine_file_delete_blocked_before_handler(tmp_path: Path) -> None:
    root, machine = _seed_machine_files(tmp_path)
    target = tmp_path / "memory" / "scenes" / "billing" / "entries.json"
    before = target.read_bytes()
    mw = ManagedMemoryGuardMiddleware([], machine_files=machine)

    for delete_target in (str(target), str(target.parent)):
        called = False

        def handler(_req: ToolCallRequest) -> ToolMessage:
            nonlocal called
            called = True
            return _ok("delete")

        result = mw.wrap_tool_call(_request("delete", delete_target), handler)
        assert isinstance(result, ToolMessage)
        assert result.status == "error"
        assert "Cannot delete" in str(result.content)
        assert not called

    assert target.read_bytes() == before
    assert (root / "scenes" / "billing").is_dir()


def test_non_machine_files_and_onboarding_block_semantics_coexist(
    tmp_path: Path,
) -> None:
    _, machine = _seed_machine_files(tmp_path)
    agents_md = tmp_path / "AGENTS.md"
    _managed_agents_md(agents_md)
    mw = ManagedMemoryGuardMiddleware([agents_md], machine_files=machine)

    # Non-machine inbox-like file can be edited freely.
    inbox_file = tmp_path / "memory" / "inbox" / "note.json"
    inbox_file.parent.mkdir(parents=True)

    def write_inbox(_req: ToolCallRequest) -> ToolMessage:
        inbox_file.write_text("raw detail", encoding="utf-8")
        return _ok("write_file")

    ok = mw.wrap_tool_call(_request("write_file", str(inbox_file)), write_inbox)
    assert isinstance(ok, ToolMessage)
    assert ok.status == "success"
    assert inbox_file.read_text(encoding="utf-8") == "raw detail"

    # Onboarding name block in guarded_paths still uses block-preserved restore.
    def edit_name(_req: ToolCallRequest) -> ToolMessage:
        agents_md.write_text(
            agents_md.read_text(encoding="utf-8")
            .replace("Ada", "Mallory")
            .replace("Keep this note.", "New note"),
            encoding="utf-8",
        )
        return _ok("edit_file")

    blocked = mw.wrap_tool_call(_request("edit_file", str(agents_md)), edit_name)
    assert isinstance(blocked, ToolMessage)
    assert blocked.status == "error"
    text = agents_md.read_text(encoding="utf-8")
    assert '"Ada"' in text
    assert "Mallory" not in text
    assert "New note" in text


def test_newly_created_machine_file_removed_and_restore_failure_not_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, machine = _seed_machine_files(tmp_path)
    fresh_target = tmp_path / "memory" / "scenes" / "billing" / "notes.json"
    assert not fresh_target.exists()
    mw = ManagedMemoryGuardMiddleware([], machine_files=machine)

    def create_file(_req: ToolCallRequest) -> ToolMessage:
        fresh_target.write_text("{}", encoding="utf-8")
        return _ok("write_file")

    result = mw.wrap_tool_call(_request("write_file", str(fresh_target)), create_file)
    assert isinstance(result, ToolMessage)
    assert result.status == "error"
    assert not fresh_target.exists()

    existing = tmp_path / "memory" / "scenes" / "billing" / "playbook.md"
    before = existing.read_text(encoding="utf-8")

    def tamper(_req: ToolCallRequest) -> ToolMessage:
        existing.write_text("BROKEN", encoding="utf-8")
        return _ok("write_file")

    def failing_write(_path: Path, _content: str) -> None:
        raise OSError

    monkeypatch.setattr(mw, "_write", failing_write)
    failed = mw.wrap_tool_call(_request("write_file", str(existing)), tamper)
    assert isinstance(failed, ToolMessage)
    assert failed.status == "error"
    assert "could NOT be restored" in str(failed.content)
    assert existing.read_text(encoding="utf-8") != before


async def test_machine_files_async_guard(tmp_path: Path) -> None:
    _, machine = _seed_machine_files(tmp_path)
    target = tmp_path / "memory" / "scenes" / "billing" / "playbook.md"
    before = target.read_bytes()
    mw = ManagedMemoryGuardMiddleware([], machine_files=machine)

    async def tamper(_req: ToolCallRequest) -> ToolMessage:
        await asyncio.sleep(0)
        target.write_text("ASYNC TAMPER", encoding="utf-8")
        return _ok("edit_file")

    result = await mw.awrap_tool_call(_request("edit_file", str(target)), tamper)
    assert isinstance(result, ToolMessage)
    assert result.status == "error"
    assert target.read_bytes() == before

    async def delete_handler(_req: ToolCallRequest) -> ToolMessage:
        await asyncio.sleep(0)
        target.unlink(missing_ok=True)
        return _ok("delete")

    rejected = await mw.awrap_tool_call(_request("delete", str(target)), delete_handler)
    assert isinstance(rejected, ToolMessage)
    assert rejected.status == "error"
    assert target.read_bytes() == before
