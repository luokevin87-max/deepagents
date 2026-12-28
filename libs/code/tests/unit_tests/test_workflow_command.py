"""Unit tests for `/workflow` slash-command registration and handling."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

from deepagents_code import workflow_store
from deepagents_code.app import AppMessage, DeepAgentsApp, ErrorMessage
from deepagents_code.client.remote_client import RemoteAgent
from deepagents_code.command_registry import ALWAYS_IMMEDIATE, COMMANDS, QUEUE_BOUND

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


VALID_SCRIPT = """\
const meta = { name: 'demo', phases: ['scan', 'report'] };
phase('scan');
phase('report');
return { ok: true };
"""


def _messages(mount_message: AsyncMock) -> list[str]:
    return [str(call.args[0]._content) for call in mount_message.await_args_list]


def _make_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[DeepAgentsApp, AsyncMock]:
    app = DeepAgentsApp(cwd=tmp_path, thread_id="thread-1")
    mount_message = AsyncMock()
    monkeypatch.setattr(app, "_mount_message", mount_message)
    return app, mount_message


class TestWorkflowCommandRegistration:
    def test_workflow_registered_as_queue_bound_command(self) -> None:
        entry = next(cmd for cmd in COMMANDS if cmd.name == "/workflow")

        assert entry.description
        assert "/workflow" in QUEUE_BOUND
        assert "save" in entry.argument_hint
        assert "run" in entry.argument_hint
        assert "cancel" in entry.argument_hint

    def test_workflows_registered_as_immediate_command(self) -> None:
        entry = next(cmd for cmd in COMMANDS if cmd.name == "/workflows")

        assert entry.description
        assert "/workflows" in ALWAYS_IMMEDIATE


class TestWorkflowSaveAndValidate:
    async def test_save_copies_validated_script_into_project(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)
        source = tmp_path / "draft.js"
        source.write_text(VALID_SCRIPT, encoding="utf-8")

        await app._handle_workflow_command(f"/workflow save demo {source}")

        messages = _messages(mount)
        assert any("Saved workflow 'demo'" in text for text in messages)
        saved = workflow_store.read_workflow(tmp_path, "demo")
        assert saved == VALID_SCRIPT
        assert "scan → report" in messages[-1]

    async def test_save_rejects_invalid_meta_without_writing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)
        source = tmp_path / "draft.js"
        source.write_text("return 1;\n", encoding="utf-8")

        await app._handle_workflow_command(f"/workflow save demo {source}")

        mounted = mount.await_args_list
        assert isinstance(mounted[-1].args[0], ErrorMessage)
        assert "meta_missing" in _messages(mount)[-1]
        assert workflow_store.list_workflows(tmp_path) == []

    async def test_save_rejects_name_mismatch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)
        source = tmp_path / "draft.js"
        source.write_text(VALID_SCRIPT, encoding="utf-8")

        await app._handle_workflow_command(f"/workflow save other {source}")

        mounted = mount.await_args_list
        assert isinstance(mounted[-1].args[0], ErrorMessage)
        assert "meta_name_mismatch" in _messages(mount)[-1]
        assert workflow_store.list_workflows(tmp_path) == []

    async def test_save_rejects_invalid_workflow_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)
        source = tmp_path / "draft.js"
        source.write_text(VALID_SCRIPT, encoding="utf-8")

        await app._handle_workflow_command(f"/workflow save ../evil {source}")

        mounted = mount.await_args_list
        assert isinstance(mounted[-1].args[0], ErrorMessage)
        assert "invalid workflow name" in _messages(mount)[-1]

    async def test_validate_reports_phases(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)
        workflow_store.write_workflow(tmp_path, "demo", VALID_SCRIPT)

        await app._handle_workflow_command("/workflow validate demo")

        mounted = mount.await_args_list
        assert isinstance(mounted[-1].args[0], AppMessage)
        assert "Phases: scan → report" in _messages(mount)[-1]

    async def test_list_shows_saved_workflows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)
        workflow_store.write_workflow(tmp_path, "zeta", VALID_SCRIPT)
        workflow_store.write_workflow(tmp_path, "alpha", VALID_SCRIPT)

        await app._handle_workflow_command("/workflow list")

        text = _messages(mount)[-1]
        assert "alpha" in text
        assert "zeta" in text

    async def test_list_with_no_workflows_shows_empty_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)

        await app._handle_workflow_command("/workflow")

        assert "No workflows found" in _messages(mount)[-1]


class TestWorkflowRun:
    async def test_run_starts_background_without_blocking_conversation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)
        workflow_store.write_workflow(tmp_path, "demo", VALID_SCRIPT)
        remote = RemoteAgent("http://localhost:2024")
        astart = AsyncMock(
            return_value={
                "run_id": "run-1",
                "thread_id": "wf-thread-1",
                "workflow_name": "demo",
                "parent_thread_id": "thread-1",
                "status": "pending",
            }
        )
        gate = asyncio.Event()
        sub_event = {
            "type": "subagent",
            "phase": "start",
            "id": "s1",
            "eval_id": "e1",
        }

        async def watch_impl(*_args: Any, **kwargs: Any) -> dict[str, Any]:
            kwargs["on_subagent_event"](sub_event)
            await gate.wait()
            return {
                "outcome": "success",
                "workflow_name": "demo",
                "result": {"ok": True},
                "phases": ["scan", "report"],
                "cost": 0.5,
                "error": None,
            }

        monkeypatch.setattr(remote, "astart_workflow", astart)
        monkeypatch.setattr(remote, "awatch_workflow", watch_impl)
        monkeypatch.setattr(
            remote,
            "get_cached_session_cost",
            MagicMock(return_value={"total": 0.5, "breakdown": None}),
        )
        monkeypatch.setattr(app, "_set_session_cost", MagicMock())
        sub_spy = MagicMock()
        monkeypatch.setattr(app, "_on_subagent_event", sub_spy)
        app._agent = remote

        await asyncio.wait_for(
            app._handle_workflow_command("/workflow run demo --yes"), timeout=1.0
        )

        astart.assert_awaited_once()
        call = astart.await_args
        assert call is not None
        assert call.kwargs["workflow_name"] == "demo"
        start_text = _messages(mount)[-1]
        assert "Started workflow 'demo' in the background" in start_text
        assert "Run ID: run-1" in start_text

        tasks = list(app._workflow_watch_tasks.values())
        assert len(tasks) == 1
        assert not tasks[0].done()
        gate.set()
        await asyncio.wait_for(tasks[0], timeout=2.0)

        sub_spy.assert_called_once_with(sub_event)
        assert not app._workflow_watch_tasks
        text = _messages(mount)[-1]
        assert "Workflow 'demo' completed" in text
        assert "Phases: scan → report" in text
        assert "Cost: $0.500000" in text

    async def test_run_surfaces_astart_runtime_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)
        workflow_store.write_workflow(tmp_path, "demo", VALID_SCRIPT)
        remote = RemoteAgent("http://localhost:2024")
        monkeypatch.setattr(
            remote,
            "astart_workflow",
            AsyncMock(side_effect=RuntimeError("no workflow_runner graph")),
        )
        app._agent = remote

        await app._handle_workflow_command("/workflow run demo --yes")

        assert isinstance(mount.await_args_list[-1].args[0], ErrorMessage)
        assert "no workflow_runner graph" in _messages(mount)[-1]

    async def test_background_error_envelope_rendered_on_completion(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)
        remote = RemoteAgent("http://localhost:2024")
        monkeypatch.setattr(
            remote,
            "awatch_workflow",
            AsyncMock(
                return_value={
                    "outcome": "error",
                    "workflow_name": "demo",
                    "result": None,
                    "phases": ["scan"],
                    "cost": 0.1,
                    "error": {"type": "Error", "message": "boom"},
                }
            ),
        )
        monkeypatch.setattr(
            remote, "get_cached_session_cost", MagicMock(return_value=None)
        )
        task = app._spawn_workflow_watcher(
            remote,
            {
                "run_id": "r-err",
                "thread_id": "t-err",
                "workflow_name": "demo",
                "parent_thread_id": "thread-1",
            },
        )
        await asyncio.wait_for(task, timeout=2.0)

        text = _messages(mount)[-1]
        assert "Workflow 'demo' failed (Error)" in text
        assert "boom" in text

    async def test_local_agent_fallback_still_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)
        workflow_store.write_workflow(tmp_path, "demo", VALID_SCRIPT)
        app._agent = SimpleNamespace(
            aget_state=AsyncMock(return_value=SimpleNamespace(values={"messages": []}))
        )

        await app._handle_workflow_command("/workflow run demo --yes")

        assert "Workflow 'demo' completed" in _messages(mount)[-1]

    async def test_run_requires_connection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)
        workflow_store.write_workflow(tmp_path, "demo", VALID_SCRIPT)

        await app._handle_workflow_command("/workflow run demo")

        assert "Connect to a dcode session" in _messages(mount)[-1]

    async def test_run_rejects_invalid_saved_script_before_dispatch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)
        workflow_store.write_workflow(tmp_path, "demo", "return 1;\n")

        await app._handle_workflow_command("/workflow run demo")

        mounted = mount.await_args_list
        assert isinstance(mounted[-1].args[0], ErrorMessage)
        assert "meta_missing" in _messages(mount)[-1]


async def test_unknown_workflow_subcommand_shows_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, mount = _make_app(tmp_path, monkeypatch)

    await app._handle_workflow_command("/workflow bogus")

    mounted = mount.await_args_list
    assert isinstance(mounted[-1].args[0], ErrorMessage)
    assert "Usage: /workflow" in _messages(mount)[-1]


class TestWorkflowCancelAndRunsList:
    async def test_cancel_by_name_and_run_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)
        remote = RemoteAgent("http://localhost:2024")
        remote._workflow_runs["run-9"] = {
            "run_id": "run-9",
            "thread_id": "wf-t9",
            "workflow_name": "demo",
            "status": "running",
        }
        acancel = AsyncMock(
            return_value={
                "run_id": "run-9",
                "thread_id": "wf-t9",
                "status": "interrupted",
                "cancelled": True,
            }
        )
        monkeypatch.setattr(remote, "acancel_workflow", acancel)
        app._agent = remote

        await app._handle_workflow_command("/workflow cancel demo")
        assert "Cancellation confirmed for workflow 'demo'" in _messages(mount)[-1]

        await app._handle_workflow_command("/workflow cancel run-9")
        assert acancel.await_count == 2

    async def test_cancel_unknown_target_shows_empty_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)
        remote = RemoteAgent("http://localhost:2024")
        app._agent = remote

        await app._handle_workflow_command("/workflow cancel missing")

        assert "No tracked background workflow" in _messages(mount)[-1]

    async def test_workflows_lists_runs_and_empty_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)
        remote = RemoteAgent("http://localhost:2024")
        app._agent = remote

        await app._handle_workflows_command("/workflows")
        assert "No background workflow runs" in _messages(mount)[-1]

        remote._workflow_runs["run-2"] = {
            "run_id": "run-2",
            "thread_id": "wf-t2",
            "workflow_name": "audit",
            "status": "running",
            "phases": ["scan"],
            "current_phase": "scan",
            "cost_usd": 0.125,
        }
        await app._handle_workflows_command("/workflows")

        text = _messages(mount)[-1]
        assert "audit" in text
        assert "run_id=run-2" in text
        assert "cost=$0.125000" in text
        assert "phases=scan" in text

    async def test_handle_command_dispatches_workflows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)

        await app._handle_command("/workflows")

        assert "No background workflow runs" in _messages(mount)[-1]


class TestWorkflowPanelIsolation:
    async def test_watch_filters_stale_thread_events_and_finalizes_open_rows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, _mount = _make_app(tmp_path, monkeypatch)
        panel = MagicMock()
        monkeypatch.setattr(app, "_get_subagent_panel", MagicMock(return_value=panel))
        sub_forward = MagicMock()
        monkeypatch.setattr(app, "_on_subagent_event", sub_forward)

        async def watch_impl(*_args: Any, **kwargs: Any) -> dict[str, Any]:
            await asyncio.sleep(0)
            cb = kwargs["on_subagent_event"]
            cb({"type": "subagent", "phase": "start", "id": "s1"})
            cb({"type": "subagent", "phase": "start", "id": "s2"})
            cb({"type": "subagent", "phase": "complete", "id": "s2"})
            # Thread switch happens mid-watch; subsequent events must not leak.
            app._lc_thread_id = "thread-2"
            cb({"type": "subagent", "phase": "start", "id": "s3"})
            return {
                "outcome": "success",
                "phases": ["scan"],
                "cost": 0.0,
                "result": {"ok": True},
            }

        remote = RemoteAgent("http://localhost:2024")
        monkeypatch.setattr(remote, "awatch_workflow", watch_impl)
        monkeypatch.setattr(
            remote, "get_cached_session_cost", MagicMock(return_value=None)
        )
        monkeypatch.setattr(app, "_set_session_cost", MagicMock())

        await app._watch_background_workflow(
            remote,
            {
                "run_id": "r-iso",
                "thread_id": "wf-t",
                "workflow_name": "demo",
                "parent_thread_id": "thread-1",
            },
        )

        forwarded = [
            (c.args[0]["phase"], c.args[0]["id"])
            for c in sub_forward.call_args_list
            if c.args
        ]
        # Only s1/s2 events arrived while thread-1 was active; s3 filtered out.
        assert forwarded == [
            ("start", "s1"),
            ("start", "s2"),
            ("complete", "s2"),
        ]
        # On thread switch, old rows must not finalize on the new thread's panel.
        panel.finalize_running.assert_not_called()

    async def test_watch_closes_open_subagents_on_current_thread(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, _mount = _make_app(tmp_path, monkeypatch)
        panel = MagicMock()
        monkeypatch.setattr(app, "_get_subagent_panel", MagicMock(return_value=panel))
        monkeypatch.setattr(app, "_on_subagent_event", MagicMock())

        async def watch_impl(*_args: Any, **kwargs: Any) -> dict[str, Any]:
            await asyncio.sleep(0)
            cb = kwargs["on_subagent_event"]
            cb({"type": "subagent", "phase": "start", "id": "wf-x"})
            msg = "cancelled watch"
            raise RuntimeError(msg)

        remote = RemoteAgent("http://localhost:2024")
        monkeypatch.setattr(remote, "awatch_workflow", watch_impl)

        await app._watch_background_workflow(
            remote,
            {
                "run_id": "r-close",
                "thread_id": "wf-t",
                "workflow_name": "demo",
                "parent_thread_id": "thread-1",
            },
        )

        panel.finalize_running.assert_called_once_with(ids={"wf-x"})
