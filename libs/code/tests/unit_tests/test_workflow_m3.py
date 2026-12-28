"""M3 tests: approval gate, subagent replay, stage resume, bridge and metrics."""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import TYPE_CHECKING, Annotated, Any, TypedDict, cast

from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.store.memory import InMemoryStore
from langgraph.types import Command, interrupt

from deepagents_code.client.remote_client import RemoteAgent
from deepagents_code.tui.widgets.workflow_panel import WorkflowGroupTracker
from deepagents_code.workflow_format import (
    format_workflow_outcome,
    format_workflow_runs,
)
from deepagents_code.workflow_plan import (
    build_workflow_launch_plan,
    format_workflow_plan,
    workflow_phase_metrics,
)
from deepagents_code.workflow_runner import (
    build_workflow_runner_graph,
    run_workflow_for_agent,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Mapping
    from pathlib import Path
    from unittest.mock import MagicMock

    from deepagents.middleware.subagents import CompiledSubAgent
    from langchain_core.runnables import RunnableConfig

    from deepagents_code.mcp_tools import MCPServerInfo


class _TestState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]


def _subagent_spec(
    name: str,
    pauses: int,
    work: Counter[str],
    approved: dict[str, list[str]],
    behavior: Callable[[str, str], str] | None = None,
) -> CompiledSubAgent:
    from deepagents.middleware.subagents import CompiledSubAgent

    def perform_work(state: _TestState) -> dict[str, Any]:
        content = str(state["messages"][-1].content)
        work[content] += 1
        out = behavior(content, name) if behavior is not None else f"{name} result"
        return {"messages": [AIMessage(content=out)]}

    def post_work_hook(state: _TestState) -> dict[str, Any]:
        del state
        decisions = [interrupt({"child": name, "hook": i}) for i in range(pauses)]
        approved[name] = decisions
        return {}

    graph = StateGraph(cast("Any", _TestState))
    graph.add_node("work", perform_work)
    graph.add_node("post_work_hook", post_work_hook)
    graph.add_edge(START, "work")
    graph.add_edge("work", "post_work_hook")
    graph.add_edge("post_work_hook", END)
    spec: CompiledSubAgent = {
        "name": name,
        "description": f"Run {name} work.",
        "runnable": graph.compile(),
    }
    return spec


def _task_tool_for(specs: list[CompiledSubAgent]) -> StructuredTool:
    from deepagents.middleware.subagents import _build_task_tool

    tool = _build_task_tool(specs)
    assert isinstance(tool, StructuredTool)
    return tool


def _last_envelope(values: dict[str, Any]) -> dict[str, Any]:
    env = values.get("workflow_result")
    assert isinstance(env, dict), values
    return env


class TestServerApprovalGate:
    """Runner graph must never dispatch subagents unless explicitly approved."""

    async def test_unapproved_graph_run_dispatches_zero_tasks(self) -> None:
        work: Counter[str] = Counter()
        spec = _subagent_spec("researcher", 0, work, {})
        graph = build_workflow_runner_graph([_task_tool_for([spec])])
        script = (
            "const meta = { name: 'g', phases: ['scan'] };\n"
            "phase('scan');\n"
            "const r = await task({\n"
            "  description: 'look', subagentType: 'researcher'\n"
            "});\n"
            "return { r };\n"
        )
        final: dict[str, Any] = {}
        async for mode, data in graph.astream(
            {"messages": [], "script": script, "workflow_name": "g"},
            config={"configurable": {"thread_id": "wf-unapproved-g"}},  # type: ignore[arg-type]
            stream_mode=["values"],
        ):
            if mode == "values" and isinstance(data, dict):
                final = data

        envelope = _last_envelope(final)
        assert envelope["outcome"] == "error"
        assert envelope["task_count"] == 0
        assert envelope["error"]["type"] == "WorkflowApprovalError"
        assert envelope["error"]["rule"] == "approval_required"
        assert sum(work.values()) == 0

    async def test_approval_phase_mismatch_refuses_before_dispatch(self) -> None:
        work: Counter[str] = Counter()
        spec = _subagent_spec("researcher", 0, work, {})
        graph = build_workflow_runner_graph([_task_tool_for([spec])])
        script = (
            "const meta = { name: 'g', phases: ['scan'] };\n"
            "phase('scan');\n"
            "return await task({ description: 'look', subagentType: 'researcher' });\n"
        )
        final: dict[str, Any] = {}
        async for mode, data in graph.astream(
            {
                "messages": [],
                "script": script,
                "workflow_name": "g",
                "approved": True,
                "approved_phases": ["other-phase"],
            },
            config={"configurable": {"thread_id": "wf-mismatch-g"}},  # type: ignore[arg-type]
            stream_mode=["values"],
        ):
            if mode == "values" and isinstance(data, dict):
                final = data

        envelope = _last_envelope(final)
        assert envelope["error"]["rule"] == "approval_plan_mismatch"
        assert envelope["task_count"] == 0
        assert sum(work.values()) == 0

    async def test_local_foreground_requires_approval(self) -> None:
        from types import SimpleNamespace

        agent = SimpleNamespace(nodes={}, store=None)
        out = await run_workflow_for_agent(
            agent,
            "return 1;",
            workflow_name="demo",
            state={},
            config={"configurable": {"thread_id": "local-fg"}},  # type: ignore[arg-type]
        )
        assert out["outcome"] == "error"
        assert out["error"] is not None
        assert out["error"]["type"] == "WorkflowApprovalError"


async def test_subagent_replay_reuses_upstream_checkpoint_and_stable_ids() -> None:
    """Modelled on upstream `test_subagent_replay.py`: completed work never restarts."""
    work: Counter[str] = Counter()
    approved: dict[str, list[str]] = {}
    children: list[CompiledSubAgent] = [
        _subagent_spec("fast", 0, work, approved),
        _subagent_spec("review", 1, work, approved),
        _subagent_spec("cost", 2, work, approved),
    ]
    task_tool = _task_tool_for(children)
    graph = build_workflow_runner_graph([task_tool], checkpointer=InMemorySaver())
    script = (
        "const meta = { name: 'fanout', phases: ['scan', 'report'] };\n"
        "phase('scan');\n"
        "const types = ['fast', 'review', 'cost'];\n"
        "const results = await Promise.all(types.map((t) => task({\n"
        "  description: 'do-' + t, subagentType: t\n"
        "})));\n"
        "phase('report');\n"
        "return { results };\n"
    )
    config = cast("RunnableConfig", {"configurable": {"thread_id": "wf-sub-replay"}})
    ids_by_type: dict[str, str] = {}
    rounds: list[set[str]] = []
    payload: dict[str, Any] | Command = {
        "messages": [],
        "script": script,
        "workflow_name": "fanout",
        "approved": True,
        "approved_phases": ["scan", "report"],
        "run_attempt": "attempt-stable",
    }

    for _ in range(6):
        attempt_ids: set[str] = set()
        last_values: dict[str, Any] = {}
        async for mode, chunk in graph.astream(
            payload, config, stream_mode=["custom", "values"]
        ):
            if (
                mode == "custom"
                and isinstance(chunk, dict)
                and chunk.get("type") == "subagent"
            ):
                if chunk.get("phase") == "start":
                    attempt_ids.add(chunk["id"])
                    prev = ids_by_type.get(chunk["subagent_type"])
                    if prev is not None:
                        assert prev == chunk["id"]
                    ids_by_type[chunk["subagent_type"]] = chunk["id"]
            elif mode == "values" and isinstance(chunk, dict):
                last_values = chunk
        rounds.append(attempt_ids)
        snapshot = await graph.aget_state(config)
        if not snapshot.interrupts:
            envelope = _last_envelope(last_values)
            assert envelope["outcome"] == "success", envelope
            break
        payload = Command(resume={item.id: "approved" for item in snapshot.interrupts})
    else:
        msg = "Subagent interrupts did not finish after five resumes"
        raise AssertionError(msg)

    assert len(ids_by_type) == 3
    assert rounds[0] == set(ids_by_type.values())
    assert all(r == set(ids_by_type.values()) for r in rounds)
    # Upstream subagent checkpoint replay guarantees `work` nodes ran once each.
    assert work == {"do-fast": 1, "do-review": 1, "do-cost": 1}


async def test_graph_stage_resume_skips_completed_stage_dispatches() -> None:
    work: Counter[str] = Counter()
    approved: dict[str, list[str]] = {}
    fail_flag = {"fail": True}

    def behavior(content: str, _name: str) -> str:
        if content == "verify-one" and fail_flag["fail"]:
            msg = "verify boom"
            raise RuntimeError(msg)
        return f"result:{content}"

    spec = _subagent_spec("researcher", 0, work, approved, behavior)
    task_tool = _task_tool_for([spec])
    store = InMemoryStore()
    graph = build_workflow_runner_graph(
        [task_tool], store=store, checkpointer=InMemorySaver()
    )
    script = (
        "const meta = { name: 'staged', phases: ['scan', 'verify', 'report'] };\n"
        "phase('scan');\n"
        "const s = await task({\n"
        "  description: 'scan-one', subagentType: 'researcher'\n"
        "});\n"
        "phase('verify');\n"
        "const v = await task({\n"
        "  description: 'verify-one', subagentType: 'researcher'\n"
        "});\n"
        "phase('report');\n"
        "return { pair: [s, v] };\n"
    )
    config = cast("RunnableConfig", {"configurable": {"thread_id": "wf-stage-graph"}})
    first_values: dict[str, Any] = {}
    async for mode, data in graph.astream(
        {
            "messages": [],
            "script": script,
            "workflow_name": "staged",
            "approved": True,
            "approved_phases": ["scan", "verify", "report"],
            "run_attempt": "run-a",
        },
        config=config,
        stream_mode=["values"],
    ):
        if mode == "values" and isinstance(data, dict):
            first_values = data

    first = _last_envelope(first_values)
    assert first["outcome"] == "error"
    assert first["failed_phase"] == "verify"
    assert first["completed_phases"] == ["scan"]
    assert first["error"]["stage"] == "verify"
    assert first["error"]["subagent_type"] == "researcher"
    assert work["scan-one"] == 1
    assert work["verify-one"] == 1

    fail_flag["fail"] = False
    resumed_values: dict[str, Any] = {}
    async for mode, data in graph.astream(
        {
            "messages": [],
            "script": script,
            "workflow_name": "staged",
            "workflow_result": None,
            "approved": True,
            "approved_phases": ["scan", "verify", "report"],
            "resume": True,
            "resume_completed_phases": first["completed_phases"],
            "run_attempt": "run-b",
        },
        config=config,
        stream_mode=["values"],
    ):
        if mode == "values" and isinstance(data, dict):
            resumed_values = data

    resumed = _last_envelope(resumed_values)
    assert resumed["outcome"] == "success", resumed
    assert resumed["task_cache_hits"] == 1
    assert work["scan-one"] == 1  # 0 dispatches in completed stage on resume
    assert work["verify-one"] == 2  # failed attempt + one new dispatch


def _phase_metrics_and_plan_helpers() -> None:
    metrics = workflow_phase_metrics(["a", "b", "c"], ["a", "b", "c"])
    assert metrics == {
        "phase_event_completeness": 1.0,
        "phase_sequence_consistent": True,
    }
    assert (
        workflow_phase_metrics(["a", "b"], ["b", "a"])["phase_sequence_consistent"]
        is False
    )


def test_plan_format_and_metrics_and_outcome_location() -> None:
    _phase_metrics_and_plan_helpers()
    script = (
        "const meta = { name: 'audit', phases: ['scan', 'verify', 'report'] };\n"
        "phase('scan');\nawait task({ description: 'x', subagentType: 'reviewer' });\n"
        "phase('verify');\nphase('report');\nreturn 1;\n"
    )
    plan = build_workflow_launch_plan(
        script,
        "audit",
        roster=[{"name": "reviewer", "description": "Reviews code"}],
    )
    text = format_workflow_plan(plan)
    assert "1. scan" in text
    assert "3. report" in text
    assert "reviewer: Reviews code" in text

    outcome = format_workflow_outcome(
        "audit",
        {
            "outcome": "error",
            "phases": ["scan", "verify"],
            "failed_phase": "verify",
            "error": {
                "type": "RuntimeError",
                "message": "boom",
                "stage": "verify",
                "subagent_type": "researcher",
            },
        },
    )
    assert "Stage: verify" in outcome
    assert "Subagent: researcher" in outcome


class _StubRemoteAgent(RemoteAgent):
    """RemoteAgent overriding thread/workspace RPCs for offline bridge tests."""

    async def aensure_thread(self, config: dict[str, Any]) -> None:
        del config

    async def _request_workspace(
        self,
        config: Mapping[str, Any],
        cwd: str,
        *,
        validate_only: bool = False,
    ) -> tuple[dict[str, Any], list[MCPServerInfo] | None]:
        del config, cwd, validate_only
        return {"cwd": "/tmp/proj", "workspace_id": "ws-1"}, None


async def test_bridge_resume_same_thread_and_workflows_format() -> None:
    from unittest.mock import AsyncMock, MagicMock

    remote = _StubRemoteAgent("http://localhost:2024", local_ownership=False)
    remote.set_workspace("/tmp/proj")
    graph = MagicMock()
    graph.client.http.get = AsyncMock(return_value={"cost": None})
    calls: list[tuple[str, dict[str, Any]]] = []
    script = (
        "const meta = { name: 'audit', phases: ['scan', 'verify', 'report'] };\n"
        "phase('scan');\nphase('verify');\nphase('report');\nreturn { ok: true };\n"
    )

    def fake_stream(
        thread_id: str, assistant_id: str, **kwargs: Any
    ) -> AsyncIterator[tuple[str, Any]]:
        del assistant_id
        calls.append((thread_id, kwargs))
        idx = len(calls)
        rid = f"run-{idx}"
        is_resume = kwargs["input"].get("resume", False)

        async def _body() -> AsyncIterator[tuple[str, Any]]:
            await asyncio.sleep(0)
            cb = kwargs.get("on_run_created")
            if cb is not None:
                cb({"run_id": rid, "thread_id": thread_id})
            yield ("metadata", {"run_id": rid, "thread_id": thread_id})
            for phase in ("scan", "verify"):
                yield ("custom", {"type": "workflow_phase", "phase": phase})
                if not is_resume and phase == "scan":
                    continue
            if not is_resume:
                yield (
                    "updates",
                    {
                        "tools": {
                            "workflow_result": {
                                "outcome": "error",
                                "phases": ["scan"],
                                "completed_phases": ["scan"],
                                "failed_phase": "verify",
                                "result": None,
                                "cost": 0.1,
                                "error": {
                                    "type": "RuntimeError",
                                    "message": "boom",
                                    "stage": "verify",
                                    "subagent_type": "researcher",
                                },
                            }
                        }
                    },
                )
            else:
                yield ("custom", {"type": "workflow_phase", "phase": "report"})
                yield (
                    "updates",
                    {
                        "tools": {
                            "workflow_result": {
                                "outcome": "success",
                                "phases": ["scan", "verify", "report"],
                                "result": {"ok": True},
                            }
                        }
                    },
                )
            yield ("end", {"run_id": rid, "status": "success"})

        return _body()

    runs = SimpleNamespaceMock(
        stream=fake_stream,
        get=AsyncMock(return_value={"status": "success"}),
        list=AsyncMock(return_value=[]),
        cancel=AsyncMock(return_value=None),
    )
    threads = SimpleNamespaceMock(
        create=AsyncMock(return_value={"thread_id": "new"}),
        get_state=AsyncMock(return_value={"values": {}}),
    )
    client = SimpleNamespaceMock(threads=threads, runs=runs)
    graph._validate_client.return_value = client
    remote._graph = graph

    cfg: dict[str, Any] = {"configurable": {"thread_id": "main-1"}}
    handle1 = await remote.astart_workflow(
        script, workflow_name="audit", config=cfg, approved=True
    )
    assert handle1["declared_phases"] == ["scan", "verify", "report"]
    out1 = await remote.awatch_workflow(
        handle1["run_id"], thread_id=handle1["thread_id"]
    )
    assert out1["outcome"] == "error"

    handle2 = await remote.aresume_workflow(handle1["run_id"], approved=True)
    assert handle2["thread_id"] == handle1["thread_id"]
    assert handle2["resumed_from"] == handle1["run_id"]
    resume_input = calls[1][1]["input"]
    assert resume_input["resume"] is True
    assert resume_input["approved"] is True
    assert resume_input["resume_completed_phases"] == ["scan"]
    assert resume_input["workflow_result"] is None

    out2 = await remote.awatch_workflow(
        handle2["run_id"], thread_id=handle2["thread_id"]
    )
    assert out2["outcome"] == "success"
    records = remote.get_workflow_runs()
    resumed_record = next(r for r in records if r["run_id"] == handle2["run_id"])
    rendered = format_workflow_runs([resumed_record])
    assert "stage events=100% sequence match=100%" in rendered
    assert "not started" not in rendered


class SimpleNamespaceMock:
    """Lightweight namespace allowing arbitrary attribute assignment."""

    def __init__(self, **kwargs: Any) -> None:
        self.__dict__.update(kwargs)


def test_workflow_group_tracker_statuses() -> None:
    tracker = WorkflowGroupTracker()
    group = tracker.register("wf-1", "audit", ["scan", "verify", "report"])
    assert tracker.stage_status(group, "report") == "pending"
    assert tracker.summary("wf-1") == (0, 3)

    tracker.enter_phase("wf-1", "scan")
    assert tracker.stage_status(group, "scan") == "running"
    tracker.enter_phase("wf-1", "verify")
    assert tracker.stage_status(group, "scan") == "done"
    assert tracker.stage_status(group, "verify") == "running"
    assert tracker.stage_status(group, "report") == "pending"

    tracker.record_subagent_error("wf-1", "verifier: boom")
    assert tracker.stage_status(group, "verify") == "error"
    assert group.stage_errors["verify"] == "verifier: boom"

    tracker.finish("wf-1", "error", "boom")
    assert tracker.stage_status(group, "report") == "pending"
