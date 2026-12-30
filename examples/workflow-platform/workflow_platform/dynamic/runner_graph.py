"""Thin `workflow_runner` graph factory reusing public `langchain_quickjs` APIs.

Mirrors the single-tool runner pattern: a deterministic middleware forces one
`run_workflow` tool call with verbatim `script` arguments (never rewritten by an
LLM), and the tool body receives a real `ToolRuntime` for `arun_workflow`.
`GraphBubbleUp`/`GraphInterrupt` and `asyncio.CancelledError` are never caught
into strings here so subagent HITL interrupts bubble to the outer checkpointer.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Annotated, Any, NotRequired, cast

from deepagents.backends import StateBackend
from deepagents.middleware import SubAgent, SubAgentMiddleware
from langchain.agents import AgentState, create_agent
from langchain.agents.middleware.types import AgentMiddleware, ModelRequest, ModelResponse, TracePolicy, omit_payload
from langchain.tools import tool
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables.config import ensure_config
from langchain_quickjs import SUBAGENT_STREAM_EVENT_TYPE, WorkflowErrorInfo, WorkflowResult, arun_workflow
from langgraph.prebuilt import ToolRuntime  # noqa: TC002 -- @tool resolves runtime type hints
from langgraph.types import Command

from workflow_platform.cross_track.guards import quickjs_budget, tighten_budget, validate_subagent_specs
from workflow_platform.cross_track.hitl_guard import concurrent_hitl_issue, serial_hitl_error_message

if TYPE_CHECKING:
    from langchain_core.callbacks import CallbackManagerForLLMRun
    from langchain_core.tools import BaseTool
    from langgraph.checkpoint.base import BaseCheckpointSaver
    from langgraph.graph.state import CompiledStateGraph

    from workflow_platform.cross_track.guards import RunTrackerRegistry

RUN_WORKFLOW_TOOL_NAME = "run_workflow"
WORKFLOW_RUNNER_GRAPH_ID = "workflow_runner"
DEFAULT_RUNNER_BUDGET: dict[str, Any] = {"vm_timeout": 3.0, "max_tasks": 200, "max_wall_clock": 7200.0}
"""Platform budget defaults (`vm_timeout` bounds sync JS loop cancellation latency)."""


def _last_bool_write(_left: object, right: object) -> object:
    """Last-write-wins reducer so repeated `Command(update=...)` on resume never conflicts."""
    return right


class WorkflowRunnerState(AgentState[dict[str, Any]]):
    """State schema for the single-tool `workflow_runner` agent graph."""

    script: str
    workflow_name: NotRequired[str | None]
    inputs: NotRequired[Any]
    budget: NotRequired[dict[str, Any] | None]
    approved: NotRequired[bool]
    allowed_subagents: NotRequired[list[str] | None]
    workflow_result: NotRequired[dict[str, Any] | None]
    skip_task_cache: NotRequired[Annotated[bool, _last_bool_write]]


class _RunnerStubModel(BaseChatModel):
    """Offline placeholder model never invoked over the network."""

    @property
    def _llm_type(self) -> str:
        return "workflow-platform-runner-stub"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> _RunnerStubModel:
        """Ignore tool binding and return self."""
        del tools, kwargs
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        del messages, stop, run_manager, kwargs
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="Workflow runner finished."))])


def _runner_tool_call_id(script: str) -> str:
    """Derive replay-stable tool call id so dispatch ids survive replay."""
    return f"workflow_{hashlib.sha256(script.encode('utf-8')).hexdigest()[:24]}"


class _ForceRunWorkflowMiddleware(AgentMiddleware):
    """Force one `run_workflow` call from state, then finish once it has a result."""

    trace_policy = TracePolicy(process_inputs=omit_payload)

    @staticmethod
    def _response(state: Mapping[str, Any]) -> ModelResponse[Any]:
        if state.get("workflow_result") is not None:
            return ModelResponse(result=[AIMessage(content="Workflow runner finished.")])
        args = {
            "script": state["script"],
            "approved": bool(state.get("approved", False)),
        }
        for key in ("workflow_name", "inputs", "budget", "allowed_subagents"):
            if state.get(key) is not None:
                args[key] = state[key]
        message = AIMessage(
            content="",
            tool_calls=[{"name": RUN_WORKFLOW_TOOL_NAME, "args": args, "id": _runner_tool_call_id(str(state["script"])), "type": "tool_call"}],
        )
        return ModelResponse(result=[message])

    def wrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse]) -> ModelResponse:
        """Intercept model call synchronously without LLM invocation."""
        del handler
        return self._response(request.state)

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """Intercept model call asynchronously without LLM invocation."""
        del handler
        return self._response(request.state)


def _approval_refusal(name: str | None) -> WorkflowResult:
    info: WorkflowErrorInfo = {
        "type": "WorkflowApprovalError",
        "message": "Workflow launch requires prior approval of meta.phases and subagent roster.",
        "rule": "approval_required",
    }
    return {
        "result": None,
        "phases": [],
        "cost": None,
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


def _concurrency_refusal(name: str | None, reason: str) -> WorkflowResult:
    """Build an error envelope rejecting concurrent HITL task dispatches before side effects."""
    base = _approval_refusal(name)
    base["error"] = {
        "type": "ConcurrentHitlTaskUnsupportedError",
        "message": serial_hitl_error_message(reason),
        "rule": "concurrent_hitl_task_unsupported",
    }
    return base


TaskCacheLoader = Callable[[str], Awaitable[dict[str, Any]]]
TaskCacheSaver = Callable[[str, str, str | None, object], Awaitable[None]]


def _tool_summary(envelope: Mapping[str, Any]) -> str:
    if envelope.get("outcome") == "success":
        text = json.dumps(envelope.get("result"), ensure_ascii=False, default=str)
    else:
        err = envelope.get("error")
        text = str(err.get("message", "")) if isinstance(err, Mapping) else "workflow error"
    return text[:2000]


def _runtime_thread_id(runtime: ToolRuntime) -> str | None:
    """Resolve outer `thread_id` from tool runtime config or ambient config."""
    config = runtime.config if isinstance(runtime.config, Mapping) else ensure_config()
    conf = config.get("configurable")
    if isinstance(conf, Mapping) and conf.get("thread_id"):
        return str(conf["thread_id"])
    return None


def _make_tracking_writer(
    raw_writer: Callable[[object], None],
    trackers: RunTrackerRegistry,
    thread_id: str | None,
) -> Callable[[object], None]:
    """Wrap `stream_writer` so phase/subagent events reach trackers synchronously.

    QuickJS emits `workflow_phase` before dispatching phase tasks and emits
    subagent `start` before invoking the `task` tool. Updating the shared
    `RunTracker` inside `stream_writer` therefore records the exact dispatch-time
    phase before any subagent model request runs.
    """

    def writer(event: object) -> None:
        if thread_id and isinstance(event, Mapping):
            trackers.note_custom_event(thread_id, event)
            if event.get("type") == SUBAGENT_STREAM_EVENT_TYPE:
                lifecycle = str(event.get("phase") or "")
                sub_id = str(event.get("id") or "")
                if sub_id and lifecycle in ("start", "complete", "error"):
                    trackers.note_subagent(thread_id, lifecycle, sub_id, event.get("subagent_type"))
        if callable(raw_writer):
            raw_writer(event)

    return writer


async def _load_cached_results(thread_id: str | None, loader: TaskCacheLoader | None, *, use_cache: bool) -> dict[str, Any] | None:
    """Load cached task results only when preloading is enabled for this attempt."""
    if not use_cache or loader is None or not thread_id:
        return None
    return await loader(thread_id)


def build_run_workflow_tool(
    *,
    task_tool: BaseTool | None,
    registered_subagents: Sequence[str],
    trackers: RunTrackerRegistry | None = None,
    budget_ceiling: Mapping[str, Any] | None = None,
    load_task_cache: TaskCacheLoader | None = None,
    save_task_cache: TaskCacheSaver | None = None,
    hitl_subagent_types: Sequence[str] = (),
) -> BaseTool:
    """Build `run_workflow` tool closing over the platform `task` tool."""
    task_tool_snapshot = task_tool

    async def _execute_envelope(
        *,
        script: str,
        runtime: ToolRuntime,
        inputs: dict[str, Any] | None,
        budget: dict[str, Any] | None,
        workflow_name: str | None,
        allowed_subagents: list[str] | None,
    ) -> dict[str, Any]:
        issue = concurrent_hitl_issue(script, hitl_subagent_types)
        if issue:
            return dict(_concurrency_refusal(workflow_name, issue))
        allowed = _effective_allowed(registered_subagents, allowed_subagents)
        merged_budget = _workflow_budget_for_roster(budget_ceiling, budget, allowed, hitl_subagent_types)
        thread_id = _runtime_thread_id(runtime)
        writer = _make_tracking_writer(runtime.stream_writer, trackers, thread_id) if trackers is not None else runtime.stream_writer
        if trackers is not None and thread_id:
            trackers.register(thread_id, workflow_name=str(workflow_name or ""), budget=merged_budget)
        # Persistent `dynamic_task_cache` serves audit records and cache API
        # completeness. Same-thread HITL resume relies on `skip_task_cache=True`
        # plus LangGraph subgraph checkpoint replay (skipping task() calls would
        # shift child graph namespace indices), never on preloaded task_cache hits.
        state_map = runtime.state if isinstance(runtime.state, Mapping) else {}
        use_cache = not bool(state_map.get("skip_task_cache"))
        cached = await _load_cached_results(thread_id, load_task_cache, use_cache=use_cache)

        async def on_task_complete(cache_key: str, stage: str | None, result: object) -> None:
            if save_task_cache is not None and thread_id:
                await save_task_cache(thread_id, cache_key, stage, result)

        on_complete = on_task_complete if (save_task_cache is not None and thread_id) else None
        return await _execute_with_wall_clock(
            script=script,
            runtime=runtime,
            writer=writer,
            task_tool=task_tool_snapshot,
            merged_budget=merged_budget,
            workflow_name=workflow_name,
            allowed=allowed,
            inputs=inputs,
            cached=cached,
            on_complete=on_complete,
        )

    @tool(RUN_WORKFLOW_TOOL_NAME)
    async def run_workflow(
        script: str,
        runtime: ToolRuntime,
        inputs: dict[str, Any] | None = None,
        budget: dict[str, Any] | None = None,
        approved: bool = False,  # noqa: FBT001, FBT002 -- tool JSON arg
        workflow_name: str | None = None,
        allowed_subagents: list[str] | None = None,
    ) -> Command:
        """Execute a pre-approved JavaScript workflow script in QuickJS."""
        envelope: dict[str, Any]
        if not approved:
            envelope = dict(_approval_refusal(workflow_name))
        else:
            envelope = await _execute_envelope(
                script=script,
                runtime=runtime,
                inputs=inputs,
                budget=budget,
                workflow_name=workflow_name,
                allowed_subagents=allowed_subagents,
            )
        return Command(
            update={
                "workflow_result": envelope,
                "messages": [
                    ToolMessage(
                        content=_tool_summary(envelope),
                        tool_call_id=runtime.tool_call_id or "",
                        name=RUN_WORKFLOW_TOOL_NAME,
                    )
                ],
            }
        )

    return run_workflow


def _effective_allowed(registered: Sequence[str], requested: Sequence[str] | None) -> list[str]:
    if requested is None:
        return sorted(set(registered))
    return sorted(set(registered) & set(requested))


def _workflow_budget_for_roster(
    budget_ceiling: Mapping[str, Any] | None,
    budget: Mapping[str, Any] | None,
    allowed: Sequence[str],
    hitl_subagent_types: Sequence[str],
) -> dict[str, float | int]:
    """Merge budgets, forcing `max_subagent_concurrency=1` when HITL subagents are allowed.

    Runtime hard HITL boundary (independent of static script syntax): with 1 semaphore
    slot, a task interrupting sets kernel sticky `_wf_fatal` and queued tasks re-raise
    it before entering any subagent dispatch. Non-HITL runs keep full parallelism.
    """
    merged = tighten_budget(budget_ceiling, DEFAULT_RUNNER_BUDGET, budget)
    if set(allowed) & set(hitl_subagent_types):
        return {**merged, "max_subagent_concurrency": 1}
    return merged


_WALL_CLOCK_KERNEL_GRACE_SECONDS = 1.0
"""Grace between task-level deadline cancellation and kernel hard eval cancellation."""


def _task_tool_with_wall_clock(task_tool: BaseTool, deadline: float, wall_clock: float) -> BaseTool:
    """Wrap `task` coroutine so wall-clock expiry cancels the task, not the worker VM eval.

    Cancelling `arun_workflow` hard mid-bridge cancels the cross-thread worker future;
    its still-running `_aeval_async` then touches a closed wasmtime store (`already closed`)
    and logs unretrieved background task exceptions. Timing out the `task` tool itself
    rejects the JS promise cleanly so QuickJS unwinds and disposes its context normally.
    `GraphBubbleUp` inherits `BaseException` and passes through `asyncio.wait_for` intact.
    """
    original_coro = getattr(task_tool, "coroutine", None)
    if original_coro is None:
        return task_tool

    async def timed_coro(*args: Any, **kwargs: Any) -> object:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            msg = f"Workflow exceeded max_wall_clock of {wall_clock}s before task() dispatch"
            raise TimeoutError(msg)
        try:
            return await asyncio.wait_for(original_coro(*args, **kwargs), timeout=remaining)
        except TimeoutError as exc:
            msg = f"Workflow exceeded max_wall_clock of {wall_clock}s during task()"
            raise TimeoutError(msg) from exc

    return task_tool.model_copy(update={"coroutine": timed_coro})


def _wall_clock_timeout_copy(envelope: Mapping[str, Any], wall_clock: float) -> dict[str, Any]:
    """Convert a late success envelope into a `max_wall_clock` timeout error envelope."""
    info: WorkflowErrorInfo = {
        "type": "WorkflowTimeoutError",
        "message": f"Workflow exceeded max_wall_clock of {wall_clock}s",
    }
    return {**envelope, "result": None, "outcome": "error", "error": info}


async def _execute_with_wall_clock(
    *,
    script: str,
    runtime: ToolRuntime,
    writer: Callable[[object], None] | None,
    task_tool: BaseTool | None,
    merged_budget: Mapping[str, float | int],
    workflow_name: str | None,
    allowed: Sequence[str],
    inputs: dict[str, Any] | None,
    cached: dict[str, Any] | None,
    on_complete: Callable[[str, str | None, object], Awaitable[None]] | None,
) -> dict[str, Any]:
    """Run `arun_workflow` with task-level wall-clock cutoff and a pure-JS kernel backstop."""
    wall_clock = float(merged_budget.get("max_wall_clock", 7200.0))
    start = time.monotonic()
    deadline = start + wall_clock
    effective_task = _task_tool_with_wall_clock(task_tool, deadline, wall_clock) if task_tool is not None else None
    outer_tools = _outer_tools_with_task(list(runtime.tools), effective_task)
    outer_runtime = dataclasses.replace(runtime, tools=outer_tools, stream_writer=writer)
    kernel_budget = {**merged_budget, "max_wall_clock": wall_clock + _WALL_CLOCK_KERNEL_GRACE_SECONDS}
    result = dict(
        await arun_workflow(
            script,
            outer_runtime,
            quickjs_budget(kernel_budget),
            expected_name=workflow_name,
            allowed_subagents=allowed,
            inputs=inputs,
            task_cache=cached or None,
            on_task_complete=on_complete,
        )
    )
    if result.get("outcome") == "success" and time.monotonic() - start > wall_clock:
        return _wall_clock_timeout_copy(result, wall_clock)
    return result


def _outer_tools_with_task(runtime_tools: list[BaseTool], task_tool: BaseTool | None) -> list[BaseTool]:
    """Merge task tool into runtime tools, overriding any existing unwrapped `task` entry."""
    tools: dict[str, BaseTool] = {t.name: t for t in runtime_tools}
    if task_tool is not None:
        tools[task_tool.name] = task_tool
    return list(tools.values())


def build_workflow_runner_graph(
    *,
    subagents: Sequence[Mapping[str, Any]] = (),
    checkpointer: BaseCheckpointSaver | None = None,
    extra_tools: Sequence[BaseTool] = (),
    trackers: RunTrackerRegistry | None = None,
    budget_ceiling: Mapping[str, Any] | None = None,
    load_task_cache: TaskCacheLoader | None = None,
    save_task_cache: TaskCacheSaver | None = None,
    hitl_subagent_types: Sequence[str] = (),
) -> tuple[CompiledStateGraph[Any, Any, Any, Any], list[str]]:
    """Compile a `workflow_runner` graph and return `(graph, registered_names)`.

    Returns the registered subagent roster names alongside the compiled graph so
    callers can scope static validation and dynamic runs to the same allowlist.
    Declarative `subagents` passed here are only wrapped with the 05 model/tool
    call-limit guards when the caller (e.g. `DynamicRunManager`) first applies
    `apply_cross_track_subagent_guards`; this factory rejects `runnable` specs and
    the dynamic run entrypoint wraps all declarative specs uniformly.

    Raises:
        ValueError: If `subagents` contains `runnable` CompiledSubAgent specs.
    """
    validate_subagent_specs(subagents)
    specs = [dict(spec) for spec in subagents]
    task_tool: BaseTool | None = None
    names: list[str] = []
    if specs:
        middleware = SubAgentMiddleware(backend=StateBackend(), subagents=cast("list[SubAgent]", specs))
        task_tool = middleware.tools[0]
        names = [str(item["name"]) for item in specs]
    run_tool = build_run_workflow_tool(
        task_tool=task_tool,
        registered_subagents=names,
        trackers=trackers,
        budget_ceiling=budget_ceiling,
        load_task_cache=load_task_cache,
        save_task_cache=save_task_cache,
        hitl_subagent_types=hitl_subagent_types,
    )
    tool_list: list[BaseTool] = [run_tool, *extra_tools]
    if task_tool is not None:
        tool_list.append(task_tool)
    graph = create_agent(
        model=_RunnerStubModel(),
        tools=tool_list,
        state_schema=WorkflowRunnerState,
        middleware=[_ForceRunWorkflowMiddleware()],
        checkpointer=checkpointer,
        name=WORKFLOW_RUNNER_GRAPH_ID,
    )
    return graph, names


__all__ = [
    "DEFAULT_RUNNER_BUDGET",
    "RUN_WORKFLOW_TOOL_NAME",
    "SUBAGENT_STREAM_EVENT_TYPE",
    "WORKFLOW_RUNNER_GRAPH_ID",
    "WorkflowRunnerState",
    "build_run_workflow_tool",
    "build_workflow_runner_graph",
]
