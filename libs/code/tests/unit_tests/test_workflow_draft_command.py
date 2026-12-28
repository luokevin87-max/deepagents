"""Unit tests for `/workflow draft` TUI approval and no-write-before-approval."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

from textual.app import App

from deepagents_code import workflow_store
from deepagents_code.app import DeepAgentsApp
from deepagents_code.client.remote_client import RemoteAgent
from deepagents_code.tui.widgets.workflow_confirm import (
    WorkflowLaunchConfirmScreen,
)

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

VALID_SCRIPT = """\
const meta = { name: 'draft-demo', phases: ['scan', 'report'] };
phase('scan');
phase('report');
return { ok: true };
"""


def _messages(mount: AsyncMock) -> list[str]:
    return [str(call.args[0]._content) for call in mount.await_args_list]


def _make_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[DeepAgentsApp, AsyncMock, AsyncMock, AsyncMock, AsyncMock]:
    app = DeepAgentsApp(cwd=tmp_path, thread_id="thread-1")
    mount = AsyncMock()
    monkeypatch.setattr(app, "_mount_message", mount)
    remote = RemoteAgent("http://localhost:2024")
    result = {
        "ok": True,
        "workflow_name": "draft-demo",
        "script": VALID_SCRIPT,
        "phases": ["scan", "report"],
        "attempts": 1,
        "rewrites": 0,
        "errors": [],
        "dry_run": {"phases": ["scan", "report"], "task_count": 0, "duration_ms": 3},
        "plan": {
            "workflow_name": "draft-demo",
            "phases": ["scan", "report"],
            "referenced_subagents": [],
            "roster": [{"name": "researcher", "description": "Research"}],
            "approved_subagents": ["researcher"],
            "budget": {},
        },
    }
    adraft = AsyncMock(return_value=result)
    astart = AsyncMock()
    confirm = AsyncMock(return_value=True)
    monkeypatch.setattr(remote, "adraft_workflow", adraft)
    monkeypatch.setattr(remote, "astart_workflow", astart)
    monkeypatch.setattr(app, "_confirm_workflow_plan", confirm)
    app._agent = remote
    return app, mount, adraft, astart, confirm


def test_parse_draft_args_supports_goal_only_and_explicit_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _mount, _adraft, _astart, _confirm = _make_app(tmp_path, monkeypatch)
    assert app._parse_workflow_draft_args("/workflow draft 提取发票要素并核对") == (
        None,
        "提取发票要素并核对",
    )
    assert app._parse_workflow_draft_args("/workflow draft draft-demo 提取发票") == (
        "draft-demo",
        "提取发票",
    )
    assert app._parse_workflow_draft_args("/workflow draft ../bad 提取发票") == (
        None,
        "../bad 提取发票",
    )


async def test_unapproved_draft_in_non_modal_mode_is_not_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, mount, adraft, astart, _confirm = _make_app(tmp_path, monkeypatch)
    monkeypatch.setattr(app, "_can_prompt_workflow_modal", lambda: False)

    await app._handle_workflow_command("/workflow draft draft-demo 审核发票")

    adraft.assert_awaited_once()
    call = adraft.await_args
    assert call is not None
    assert call.kwargs["workflow_name"] == "draft-demo"
    assert not (tmp_path / ".deepagents").exists()
    astart.assert_not_awaited()
    texts = _messages(mount)
    assert any("not saved" in t and "no file" in t for t in texts)


async def test_modal_decline_never_writes_draft_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, mount, _adraft, astart, confirm = _make_app(tmp_path, monkeypatch)
    monkeypatch.setattr(app, "_can_prompt_workflow_modal", lambda: True)
    confirm.return_value = False

    await app._handle_workflow_command("/workflow draft draft-demo 审核发票")
    tasks = list(app._modal_command_tasks.values())
    assert len(tasks) == 1
    await asyncio.wait_for(tasks[0], timeout=2.0)

    assert confirm.await_count == 1
    call = confirm.await_args
    assert call is not None
    assert call.kwargs["extra_text"]
    assert not (tmp_path / ".deepagents").exists()
    astart.assert_not_awaited()
    assert any("not approved" in t for t in _messages(mount))


async def test_modal_approve_saves_draft_but_does_not_dispatch_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, mount, _adraft, astart, confirm = _make_app(tmp_path, monkeypatch)
    monkeypatch.setattr(app, "_can_prompt_workflow_modal", lambda: True)

    await app._handle_workflow_command("/workflow draft 审核发票")
    tasks = list(app._modal_command_tasks.values())
    assert len(tasks) == 1
    await asyncio.wait_for(tasks[0], timeout=2.0)

    saved = workflow_store.read_workflow(tmp_path, "draft-demo")
    assert saved == VALID_SCRIPT
    assert confirm.await_count == 1
    astart.assert_not_awaited()
    assert any("Saved drafted workflow 'draft-demo'" in t for t in _messages(mount))


async def test_assume_yes_saves_without_modal_and_without_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _mount, adraft, astart, confirm = _make_app(tmp_path, monkeypatch)

    await app._handle_workflow_command("/workflow draft draft-demo 审核发票 --yes")

    confirm.assert_not_awaited()
    assert workflow_store.read_workflow(tmp_path, "draft-demo") == VALID_SCRIPT
    astart.assert_not_awaited()
    call = adraft.await_args
    assert call is not None
    assert call.kwargs["workflow_name"] == "draft-demo"


async def test_failed_draft_gate_never_writes_even_with_assume_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, mount, adraft, astart, _confirm = _make_app(tmp_path, monkeypatch)
    failed = dict(adraft.return_value)
    failed.update(
        {
            "ok": False,
            "errors": [
                {
                    "rule": "unregistered_subagent",
                    "message": "unknown subagent",
                    "line": 4,
                    "expected": ["researcher"],
                    "source": "static",
                }
            ],
        }
    )
    adraft.return_value = failed

    await app._handle_workflow_command("/workflow draft draft-demo 审核发票 --yes")

    assert not (tmp_path / ".deepagents").exists()
    astart.assert_not_awaited()
    texts = _messages(mount)
    assert any("did NOT pass" in t for t in texts)
    assert any("unregistered_subagent" in t for t in texts)


async def test_goal_only_command_passes_none_name_and_full_goal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _mount, adraft, _astart, _confirm = _make_app(tmp_path, monkeypatch)
    monkeypatch.setattr(app, "_can_prompt_workflow_modal", lambda: False)

    await app._handle_workflow_command("/workflow draft 分析 所有 未结发票 --yes")

    call = adraft.await_args
    assert call is not None
    assert call.args[0] == "分析 所有 未结发票"
    assert call.kwargs["workflow_name"] is None


async def test_modal_extra_params_render_without_markup_errors() -> None:
    class _Host(App[None]):
        pass

    host = _Host()
    async with host.run_test() as pilot:
        results: list[bool] = []

        def on_result(value: bool | None) -> None:
            results.append(value is True)

        host.push_screen(
            WorkflowLaunchConfirmScreen(
                {"workflow_name": "w[1]", "phases": ["p1"]},
                title="Save draft 'w[1]'?",
                help_text="Enter: save · Esc: discard",
                extra_text="const x = '[bold]';",
            ),
            on_result,
        )
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert results == [True]
