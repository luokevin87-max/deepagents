"""End-to-end M2 background workflow tests against a real `langgraph dev` server."""

from __future__ import annotations

import asyncio
import os
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from deepagents_code.client.remote_client import RemoteAgent

import pytest

_MODEL_MODULE = '''\
from __future__ import annotations

import asyncio
import os
import time
import uuid
from pathlib import Path

from deepagents_code._testing_models import DeterministicIntegrationChatModel


class WfIntegrationChatModel(DeterministicIntegrationChatModel):
    """Gates only prompts containing WF_SLOW_GATE on a cancellable asyncio sleep."""

    disable_streaming: bool = True

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        text = "\\n".join(str(getattr(m, "content", m)) for m in messages)
        if "WF_SLOW_GATE" in text:
            gate_dir = Path(os.environ["ITEST_WF_GATE_DIR"])
            marker = gate_dir / (uuid.uuid4().hex + ".started")
            marker.write_text("started", encoding="utf-8")
            deadline = time.monotonic() + 60.0
            while not (gate_dir / "release").exists():
                if time.monotonic() > deadline:
                    break
                await asyncio.sleep(0.02)
        return self._generate(messages, stop, run_manager, **kwargs)
'''


def _write_model_config(home_dir: Path) -> None:
    config_dir = home_dir / ".deepagents"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.toml").write_text(
        """
[models.providers.itest]
class_path = "itest_wf_model:WfIntegrationChatModel"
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


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    index = max(0, int(len(ordered) * 0.95) - 1)
    return ordered[index]


@pytest.mark.timeout(180)
async def test_background_workflow_m2_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_dir = tmp_path / "home"
    project_dir = tmp_path / "project"
    gate_dir = tmp_path / "gate"
    home_dir.mkdir()
    project_dir.mkdir()
    gate_dir.mkdir()
    _write_model_config(home_dir)
    (project_dir / "itest_wf_model.py").write_text(_MODEL_MODULE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(project_dir))

    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("DEEPAGENTS_HOME", str(home_dir / ".deepagents"))
    monkeypatch.setenv("DEEPAGENTS_CODE_NO_UPDATE_CHECK", "1")
    monkeypatch.setenv("DEEPAGENTS_CODE_OFFLINE", "1")
    monkeypatch.setenv("ITEST_WF_GATE_DIR", str(gate_dir))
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
        (work_dir / "itest_wf_model.py").write_text(_MODEL_MODULE, encoding="utf-8")

    monkeypatch.setattr(server_manager, "_scaffold_workspace", scaffold_with_model)

    from deepagents_code.client.launch.server_manager import server_session
    from deepagents_code.config import create_model
    from deepagents_code.sessions import generate_thread_id

    create_model("itest:fake").apply_to_runtime_state()
    main_thread_id = generate_thread_id()
    main_cfg = {"configurable": {"thread_id": main_thread_id}}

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
        await remote.abind_workspace(main_cfg, str(project_dir))
        await _run_main_turn(remote, main_cfg, "warm up main conversation")

        # 1) Startup latency P95 < 1s on 5 real background `runs.create` calls.
        noop_latencies: list[float] = []
        for i in range(5):
            noop_script = (
                "const meta = { name: 'noop', phases: ['p'] };\n"
                "phase('p');\n"
                f"return {{ idx: {i} }};\n"
            )
            t0 = time.perf_counter()
            handle = await remote.astart_workflow(
                noop_script, workflow_name="noop", config=main_cfg, approved=True
            )
            noop_latencies.append(time.perf_counter() - t0)
            result = await remote.awatch_workflow(handle["run_id"], wait_timeout=30)
            assert result["outcome"] == "success"
            assert result["result"] == {"idx": i}
        assert _p95(noop_latencies) < 1.0, f"startup latencies: {noop_latencies}"

        # 2) Session availability + B3 events + cost exactly once.
        slow_script = (
            "const meta = { name: 'audit', phases: ['scan', 'report'] };\n"
            "const desc = (x) => ({description: x, subagentType: 'general-purpose'});\n"
            "phase('scan');\n"
            "const items = await Promise.all([\n"
            "  task(desc('WF_SLOW_GATE alpha')),\n"
            "  task(desc('WF_SLOW_GATE beta'))\n"
            "]);\n"
            "phase('report');\n"
            "return { count: items.length };\n"
        )
        sub_events: list[dict[str, Any]] = []
        phase_events: list[dict[str, Any]] = []
        handle = await remote.astart_workflow(
            slow_script, workflow_name="audit", config=main_cfg, approved=True
        )
        watch = asyncio.create_task(
            remote.awatch_workflow(
                handle["run_id"],
                thread_id=handle["thread_id"],
                on_subagent_event=sub_events.append,
                on_phase_event=phase_events.append,
                wait_timeout=60,
            )
        )

        await _wait_or_fail(
            lambda: len(list(gate_dir.glob("*.started"))) >= 2,
            (watch,),
        )
        # Main thread remains usable while subagents are blocked on the gate.
        await asyncio.wait_for(
            _run_main_turn(remote, main_cfg, "hello from main while workflow runs"),
            timeout=15.0,
        )

        (gate_dir / "release").touch()
        outcome = await asyncio.wait_for(watch, timeout=30)
        assert outcome["outcome"] == "success", outcome
        assert outcome["result"] == {"count": 2}
        assert outcome["phases"] == ["scan", "report"]

        assert [e["phase"] for e in phase_events] == ["scan", "report"]
        sub_starts = [e for e in sub_events if e.get("phase") == "start"]
        sub_done = [e for e in sub_events if e.get("phase") == "complete"]
        assert len(sub_starts) == 2
        assert len(sub_done) == 2
        assert all("workflow_name" not in e for e in sub_events)

        # Each subagent model call is priced by prices.json: 100 input tok @ $100/M
        # + 20 output tok @ $200/M = $0.014. Two calls = $0.028.
        expected_wf_cost = 2 * (100 * 100.0 + 20 * 200.0) / 1_000_000
        assert outcome["cost"] == pytest.approx(expected_wf_cost, rel=1e-6), (
            f"unexpected workflow cost; envelope={outcome}"
        )

        main_state = await remote.aget_state(main_cfg)
        main_graph_cost = float(main_state.values.get("_session_cost_usd") or 0.0)
        combined = await remote.aget_session_cost(
            main_cfg,
            checkpoint=main_state.values,
        )
        assert combined is not None
        assert combined["total"] == pytest.approx(
            main_graph_cost + expected_wf_cost, rel=1e-6
        )
        assert combined["breakdown"] is not None
        assert combined["breakdown"]["total_cost_usd"] == pytest.approx(
            combined["total"], rel=1e-6
        )
        # Re-reconciling main cost must neither duplicate nor drop workflow spend.
        combined_again = await remote.aget_session_cost(
            main_cfg,
            checkpoint=main_state.values,
        )
        assert combined_again is not None
        assert combined_again["total"] == pytest.approx(combined["total"], rel=1e-9)
        ledger = remote._cost_tracker(main_thread_id).workflow_costs
        assert sum(amount for amount, _ in ledger.values()) == pytest.approx(
            expected_wf_cost
        )
        assert ledger[handle["run_id"]][0] == pytest.approx(expected_wf_cost)

        # 3) Cancellation converges < 10s and dispatches zero new task() calls after.
        (gate_dir / "release").unlink()
        for old_marker in gate_dir.glob("*.started"):
            old_marker.unlink()
        loop_script = (
            "const meta = { name: 'loop', phases: ['scan'] };\n"
            "const mk = (i) => ({\n"
            "  description: 'WF_SLOW_GATE ' + i,\n"
            "  subagentType: 'general-purpose',\n"
            "});\n"
            "phase('scan');\n"
            "for (let i = 0; i < 50; i++) {\n"
            "  await task(mk(i));\n"
            "}\n"
            "return { finished: true };\n"
        )
        loop_events: list[dict[str, Any]] = []
        handle2 = await remote.astart_workflow(
            loop_script, workflow_name="loop", config=main_cfg, approved=True
        )
        watch2 = asyncio.create_task(
            remote.awatch_workflow(
                handle2["run_id"],
                thread_id=handle2["thread_id"],
                on_subagent_event=loop_events.append,
                wait_timeout=60,
            )
        )
        await _wait_or_fail(
            lambda: len(list(gate_dir.glob("*.started"))) >= 1,
            (watch2,),
        )
        await _wait_or_fail(
            lambda: any(e.get("phase") == "start" for e in loop_events),
            (watch2,),
        )

        before_markers = len(list(gate_dir.glob("*.started")))
        t0 = time.perf_counter()
        cancel_res = await remote.acancel_workflow(
            handle2["run_id"], thread_id=handle2["thread_id"]
        )
        cancel_elapsed = time.perf_counter() - t0
        assert cancel_elapsed < 10.0, f"cancel took {cancel_elapsed:.2f}s"
        assert cancel_res["cancelled"] is True

        starts_after_cancel = len([e for e in loop_events if e.get("phase") == "start"])
        await asyncio.sleep(0.5)
        assert len(list(gate_dir.glob("*.started"))) == before_markers
        assert len([e for e in loop_events if e.get("phase") == "start"]) == (
            starts_after_cancel
        )

        outcome2 = await asyncio.wait_for(watch2, timeout=20)
        assert outcome2["outcome"] == "error"
        assert outcome2["error"]["type"] == "WorkflowCancelled"
        ledger = remote._cost_tracker(main_thread_id).workflow_costs
        assert ledger[handle2["run_id"]][0] == pytest.approx(
            float(outcome2["cost"]), rel=1e-6
        )
        await remote._get_graph().client.aclose()


async def _run_main_turn(
    remote: RemoteAgent, config: dict[str, Any], prompt: str
) -> str:
    before = await remote.aget_state(config)
    before_count = len(
        (before.values if before is not None else {}).get("messages", [])
    )
    async for _chunk in remote.astream(
        {"messages": [{"role": "user", "content": prompt}]},
        stream_mode=["messages", "updates"],
        config=config,
        context={},
    ):
        pass
    after = await remote.aget_state(config)
    messages = after.values.get("messages", [])
    assert len(messages) > before_count, "main turn did not append messages"
    last = messages[-1]
    content = (
        last.get("content") if isinstance(last, dict) else getattr(last, "content", "")
    )
    assert isinstance(content, str), f"unexpected main reply: {last!r}"
    assert content, f"empty main reply: {last!r}"
    return content


async def _wait_or_fail(
    predicate: Callable[[], bool],
    watches: tuple[asyncio.Task[Any], ...],
    timeout_s: float = 30.0,
) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate():
        finished = [w for w in watches if w.done()]
        if finished:
            outcomes = [repr(w.result())[:1200] for w in finished]
            msg = f"watch finished early before condition met: {outcomes}"
            raise AssertionError(msg)
        if time.monotonic() > deadline:
            msg = f"condition not met within {timeout_s}s"
            raise AssertionError(msg)
        await asyncio.sleep(0.05)
