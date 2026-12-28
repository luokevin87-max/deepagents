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
import hashlib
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
    from collections.abc import Awaitable, Callable, Collection, Sequence

    from langchain.agents.factory import Checkpointer
    from langchain_core.callbacks import CallbackManagerForLLMRun
    from langchain_core.runnables import RunnableConfig
    from langchain_quickjs import WorkflowBudget, WorkflowErrorInfo, WorkflowResult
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
    approved: NotRequired[bool]
    approved_phases: NotRequired[list[str]]
    approved_subagents: NotRequired[list[str] | None]
    resume: NotRequired[bool]
    resume_completed_phases: NotRequired[list[str]]
    run_attempt: NotRequired[str]
    workflow_cost_usd: NotRequired[float]
    workflow_result: NotRequired[dict[str, Any] | None]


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


def _runner_tool_call_id(state: Mapping[str, Any]) -> str:
    """Derive a replay-stable tool-call id for the current run attempt.

    Keeping `tool_call_id` constant across LangGraph interrupt replays keeps
    `eval_id` stable for QuickJS `_derive_dispatch_id`, which lets upstream
    checkpointed subagent replay skip already-completed subagent work.

    Returns:
        Deterministic `workflow_<sha256>` tool-call identifier.
    """
    attempt = state.get("run_attempt")
    suffix = attempt if isinstance(attempt, str) else ""
    seed = f"{state.get('script', '')}|{suffix}"
    return f"workflow_{hashlib.sha256(seed.encode()).hexdigest()[:24]}"


def _workflow_tool_args(state: Mapping[str, Any]) -> dict[str, Any]:
    """Build `run_workflow` arguments verbatim from the run's state.

    Returns:
        Keyword arguments forwarded to the `run_workflow` tool.
    """
    args: dict[str, Any] = {
        "script": state["script"],
        "approved": bool(state.get("approved", False)),
        "resume": bool(state.get("resume", False)),
    }
    for key in (
        "workflow_name",
        "budget",
        "inputs",
        "approved_phases",
        "approved_subagents",
        "resume_completed_phases",
    ):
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
        if state.get("workflow_result") is not None:
            return ModelResponse(result=[AIMessage(content="Workflow finished.")])
        message = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": RUN_WORKFLOW_TOOL_NAME,
                    "args": _workflow_tool_args(state),
                    "id": _runner_tool_call_id(state),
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


def _approval_error_envelope(
    message: str, rule: str, name: str | None
) -> WorkflowResult:
    """Build an error envelope for a pre-dispatch approval refusal.

    Returns:
        `WorkflowResult`-shaped envelope with `task_count=0`.
    """
    info: WorkflowErrorInfo = {
        "type": "WorkflowApprovalError",
        "message": message,
        "rule": rule,
    }
    return {
        "result": None,
        "phases": [],
        "cost": 0.0,
        "error": info,
        "outcome": "error",
        "task_count": 0,
        "duration_ms": 0,
        "workflow_name": name,
        "result_truncated": False,
        "stdout": "",
        "failed_phase": None,
        "task_cache_hits": 0,
        "completed_phases": [],
    }


def _tool_update_command(
    envelope: Mapping[str, Any], tool_call_id: str | None
) -> Command:
    """Wrap a workflow result envelope in a graph `Command` state update.

    Returns:
        LangGraph `Command` updating workflow result, cost, and messages.
    """
    return Command(
        update={
            "workflow_result": dict(envelope),
            "workflow_cost_usd": float(envelope.get("cost") or 0.0),
            "_session_cost_usd": float(envelope.get("cost") or 0.0),
            "messages": [
                ToolMessage(
                    content=_tool_summary(envelope),
                    tool_call_id=tool_call_id or "",
                    name=RUN_WORKFLOW_TOOL_NAME,
                )
            ],
        }
    )


def _effective_subagent_scope(
    registered_names: Sequence[str],
    approved_subagents: Sequence[str] | None,
) -> list[str] | None:
    """Intersect approved roster with server-registered subagent names.

    Returns:
        Effective allowed `subagentType` list, or `None` when unconstrained.
    """
    if approved_subagents is not None:
        if registered_names:
            return sorted(set(approved_subagents) & set(registered_names))
        return list(approved_subagents)
    return list(registered_names) if registered_names else None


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
        approved: bool = False,
        approved_phases: list[str] | None = None,
        approved_subagents: list[str] | None = None,
        resume: bool = False,
        resume_completed_phases: list[str] | None = None,
    ) -> Command:
        """Execute a pre-approved JavaScript workflow script in QuickJS.

        Returns:
            State update storing the result envelope and a `ToolMessage`.
        """
        from langchain_quickjs import (
            WorkflowValidationError,
            arun_workflow,
            extract_workflow_subagent_roster,
            parse_workflow_meta,
        )

        from deepagents_code._js_cost import _ACCOUNTING_KEY, _receipt_total
        from deepagents_code.workflow_cache import WorkflowStageCache

        if not approved:
            envelope = _approval_error_envelope(
                "Workflow launch requires one-time approval of meta.phases "
                "and subagent roster before running.",
                "approval_required",
                workflow_name,
            )
            return _tool_update_command(envelope, runtime.tool_call_id)

        registered = [
            item["name"] for item in extract_workflow_subagent_roster(tools_snapshot)
        ]
        allowed_subagents = _effective_subagent_scope(registered, approved_subagents)
        try:
            meta = parse_workflow_meta(script)
        except WorkflowValidationError:
            meta = None
        if (
            meta is not None
            and approved_phases is not None
            and list(approved_phases) != meta["phases"]
        ):
            envelope = _approval_error_envelope(
                "Workflow meta.phases differ from the approved phase list.",
                "approval_plan_mismatch",
                workflow_name,
            )
            return _tool_update_command(envelope, runtime.tool_call_id)

        conf = runtime.config.get("configurable", {})
        thread_id = str(conf.get("thread_id") or "")
        # Deterministic per run attempt: stable across interrupt replays of one
        # run so subagent cost receipts deduplicate, while a fresh resume run
        # gets its own receipt owner (never re-bridging earlier runs' spend).
        accounting = f"workflow|{thread_id}|{runtime.tool_call_id or uuid.uuid4().hex}"
        loop = asyncio.get_running_loop()
        configurable = {
            **conf,
            _ACCOUNTING_KEY: accounting,
            "__deepagents_js_cost_loop": loop,
        }
        outer_config = {**runtime.config, "configurable": configurable}
        cache = WorkflowStageCache(outer_config, script=script)
        task_cache = (
            await cache.load_completed_results(resume_completed_phases)
            if resume
            else None
        )
        outer_runtime = dataclasses.replace(
            runtime, tools=list(tools_snapshot), config=outer_config
        )
        envelope = await arun_workflow(
            script,
            outer_runtime,
            budget,
            expected_name=workflow_name,
            allowed_subagents=allowed_subagents,
            inputs=inputs,
            task_cache=task_cache,
            on_task_complete=cache.on_task_complete if cache.enabled else None,
        )

        receipt = await _receipt_total(runtime.config, accounting)
        total = receipt[0] if receipt is not None else 0.0
        breakdown = receipt[1] if receipt is not None else None
        envelope["cost"] = total
        _emit_workflow_cost_event(runtime, total, breakdown)
        return _tool_update_command(envelope, runtime.tool_call_id)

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
    runtime_store = getattr(runtime, "store", None)
    store = (
        runtime_store
        if runtime_store is not None
        else getattr(server.agent, "store", None)
    )
    return build_workflow_runner_graph(
        collect_agent_tools(server.agent),
        store=store,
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
    approved: bool = False,
    allowed_subagents: Collection[str] | None = None,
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
        approved: Whether the user already approved phases and subagents.
        allowed_subagents: Optional approved `subagentType` scope.

    Returns:
        The workflow result envelope from `arun_workflow` (`outcome`,
        `result`, `phases`, `error`, ...).
    """
    if not approved:
        return _approval_error_envelope(
            "Workflow launch requires one-time approval of meta.phases "
            "and subagent roster before running.",
            "approval_required",
            workflow_name,
        )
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
        allowed_subagents=allowed_subagents,
    )


def _noop_writer(_event: object) -> None:
    """Drop one subagent lifecycle event."""
