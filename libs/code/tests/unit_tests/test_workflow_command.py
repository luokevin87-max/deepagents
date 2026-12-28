"""Unit tests for `/workflow` slash-command registration and handling."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

from deepagents_code import workflow_store
from deepagents_code.app import AppMessage, DeepAgentsApp, ErrorMessage
from deepagents_code.client.remote_client import RemoteAgent
from deepagents_code.command_registry import COMMANDS, QUEUE_BOUND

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
    async def test_run_forwards_script_to_remote_agent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)
        workflow_store.write_workflow(tmp_path, "demo", VALID_SCRIPT)
        remote = RemoteAgent("http://localhost:2024")
        arun_workflow = AsyncMock(
            return_value={
                "outcome": "success",
                "workflow_name": "demo",
                "result": {"ok": True},
                "phases": ["scan", "report"],
                "error": None,
            }
        )
        monkeypatch.setattr(remote, "arun_workflow", arun_workflow)
        app._agent = remote

        await app._handle_workflow_command("/workflow run demo")

        arun_workflow.assert_awaited_once()
        call = arun_workflow.await_args
        assert call is not None
        assert call.args[0] == VALID_SCRIPT
        assert call.kwargs["workflow_name"] == "demo"
        assert call.kwargs["config"] == {"configurable": {"thread_id": "thread-1"}}
        text = _messages(mount)[-1]
        assert "Workflow 'demo' completed" in text
        assert "Phases: scan → report" in text

    async def test_run_surfaces_runtime_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, mount = _make_app(tmp_path, monkeypatch)
        workflow_store.write_workflow(tmp_path, "demo", VALID_SCRIPT)
        remote = RemoteAgent("http://localhost:2024")
        monkeypatch.setattr(
            remote,
            "arun_workflow",
            AsyncMock(
                return_value={
                    "outcome": "error",
                    "workflow_name": "demo",
                    "result": None,
                    "phases": ["scan"],
                    "error": {"type": "Error", "message": "boom"},
                }
            ),
        )
        app._agent = remote

        await app._handle_workflow_command("/workflow run demo")

        text = _messages(mount)[-1]
        assert "Workflow 'demo' failed (Error)" in text
        assert "boom" in text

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
