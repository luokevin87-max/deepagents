"""M4 `/workflow draft` end-to-end test against a real `langgraph dev` server."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

if TYPE_CHECKING:
    from pathlib import Path

_MODEL_MODULE = '''\
from __future__ import annotations

import os
import uuid
from pathlib import Path

from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from deepagents_code._testing_models import DeterministicIntegrationChatModel

_BAD_SCRIPT = (
    "const meta = { name: 'wf-draft-e2e', phases: ['scan', 'report'] };\\n"
    "phase('scan');\\n"
    "const r = await task({ description: 'WF_DRAFT_E2E_SCAN_TASK bad', "
    "subagentType: 'made-up-agent' });\\n"
    "phase('report');\\n"
    "return { ok: true };\\n"
)

_GOOD_SCRIPT = (
    "const meta = { name: 'wf-draft-e2e', phases: ['scan', 'report'] };\\n"
    "phase('scan');\\n"
    "const r = await task({ description: 'WF_DRAFT_E2E_SCAN_TASK real', "
    "subagentType: 'general-purpose' });\\n"
    "phase('report');\\n"
    "return { ok: r.ok === true || typeof r === 'string' };\\n"
)


class WfDraftIntegrationChatModel(DeterministicIntegrationChatModel):
    """Drafts a bad script first, then fixes it on structured feedback."""

    disable_streaming: bool = True

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        text = "\\n".join(str(getattr(m, "content", m)) for m in messages)
        if "You are a workflow draft generator for deepagents." in text:
            script = (
                _GOOD_SCRIPT
                if "unregistered_subagent" in text
                else _BAD_SCRIPT
            )
            return ChatResult(
                generations=[ChatGeneration(message=AIMessage(content=script))]
            )
        if "WF_DRAFT_E2E_SCAN_TASK" in text:
            marker = (
                Path(os.environ["ITEST_WF_DRAFT_GATE_DIR"])
                / f"SUBAGENT-{uuid.uuid4().hex}.marker"
            )
            marker.write_text(text[-300:], encoding="utf-8")
        return self._generate(messages, stop, run_manager, **kwargs)

'''


def _write_model_config(home_dir: Path) -> None:
    config_dir = home_dir / ".deepagents"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.toml").write_text(
        """
[models.providers.itest]
class_path = "itest_wf_draft_model:WfDraftIntegrationChatModel"
models = ["fake"]

[models.providers.itest.profile]
max_input_tokens = 32000
""".strip()
        + "\n",
        encoding="utf-8",
    )


def _count_markers(gate_dir: Path) -> int:
    return len(list(gate_dir.glob("SUBAGENT-*.marker")))


@pytest.mark.timeout(240)
async def test_workflow_draft_gate_approval_and_run_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_dir = tmp_path / "home"
    project_dir = tmp_path / "project"
    gate_dir = tmp_path / "gate"
    home_dir.mkdir()
    project_dir.mkdir()
    gate_dir.mkdir()
    _write_model_config(home_dir)
    (project_dir / "itest_wf_draft_model.py").write_text(
        _MODEL_MODULE, encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(project_dir))

    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("DEEPAGENTS_HOME", str(home_dir / ".deepagents"))
    monkeypatch.setenv("DEEPAGENTS_CODE_NO_UPDATE_CHECK", "1")
    monkeypatch.setenv("DEEPAGENTS_CODE_OFFLINE", "1")
    monkeypatch.setenv("ITEST_WF_DRAFT_GATE_DIR", str(gate_dir))
    monkeypatch.chdir(project_dir)

    from deepagents_code import model_config, sessions, workflow_store
    from deepagents_code.app import DeepAgentsApp
    from deepagents_code.client.launch import server_manager

    monkeypatch.setattr(model_config, "DEFAULT_CONFIG_DIR", home_dir / ".deepagents")
    monkeypatch.setattr(
        model_config, "DEFAULT_CONFIG_PATH", home_dir / ".deepagents" / "config.toml"
    )
    monkeypatch.setattr(sessions, "_db_path", None)
    model_config.clear_caches()

    import deepagents_code.config as config_mod

    monkeypatch.setattr(config_mod._bootstrap_state, "done", True)
    monkeypatch.setattr(config_mod._bootstrap_state, "error", None)
    monkeypatch.setattr(
        config_mod._bootstrap_state,
        "launch_langsmith_env",
        config_mod._langsmith_selectors_from({}),
    )
    monkeypatch.setattr(
        config_mod._bootstrap_state,
        "user_langsmith_env",
        config_mod._langsmith_selectors_from({}),
    )

    original_scaffold = server_manager._scaffold_workspace

    def scaffold_with_model(work_dir: Path) -> None:
        original_scaffold(work_dir)
        (work_dir / "itest_wf_draft_model.py").write_text(
            _MODEL_MODULE, encoding="utf-8"
        )

    monkeypatch.setattr(server_manager, "_scaffold_workspace", scaffold_with_model)

    from deepagents_code.client.launch.server_manager import server_session
    from deepagents_code.config import create_model
    from deepagents_code.sessions import generate_thread_id

    create_model("itest:fake").apply_to_runtime_state()
    main_thread_id = generate_thread_id()
    main_cfg: dict[str, Any] = {"configurable": {"thread_id": main_thread_id}}

    async with server_session(
        assistant_id="agent",
        model_name="itest:fake",
        no_mcp=True,
        enable_shell=False,
        enable_interpreter=False,
        interactive=True,
        auto_approve=True,
        cwd=str(project_dir),
    ) as (remote, _server_proc):
        try:
            await remote.abind_workspace(main_cfg, str(project_dir))

            # 1) API draft: bad subagent fed back, rewrite passes dry-run.
            direct = await remote.adraft_workflow(
                "audit invoices",
                workflow_name="wf-draft-e2e",
                config=main_cfg,
            )
            assert direct["ok"] is True, direct
            assert direct["attempts"] == 2, direct
            assert direct["rewrites"] == 1
            assert direct["phases"] == ["scan", "report"]
            assert direct["dry_run"]["task_count"] == 0
            assert _count_markers(gate_dir) == 0
            assert not workflow_store.workflow_path(
                project_dir, "wf-draft-e2e"
            ).exists()

            # 2) Unapproved CLI command: nothing written to disk.
            app = DeepAgentsApp(cwd=project_dir, thread_id=main_thread_id)
            mount = AsyncMock()
            monkeypatch.setattr(app, "_mount_message", mount)
            monkeypatch.setattr(app, "_can_prompt_workflow_modal", lambda: False)
            app._agent = remote

            await app._handle_workflow_command("/workflow draft wf-draft-e2e 审核发票")
            target_path = workflow_store.workflow_path(project_dir, "wf-draft-e2e")
            assert not target_path.exists()

            # 3) Explicit user approval in modal: saves draft, still 0 dispatches.
            monkeypatch.setattr(app, "_can_prompt_workflow_modal", lambda: True)
            confirm = AsyncMock(return_value=True)
            monkeypatch.setattr(app, "_confirm_workflow_plan", confirm)

            await app._handle_workflow_command("/workflow draft wf-draft-e2e 审核发票")
            tasks = list(app._modal_command_tasks.values())
            assert len(tasks) == 1
            await asyncio.wait_for(tasks[0], timeout=10.0)

            assert target_path.is_file()
            script = workflow_store.read_workflow(project_dir, "wf-draft-e2e")
            assert "general-purpose" in script
            assert confirm.await_count == 1
            assert _count_markers(gate_dir) == 0

            # 4) Real run of approved script shares control flow and dispatches.
            handle = await remote.astart_workflow(
                script,
                workflow_name="wf-draft-e2e",
                config=main_cfg,
                approved=True,
            )
            envelope = await remote.awatch_workflow(
                handle["run_id"],
                thread_id=handle["thread_id"],
                wait_timeout=60,
            )
            assert envelope["outcome"] == "success", envelope
            assert envelope["phases"] == ["scan", "report"]
            assert _count_markers(gate_dir) >= 1
        finally:
            await remote._get_graph().client.aclose()
