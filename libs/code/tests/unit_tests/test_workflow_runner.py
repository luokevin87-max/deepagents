"""Unit tests for workflow execution helpers and the M2 runner graph."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from deepagents_code.workflow_runner import (
    build_workflow_runner_graph,
    collect_agent_tools,
    make_graph,
    run_workflow_for_agent,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from langchain_core.tools import BaseTool

SCRIPT = """\
const meta = { name: 'demo', phases: ['scan', 'report'] };
phase('scan');
const out = await task({ description: 'look it up', subagentType: 'researcher' });
phase('report');
return { out };
"""


class _FakeChatModel(GenericFakeChatModel):
    """Fake model whose `bind_tools` returns itself."""

    def bind_tools(self, tools: Sequence[object], **_: object) -> _FakeChatModel:
        del tools
        return self


def _task_tool(
    model: GenericFakeChatModel | None = None,
    *,
    nested_cost: bool = False,
) -> BaseTool:
    from deepagents.middleware.subagents import _build_task_tool

    sub_model = model or _FakeChatModel(
        messages=iter(
            [
                AIMessage(
                    "found it",
                    usage_metadata={
                        "input_tokens": 10,
                        "output_tokens": 5,
                        "total_tokens": 15,
                    },
                )
                for _ in range(8)
            ]
        )
    )
    if not nested_cost:
        return _build_task_tool(
            [
                {
                    "name": "researcher",
                    "description": "Researches things",
                    "system_prompt": "Answer briefly.",
                    "tools": [],
                    "model": sub_model,
                }
            ]
        )

    from langchain.agents import create_agent

    from deepagents_code.cost_tracking import CostTrackingMiddleware

    sub_agent = create_agent(
        model=sub_model,
        tools=[],
        middleware=[CostTrackingMiddleware(nested=True)],
        name="researcher",
    )
    return _build_task_tool(
        [
            {
                "name": "researcher",
                "description": "Researches things",
                "runnable": sub_agent,
            }
        ],
        private_state_keys=frozenset({"_session_cost_usd", "_session_cost_breakdown"}),
    )


def _agent_with_tools(*tools: BaseTool) -> SimpleNamespace:
    tool_node = SimpleNamespace(tools_by_name={tool.name: tool for tool in tools})
    return SimpleNamespace(
        nodes={"tools": SimpleNamespace(bound=tool_node)},
        store=None,
    )


def test_collect_agent_tools_reads_tool_node() -> None:
    tool = _task_tool()

    tools = collect_agent_tools(_agent_with_tools(tool))

    assert tools == [tool]


def test_collect_agent_tools_handles_uninspectable_agent() -> None:
    assert collect_agent_tools(object()) == []


async def test_run_workflow_for_agent_dispatches_real_task_tool() -> None:
    events: list[Any] = []
    agent = _agent_with_tools(_task_tool())

    result = await run_workflow_for_agent(
        agent,
        SCRIPT,
        workflow_name="demo",
        state={"messages": []},
        config={"configurable": {"thread_id": "thread-1"}},
        stream_writer=events.append,
        approved=True,
    )

    assert result["outcome"] == "success"
    assert result["result"] == {"out": "found it"}
    assert result["phases"] == ["scan", "report"]
    events_by_type: list[dict[str, Any]] = [e for e in events if isinstance(e, dict)]
    phase_events = [e["phase"] for e in events_by_type if e["type"] == "workflow_phase"]
    subagent_phases = [e["phase"] for e in events_by_type if e["type"] == "subagent"]
    assert phase_events == ["scan", "report"]
    assert subagent_phases == ["start", "complete"]


async def test_workflow_runner_graph_executes_verbatim_script_and_tracks_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B2: ToolNode gives a real ToolRuntime and native subagent events flow out."""
    import deepagents_code.cost_tracking as cost_module

    monkeypatch.setattr(
        cost_module,
        "estimate_cost",
        lambda usage, _model, _provider: 0.25 if usage else None,
    )
    from langgraph.checkpoint.memory import InMemorySaver

    graph = build_workflow_runner_graph(
        [_task_tool(nested_cost=True)], checkpointer=InMemorySaver()
    )
    script = (
        "const meta = { name: 'demo', phases: ['scan', 'report'] };\n"
        "phase('scan');\n"
        "const opts = (d) => ({ description: d, subagentType: 'researcher' });\n"
        "const a = await task(opts('one'));\n"
        "const b = await task(opts('two'));\n"
        "phase('report');\n"
        "return { items: [a, b], inputSeen: input.tag };\n"
    )
    custom: list[Any] = []
    last_values: dict[str, Any] = {}
    async for mode, data in graph.astream(
        {
            "messages": [],
            "script": script,
            "workflow_name": "demo",
            "inputs": {"tag": 7},
            "approved": True,
        },
        config={"configurable": {"thread_id": "wf-unit-1"}},
        stream_mode=["custom", "values"],
    ):
        if mode == "custom":
            custom.append(data)
        elif isinstance(data, dict):
            last_values = data

    envelope = last_values["workflow_result"]
    assert envelope["outcome"] == "success"
    assert envelope["result"] == {"items": ["found it", "found it"], "inputSeen": 7}
    assert envelope["phases"] == ["scan", "report"]
    assert envelope["task_count"] == 2
    assert last_values["_session_cost_usd"] == pytest.approx(0.5)
    assert envelope["cost"] == pytest.approx(0.5)
    cost_events = [e for e in custom if e.get("type") == "session_cost"]
    assert len(cost_events) == 1
    assert cost_events[0]["total"] == pytest.approx(0.5)
    breakdown = cost_events[0]["breakdown"]
    assert isinstance(breakdown, dict)
    assert breakdown["total_cost_usd"] == pytest.approx(0.5)
    assert [e["phase"] for e in custom if e.get("type") == "workflow_phase"] == [
        "scan",
        "report",
    ]
    assert len([e for e in custom if e.get("type") == "subagent"]) == 4


async def test_workflow_runner_graph_reports_error_envelope() -> None:
    graph = build_workflow_runner_graph([_task_tool()])
    final: dict[str, Any] = {}
    async for mode, data in graph.astream(
        {
            "messages": [],
            "script": "return 1;",
            "workflow_name": "demo",
            "approved": True,
        },
        config={"configurable": {"thread_id": "wf-unit-invalid"}},
        stream_mode=["values"],
    ):
        if mode == "values" and isinstance(data, dict):
            final = data

    envelope = final["workflow_result"]
    assert envelope["outcome"] == "error"
    assert envelope["error"]["rule"] == "meta_missing"


class _SlowModel(GenericFakeChatModel):
    """Model that sleeps indefinitely until cancelled, counting starts."""

    started_calls: list[str] = Field(default_factory=list)
    started_event: asyncio.Event = Field(default_factory=asyncio.Event, exclude=True)

    def bind_tools(self, tools: Sequence[object], **_: object) -> _SlowModel:
        del tools
        return self

    async def _agenerate(
        self,
        messages: list[Any],
        stop: list[str] | None = None,
        run_manager: object = None,
        **kwargs: object,
    ) -> ChatResult:
        del messages, stop, run_manager, kwargs
        self.started_calls.append("call")
        self.started_event.set()
        await asyncio.sleep(60)
        message = AIMessage("unexpected completion")
        return ChatResult(generations=[ChatGeneration(message=message)])


async def test_workflow_runner_settles_nested_subagent_cost_receipts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Like production subagents with nested CostTrackingMiddleware, cost arrives."""
    from deepagents.middleware.subagents import _build_task_tool
    from langchain.agents import create_agent
    from langgraph.checkpoint.memory import InMemorySaver

    import deepagents_code.cost_tracking as cost_module

    monkeypatch.setattr(
        cost_module,
        "estimate_cost",
        lambda usage, _model, _provider: 0.3 if usage else None,
    )
    sub_model = _FakeChatModel(
        messages=iter(
            [
                AIMessage(
                    "ok",
                    usage_metadata={
                        "input_tokens": 10,
                        "output_tokens": 5,
                        "total_tokens": 15,
                    },
                )
                for _ in range(4)
            ]
        )
    )
    sub_agent = create_agent(
        model=sub_model,
        tools=[],
        middleware=[cost_module.CostTrackingMiddleware(nested=True)],
        name="researcher",
    )
    task_tool = _build_task_tool(
        [{"name": "researcher", "description": "Researches", "runnable": sub_agent}],
        private_state_keys=frozenset({"_session_cost_usd", "_session_cost_breakdown"}),
    )
    graph = build_workflow_runner_graph([task_tool], checkpointer=InMemorySaver())
    final: dict[str, Any] = {}
    async for mode, data in graph.astream(
        {"messages": [], "script": SCRIPT, "workflow_name": "demo", "approved": True},
        config={"configurable": {"thread_id": "wf-nested-cost-t"}},
        stream_mode=["values"],
    ):
        if mode == "values" and isinstance(data, dict):
            final = data

    assert final["workflow_result"]["outcome"] == "success", final["workflow_result"]
    assert final["workflow_result"]["cost"] == pytest.approx(0.3)
    assert final["_session_cost_usd"] == pytest.approx(0.3)


async def test_workflow_runner_cancellation_stops_new_task_dispatches() -> None:
    """Cancelling a running workflow stops dispatching new task() calls promptly."""
    slow_model = _SlowModel(messages=iter([]))
    graph = build_workflow_runner_graph([_task_tool(slow_model)])
    script = (
        "const meta = { name: 'loop', phases: ['scan'] };\n"
        "phase('scan');\n"
        "for (let i = 0; i < 20; i++) {\n"
        "  await task({ description: 'slow ' + i, subagentType: 'researcher' });\n"
        "}\n"
        "return { done: true };\n"
    )
    run = asyncio.create_task(
        graph.ainvoke(
            {"messages": [], "script": script, "approved": True},
            config={"configurable": {"thread_id": "wf-unit-cancel"}},
        )
    )
    await asyncio.wait_for(slow_model.started_event.wait(), timeout=10.0)
    assert len(slow_model.started_calls) == 1

    cancelled_at = time.monotonic()
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    converge_s = time.monotonic() - cancelled_at

    assert converge_s < 5.0
    starts_at_cancel = len(slow_model.started_calls)
    await asyncio.sleep(0.3)
    assert len(slow_model.started_calls) == starts_at_cancel


async def test_make_graph_uses_workspace_runtime_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`make_graph` resolves parent tools through workspace binding."""
    from langgraph.graph.state import CompiledStateGraph

    import deepagents_code.workspace as workspace_module
    from deepagents_code import server_graph

    binding = object()
    agent = _agent_with_tools(_task_tool())
    monkeypatch.setattr(
        server_graph,
        "_workspace_runtime",
        AsyncMock(return_value=SimpleNamespace(agent=agent)),
    )
    require_ws = AsyncMock(return_value=binding)
    monkeypatch.setattr(workspace_module, "require_thread_workspace", require_ws)
    runtime = cast(
        "Any",
        SimpleNamespace(
            execution_runtime=SimpleNamespace(context={"workspace": {"cwd": "/proj"}})
        ),
    )

    graph = await make_graph(
        {"configurable": {"thread_id": "wf-factory-t"}},
        runtime,
    )

    assert isinstance(graph, CompiledStateGraph)
    require_ws.assert_awaited_once_with("wf-factory-t", {"cwd": "/proj"})
