"""Execution helpers and background graph factory for dynamic workflows.

The M1 foreground path runs scripts through `run_workflow_for_agent`. The M2
background path exposes `make_graph` (registered as `workflow_runner` in
`langgraph.json`), a single-tool agent graph whose sole `run_workflow` tool
executes the exact submitted script text against workspace `task()` subagents
inside a real `ToolRuntime`, with thread-level cost tracking.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import operator
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Annotated, Any, NotRequired

from langchain.agents import AgentState, create_agent
from langchain.agents.middleware.types import (
    AgentMiddleware,
    ModelRequest,
    ModelResponse,
    PrivateStateAttr,
    TracePolicy,
    omit_payload,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import BaseTool, tool
from langgraph.prebuilt import ToolRuntime
from langgraph.types import Command
from langgraph_sdk.runtime import ServerRuntime as LangGraphServerRuntime  # noqa: TC002

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from langchain.agents.factory import Checkpointer
    from langchain_core.callbacks import CallbackManagerForLLMRun
    from langchain_core.runnables import RunnableConfig
    from langchain_quickjs import WorkflowBudget, WorkflowResult
    from langgraph.graph.state import CompiledStateGraph
    from langgraph.store.base import BaseStore

RUN_WORKFLOW_TOOL_NAME = "run_workflow"
"""Name of the single tool exposed by the `workflow_runner` graph."""

_TOOL_MESSAGE_MAX_CHARS = 2_000
"""Cap tool message text; the full envelope lives in `workflow_result` state."""


class WorkflowRunnerState(AgentState[dict[str, Any]]):
    """State schema for the `workflow_runner` single-tool agent graph."""

    _session_cost_usd: Annotated[NotRequired[float], PrivateStateAttr, operator.add]
    script: str
    workflow_name: NotRequired[str]
    budget: NotRequired[dict[str, Any]]
    inputs: NotRequired[object]
    workflow_result: NotRequired[dict[str, Any]]


class _RunnerStubModel(BaseChatModel):
    """Placeholder model never called over the network by the runner.

    `_ForceRunWorkflowMiddleware` intercepts every model call. If a caller
    somehow bypasses middleware, returning plain text without tool calls still
    terminates the agent loop rather than spinning.
    """

    @property
    def _llm_type(self) -> str:
        """Model type identifier."""
        return "workflow-runner-stub"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> _RunnerStubModel:
        """Accept tool binding requested by `create_agent` as a no-op.

        Returns:
            This model instance.
        """
        del tools, kwargs
        return self

    def _generate(  # noqa: PLR6301 — BaseChatModel override signature
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        """Return a terminal message without network access or tool calls.

        Returns:
            A single non-tool-call AI message result.
        """
        del messages, stop, run_manager, kwargs
        message = AIMessage(content="Workflow finished.")
        return ChatResult(generations=[ChatGeneration(message=message)])


def _workflow_tool_args(state: Mapping[str, Any]) -> dict[str, Any]:
    """Build `run_workflow` arguments verbatim from the run's state.

    Returns:
        Keyword arguments forwarded to the `run_workflow` tool.
    """
    args: dict[str, Any] = {"script": state["script"]}
    for key in ("workflow_name", "budget", "inputs"):
        if key in state and state[key] is not None:
            args[key] = state[key]
    return args


class _ForceRunWorkflowMiddleware(AgentMiddleware):
    """Force exactly one `run_workflow` tool call with verbatim script args.

    Enforcing `tool_choice` structurally (instead of asking a chat model to
    re-emit the script) avoids an LLM round-trip that could rewrite, truncate,
    or fail to copy long script text, and adds no model token cost. ToolNode
    still executes the tool normally and injects a real `ToolRuntime`.
    """

    trace_policy = TracePolicy(process_inputs=omit_payload)

    @staticmethod
    def _response(state: Mapping[str, Any]) -> ModelResponse[Any]:
        """Produce the next model-node output for the given agent state.

        Returns:
            Model response holding a tool call first, then a final reply.
        """
        if "workflow_result" in state:
            return ModelResponse(result=[AIMessage(content="Workflow finished.")])
        message = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": RUN_WORKFLOW_TOOL_NAME,
                    "args": _workflow_tool_args(state),
                    "id": f"workflow_{uuid.uuid4().hex}",
                }
            ],
        )
        return ModelResponse(result=[message])

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        """Return the forced tool call without invoking a model.

        Returns:
            The synthetic model response directing one `run_workflow` call.
        """
        del handler
        return self._response(request.state)

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """Return the forced tool call without invoking a model (async).

        Returns:
            The synthetic model response directing one `run_workflow` call.
        """
        del handler
        return self._response(request.state)


def build_run_workflow_tool(parent_tools: Sequence[BaseTool]) -> BaseTool:
    """Build the `run_workflow` tool bound to the workspace's `task()` tools.

    Args:
        parent_tools: Tools exposed to workflow `task()` dispatches, normally
            collected from the workspace agent's tool node.

    Returns:
        A structured async tool that runs scripts and stores `workflow_result`.
    """
    tools_snapshot = list(parent_tools)

    @tool(RUN_WORKFLOW_TOOL_NAME)
    async def run_workflow(
        script: str,
        runtime: ToolRuntime,
        workflow_name: str | None = None,
        budget: dict[str, Any] | None = None,
        inputs: object = None,
    ) -> Command:
        """Execute a validated JavaScript workflow script in QuickJS.

        Returns:
            State update storing the result envelope and a `ToolMessage`.
        """
        from langchain_quickjs import arun_workflow

        from deepagents_code._js_cost import _ACCOUNTING_KEY, _receipt_total

        # QuickJS's `task()` bridge consumes each `task` tool Command as the JS
        # return value, so subagent `_session_cost_transfers` never reach this
        # graph's state. Use the same checkpoint receipt transport as `js_eval`:
        # tagging the config makes subagent cost hooks persist deduplicated
        # receipts keyed by `owner`, which we settle once below.
        accounting = f"workflow|{uuid.uuid4().hex}"
        configurable = {
            **runtime.config.get("configurable", {}),
            _ACCOUNTING_KEY: accounting,
            "__deepagents_js_cost_loop": asyncio.get_running_loop(),
        }
        outer_config = {**runtime.config, "configurable": configurable}
        outer_runtime = dataclasses.replace(
            runtime, tools=list(tools_snapshot), config=outer_config
        )
        envelope = await arun_workflow(
            script,
            outer_runtime,
            budget,
            expected_name=workflow_name,
            inputs=inputs,
        )

        receipt = await _receipt_total(runtime.config, accounting)
        total = receipt[0] if receipt is not None else 0.0
        breakdown = receipt[1] if receipt is not None else None
        envelope["cost"] = total
        _emit_workflow_cost_event(runtime, total, breakdown)
        summary = _tool_summary(envelope)
        return Command(
            update={
                "workflow_result": envelope,
                "_session_cost_usd": total,
                "messages": [
                    ToolMessage(
                        content=summary,
                        tool_call_id=runtime.tool_call_id or "",
                        name=RUN_WORKFLOW_TOOL_NAME,
                    )
                ],
            }
        )

    return run_workflow


def _tool_summary(envelope: Mapping[str, Any]) -> str:
    """Render a compact ToolMessage preview of a workflow result envelope.

    Returns:
        Bounded plain-text summary of the outcome or error.
    """
    error = envelope.get("error")
    error_type = error.get("type", "Error") if isinstance(error, Mapping) else "Error"
    if envelope.get("outcome") == "success":
        text = json.dumps(envelope.get("result"), ensure_ascii=False)
    else:
        detail = error.get("message", "") if isinstance(error, Mapping) else str(error)
        text = f"{error_type}: {detail}"
    return text[:_TOOL_MESSAGE_MAX_CHARS]


def _emit_workflow_cost_event(
    runtime: ToolRuntime,
    total: float,
    breakdown: object,
) -> None:
    """Emit one absolute `session_cost` custom event for this workflow run."""
    writer = getattr(runtime, "stream_writer", None)
    if not callable(writer):
        return
    from deepagents_code.cost_tracking import (
        SESSION_COST_EVENT_TYPE,
        SESSION_COST_EVENT_VERSION,
    )

    thread_id = str(runtime.config.get("configurable", {}).get("thread_id") or "")
    writer(
        {
            "type": SESSION_COST_EVENT_TYPE,
            "version": SESSION_COST_EVENT_VERSION,
            "total": total,
            "breakdown": breakdown,
            "thread_id": thread_id,
        }
    )


def build_workflow_runner_graph(
    parent_tools: Sequence[BaseTool],
    *,
    store: BaseStore | None = None,
    checkpointer: Checkpointer | None = None,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Compile the single-tool `workflow_runner` agent graph.

    Subagent cost receipts are settled once per run into `_session_cost_usd`
    (an additive checkpoint channel) and paired with a single `session_cost`
    custom event carrying the same `total` and `breakdown`, so the parent CLI
    session can bridge them exactly once per run_id. `CostTrackingMiddleware`
    is intentionally not stacked here: it would overwrite `_session_cost_usd`
    and emit `session_cost` breakdowns that omit receipt-settled subagent spend.

    Args:
        parent_tools: Workspace agent tools made available to `task()`.
        store: Optional LangGraph store shared with the workspace runtime.
        checkpointer: Optional checkpointer for standalone local runs; the
            LangGraph server supplies its own when left `None`.

    Returns:
        Compiled graph ready for local execution or LangGraph server hosting.
    """
    from deepagents_code._cli_context import CLIContextSchema

    middleware: list[AgentMiddleware[Any, Any]] = [_ForceRunWorkflowMiddleware()]
    return create_agent(
        model=_RunnerStubModel(),
        tools=[build_run_workflow_tool(parent_tools)],
        state_schema=WorkflowRunnerState,
        context_schema=CLIContextSchema,
        middleware=middleware,
        store=store,
        checkpointer=checkpointer,
        name="workflow_runner",
    )


def collect_agent_tools(agent: object) -> list[BaseTool]:
    """Return the tool objects bound to a compiled agent's tool node.

    LangGraph does not expose a public tool-enumeration API, so this reads the
    compiled graph's conventional `nodes["tools"].bound.tools_by_name` shape,
    matching `tool_catalog.collect_tools_from_agent`.

    Args:
        agent: Compiled agent graph.

    Returns:
        Bound tool objects in graph order; empty when the agent is not a local
        graph or binds no tools.
    """
    nodes = getattr(agent, "nodes", None)
    if not isinstance(nodes, Mapping):
        return []
    tool_node = getattr(nodes.get("tools"), "bound", None)
    tools_by_name = getattr(tool_node, "tools_by_name", None)
    if not isinstance(tools_by_name, Mapping):
        return []
    return [tool for name, tool in tools_by_name.items() if isinstance(name, str)]


async def make_graph(
    config: dict[str, Any] | None = None,
    runtime: LangGraphServerRuntime | None = None,
) -> object:
    """Return the `workflow_runner` graph for a LangGraph server run.

    Resolves workspace-bound `task()` tools from the same workspace policy as
    the main `agent` graph so subagent rosters and credentials match the CLI
    session that launched the workflow.

    Args:
        config: Runnable config passed by the LangGraph server.
        runtime: Server runtime carrying the run's `context.workspace`.

    Returns:
        The compiled `workflow_runner` graph.
    """
    from deepagents_code._cli_context import CLIContextSchema
    from deepagents_code.server_graph import _workspace_runtime, get_server_runtime
    from deepagents_code.workspace import require_thread_workspace

    thread_id = str((config or {}).get("configurable", {}).get("thread_id") or "")
    execution = runtime.execution_runtime if runtime is not None else None
    context = CLIContextSchema.from_payload(
        getattr(execution, "context", None) if execution is not None else None
    )
    server = None
    if thread_id and context is not None and context.workspace:
        binding = await require_thread_workspace(thread_id, context.workspace)
        server = await _workspace_runtime(binding)
    if server is None:
        server = await get_server_runtime()
    return build_workflow_runner_graph(
        collect_agent_tools(server.agent),
        store=getattr(server.agent, "store", None),
    )


async def run_workflow_for_agent(
    agent: object,
    script: str,
    *,
    workflow_name: str,
    state: Mapping[str, Any],
    config: RunnableConfig,
    budget: WorkflowBudget | None = None,
    stream_writer: Callable[[object], None] | None = None,
) -> WorkflowResult:
    """Execute a workflow script against a compiled agent's tools.

    Args:
        agent: Compiled agent graph (or any object exposing `nodes["tools"]`
            and optionally `store`).
        script: Full JavaScript workflow script text.
        workflow_name: Expected workflow name checked against `meta.name`.
        state: Graph state handed to the task tool runtime.
        config: Runnable config for the task tool runtime; should carry
            `configurable.thread_id`.
        budget: Workflow resource budget overrides.
        stream_writer: Receiver for subagent lifecycle events; defaults to a
            no-op sink.

    Returns:
        The workflow result envelope from `arun_workflow` (`outcome`,
        `result`, `phases`, `error`, ...).
    """
    from langchain_quickjs import arun_workflow

    runtime = ToolRuntime(
        state=dict(state),
        context=None,
        config=config,
        stream_writer=stream_writer or _noop_writer,
        tool_call_id=f"workflow_{uuid.uuid4().hex}",
        store=getattr(agent, "store", None),
        tools=collect_agent_tools(agent),
    )
    return await arun_workflow(
        script,
        runtime,
        budget,
        expected_name=workflow_name,
    )


def _noop_writer(_event: object) -> None:
    """Drop one subagent lifecycle event."""
