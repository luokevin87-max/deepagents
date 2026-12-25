"""Offline tests for `NoProgressMiddleware`.

Every test uses `GenericFakeChatModel` and in-memory checkpointers with sockets
disabled. Covers validation, canonical argument hashing, default consecutive
semantics vs. widened window cycles, cross-turn isolation, checkpoint resume
safety, orthogonality with call-count limits, and staying out of the default stack.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import BaseTool, tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command

from deepagents import create_deep_agent, graph as deepagents_graph
from deepagents.middleware import (
    NoProgressDetectedError,
    NoProgressMiddleware,
    create_model_call_limit_middleware,
    create_tool_call_limit_middleware,
)
from tests.unit_tests.chat_model import GenericFakeChatModel

if TYPE_CHECKING:
    from collections.abc import Iterator

    from langchain_core.runnables import RunnableConfig

_Agent = CompiledStateGraph[Any, Any, Any, Any]


@pytest.fixture(params=["sync", "async"])
def mode(request: pytest.FixtureRequest) -> str:
    """Run each behavior test through both `invoke` and `ainvoke`."""
    return request.param


@pytest.fixture
def effects() -> list[str]:
    """Collect `(tool_name, arg)` effects of executed tool calls."""
    return []


@pytest.fixture
def record_tool(effects: list[str]) -> BaseTool:
    """A tool that records its `path` argument on every execution."""

    @tool
    def read_page(path: str) -> str:
        """Read a page identified by `path`."""
        effects.append(path)
        return f"contents of {path}"

    return read_page


def _call(tool_name: str, args: dict[str, Any], seq: int) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": tool_name, "args": args, "id": f"call_{seq}", "type": "tool_call"}],
    )


def _scripted_turns(steps: list[tuple[str, dict[str, Any]]], final: str = "done") -> GenericFakeChatModel:
    """Emit the scripted tool calls in order, then a final answer."""

    def turns() -> Iterator[AIMessage]:
        for idx, (name, args) in enumerate(steps, start=1):
            yield _call(name, args, idx)
        yield AIMessage(content=final)

    return GenericFakeChatModel(messages=turns())


def _loop_turns(tool_name: str, args: dict[str, Any]) -> GenericFakeChatModel:
    """Emit the exact same tool (with fresh call ids) forever."""

    def turns() -> Iterator[AIMessage]:
        seq = 0
        while True:
            seq += 1
            yield _call(tool_name, args, seq)

    return GenericFakeChatModel(messages=turns())


async def _invoke(agent: _Agent, payload: dict[str, Any] | Command, mode: str, config: RunnableConfig | None = None) -> dict[str, Any]:
    if mode == "sync":
        return agent.invoke(payload, config)
    return await agent.ainvoke(payload, config)


@pytest.mark.parametrize("bad", [0, -1, True, False, 1.5, "3"])
def test_threshold_must_be_positive_int(bad: object) -> None:
    with pytest.raises(ValueError, match="threshold must be a positive int"):
        NoProgressMiddleware(threshold=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [0, -2, True])
def test_window_must_be_positive_int(bad: object) -> None:
    with pytest.raises(ValueError, match="window must be a positive int"):
        NoProgressMiddleware(threshold=2, window=bad)  # type: ignore[arg-type]


def test_window_must_be_at_least_threshold() -> None:
    with pytest.raises(ValueError, match="window"):
        NoProgressMiddleware(threshold=4, window=3)


@pytest.mark.parametrize("behavior", ["continue", "stop"])
def test_exit_behavior_rejects_continue_and_unknown(behavior: str) -> None:
    with pytest.raises(ValueError, match="exit_behavior"):
        NoProgressMiddleware(exit_behavior=behavior)  # type: ignore[arg-type]


async def test_consecutive_identical_calls_stop_before_next_model_call(mode: str, effects: list[str], record_tool: BaseTool) -> None:
    model = _loop_turns("read_page", {"path": "a.py"})
    agent = create_deep_agent(
        model=model,
        tools=[record_tool],
        middleware=[NoProgressMiddleware(threshold=3)],
    )

    result = await _invoke(agent, {"messages": [HumanMessage(content="go")]}, mode)

    assert effects == ["a.py", "a.py", "a.py"]
    assert len(model.call_history) == 3  # never makes a 4th model call
    last = result["messages"][-1]
    assert isinstance(last, AIMessage)
    assert "No progress detected" in last.content
    assert "read_page" in last.content


async def test_error_behavior_raises_catchable_exception(mode: str, record_tool: BaseTool) -> None:
    model = _loop_turns("read_page", {"path": "a.py"})
    agent = create_deep_agent(
        model=model,
        tools=[record_tool],
        middleware=[NoProgressMiddleware(threshold=2, exit_behavior="error")],
    )

    with pytest.raises(NoProgressDetectedError, match="No progress detected") as exc_info:
        await _invoke(agent, {"messages": [HumanMessage(content="go")]}, mode)

    assert exc_info.value.tool_name == "read_page"
    assert exc_info.value.count == 2
    assert exc_info.value.window_size == 2


async def test_argument_dict_key_order_does_not_break_identity(record_tool: BaseTool) -> None:
    steps = [("read_page", {"a": 1, "b": 2}), ("read_page", {"b": 2, "a": 1}), ("read_page", {"a": 1, "b": 2})]
    model = _scripted_turns(steps)
    agent = create_deep_agent(
        model=model,
        tools=[record_tool],
        middleware=[NoProgressMiddleware(threshold=3)],
    )

    result = await agent.ainvoke({"messages": [HumanMessage(content="go")]})

    assert "No progress detected" in result["messages"][-1].content


async def test_fewer_repeats_than_threshold_converge_normally(mode: str, effects: list[str], record_tool: BaseTool) -> None:
    model = _scripted_turns([("read_page", {"path": "a"}), ("read_page", {"path": "a"})], final="finished cleanly")
    agent = create_deep_agent(
        model=model,
        tools=[record_tool],
        middleware=[NoProgressMiddleware(threshold=3)],
    )

    result = await _invoke(agent, {"messages": [HumanMessage(content="go")]}, mode)

    assert effects == ["a", "a"]
    assert result["messages"][-1].content == "finished cleanly"


async def test_distinct_arguments_on_same_tool_are_progress_not_stuck(mode: str, effects: list[str], record_tool: BaseTool) -> None:
    """Paging through distinct arguments repeatedly must never trigger no-progress."""
    steps = [("read_page", {"path": f"page-{i}"}) for i in range(8)]
    model = _scripted_turns(steps, final="all pages read")
    agent = create_deep_agent(
        model=model,
        tools=[record_tool],
        middleware=[NoProgressMiddleware(threshold=3)],
    )

    result = await _invoke(agent, {"messages": [HumanMessage(content="go")]}, mode)

    assert len(effects) == 8
    assert result["messages"][-1].content == "all pages read"


async def test_default_window_ignores_alternating_calls(record_tool: BaseTool) -> None:
    """With default window=threshold, A,B,A,B,A,B is not 3 consecutive identical calls."""
    steps = [("read_page", {"path": "x" if i % 2 == 0 else "y"}) for i in range(8)]
    model = _scripted_turns(steps, final="alternating done")
    agent = create_deep_agent(
        model=model,
        tools=[record_tool],
        middleware=[NoProgressMiddleware(threshold=3)],
    )

    result = await agent.ainvoke({"messages": [HumanMessage(content="go")]})

    assert result["messages"][-1].content == "alternating done"


async def test_wider_window_catches_small_period_cycles(effects: list[str], record_tool: BaseTool) -> None:
    """With threshold=3 and window=5, A,B,A,B,A contains 3 occurrences of A."""
    steps = [
        ("read_page", {"path": "A"}),
        ("read_page", {"path": "B"}),
        ("read_page", {"path": "A"}),
        ("read_page", {"path": "B"}),
        ("read_page", {"path": "A"}),
    ]
    model = _scripted_turns(steps)
    agent = create_deep_agent(
        model=model,
        tools=[record_tool],
        middleware=[NoProgressMiddleware(threshold=3, window=5)],
    )

    result = await agent.ainvoke({"messages": [HumanMessage(content="go")]})

    assert "No progress detected" in result["messages"][-1].content
    assert effects == ["A", "B", "A", "B", "A"]


def test_cross_user_turns_do_not_accumulate_history(record_tool: BaseTool) -> None:
    """Two identical calls in turn 1 plus two in turn 2 must not sum to 4 under threshold=3."""

    def turns() -> Iterator[AIMessage]:
        yield _call("read_page", {"path": "same"}, 1)
        yield _call("read_page", {"path": "same"}, 2)
        yield AIMessage(content="turn 1 done")
        yield _call("read_page", {"path": "same"}, 3)
        yield _call("read_page", {"path": "same"}, 4)
        yield AIMessage(content="turn 2 done")

    model = GenericFakeChatModel(messages=turns())
    agent = create_deep_agent(
        model=model,
        tools=[record_tool],
        middleware=[NoProgressMiddleware(threshold=3)],
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "two-turns"}}

    first = agent.invoke({"messages": [HumanMessage(content="first")]}, config)
    second = agent.invoke({"messages": [HumanMessage(content="second, run again")]}, config)

    assert first["messages"][-1].content == "turn 1 done"
    assert second["messages"][-1].content == "turn 2 done"


def test_checkpoint_resume_after_interrupt_does_not_double_count(effects: list[str]) -> None:
    """Interrupting after tool calls and resuming must not replay-count tool calls."""

    @tool
    def guarded_write(path: str) -> str:
        """Write with approval; records execution."""
        effects.append(path)
        return f"wrote {path}"

    model = _scripted_turns(
        [("guarded_write", {"path": "a"}), ("guarded_write", {"path": "b"})],
        final="writes complete",
    )
    agent = create_deep_agent(
        model=model,
        tools=[guarded_write],
        middleware=[NoProgressMiddleware(threshold=2)],
        interrupt_on={"guarded_write": True},
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "np-hitl"}}

    paused = agent.invoke({"messages": [HumanMessage(content="go")]}, config)
    assert "__interrupt__" in paused
    assert effects == []

    resumed = agent.invoke(Command(resume={"decisions": [{"type": "approve"}]}), config)
    assert "__interrupt__" in resumed  # second distinct write still asks approval
    resumed2 = agent.invoke(Command(resume={"decisions": [{"type": "approve"}]}), config)
    assert effects == ["a", "b"]
    assert resumed2["messages"][-1].content == "writes complete"


async def test_orthogonal_with_total_call_limits(mode: str, record_tool: BaseTool) -> None:
    """No-progress stops a repeating agent long before generous total limits."""
    model = _loop_turns("read_page", {"path": "same"})
    agent = create_deep_agent(
        model=model,
        tools=[record_tool],
        middleware=[
            create_model_call_limit_middleware(run_limit=50),
            create_tool_call_limit_middleware(run_limit=50),
            NoProgressMiddleware(threshold=2),
        ],
    )

    result = await _invoke(agent, {"messages": [HumanMessage(content="go")]}, mode)

    assert "No progress detected" in result["messages"][-1].content
    assert len(model.call_history) == 2


def test_not_in_default_middleware_stack() -> None:
    """The default stack never includes NoProgressMiddleware."""
    real_create_agent = deepagents_graph.create_agent
    with patch("deepagents.graph.create_agent", wraps=real_create_agent) as spy:
        create_deep_agent(model=GenericFakeChatModel(messages=iter([AIMessage(content="hi")])))
    names = [m.name for m in spy.call_args.kwargs["middleware"]]
    assert "NoProgressMiddleware" not in names
