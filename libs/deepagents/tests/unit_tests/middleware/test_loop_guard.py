"""Offline tests for the call-limit guards in `deepagents.middleware.loop_guard`.

Every test drives a compiled deep agent with `GenericFakeChatModel` and no
network access (`--disable-socket`). Coverage: factory validation, the default
stack staying guard-free, both exit behaviors of both guards, thread-level
accumulation across invocations, checkpoint recovery after a guard error, and
human-in-the-loop interrupts surviving the guards.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from langchain.agents.middleware import ModelCallLimitMiddleware, ToolCallLimitMiddleware
from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain.agents.middleware.tool_call_limit import ToolCallLimitExceededError
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool, tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, interrupt

from deepagents import create_deep_agent, graph as deepagents_graph
from deepagents.middleware import create_model_call_limit_middleware, create_tool_call_limit_middleware
from tests.unit_tests.chat_model import GenericFakeChatModel

if TYPE_CHECKING:
    from collections.abc import Iterator

    from langchain_core.runnables import RunnableConfig

_Tool = "noisy"
_Agent = CompiledStateGraph[Any, Any, Any, Any]

# The middleware stack `create_deep_agent` assembles without any caller
# middleware, pinned by `.name` in stack order. Any addition or reordering
# here is an intentional change to the default stack and must update this list.
_BASELINE_STACK = [
    "FilesystemMiddleware",
    "SubAgentMiddleware",
    "_ParentNotifierMiddleware",
    "SummarizationMiddleware",
    "PatchToolCallsMiddleware",
    "AnthropicPromptCachingMiddleware",
    "BedrockPromptCachingMiddleware",
    "OpenAIPromptCachingMiddleware",
    "UnsupportedContentMiddleware",
    "ModelRefusalMiddleware",
]


@pytest.fixture(params=["sync", "async"])
def mode(request: pytest.FixtureRequest) -> str:
    """Run each behavior test through both `invoke` and `ainvoke`."""
    return request.param


@pytest.fixture
def effects() -> list[str]:
    """Collect the side effect of every executed tool call."""
    return []


@pytest.fixture
def noisy(effects: list[str]) -> BaseTool:
    """A tool that records each execution into `effects`."""

    def noisy(x: str) -> str:
        """Noisy tool with an observable side effect."""
        effects.append(x)
        return f"ran {x}"

    return tool(noisy)


@pytest.fixture
def noisy_and_quiet(effects: list[str]) -> list[BaseTool]:
    """Two tools recording into one `effects` list, prefixed by tool name."""

    def noisy(x: str) -> str:
        """Noisy tool."""
        effects.append(f"noisy:{x}")
        return f"ran noisy {x}"

    def quiet(x: str) -> str:
        """Quiet tool."""
        effects.append(f"quiet:{x}")
        return f"ran quiet {x}"

    return [tool(noisy), tool(quiet)]


def _tool_call(turn: int, *, count: int = 1) -> AIMessage:
    """An `AIMessage` with `count` calls of `_Tool`, uniquely identified by `turn`."""
    calls = [{"name": _Tool, "args": {"x": f"v{turn}-{i}"}, "id": f"call_{turn}_{i}", "type": "tool_call"} for i in range(count)]
    return AIMessage(content="", tool_calls=calls)


def _looping_model(*, per_turn: int = 1) -> GenericFakeChatModel:
    """A fake model calling `_Tool` `per_turn` times per turn, forever, with unique ids."""

    def turns() -> Iterator[AIMessage]:
        turn = 0
        while True:
            turn += 1
            yield _tool_call(turn, count=per_turn)

    return GenericFakeChatModel(messages=turns())


def _pair_model() -> GenericFakeChatModel:
    """A fake model calling `noisy` and `quiet` once per turn, forever."""

    def turns() -> Iterator[AIMessage]:
        turn = 0
        while True:
            turn += 1
            yield AIMessage(
                content="",
                tool_calls=[
                    {"name": "noisy", "args": {"x": f"v{turn}"}, "id": f"noisy_{turn}", "type": "tool_call"},
                    {"name": "quiet", "args": {"x": f"v{turn}"}, "id": f"quiet_{turn}", "type": "tool_call"},
                ],
            )

    return GenericFakeChatModel(messages=turns())


async def _run(
    agent: _Agent,
    payload: dict[str, Any] | Command,
    mode: str,
    config: RunnableConfig | None = None,
) -> dict[str, Any]:
    """Run `agent` through its native sync `invoke` or async `ainvoke` entry point."""
    if mode == "sync":
        return agent.invoke(payload, config)
    return await agent.ainvoke(payload, config)


def _unanswered_tool_call_ids(messages: list[BaseMessage]) -> set[str]:
    """Ids of tool calls in `messages` that no `ToolMessage` answers."""
    answered = {m.tool_call_id for m in messages if isinstance(m, ToolMessage)}
    return {tc["id"] for m in messages if isinstance(m, AIMessage) for tc in m.tool_calls if tc["id"] not in answered}


def test_factories_require_at_least_one_limit() -> None:
    """Both limits left as `None` is refused instead of disabling the guard."""
    for factory in (create_model_call_limit_middleware, create_tool_call_limit_middleware):
        with pytest.raises(ValueError, match="At least one"):
            factory()


@pytest.mark.parametrize(
    "bad_limit",
    [pytest.param(0, id="zero"), pytest.param(-3, id="negative"), pytest.param(True, id="true"), pytest.param(False, id="false")],
)
def test_factories_reject_non_positive_and_bool_limits(bad_limit: int) -> None:
    """Zero, negatives, and bools are refused; `bool` is an `int` subclass, so this needs an explicit check."""
    for factory in (create_model_call_limit_middleware, create_tool_call_limit_middleware):
        with pytest.raises(ValueError, match="positive int"):
            factory(run_limit=bad_limit)
        with pytest.raises(ValueError, match="positive int"):
            factory(thread_limit=bad_limit)


def test_model_guard_rejects_continue_exit_behavior() -> None:
    """`'continue'` feeds the limit error back to the model and must never be mountable."""
    with pytest.raises(ValueError, match="exit_behavior"):
        create_model_call_limit_middleware(run_limit=3, exit_behavior="continue")  # type: ignore[arg-type]


@pytest.mark.parametrize("behavior", ["continue", "end"])
def test_tool_guard_rejects_everything_but_error(behavior: str) -> None:
    """The tool guard raises on overrun; a silent stop or error feedback is never offered."""
    with pytest.raises(ValueError, match="exit_behavior"):
        create_tool_call_limit_middleware(run_limit=3, exit_behavior=behavior)  # type: ignore[arg-type]


def test_tool_guard_rejects_empty_tool_name() -> None:
    """An empty `tool_name` would silently guard nothing."""
    with pytest.raises(ValueError, match="tool_name"):
        create_tool_call_limit_middleware(run_limit=3, tool_name="")


def test_factories_build_configured_upstream_middleware() -> None:
    """The factories return the upstream middleware with the validated values and explicit defaults."""
    model_guard = create_model_call_limit_middleware(run_limit=7, thread_limit=9, exit_behavior="error")
    assert isinstance(model_guard, ModelCallLimitMiddleware)
    assert (model_guard.run_limit, model_guard.thread_limit, model_guard.exit_behavior) == (7, 9, "error")
    assert create_model_call_limit_middleware(run_limit=2).exit_behavior == "end"

    tool_guard = create_tool_call_limit_middleware(run_limit=5, tool_name="search")
    assert isinstance(tool_guard, ToolCallLimitMiddleware)
    assert (tool_guard.tool_name, tool_guard.run_limit, tool_guard.thread_limit, tool_guard.exit_behavior) == (
        "search",
        5,
        None,
        "error",
    )


def test_default_stack_is_unchanged_and_guard_free() -> None:
    """Without guards, `create_deep_agent` assembles the baseline stack and calls no factory."""
    real_create_agent = deepagents_graph.create_agent
    with (
        patch("deepagents.graph.create_agent", wraps=real_create_agent) as create_agent_spy,
        patch("deepagents.middleware.loop_guard.create_model_call_limit_middleware") as model_factory,
        patch("deepagents.middleware.loop_guard.create_tool_call_limit_middleware") as tool_factory,
    ):
        create_deep_agent(model=GenericFakeChatModel(messages=iter([AIMessage(content="hi")])))

    assert not model_factory.called
    assert not tool_factory.called
    stack = create_agent_spy.call_args.kwargs["middleware"]
    assert [m.name for m in stack] == _BASELINE_STACK


async def test_model_guard_end_stops_the_run_cleanly(mode: str, effects: list[str], noisy: BaseTool) -> None:
    """`exit_behavior='end'` ends the run with a limit message; no tool overruns the cap."""
    model = _looping_model()
    agent = create_deep_agent(
        model=model,
        tools=[noisy],
        middleware=[create_model_call_limit_middleware(run_limit=3)],
    )

    result = await _run(agent, {"messages": [HumanMessage("go")]}, mode)

    assert len(model.call_history) == 3
    assert effects == ["v1-0", "v2-0", "v3-0"]
    last = result["messages"][-1]
    assert isinstance(last, AIMessage)
    assert "Model call limits exceeded" in last.content
    assert "run limit (3/3)" in last.content


async def test_model_guard_error_raises_limit_exceeded(mode: str, effects: list[str], noisy: BaseTool) -> None:
    """`exit_behavior='error'` raises the upstream limit error instead of ending silently."""
    model = _looping_model()
    agent = create_deep_agent(
        model=model,
        tools=[noisy],
        middleware=[create_model_call_limit_middleware(run_limit=2, exit_behavior="error")],
    )

    with pytest.raises(ModelCallLimitExceededError, match="Model call limits exceeded"):
        await _run(agent, {"messages": [HumanMessage("go")]}, mode)

    assert effects == ["v1-0", "v2-0"]


@pytest.mark.parametrize(
    ("per_turn", "expected"),
    [
        pytest.param(1, ["v1-0", "v2-0", "v3-0"], id="serial"),
        pytest.param(2, ["v1-0", "v1-1"], id="parallel-batch-dropped"),
    ],
)
async def test_tool_guard_error_raises_before_over_limit_tools_run(
    mode: str, effects: list[str], noisy: BaseTool, per_turn: int, expected: list[str]
) -> None:
    """Serial and parallel batches raise `ToolCallLimitExceededError` (not `NotImplementedError`); the exceeding batch leaves no trace."""
    model = _looping_model(per_turn=per_turn)
    agent = create_deep_agent(
        model=model,
        tools=[noisy],
        middleware=[create_tool_call_limit_middleware(run_limit=3)],
    )

    with pytest.raises(ToolCallLimitExceededError, match="run limit exceeded"):
        await _run(agent, {"messages": [HumanMessage("go")]}, mode)

    # Parallel calls in one batch run concurrently; assert the exact multiset of
    # executed calls rather than their nondeterministic completion order.
    assert sorted(effects) == sorted(expected)


async def test_tool_guard_with_tool_name_guards_only_that_tool(mode: str, effects: list[str], noisy_and_quiet: list[BaseTool]) -> None:
    """A `tool_name` guard counts only its tool; the other runs unguarded until the raise."""
    agent = create_deep_agent(
        model=_pair_model(),
        tools=noisy_and_quiet,
        middleware=[create_tool_call_limit_middleware(run_limit=2, tool_name="quiet")],
    )

    with pytest.raises(ToolCallLimitExceededError):
        await _run(agent, {"messages": [HumanMessage("go")]}, mode)

    # Turn 3's batch is dropped whole: `quiet` hits the cap, so `noisy` in the same batch never runs.
    # Within each turn `noisy` and `quiet` run concurrently, so compare as multisets.
    assert sorted(effects) == ["noisy:v1", "noisy:v2", "quiet:v1", "quiet:v2"]


async def test_thread_limit_accumulates_across_invocations(mode: str, effects: list[str], noisy: BaseTool) -> None:
    """The same `thread_id` exhausts a shared budget; another `thread_id` starts fresh."""
    checkpointer = InMemorySaver()
    same_thread: RunnableConfig = {"configurable": {"thread_id": "budget"}}
    other_thread: RunnableConfig = {"configurable": {"thread_id": "fresh"}}
    model = _looping_model()
    agent = create_deep_agent(
        model=model,
        tools=[noisy],
        middleware=[create_model_call_limit_middleware(thread_limit=2)],
        checkpointer=checkpointer,
    )

    first = await _run(agent, {"messages": [HumanMessage("a1")]}, mode, same_thread)
    assert len(model.call_history) == 2
    assert effects == ["v1-0", "v2-0"]
    assert "Model call limits exceeded" in first["messages"][-1].content

    second = await _run(agent, {"messages": [HumanMessage("a2")]}, mode, same_thread)
    assert len(model.call_history) == 2  # budget exhausted: no further model calls
    assert "Model call limits exceeded" in second["messages"][-1].content

    await _run(agent, {"messages": [HumanMessage("b1")]}, mode, other_thread)
    assert len(model.call_history) == 4  # a new thread gets a fresh budget
    assert effects == ["v1-0", "v2-0", "v3-0", "v4-0"]


async def test_thread_recovers_after_tool_guard_error(effects: list[str], noisy: BaseTool) -> None:
    """After `ToolCallLimitExceededError`, the checkpointed history stays resumable and nothing re-runs."""
    checkpointer = InMemorySaver()
    config: RunnableConfig = {"configurable": {"thread_id": "recover"}}
    failed = create_deep_agent(
        model=_looping_model(),
        tools=[noisy],
        middleware=[create_tool_call_limit_middleware(run_limit=2)],
        checkpointer=checkpointer,
    )

    with pytest.raises(ToolCallLimitExceededError):
        await _run(failed, {"messages": [HumanMessage("go")]}, "sync", config)
    assert effects == ["v1-0", "v2-0"]

    state = failed.get_state(config)
    executed = [m.content for m in state.values["messages"] if isinstance(m, ToolMessage)]
    assert executed == ["ran v1-0", "ran v2-0"]  # the blocked batch never reached the tools node

    # A rebuilt agent on the same thread: `PatchToolCallsMiddleware` answers the dangling
    # call, the scripted model closes the run, and the executed tools do not re-run.
    scripted = GenericFakeChatModel(messages=iter([AIMessage(content="resumed fine")]))
    agent = create_deep_agent(
        model=scripted,
        tools=[noisy],
        middleware=[create_tool_call_limit_middleware(run_limit=2)],
        checkpointer=checkpointer,
    )

    result = await _run(agent, {"messages": [HumanMessage("continue")]}, "sync", config)

    assert result["messages"][-1].content == "resumed fine"
    assert not _unanswered_tool_call_ids(result["messages"])
    assert effects == ["v1-0", "v2-0"]


async def test_interrupt_survives_both_guards(mode: str, effects: list[str], noisy: BaseTool) -> None:
    """`interrupt_on` still pauses and resumes with both guards mounted."""
    checkpointer = InMemorySaver()
    config: RunnableConfig = {"configurable": {"thread_id": "hitl"}}
    model = GenericFakeChatModel(messages=iter([_tool_call(1), AIMessage(content="approved and done")]))
    agent = create_deep_agent(
        model=model,
        tools=[noisy],
        middleware=[
            create_model_call_limit_middleware(run_limit=2),
            create_tool_call_limit_middleware(run_limit=1),
        ],
        interrupt_on={_Tool: True},
        checkpointer=checkpointer,
    )

    paused = await _run(agent, {"messages": [HumanMessage("go")]}, mode, config)
    assert "__interrupt__" in paused
    assert effects == []  # the tool waits for approval

    resumed = await _run(agent, Command(resume={"decisions": [{"type": "approve"}]}), mode, config)
    assert effects == ["v1-0"]
    assert resumed["messages"][-1].content == "approved and done"


async def test_interrupt_inside_tool_survives_both_guards(mode: str, effects: list[str]) -> None:
    """A bare `interrupt()` called inside a tool still pauses and resumes with guards mounted."""

    @tool
    def confirm_and_write(text: str) -> str:
        """Pause for confirmation, then write the confirmed text."""
        approved = interrupt({"question": f"Write {text}?"})
        if approved is not True:
            return "aborted"
        effects.append(text)
        return f"wrote {text}"

    checkpointer = InMemorySaver()
    config: RunnableConfig = {"configurable": {"thread_id": "tool-interrupt"}}
    model = GenericFakeChatModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[{"name": "confirm_and_write", "args": {"text": "note"}, "id": "call_ti", "type": "tool_call"}],
                ),
                AIMessage(content="all done"),
            ]
        )
    )
    agent = create_deep_agent(
        model=model,
        tools=[confirm_and_write],
        middleware=[
            create_model_call_limit_middleware(run_limit=5),
            create_tool_call_limit_middleware(run_limit=5),
        ],
        checkpointer=checkpointer,
    )

    paused = await _run(agent, {"messages": [HumanMessage("go")]}, mode, config)
    assert "__interrupt__" in paused
    assert effects == []

    resumed = await _run(agent, Command(resume=True), mode, config)
    assert effects == ["note"]
    assert resumed["messages"][-1].content == "all done"
