"""Compile flat-DAG Workflow IR into a LangGraph `StateGraph`."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Annotated, Any, cast

from jsonschema import ValidationError as JsonSchemaError, validate as jsonschema_validate
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from typing_extensions import TypedDict

from workflow_platform.ir.condition import DEFAULT_HANDLE, choose_branch_handle
from workflow_platform.ir.schema import WorkflowIR, WorkflowIRValidationError
from workflow_platform.ir.validate import validate_workflow
from workflow_platform.ir.values import resolve_flow_value
from workflow_platform.registry import (
    default_agent_registry,
    default_tool_registry,
)

if TYPE_CHECKING:
    from collections.abc import Hashable

    from langgraph.checkpoint.base import BaseCheckpointSaver
    from langgraph.graph.state import CompiledStateGraph

    from workflow_platform.ir.schema import IREdge, IRNode
    from workflow_platform.registry import AgentRegistry, ToolRegistry

NodeEventCallback = Callable[[dict[str, Any]], Awaitable[None]]
_DEFAULT_NODE_TIMEOUT = 60.0


def _merge_node_outputs(left: Mapping[str, Any] | None, right: Mapping[str, Any] | None) -> dict[str, Any]:
    merged = dict(left or {})
    merged.update(right or {})
    return merged


class WorkflowState(TypedDict):
    """Single state schema shared by all compiled workflow nodes."""

    inputs: dict[str, Any]
    node_outputs: Annotated[dict[str, Any], _merge_node_outputs]
    meta: dict[str, Any]
    result: dict[str, Any]


class NodeExecutionError(RuntimeError):
    """Raised when a workflow node fails execution with a Chinese summary."""

    def __init__(self, node_id: str, node_title: str, cause: Exception) -> None:
        """Initialize node error with identifier, title, and cause."""
        self.node_id = node_id
        self.node_title = node_title
        super().__init__(f"节点「{node_title}」执行失败: {cause}")


def _resolve_mapping(mapping: Mapping[str, Any], state: WorkflowState, start_id: str) -> dict[str, Any]:
    return {key: resolve_flow_value(spec, state, start_id) for key, spec in mapping.items() if isinstance(spec, Mapping)}


async def _run_agent_node(node: IRNode, state: WorkflowState, start_id: str, agents: AgentRegistry) -> dict[str, Any]:
    tpl = agents.get(str(node.config.get("agent_ref") or ""))
    if tpl is None:
        msg = f"未注册的 AI 助手模板: {node.config.get('agent_ref')}"
        raise ValueError(msg)
    mapping = node.config.get("inputs")
    resolved = _resolve_mapping(mapping if isinstance(mapping, Mapping) else {}, state, start_id)
    return await tpl.run(resolved)


async def _run_tool_node(node: IRNode, state: WorkflowState, start_id: str, tools: ToolRegistry) -> dict[str, Any]:
    tool = tools.get(str(node.config.get("tool_id") or ""))
    if tool is None:
        msg = f"未注册的业务工具: {node.config.get('tool_id')}"
        raise ValueError(msg)
    mapping = node.config.get("inputs")
    resolved = _resolve_mapping(mapping if isinstance(mapping, Mapping) else {}, state, start_id)
    try:
        jsonschema_validate(instance=resolved, schema=tool.input_schema)
    except JsonSchemaError as exc:
        msg = f"工具入参不符合 Schema 要求: {exc.message}"
        raise ValueError(msg) from exc
    return await tool.run(resolved)


async def _compute_node(node: IRNode, state: WorkflowState, start_id: str, agents: AgentRegistry, tools: ToolRegistry) -> dict[str, Any]:
    if node.type == "start":
        return dict(state.get("inputs") or {})
    if node.type == "agent":
        return await _run_agent_node(node, state, start_id, agents)
    if node.type == "tool":
        return await _run_tool_node(node, state, start_id, tools)
    if node.type == "condition":
        return {"branch": choose_branch_handle(node, state, start_id)}
    key = "values" if node.type == "assign" else "outputs"
    mapping = node.config.get(key)
    resolved = _resolve_mapping(mapping if isinstance(mapping, Mapping) else {}, state, start_id)
    if node.type == "end":
        return {"__end_outputs__": resolved}
    return resolved


def _node_timeout(node: IRNode, agents: AgentRegistry, tools: ToolRegistry) -> float:
    if node.type == "tool":
        tool_def = tools.get(str(node.config.get("tool_id") or ""))
        default_t = tool_def.timeout_seconds if tool_def else _DEFAULT_NODE_TIMEOUT
        return float(node.config.get("timeout_seconds") or default_t)
    if node.type == "agent":
        tpl = agents.get(str(node.config.get("agent_ref") or ""))
        return float(tpl.timeout_seconds if tpl else 120.0)
    return _DEFAULT_NODE_TIMEOUT


def _wrap_node(
    node: IRNode,
    *,
    start_id: str,
    agents: AgentRegistry,
    tools: ToolRegistry,
    on_event: NodeEventCallback | None,
) -> Callable[[WorkflowState], Awaitable[dict[str, Any]]]:
    timeout = _node_timeout(node, agents, tools)

    async def run_node(state: WorkflowState) -> dict[str, Any]:
        started = time.monotonic()
        if on_event is not None:
            await on_event(
                {
                    "kind": "node.started",
                    "node_id": node.id,
                    "title": node.display_name(),
                    "node_type": node.type,
                }
            )
        try:
            raw = await asyncio.wait_for(_compute_node(node, state, start_id, agents, tools), timeout=timeout)
        except Exception as exc:
            wrapped = exc if isinstance(exc, NodeExecutionError) else NodeExecutionError(node.id, node.display_name(), exc)
            if on_event is not None:
                await on_event(
                    {
                        "kind": "node.failed",
                        "node_id": node.id,
                        "title": node.display_name(),
                        "node_type": node.type,
                        "error": str(wrapped),
                    }
                )
            raise wrapped from exc

        duration_ms = int((time.monotonic() - started) * 1000)
        output_for_event = raw.get("__end_outputs__") if node.type == "end" else raw
        update: dict[str, Any] = {"node_outputs": {node.id: output_for_event}}
        if node.type == "end":
            update["result"] = output_for_event
        if on_event is not None:
            await on_event(
                {
                    "kind": "node.completed",
                    "node_id": node.id,
                    "title": node.display_name(),
                    "node_type": node.type,
                    "output": output_for_event,
                    "duration_ms": duration_ms,
                }
            )
        return update

    return run_node


def _add_condition_router(builder: StateGraph, node: IRNode, edges: list[IREdge]) -> None:
    """Attach one `add_conditional_edges` router for a condition node."""
    mapping: dict[Hashable, str] = {str(edge.source_handle): edge.target for edge in edges if edge.source == node.id and edge.source_handle}

    def route(state: WorkflowState) -> str:
        output = (state.get("node_outputs") or {}).get(node.id)
        handle = output.get("branch") if isinstance(output, Mapping) else None
        return handle if isinstance(handle, str) and handle in mapping else DEFAULT_HANDLE

    builder.add_conditional_edges(node.id, route, mapping)


def compile_workflow(
    ir_input: WorkflowIR | Mapping[str, Any],
    *,
    agent_registry: AgentRegistry | None = None,
    tool_registry: ToolRegistry | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
    on_node_event: NodeEventCallback | None = None,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Validate and compile Workflow IR into a checkpointer-backed StateGraph.

    Args:
        ir_input: `WorkflowIR` or mapping of the flat DAG.
        agent_registry: Pre-registered agent templates for `agent` nodes.
        tool_registry: Whitelist-registered business tools for `tool` nodes.
        checkpointer: Checkpointer instance; defaults to in-memory `MemorySaver`.
        on_node_event: Optional async callback receiving `node.started`,
            `node.completed`, and `node.failed` events in real time.

    Returns:
        Compiled LangGraph `StateGraph` ready for `ainvoke`/`astream`.

    Raises:
        WorkflowIRValidationError: If IR fails structural or semantic validation.
    """
    agents = agent_registry or default_agent_registry()
    tools = tool_registry or default_tool_registry()
    report = validate_workflow(ir_input, agent_registry=agents, tool_registry=tools)
    if not report.valid:
        raise WorkflowIRValidationError(report)
    ir = ir_input if isinstance(ir_input, WorkflowIR) else WorkflowIR.model_validate(dict(ir_input))
    start_node = next(node for node in ir.nodes if node.type == "start")

    builder: Any = StateGraph(cast("Any", WorkflowState))
    for node in ir.nodes:
        runner = _wrap_node(
            node,
            start_id=start_node.id,
            agents=agents,
            tools=tools,
            on_event=on_node_event,
        )
        builder.add_node(node.id, runner)
    nodes_by_id = {node.id: node for node in ir.nodes}
    builder.add_edge(START, start_node.id)
    for edge in ir.edges:
        source_type = nodes_by_id[edge.source].type if edge.source in nodes_by_id else ""
        if source_type != "condition":
            builder.add_edge(edge.source, edge.target)
    for node in ir.nodes:
        if node.type == "condition":
            _add_condition_router(builder, node, ir.edges)
        if node.type == "end":
            builder.add_edge(node.id, END)

    return builder.compile(checkpointer=checkpointer if checkpointer is not None else MemorySaver())
