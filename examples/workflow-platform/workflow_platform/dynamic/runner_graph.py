"""Thin `workflow_runner` graph factory reusing public `langchain_quickjs` APIs.

Mirrors the single-tool runner pattern: a deterministic middleware forces one
`run_workflow` tool call with verbatim `script` arguments (never rewritten by an
LLM), and the tool body receives a real `ToolRuntime` for `arun_workflow`.
`GraphBubbleUp`/`GraphInterrupt` and `asyncio.CancelledError` are never caught
into strings here so subagent HITL interrupts bubble to the outer checkpointer.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, NotRequired, cast

from deepagents.backends import StateBackend
from deepagents.middleware import SubAgent, SubAgentMiddleware
from langchain.agents import AgentState, create_agent
from langchain.agents.middleware.types import AgentMiddleware, ModelRequest, ModelResponse, TracePolicy, omit_payload
from langchain.tools import tool
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_quickjs import SUBAGENT_STREAM_EVENT_TYPE, WorkflowErrorInfo, WorkflowResult, arun_workflow
from langgraph.prebuilt import ToolRuntime  # noqa: TC002 -- @tool resolves runtime type hints
from langgraph.types import Command

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain_core.callbacks import CallbackManagerForLLMRun
    from langchain_core.tools import BaseTool
    from langgraph.checkpoint.base import BaseCheckpointSaver
    from langgraph.graph.state import CompiledStateGraph

RUN_WORKFLOW_TOOL_NAME = "run_workflow"
WORKFLOW_RUNNER_GRAPH_ID = "workflow_runner"
DEFAULT_RUNNER_BUDGET: dict[str, Any] = {"vm_timeout": 3.0, "max_tasks": 200, "max_wall_clock": 7200.0}
"""Platform budget defaults (`vm_timeout` bounds sync JS loop cancellation latency)."""


class WorkflowRunnerState(AgentState[dict[str, Any]]):
    """State schema for the single-tool `workflow_runner` agent graph."""

    script: str
    workflow_name: NotRequired[str | None]
    inputs: NotRequired[Any]
    budget: NotRequired[dict[str, Any] | None]
    approved: NotRequired[bool]
    allowed_subagents: NotRequired[list[str] | None]
    workflow_result: NotRequired[dict[str, Any] | None]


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


def _tool_summary(envelope: Mapping[str, Any]) -> str:
    if envelope.get("outcome") == "success":
        text = json.dumps(envelope.get("result"), ensure_ascii=False, default=str)
    else:
        err = envelope.get("error")
        text = str(err.get("message", "")) if isinstance(err, Mapping) else "workflow error"
    return text[:2000]


def build_run_workflow_tool(
    *,
    task_tool: BaseTool | None,
    registered_subagents: Sequence[str],
) -> BaseTool:
    """Build `run_workflow` tool closing over the platform `task` tool."""
    task_tool_snapshot = task_tool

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
        if not approved:
            envelope: dict[str, Any] = dict(_approval_refusal(workflow_name))
        else:
            allowed = _effective_allowed(registered_subagents, allowed_subagents)
            outer_tools = _outer_tools_with_task(list(runtime.tools), task_tool_snapshot)
            outer_runtime = dataclasses.replace(runtime, tools=outer_tools)
            merged_budget: dict[str, Any] = {**DEFAULT_RUNNER_BUDGET, **(budget or {})}
            envelope = dict(
                await arun_workflow(
                    script,
                    outer_runtime,
                    merged_budget,
                    expected_name=workflow_name,
                    allowed_subagents=allowed,
                    inputs=inputs,
                )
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


def _outer_tools_with_task(runtime_tools: list[BaseTool], task_tool: BaseTool | None) -> list[BaseTool]:
    tools: dict[str, BaseTool] = {t.name: t for t in runtime_tools}
    if task_tool is not None:
        tools.setdefault(task_tool.name, task_tool)
    return list(tools.values())


def build_workflow_runner_graph(
    *,
    subagents: Sequence[Mapping[str, Any]] = (),
    checkpointer: BaseCheckpointSaver | None = None,
    extra_tools: Sequence[BaseTool] = (),
) -> tuple[CompiledStateGraph[Any, Any, Any, Any], list[str]]:
    """Compile a `workflow_runner` graph and return `(graph, registered_names)`.

    Returns the registered subagent roster names alongside the compiled graph so
    callers can scope static validation and dynamic runs to the same allowlist.
    """
    specs = [dict(spec) for spec in subagents]
    task_tool: BaseTool | None = None
    names: list[str] = []
    if specs:
        middleware = SubAgentMiddleware(backend=StateBackend(), subagents=cast("list[SubAgent]", specs))
        task_tool = middleware.tools[0]
        names = [str(item["name"]) for item in specs]
    run_tool = build_run_workflow_tool(task_tool=task_tool, registered_subagents=names)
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
