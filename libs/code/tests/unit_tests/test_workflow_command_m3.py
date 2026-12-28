"""M3 command tests: pre-run approval, refusal without dispatch, and resume."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from textual.app import App

from deepagents_code import workflow_store
from deepagents_code.app import DeepAgentsApp
from deepagents_code.client.remote_client import RemoteAgent
from deepagents_code.tui.widgets.workflow_confirm import WorkflowLaunchConfirmScreen
from deepagents_code.workflow_format import format_workflow_runs

if TYPE_CHECKING:
    from pathlib import Path

    import pytest
    from textual.app import ComposeResult

VALID_SCRIPT = """\
const meta = { name: 'demo', phases: ['scan', 'report'] };
phase('scan');
phase('report');
return { ok: true };
"""


def _messages(mount: AsyncMock) -> list[str]:
    return [str(call.args[0]._content) for call in mount.await_args_list]


def _make_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[DeepAgentsApp, AsyncMock, RemoteAgent, AsyncMock]:
    app = DeepAgentsApp(cwd=tmp_path, thread_id="thread-1")
    mount = AsyncMock()
    monkeypatch.setattr(app, "_mount_message", mount)
    workflow_store.write_workflow(tmp_path, "demo", VALID_SCRIPT)
    remote = RemoteAgent("http://localhost:2024")
    astart = AsyncMock(
        return_value={
            "run_id": "run-1",
            "thread_id": "wf-thread-1",
            "workflow_name": "demo",
            "parent_thread_id": "thread-1",
            "status": "pending",
            "declared_phases": ["scan", "report"],
        }
    )
    monkeypatch.setattr(remote, "astart_workflow", astart)
    monkeypatch.setattr(
        remote,
        "awatch_workflow",
        AsyncMock(
            return_value={
                "outcome": "success",
                "workflow_name": "demo",
                "result": {"ok": True},
                "phases": ["scan", "report"],
                "cost": 0.0,
                "error": None,
            }
        ),
    )
    monkeypatch.setattr(remote, "get_cached_session_cost", MagicMock(return_value=None))
    monkeypatch.setattr(app, "_set_session_cost", MagicMock())
    app._agent = remote
    return app, mount, remote, astart


async def test_unapproved_command_without_modal_does_not_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, mount, _remote, astart = _make_app(tmp_path, monkeypatch)
    monkeypatch.setattr(app, "_can_prompt_workflow_modal", lambda: False)

    await app._handle_workflow_command("/workflow run demo")

    astart.assert_not_awaited()
    texts = _messages(mount)
    assert any("1. scan" in t and "2. report" in t for t in texts)
    assert any("approval required" in t and "0 dispatches" in t for t in texts)


async def test_modal_decline_never_starts_or_dispatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, mount, _remote, astart = _make_app(tmp_path, monkeypatch)
    monkeypatch.setattr(app, "_can_prompt_workflow_modal", lambda: True)
    confirm = AsyncMock(return_value=False)
    monkeypatch.setattr(app, "_confirm_workflow_plan", confirm)

    await app._handle_workflow_command("/workflow run demo")
    tasks = list(app._modal_command_tasks.values())
    assert len(tasks) == 1
    await asyncio.wait_for(tasks[0], timeout=2.0)

    astart.assert_not_awaited()
    assert confirm.await_count == 1
    assert any("was not approved" in t for t in _messages(mount))


async def test_modal_approve_starts_once_with_approved_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, mount, _remote, astart = _make_app(tmp_path, monkeypatch)
    monkeypatch.setattr(app, "_can_prompt_workflow_modal", lambda: True)
    confirm = AsyncMock(return_value=True)
    monkeypatch.setattr(app, "_confirm_workflow_plan", confirm)

    await app._handle_workflow_command("/workflow run demo")
    tasks = list(app._modal_command_tasks.values())
    assert len(tasks) == 1
    await asyncio.wait_for(tasks[0], timeout=2.0)
    watchers = list(app._workflow_watch_tasks.values())
    for w in watchers:
        await asyncio.wait_for(w, timeout=2.0)

    assert confirm.await_count == 1
    astart.assert_awaited_once()
    start_call = astart.await_args
    assert start_call is not None
    kwargs = start_call.kwargs
    assert kwargs["approved"] is True
    assert any("Started workflow 'demo'" in t for t in _messages(mount))


async def test_resume_command_previews_and_resumes_with_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, mount, remote, _astart = _make_app(tmp_path, monkeypatch)
    info = {
        "run_id": "old-run",
        "thread_id": "wf-thread-1",
        "workflow_name": "demo",
        "parent_thread_id": "thread-1",
        "status": "error",
        "script": VALID_SCRIPT,
        "inputs": None,
        "budget": {},
        "approved_subagents": None,
        "declared_phases": ["scan", "report"],
        "failed_phase": "report",
        "resume_completed_phases": ["scan"],
    }
    monkeypatch.setattr(
        remote, "aget_workflow_launch_info", AsyncMock(return_value=info)
    )
    aresume = AsyncMock(
        return_value={
            "run_id": "run-2",
            "thread_id": "wf-thread-1",
            "workflow_name": "demo",
            "parent_thread_id": "thread-1",
            "status": "pending",
            "declared_phases": ["scan", "report"],
            "resumed_from": "old-run",
        }
    )
    monkeypatch.setattr(remote, "aresume_workflow", aresume)

    await app._handle_workflow_command("/workflow resume demo --yes")
    watchers = list(app._workflow_watch_tasks.values())
    for w in watchers:
        await asyncio.wait_for(w, timeout=2.0)

    aresume.assert_awaited_once()
    resume_call = aresume.await_args
    assert resume_call is not None
    assert resume_call.args[0] == "old-run"
    assert resume_call.kwargs["approved"] is True
    texts = _messages(mount)
    assert any("Workflow resume plan" in t for t in texts)
    assert any("0 dispatches expected" in t for t in texts)
    assert any("Resumed workflow 'demo'" in t for t in texts)


def test_workflows_list_shows_unstarted_stages_and_metrics() -> None:
    text = format_workflow_runs(
        [
            {
                "run_id": "r1",
                "thread_id": "t1",
                "workflow_name": "audit",
                "status": "running",
                "phases": ["scan"],
                "declared_phases": ["scan", "verify", "report"],
                "current_phase": "scan",
                "cost_usd": 0.0,
                "result": None,
            }
        ]
    )
    assert "scan: running" in text
    assert "verify: not started" in text
    assert "report: not started" in text
    assert "sequence match=100%" in text


class _ModalHost(App[None]):
    """Minimal host pushing `WorkflowLaunchConfirmScreen` for key tests."""

    def compose(self) -> ComposeResult:
        from textual.widgets import Static

        yield Static("host")


async def test_launch_modal_enter_approves_and_escape_cancels() -> None:
    plan = {
        "workflow_name": "audit",
        "phases": ["scan", "report"],
        "referenced_subagents": ["reviewer"],
        "roster": [{"name": "reviewer", "description": "Reviews"}],
    }
    results: list[bool] = []

    def on_result(value: bool | None) -> None:
        results.append(value is True)

    app = _ModalHost()
    async with app.run_test() as pilot:
        app.push_screen(WorkflowLaunchConfirmScreen(plan), on_result)
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert results == [True]

        app.push_screen(WorkflowLaunchConfirmScreen(plan), on_result)
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert results == [True, False]
