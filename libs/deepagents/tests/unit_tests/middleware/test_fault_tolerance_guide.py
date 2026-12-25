"""Tests for the fault-tolerance guide module and the behavior of its examples.

Covers two things: the guide content mentions every required fault-tolerance
topic, and the example code strings are syntactically valid and exhibit the
behavior they claim (middleware wiring order, idempotency dedupe, guardrail
parameters, boundary cleanup). The real `ToolErrorMiddleware` is then driven
end to end: it feeds `ValueError` back to the model, lets other exceptions
propagate, and never swallows `interrupt()`.
"""

from __future__ import annotations

import ast
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import (
    ModelCallLimitMiddleware,
    ModelRetryMiddleware,
    ToolCallLimitMiddleware,
    ToolCallRequest,
    ToolErrorMiddleware,
    ToolRetryMiddleware,
)
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphInterrupt, GraphRecursionError
from langgraph.types import Command, interrupt

from deepagents.middleware.fault_tolerance import (
    CALL_LIMIT_GUARD_EXAMPLE,
    FAULT_TOLERANCE_GUIDE,
    IDEMPOTENT_WRITE_TOOL_EXAMPLE,
    OUTER_BOUNDARY_EXAMPLE,
    TOOL_ERROR_LAYER_EXAMPLE,
)
from tests.unit_tests.chat_model import GenericFakeChatModel

if TYPE_CHECKING:
    from collections.abc import Callable

    from langchain_core.runnables import RunnableConfig


@pytest.mark.parametrize(
    "example",
    [TOOL_ERROR_LAYER_EXAMPLE, IDEMPOTENT_WRITE_TOOL_EXAMPLE, CALL_LIMIT_GUARD_EXAMPLE, OUTER_BOUNDARY_EXAMPLE],
    ids=["tool_error_layer", "idempotent_write", "call_limit_guard", "outer_boundary"],
)
def test_examples_are_syntactically_valid(example: str) -> None:
    """Every example constant must parse as valid Python."""
    ast.parse(example)


def test_guide_covers_required_topics() -> None:
    """The guide must name the four layers and every required configuration fact."""
    required = [
        "Tool/model call wrapper",
        "Node/graph fault tolerance",
        "Outer call boundary",
        "Control-flow signals",
        "interrupt",
        "Command(resume=",
        "idempotent",
        "idempotency key",
        "at-least-once",
        "exit_behavior",
        '"continue"',
        "NotImplementedError",
        "checkpointer",
        "recursion_limit",
        "GraphBubbleUp",
        "GraphInterrupt",
        "ModelCallLimitMiddleware",
        "ToolCallLimitMiddleware",
        "ToolErrorMiddleware",
        "ToolRetryMiddleware",
        "ModelRetryMiddleware",
        'on_failure="error"',
        "retry_policy",
        "error_handler",
        "CodeModelRetryMiddleware",
        "9_999",
        "thread_limit",
        "run_limit",
        "SubAgent",
    ]
    missing = [topic for topic in required if topic not in FAULT_TOLERANCE_GUIDE]
    assert not missing, f"guide is missing required topics: {missing}"


def test_tool_error_example_wires_the_official_order() -> None:
    """The example must place `ToolErrorMiddleware` before `ToolRetryMiddleware`."""
    namespace: dict[str, Any] = {"model": None, "search": None}
    with patch("deepagents.create_deep_agent") as factory:
        exec(TOOL_ERROR_LAYER_EXAMPLE, namespace)  # noqa: S102  # trusted module constant
    middleware = factory.call_args.kwargs["middleware"]
    assert [type(m) for m in middleware] == [ModelRetryMiddleware, ToolErrorMiddleware, ToolRetryMiddleware]
    model_retry, _error_handler, tool_retry = middleware
    assert model_retry.max_retries == 3
    assert tool_retry.max_retries == 2
    assert tool_retry.retry_on == (TimeoutError, ConnectionError)
    assert tool_retry.on_failure == "error"


def test_tool_error_example_handler_behavior() -> None:
    """The example handler converts `ValueError` and lets everything else through."""
    namespace: dict[str, Any] = {"model": None, "search": None}
    with patch("deepagents.create_deep_agent"):
        exec(TOOL_ERROR_LAYER_EXAMPLE, namespace)  # noqa: S102  # trusted module constant
    handler: Callable[[Exception, SimpleNamespace], str | None] = namespace["on_tool_error"]
    request = SimpleNamespace(tool_call={"name": "search"})
    assert "search" in (handler(ValueError("bad args"), request) or "")
    assert handler(RuntimeError("bug"), request) is None
    # The middleware re-raises `GraphBubbleUp` before consulting the handler;
    # the handler itself must not convert control flow into feedback either.
    assert handler(GraphInterrupt(), request) is None


def test_idempotent_write_example_dedupes_replays() -> None:
    """A replayed write with the same key must not run twice."""
    namespace: dict[str, Any] = {}
    exec(IDEMPOTENT_WRITE_TOOL_EXAMPLE, namespace)  # noqa: S102  # trusted module constant
    place_order = namespace["place_order"]
    args = {"order_id": "o-1", "item": "book", "amount_cents": 1200}
    first = place_order.invoke(args)
    second = place_order.invoke(args)
    assert first.startswith("placed order o-1")
    assert second.startswith("Order o-1 already processed")
    assert namespace["_PROCESSED_ORDERS"] == {"o-1": first}
    other = place_order.invoke({"order_id": "o-2", "item": "pen", "amount_cents": 300})
    assert other.startswith("placed order o-2")


def test_call_limit_example_sets_explicit_guards() -> None:
    """Guardrail example: explicit numeric limits, no `continue`, checkpointer passed."""
    checkpointer = object()
    namespace: dict[str, Any] = {"model": None, "search": None, "checkpointer": checkpointer}
    with patch("deepagents.create_deep_agent") as factory:
        exec(CALL_LIMIT_GUARD_EXAMPLE, namespace)  # noqa: S102  # trusted module constant
    call_kwargs = factory.call_args.kwargs
    assert call_kwargs["checkpointer"] is checkpointer
    model_limit, tool_limit = call_kwargs["middleware"]
    assert isinstance(model_limit, ModelCallLimitMiddleware)
    assert model_limit.run_limit == 50
    assert model_limit.exit_behavior == "end"
    assert isinstance(tool_limit, ToolCallLimitMiddleware)
    assert tool_limit.run_limit == 100
    assert tool_limit.exit_behavior == "error"


class _ScriptedAgent:
    """Stand-in for a compiled agent that raises or returns a scripted outcome."""

    def __init__(self, outcome: BaseException | dict[str, Any]) -> None:
        self.outcome = outcome

    def invoke(self, inputs: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return dict(self.outcome)


class _ReleaseLog:
    """Records that the boundary's `finally` block ran cleanup."""

    def __init__(self) -> None:
        self.entries: list[str] = []

    def release(self) -> None:
        self.entries.append("released")


def test_outer_boundary_example_maps_budget_error_and_cleans_up() -> None:
    """Budget errors are mapped; cleanup always runs; signals and bugs propagate."""
    namespace: dict[str, Any] = {}
    exec(OUTER_BOUNDARY_EXAMPLE, namespace)  # noqa: S102  # trusted module constant
    run_agent: Callable[..., dict[str, Any]] = namespace["run_agent"]
    budget_exceeded: type[Exception] = namespace["AgentRunBudgetExceeded"]

    cases: tuple[tuple[BaseException, type[BaseException]], ...] = (
        (GraphRecursionError("steps"), budget_exceeded),
        (ValueError("bug"), ValueError),
        (GraphInterrupt(), GraphInterrupt),
    )
    for outcome, expected in cases:
        log = _ReleaseLog()
        with pytest.raises(expected) as caught:
            run_agent(_ScriptedAgent(outcome), "t-1", "hi", release=log.release)
        assert log.entries == ["released"]
        if expected is budget_exceeded:
            assert isinstance(caught.value.__cause__, GraphRecursionError)

    log = _ReleaseLog()
    assert run_agent(_ScriptedAgent({"ok": True}), "t-1", "hi", release=log.release) == {"ok": True}
    assert log.entries == ["released"]


def _tool_call(name: str, args: dict[str, Any], call_id: str) -> AIMessage:
    """An `AIMessage` requesting one tool call, as a model would emit."""
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}])


def test_tool_error_middleware_feeds_value_error_back_to_model() -> None:
    """A handled `ValueError` becomes an error `ToolMessage` and the run continues."""

    @tool
    def flaky_search(query: str) -> str:
        """Search that rejects unsupported queries."""
        msg = f"unsupported query: {query}"
        raise ValueError(msg)

    seen: list[Exception] = []

    def on_tool_error(exc: Exception, request: ToolCallRequest) -> str | None:
        seen.append(exc)
        if isinstance(exc, ValueError):
            return f"Check the input to `{request.tool_call['name']}` and try again."
        return None

    model = GenericFakeChatModel(messages=iter([_tool_call("flaky_search", {"query": "x"}, "c1"), AIMessage(content="recovered")]))
    agent = create_agent(model, tools=[flaky_search], middleware=[ToolErrorMiddleware(on_tool_error)])

    result = agent.invoke({"messages": [HumanMessage("go")]})

    assert len(seen) == 1
    assert isinstance(seen[0], ValueError)
    tool_msgs = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 1
    assert tool_msgs[0].status == "error"
    assert "flaky_search" in tool_msgs[0].content
    assert result["messages"][-1].content == "recovered"


def test_tool_error_middleware_lets_unhandled_exceptions_propagate() -> None:
    """A handler returning `None` halts the run with the original exception."""

    @tool
    def broken_tool() -> str:
        """Tool with an implementation bug."""
        msg = "implementation bug"
        raise RuntimeError(msg)

    def on_tool_error(exc: Exception, request: ToolCallRequest) -> str | None:  # noqa: ARG001  # official handler signature
        return None  # propagate everything

    model = GenericFakeChatModel(messages=iter([_tool_call("broken_tool", {}, "c1")]))
    agent = create_agent(model, tools=[broken_tool], middleware=[ToolErrorMiddleware(on_tool_error)])

    with pytest.raises(RuntimeError, match="implementation bug"):
        agent.invoke({"messages": [HumanMessage("go")]})


def test_interrupt_is_not_swallowed_by_tool_error_middleware() -> None:
    """`interrupt()` suspends the run; the error handler never sees it."""

    @tool
    def ask_human(question: str) -> str:
        """Ask a human before proceeding."""
        answer = interrupt(question)
        return f"human said: {answer}"

    seen: list[Exception] = []

    def on_tool_error(exc: Exception, request: ToolCallRequest) -> str | None:  # noqa: ARG001  # official handler signature
        seen.append(exc)
        return None

    model = GenericFakeChatModel(messages=iter([_tool_call("ask_human", {"question": "proceed?"}, "c1"), AIMessage(content="done")]))
    agent = create_agent(
        model,
        tools=[ask_human],
        middleware=[ToolErrorMiddleware(on_tool_error)],
        checkpointer=InMemorySaver(),
    )
    config: RunnableConfig = {"configurable": {"thread_id": "interrupt-guard"}}

    paused = agent.invoke({"messages": [HumanMessage("go")]}, config)
    [pending] = paused["__interrupt__"]
    assert pending.value == "proceed?"
    assert seen == []

    resumed = agent.invoke(Command(resume="yes"), config)
    assert seen == []
    answers = [m for m in resumed["messages"] if isinstance(m, ToolMessage) and m.name == "ask_human"]
    assert [m.content for m in answers] == ["human said: yes"]
    assert resumed["messages"][-1].content == "done"
