"""M3 end-to-end tests against a real `langgraph dev` server."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from pathlib import Path

_MODEL_MODULE = '''\
from __future__ import annotations

import os
import uuid
from pathlib import Path

from deepagents_code._testing_models import DeterministicIntegrationChatModel


class WfM3IntegrationChatModel(DeterministicIntegrationChatModel):
    """Logs task subagent prompts to marker files and fails verify on demand."""

    disable_streaming: bool = True

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        text = "\\n".join(str(getattr(m, "content", m)) for m in messages)
        gate_dir = Path(os.environ["ITEST_WF_M3_GATE_DIR"])
        for tag in ("M3_TAG_SCAN", "M3_TAG_VERIFY", "M3_TAG_REPORT"):
            if tag in text:
                marker = gate_dir / f"{tag}-{uuid.uuid4().hex}.marker"
                marker.write_text(text[-400:], encoding="utf-8")
                break
        if "M3_FAIL_VERIFY" in text and not (gate_dir / "release_verify").exists():
            msg = "M3 injected verify failure"
            raise RuntimeError(msg)
        return self._generate(messages, stop, run_manager, **kwargs)
'''


def _write_model_config(home_dir: Path) -> None:
    config_dir = home_dir / ".deepagents"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.toml").write_text(
        """
[models.providers.itest]
class_path = "itest_wf_m3_model:WfM3IntegrationChatModel"
models = ["fake"]

[models.providers.itest.profile]
max_input_tokens = 32000
""".strip()
        + "\n",
        encoding="utf-8",
    )
    (config_dir / "prices.json").write_text(
        """[
  {
    "id": "itest",
    "name": "Integration Test",
    "api_pattern": "itest",
    "models": [
      {
        "id": "fake",
        "match": {"equals": "fake"},
        "prices": {"input_mtok": 100.0, "output_mtok": 200.0}
      }
    ]
  }
]""",
        encoding="utf-8",
    )


def _count_markers(gate_dir: Path, tag: str) -> int:
    return len(list(gate_dir.glob(f"{tag}-*.marker")))


@pytest.mark.timeout(240)
async def test_workflow_m3_server_approval_resume_and_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from deepagents_code.workflow_plan import workflow_phase_metrics

    home_dir = tmp_path / "home"
    project_dir = tmp_path / "project"
    gate_dir = tmp_path / "gate"
    home_dir.mkdir()
    project_dir.mkdir()
    gate_dir.mkdir()
    _write_model_config(home_dir)
    (project_dir / "itest_wf_m3_model.py").write_text(_MODEL_MODULE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(project_dir))

    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("DEEPAGENTS_HOME", str(home_dir / ".deepagents"))
    monkeypatch.setenv("DEEPAGENTS_CODE_NO_UPDATE_CHECK", "1")
    monkeypatch.setenv("DEEPAGENTS_CODE_OFFLINE", "1")
    monkeypatch.setenv("ITEST_WF_M3_GATE_DIR", str(gate_dir))
    monkeypatch.chdir(project_dir)

    from deepagents_code import model_config, sessions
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
        (work_dir / "itest_wf_m3_model.py").write_text(_MODEL_MODULE, encoding="utf-8")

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

            # 1) Direct server run without approval: refused, 0 subagents dispatched.
            unapproved_script = (
                "const meta = { name: 'blocked', phases: ['scan'] };\n"
                "phase('scan');\n"
                "return await task({ description: 'M3_TAG_SCAN unapproved', "
                "subagentType: 'general-purpose' });\n"
            )
            handle_blocked = await remote.astart_workflow(
                unapproved_script,
                workflow_name="blocked",
                config=main_cfg,
                approved=False,
            )
            blocked = await remote.awatch_workflow(
                handle_blocked["run_id"],
                thread_id=handle_blocked["thread_id"],
                wait_timeout=30,
            )
            assert blocked["outcome"] == "error", blocked
            assert blocked["error"]["type"] == "WorkflowApprovalError"
            assert blocked["task_count"] == 0
            assert _count_markers(gate_dir, "M3_TAG_SCAN") == 0

            # 2) Approved run failing at stage `verify` with stage+subagent location.
            script = (
                "const meta = {\n"
                "  name: 'staged',\n"
                "  phases: ['scan', 'verify', 'report']\n"
                "};\n"
                "phase('scan');\n"
                "const a = await task({ description: 'M3_TAG_SCAN item', "
                "subagentType: 'general-purpose' });\n"
                "phase('verify');\n"
                "const b = await task({ description: 'M3_TAG_VERIFY M3_FAIL_VERIFY', "
                "subagentType: 'general-purpose' });\n"
                "phase('report');\n"
                "return { pair: [String(a).length, String(b).length] };\n"
            )
            h1 = await remote.astart_workflow(
                script, workflow_name="staged", config=main_cfg, approved=True
            )
            phase_events_1: list[dict[str, Any]] = []
            out1 = await remote.awatch_workflow(
                h1["run_id"],
                thread_id=h1["thread_id"],
                on_phase_event=phase_events_1.append,
                wait_timeout=90,
            )
            assert out1["outcome"] == "error", out1
            assert out1["failed_phase"] == "verify"
            assert out1["error"]["stage"] == "verify"
            assert out1["error"]["subagent_type"] == "general-purpose"
            assert out1["completed_phases"] == ["scan"]
            scan_markers_after_1 = _count_markers(gate_dir, "M3_TAG_SCAN")
            assert scan_markers_after_1 == 1

            # 3) Resume from failed stage after releasing failure gate.
            (gate_dir / "release_verify").write_text("1", encoding="utf-8")
            verify_before_resume = _count_markers(gate_dir, "M3_TAG_VERIFY")
            h2 = await remote.aresume_workflow(h1["run_id"], approved=True)
            assert h2["thread_id"] == h1["thread_id"]
            phase_events_2: list[dict[str, Any]] = []
            sub_events_2: list[dict[str, Any]] = []
            out2 = await remote.awatch_workflow(
                h2["run_id"],
                thread_id=h2["thread_id"],
                on_phase_event=phase_events_2.append,
                on_subagent_event=sub_events_2.append,
                wait_timeout=90,
            )
            assert out2["outcome"] == "success", out2
            assert out2["task_cache_hits"] >= 1
            assert out2["phases"] == ["scan", "verify", "report"]
            # Completed `scan` stage made 0 real subagent model calls on resume.
            assert _count_markers(gate_dir, "M3_TAG_SCAN") == scan_markers_after_1
            assert _count_markers(gate_dir, "M3_TAG_VERIFY") > verify_before_resume

            # 4) Phase event completeness & sequence consistency = 100%.
            metrics = workflow_phase_metrics(
                ["scan", "verify", "report"], out2["phases"]
            )
            assert metrics["phase_event_completeness"] == pytest.approx(1.0)
            assert metrics["phase_sequence_consistent"] is True
            emitted_phases = [e["phase"] for e in phase_events_2]
            assert emitted_phases == ["scan", "verify", "report"]
            assert out2["result"] is not None
            assert isinstance(out2["result"], dict)
            assert out2["result"].get("pair") is not None
            await asyncio.sleep(0.1)
        finally:
            await remote._get_graph().client.aclose()
