"""Day-0 report 2 experiments: call-limit boundaries and subgraph interrupt bubbling.

Every asserted value below was measured against the versions pinned by this
package's `uv.lock` (langchain 1.7.1, langgraph 1.3.6, deepagents 0.7.56,
langchain-core 1.9.6). The numbers are deliberately exact: they document where
each guardrail actually fires so the workflow platform can rely on them. All
models are fake and offline; checkpointing is in-memory only.
"""

import importlib.metadata
from typing import Annotated, TypedDict

import pytest
from deepagents import create_deep_agent
from langchain.agents import create_agent
from langchain.agents.middleware import ModelCallLimitMiddleware, ToolCallLimitMiddleware
from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain.agents.middleware.tool_call_limit import ToolCallLimitExceededError
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langgraph.checkpoint.memory import MemorySaver
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import Command, interrupt

EXECUTIONS: list[int] = []
"""Log of `loop_tool` executions; each test clears it before running its agent."""


class LoopingToolModel(BaseChatModel):
    """Fake model that emits `per_turn` `loop_tool` calls with unique ids forever."""

    per_turn: int = 1
    call_count: int = 0

    @property
    def _llm_type(self) -> str:
        return "looping-tool"

    def bind_tools(self, tools: object, **kwargs: object) -> "LoopingToolModel":
        return self

    def _generate(self, messages: object, stop: object = None, run_manager: object = None, **kwargs: object) -> ChatResult:
        self.call_count += 1
        tool_calls = [
            {
                "name": "loop_tool",
                "args": {"step": self.call_count},
                "id": f"call_{self.call_count}_{index}",
                "type": "tool_call",
            }
            for index in range(self.per_turn)
        ]
        message = AIMessage(content="", tool_calls=tool_calls)
        return ChatResult(generations=[ChatGeneration(message=message)])


class StopAfterToolsModel(BaseChatModel):
    """Returns a final answer once any ToolMessage exists; otherwise one tool call."""

    call_count: int = 0

    @property
    def _llm_type(self) -> str:
        return "stop-after-tools"

    def bind_tools(self, tools: object, **kwargs: object) -> "StopAfterToolsModel":
        return self

    def _generate(self, messages: object, stop: object = None, run_manager: object = None, **kwargs: object) -> ChatResult:
        self.call_count += 1
        if any(isinstance(message, ToolMessage) for message in messages):  # type: ignore[arg-type]
            message = AIMessage(content="final answer")
        else:
            message = AIMessage(
                content="",
                tool_calls=[{"name": "loop_tool", "args": {"step": 99}, "id": f"rec_{self.call_count}", "type": "tool_call"}],
            )
        return ChatResult(generations=[ChatGeneration(message=message)])


class ScriptedApprovalModel(BaseChatModel):
    """First turn calls `ask_human`; every later turn returns a final answer."""

    call_count: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted-approval"

    def bind_tools(self, tools: object, **kwargs: object) -> "ScriptedApprovalModel":
        return self

    def _generate(self, messages: object, stop: object = None, run_manager: object = None, **kwargs: object) -> ChatResult:
        self.call_count += 1
        if self.call_count == 1:
            message = AIMessage(
                content="",
                tool_calls=[{"name": "ask_human", "args": {"question": "deploy?"}, "id": "ask_1", "type": "tool_call"}],
            )
        else:
            message = AIMessage(content="all done")
        return ChatResult(generations=[ChatGeneration(message=message)])


@tool
def loop_tool(step: int) -> str:
    """Record that this tool ran."""
    EXECUTIONS.append(step)
    return f"executed step {step}"


def _make_ask_human(side_effects: list[str]):
    """Build the `ask_human` tool whose interrupt the experiments observe."""

    @tool
    def ask_human(question: str) -> str:
        """Ask a human for approval."""
        side_effects.append("ask-human-before-interrupt")
        answer = interrupt({"kind": "approval", "question": question})
        side_effects.append("ask-human-after-resume")
        return f"human said: {answer}"

    return ask_human


def _config(thread_id: str | None = None, recursion_limit: int = 25) -> dict:
    config: dict = {"recursion_limit": recursion_limit}
    if thread_id is not None:
        config["configurable"] = {"thread_id": thread_id}
    return config


def _agent(middleware: object, *, per_turn: int = 1, checkpointer: object = None, model: object = None):
    """Create a `create_agent` agent running the looping fake model with one middleware."""
    chosen = model if model is not None else LoopingToolModel(per_turn=per_turn)
    agent = create_agent(chosen, [loop_tool], middleware=[middleware], checkpointer=checkpointer)  # type: ignore[arg-type]
    return agent, chosen


def _checkpoint_messages(saver: MemorySaver, thread_id: str) -> list:
    tup = saver.get_tuple({"configurable": {"thread_id": thread_id}})
    return tup.checkpoint["channel_values"]["messages"]


def _dangling_tool_call_count(messages: list) -> int:
    """Count AIMessages whose tool_calls have no matching ToolMessage."""
    answered = {message.tool_call_id for message in messages if isinstance(message, ToolMessage)}
    return sum(1 for message in messages if isinstance(message, AIMessage) and any(call["id"] not in answered for call in message.tool_calls))


def test_langchain_version_meets_day0_floor() -> None:
    """The sub-plan requires langchain >= 1.5.2 for the limit middlewares."""
    version = importlib.metadata.version("langchain")
    major, minor = (int(part) for part in version.split(".")[:2])
    assert (major, minor) >= (1, 5)


def test_model_call_limit_error_fires_on_fourth_attempt() -> None:
    """`run_limit=3` + `error`: 3 model calls run, the 4th attempt raises."""
    EXECUTIONS.clear()
    agent, model = _agent(ModelCallLimitMiddleware(run_limit=3, exit_behavior="error"))
    with pytest.raises(ModelCallLimitExceededError, match=r"run limit \(3/3\)"):
        agent.invoke({"messages": [HumanMessage("go")]}, _config())
    assert model.call_count == 3
    assert EXECUTIONS == [1, 2, 3]


def test_tool_call_limit_error_fires_on_fourth_tool_call() -> None:
    """`run_limit=3` + `error`: 3 tools run, the 4th model turn's call raises."""
    EXECUTIONS.clear()
    agent, model = _agent(ToolCallLimitMiddleware(run_limit=3, exit_behavior="error"))
    with pytest.raises(ToolCallLimitExceededError, match=r"run limit exceeded \(4/3 calls\)"):
        agent.invoke({"messages": [HumanMessage("go")]}, _config())
    assert model.call_count == 4
    assert EXECUTIONS == [1, 2, 3]


def test_model_limit_error_leaves_clean_checkpoint() -> None:
    """The model-limit error fires before the model node, so no dangling tool_calls."""
    EXECUTIONS.clear()
    saver = MemorySaver()
    agent, _ = _agent(ModelCallLimitMiddleware(run_limit=3, exit_behavior="error"), checkpointer=saver)
    with pytest.raises(ModelCallLimitExceededError):
        agent.invoke({"messages": [HumanMessage("go")]}, _config("m-clean"))
    messages = _checkpoint_messages(saver, "m-clean")
    assert len(messages) == 7
    assert isinstance(messages[-1], ToolMessage)
    assert _dangling_tool_call_count(messages) == 0


def test_tool_limit_error_checkpoint_dangles_and_recovers_on_same_thread() -> None:
    """The tool-limit error fires after the model node committed, leaving one dangling AIMessage."""
    EXECUTIONS.clear()
    saver = MemorySaver()
    agent, _ = _agent(ToolCallLimitMiddleware(run_limit=3, exit_behavior="error"), checkpointer=saver)
    with pytest.raises(ToolCallLimitExceededError):
        agent.invoke({"messages": [HumanMessage("go")]}, _config("m-dangle"))
    messages = _checkpoint_messages(saver, "m-dangle")
    assert len(messages) == 8
    assert _dangling_tool_call_count(messages) == 1
    EXECUTIONS.clear()
    recovered = StopAfterToolsModel()
    agent2 = create_agent(
        recovered,
        [loop_tool],
        middleware=[ToolCallLimitMiddleware(run_limit=3, exit_behavior="error")],
        checkpointer=saver,
    )
    result = agent2.invoke({"messages": []}, _config("m-dangle"))
    assert result["messages"][-1].content == "final answer"
    assert EXECUTIONS == []
    assert recovered.call_count == 1


def test_run_limit_resets_but_thread_limit_persists() -> None:
    """Run counters are untracked (reset per invoke); thread counters survive in the checkpoint."""
    EXECUTIONS.clear()
    saver = MemorySaver()
    agent = create_agent(
        LoopingToolModel(),
        [loop_tool],
        middleware=[ToolCallLimitMiddleware(run_limit=3, exit_behavior="error")],
        checkpointer=saver,
    )
    with pytest.raises(ToolCallLimitExceededError):
        agent.invoke({"messages": [HumanMessage("go")]}, _config("r-reset"))
    assert len(EXECUTIONS) == 3
    EXECUTIONS.clear()
    with pytest.raises(ToolCallLimitExceededError):
        agent.invoke({"messages": []}, _config("r-reset"))
    assert len(EXECUTIONS) == 3
    EXECUTIONS.clear()
    saver2 = MemorySaver()
    agent2 = create_agent(
        LoopingToolModel(),
        [loop_tool],
        middleware=[ToolCallLimitMiddleware(thread_limit=3, exit_behavior="error")],
        checkpointer=saver2,
    )
    with pytest.raises(ToolCallLimitExceededError):
        agent2.invoke({"messages": [HumanMessage("go")]}, _config("r-thread"))
    assert len(EXECUTIONS) == 3
    EXECUTIONS.clear()
    with pytest.raises(ToolCallLimitExceededError):
        agent2.invoke({"messages": []}, _config("r-thread"))
    assert EXECUTIONS == []


def test_model_limit_end_stops_cleanly_with_explanatory_message() -> None:
    """`end` jumps to the end with an artificial AIMessage; no exception."""
    EXECUTIONS.clear()
    agent, model = _agent(ModelCallLimitMiddleware(run_limit=3, exit_behavior="end"))
    result = agent.invoke({"messages": [HumanMessage("go")]}, _config())
    assert model.call_count == 3
    assert EXECUTIONS == [1, 2, 3]
    last = result["messages"][-1]
    assert isinstance(last, AIMessage)
    assert last.content == "Model call limits exceeded: run limit (3/3)"


def test_tool_limit_end_single_tool_call_per_turn() -> None:
    """`end` with one pending call: error ToolMessage plus explanatory AIMessage, no raise."""
    EXECUTIONS.clear()
    agent, model = _agent(ToolCallLimitMiddleware(run_limit=3, exit_behavior="end"))
    result = agent.invoke({"messages": [HumanMessage("go")]}, _config())
    assert model.call_count == 4
    assert EXECUTIONS == [1, 2, 3]
    tool_message, final_message = result["messages"][-2:]
    assert isinstance(tool_message, ToolMessage)
    assert tool_message.status == "error"
    assert tool_message.content == "Tool call limit exceeded. Do not make additional tool calls."
    assert isinstance(final_message, AIMessage)
    assert final_message.content == "Tool call limit reached: run limit exceeded (4/3 calls)."


def test_tool_limit_end_multiple_pending_tool_calls_do_not_raise() -> None:
    """The sub-plan feared NotImplementedError for parallel calls; langchain 1.7.1 handles them."""
    EXECUTIONS.clear()
    agent, model = _agent(ToolCallLimitMiddleware(run_limit=3, exit_behavior="end"), per_turn=2)
    result = agent.invoke({"messages": [HumanMessage("go")]}, _config())
    assert model.call_count == 2
    assert EXECUTIONS == [1, 1]
    tool_messages = [message for message in result["messages"] if isinstance(message, ToolMessage)]
    assert [message.status for message in tool_messages[-2:]] == ["error", "error"]
    assert tool_messages[-2].content == "Tool call limit exceeded. Do not make additional tool calls."
    assert tool_messages[-1].content == (
        "Execution stopped before this tool call could run because another tool call in the same batch exceeded the limit."
    )
    assert result["messages"][-1].content == "Tool call limit reached: run limit exceeded (4/3 calls)."


def test_tool_limit_end_all_calls_of_batch_blocked() -> None:
    """`run_limit=1` with two calls in the first turn: nothing executes, clean stop."""
    EXECUTIONS.clear()
    agent, model = _agent(ToolCallLimitMiddleware(run_limit=1, exit_behavior="end"), per_turn=2)
    result = agent.invoke({"messages": [HumanMessage("go")]}, _config())
    assert model.call_count == 1
    assert EXECUTIONS == []
    assert result["messages"][-1].content == "Tool call limit reached: run limit exceeded (2/1 calls)."


def test_tool_limit_continue_feeds_errors_back_until_recursion_limit() -> None:
    """`continue` never stops the loop by itself; only the recursion limit ends the run."""
    EXECUTIONS.clear()
    saver = MemorySaver()
    agent, model = _agent(ToolCallLimitMiddleware(run_limit=3, exit_behavior="continue"), checkpointer=saver)
    with pytest.raises(GraphRecursionError):
        agent.invoke({"messages": [HumanMessage("go")]}, _config("cont-1", recursion_limit=15))
    assert len(EXECUTIONS) == 3
    assert model.call_count == 6
    messages = _checkpoint_messages(saver, "cont-1")
    error_messages = [message for message in messages if isinstance(message, ToolMessage) and message.status == "error"]
    assert len(error_messages) == 3
    assert error_messages[0].content == "Tool call limit exceeded. Do not make additional tool calls."


def test_limit_middleware_constructors_reject_or_default_continue() -> None:
    """The model middleware rejects `continue` at construction; the tool one defaults to it."""
    with pytest.raises(ValueError, match="Invalid exit_behavior: continue"):
        ModelCallLimitMiddleware(run_limit=3, exit_behavior="continue")
    assert ToolCallLimitMiddleware(run_limit=3).exit_behavior == "continue"


class InnerState(TypedDict, total=False):
    input: str
    result: str


class OuterState(TypedDict, total=False):
    input: str
    result: str


class AgentOuterState(TypedDict, total=False):
    input: str
    messages: Annotated[list, add_messages]


def _build_inner(side_effects: list[str]):
    """Inner graph: `prepare` (side effect) then `ask` (interrupt), no checkpointer."""

    def prepare(_state: InnerState) -> dict:
        side_effects.append("inner-prepare")
        return {}

    def ask(_state: InnerState) -> dict:
        answer = interrupt({"question": "approve inner?"})
        side_effects.append("inner-after-resume")
        return {"result": f"got:{answer}"}

    builder = StateGraph(InnerState)
    builder.add_node("prepare", prepare)
    builder.add_node("ask", ask)
    builder.add_edge(START, "prepare")
    builder.add_edge("prepare", "ask")
    builder.add_edge("ask", END)
    return builder.compile()


def _build_outer(mount: object) -> object:
    """Outer graph mounting `mount` as node `sub` with a MemorySaver checkpointer."""
    builder = StateGraph(OuterState)
    builder.add_node("sub", mount)  # type: ignore[arg-type]
    builder.add_edge(START, "sub")
    builder.add_edge("sub", END)
    return builder.compile(checkpointer=MemorySaver())


def test_native_subgraph_mount_bubbles_interrupt_and_resumes_exactly() -> None:
    """Native mount: inner interrupt pauses the outer graph; resume skips `prepare`."""
    side_effects: list[str] = []
    outer = _build_outer(_build_inner(side_effects))
    config = _config("sub-native")
    first = outer.invoke({"input": "x"}, config)
    assert "__interrupt__" in first
    assert first["__interrupt__"][0].value == {"question": "approve inner?"}
    assert side_effects == ["inner-prepare"]
    second = outer.invoke(Command(resume="yes"), config)
    assert second["result"] == "got:yes"
    assert side_effects == ["inner-prepare", "inner-after-resume"]


def test_function_node_invoke_also_bubbles_and_resumes_exactly() -> None:
    """Sub-plan 3.2 claims `.invoke()` in a function node defuses the interrupt; measured false.

    On langgraph 1.3.6 the GraphInterrupt propagates through the node function,
    the outer graph pauses, and resume continues the inner graph from its
    breakpoint: the inner progress is checkpointed under the outer checkpointer's
    `sub:<uuid>` namespace even though the inner graph has no checkpointer.
    """
    side_effects: list[str] = []
    inner = _build_inner(side_effects)

    def sub_node(state: OuterState) -> dict:
        return inner.invoke({"input": state["input"]})

    outer = _build_outer(sub_node)
    config = _config("sub-func")
    first = outer.invoke({"input": "x"}, config)
    assert "__interrupt__" in first
    assert side_effects == ["inner-prepare"]
    second = outer.invoke(Command(resume="yes"), config)
    assert second["result"] == "got:yes"
    assert side_effects.count("inner-prepare") == 1


def test_inner_with_own_checkpointer_in_function_node_still_bubbles() -> None:
    """Even an inner graph compiled with its own checkpointer raises through the node function."""
    side_effects: list[str] = []

    def prepare(_state: InnerState) -> dict:
        side_effects.append("inner-prepare")
        return {}

    def ask(_state: InnerState) -> dict:
        answer = interrupt({"question": "approve inner?"})
        side_effects.append("inner-after-resume")
        return {"result": f"got:{answer}"}

    builder = StateGraph(InnerState)
    builder.add_node("prepare", prepare)
    builder.add_node("ask", ask)
    builder.add_edge(START, "prepare")
    builder.add_edge("prepare", "ask")
    builder.add_edge("ask", END)
    inner = builder.compile(checkpointer=MemorySaver())

    def sub_node(state: OuterState) -> dict:
        return inner.invoke({"input": state["input"]})

    outer = _build_outer(sub_node)
    config = _config("sub-own-saver")
    first = outer.invoke({"input": "x"}, config)
    assert "__interrupt__" in first
    assert side_effects == ["inner-prepare"]
    second = outer.invoke(Command(resume="yes"), config)
    assert second["result"] == "got:yes"
    assert side_effects.count("inner-prepare") == 1


def test_deep_agent_node_interrupt_bubbles_and_resumes() -> None:
    """`create_deep_agent` (no checkpointer) mounted natively bubbles its tool interrupt."""
    side_effects: list[str] = []
    model = ScriptedApprovalModel()
    deep_agent = create_deep_agent(model=model, tools=[_make_ask_human(side_effects)])
    builder = StateGraph(AgentOuterState)
    builder.add_node("agent", deep_agent)
    builder.add_edge(START, "agent")
    builder.add_edge("agent", END)
    outer = builder.compile(checkpointer=MemorySaver())
    config = _config("deep-agent")
    first = outer.invoke({"input": "x", "messages": []}, config)
    assert "__interrupt__" in first
    assert first["__interrupt__"][0].value == {"kind": "approval", "question": "deploy?"}
    assert side_effects == ["ask-human-before-interrupt"]
    second = outer.invoke(Command(resume="approved"), config)
    assert model.call_count == 2
    assert side_effects == [
        "ask-human-before-interrupt",
        "ask-human-before-interrupt",
        "ask-human-after-resume",
    ]
    contents = [message.content for message in second["messages"]]
    assert contents[-1] == "all done"
    assert any(message.content == "human said: approved" for message in second["messages"] if isinstance(message, ToolMessage))


def test_deep_agent_inside_function_node_also_bubbles_and_resumes() -> None:
    """The same holds when the deep agent is invoked inside a plain function node."""
    side_effects: list[str] = []
    model = ScriptedApprovalModel()
    deep_agent = create_deep_agent(model=model, tools=[_make_ask_human(side_effects)])

    def agent_node(state: AgentOuterState) -> dict:
        output = deep_agent.invoke({"messages": [("user", state.get("input", ""))]})
        return {"messages": output.get("messages", [])}

    builder = StateGraph(AgentOuterState)
    builder.add_node("agent", agent_node)
    builder.add_edge(START, "agent")
    builder.add_edge("agent", END)
    outer = builder.compile(checkpointer=MemorySaver())
    config = _config("deep-agent-func")
    first = outer.invoke({"input": "x", "messages": []}, config)
    assert "__interrupt__" in first
    assert side_effects == ["ask-human-before-interrupt"]
    second = outer.invoke(Command(resume="approved"), config)
    assert model.call_count == 2
    assert side_effects.count("ask-human-before-interrupt") == 2
    contents = [message.content for message in second["messages"]]
    assert contents[-1] == "all done"
