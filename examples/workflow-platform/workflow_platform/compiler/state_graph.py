"""Compile flat-DAG Workflow IR into a LangGraph `StateGraph`."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

from jsonschema import ValidationError as JsonSchemaError, validate as jsonschema_validate
from langgraph.checkpoint.memory import MemorySaver
from langgraph.errors import GraphBubbleUp
from langgraph.graph import END, START, StateGraph
from langgraph.types import Overwrite, interrupt
from typing_extensions import TypedDict

from workflow_platform.cross_track.fixed_agent import run_model_agent
from workflow_platform.cross_track.hooks import NodeHookContext, NodeLifecycleHooks, NodeOutcome
from workflow_platform.cross_track.scene_ids import node_scene_id
from workflow_platform.ir.approval import APPROVAL_HANDLES, build_payload_for_node, build_payload_mapping
from workflow_platform.ir.condition import DEFAULT_HANDLE, choose_branch_handle
from workflow_platform.ir.dominator import compute_dominators
from workflow_platform.ir.schema import ValidationIssue, ValidationReport, WorkflowIR, WorkflowIRValidationError
from workflow_platform.ir.subgraph import VersionLookup, lookup_subgraph_version
from workflow_platform.ir.validate import validate_workflow
from workflow_platform.ir.values import resolve_flow_value
from workflow_platform.registry import (
    default_agent_registry,
    default_tool_registry,
    runner_accepts_playbook,
)

if TYPE_CHECKING:
    from collections.abc import Hashable

    from langgraph.checkpoint.base import BaseCheckpointSaver
    from langgraph.graph.state import CompiledStateGraph

    from workflow_platform.ir.schema import IREdge, IRNode
    from workflow_platform.registry import AgentRegistry, ApproverRoleRegistry, ToolRegistry

NodeEventCallback = Callable[[dict[str, Any]], Awaitable[None]]
AgentPinRunner = Callable[..., Awaitable[dict[str, Any]]]
_DEFAULT_NODE_TIMEOUT = 60.0
logger = logging.getLogger(__name__)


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


class _SubgraphOutputState(TypedDict):
    """Only channel a mounted subgraph writes back to its parent state."""

    node_outputs: dict[str, Any]


class NodeExecutionError(RuntimeError):
    """Raised when a workflow node fails execution with a Chinese summary."""

    def __init__(self, node_id: str, node_title: str, cause: Exception) -> None:
        """Initialize node error with identifier, title, and cause."""
        self.node_id = node_id
        self.node_title = node_title
        super().__init__(f"节点「{node_title}」执行失败: {cause}")


def _resolve_mapping(mapping: Mapping[str, Any], state: WorkflowState, start_id: str) -> dict[str, Any]:
    return {key: resolve_flow_value(spec, state, start_id) for key, spec in mapping.items() if isinstance(spec, Mapping)}


async def _run_agent_node(
    node: IRNode,
    state: WorkflowState,
    start_id: str,
    agents: AgentRegistry,
    playbook_context: str = "",
    agent_pin_runner: AgentPinRunner | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    if node.config.get("agent_source") == "agent_pin":
        if agent_pin_runner is None:
            msg = f"AI 助手节点「{node.display_name()}」绑定了智能体版本 pin, 但 pin 执行器未初始化, 拒绝回退执行内置模板"
            raise RuntimeError(msg)
        pin_mapping = node.config.get("inputs")
        resolved_pin = _resolve_mapping(pin_mapping if isinstance(pin_mapping, Mapping) else {}, state, start_id)
        return await agent_pin_runner(node=node, resolved_inputs=resolved_pin, state=state, run_id=run_id)
    tpl = agents.get(str(node.config.get("agent_ref") or ""))
    if tpl is None:
        msg = f"未注册的 AI 助手模板: {node.config.get('agent_ref')}"
        raise ValueError(msg)
    mapping = node.config.get("inputs")
    resolved = _resolve_mapping(mapping if isinstance(mapping, Mapping) else {}, state, start_id)
    if tpl.model is not None:
        limits = node.config.get("limits")
        behavior = node.config.get("model_exit_behavior", "end")
        model_behavior: Literal["end", "error"] = "error" if behavior == "error" else "end"
        raw_instructions = node.config.get("instructions")
        raw_np = node.config.get("no_progress_threshold", 3)
        np_threshold = int(raw_np) if isinstance(raw_np, (int, float)) and not isinstance(raw_np, bool) else 3
        inputs = {**resolved, "playbook_context": playbook_context} if playbook_context else resolved
        return await run_model_agent(
            title=tpl.title,
            model=tpl.model,
            tools=tpl.tools,
            output_schema=getattr(node, "output_schema", None) or tpl.output_schema,
            inputs=inputs,
            limits=limits if isinstance(limits, Mapping) else None,
            instructions=raw_instructions if isinstance(raw_instructions, str) else None,
            model_exit_behavior=model_behavior,
            no_progress_threshold=np_threshold,
        )
    if playbook_context and runner_accepts_playbook(tpl.runner):
        return await tpl.run(resolved, playbook_context=playbook_context)
    return await tpl.run(resolved)


def _agent_playbook_injected(node: IRNode, agents: AgentRegistry, playbook_context: str) -> bool:
    """Return True only when `playbook_context` actually reaches the node execution body."""
    if node.type != "agent" or not playbook_context.strip():
        return False
    tpl = agents.get(str(node.config.get("agent_ref") or ""))
    if tpl is None:
        return False
    return tpl.model is not None or runner_accepts_playbook(tpl.runner)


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


def _run_approval_node(
    node: IRNode,
    state: WorkflowState,
    start_id: str,
    payload_mapping: Mapping[str, list[str]],
    subgraph_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Pause via LangGraph `interrupt` and return resume decision/comment output."""
    role = str(node.config.get("approver_role") or "")
    payload: dict[str, Any] = {
        "kind": "approval",
        "node_id": node.id,
        "title": node.display_name(),
        "approver_role": role,
        "payload": build_payload_for_node(payload_mapping, state, start_id),
    }
    if subgraph_context is not None:
        payload.update(
            {
                "inner_node_id": node.id,
                "subgraph_node_id": subgraph_context.get("root_node_id"),
                "subgraph_node_path": list(subgraph_context.get("path") or ()),
                "subgraph_workflow_id": subgraph_context.get("workflow_id"),
                "subgraph_version": subgraph_context.get("version"),
            }
        )
    resume = interrupt(payload)
    decision = resume.get("decision") if isinstance(resume, Mapping) else None
    comment = resume.get("comment", "") if isinstance(resume, Mapping) else ""
    allowed = node.config.get("allowed_decisions", list(APPROVAL_HANDLES))
    allowed_list = allowed if isinstance(allowed, list) and allowed else list(APPROVAL_HANDLES)
    if decision not in allowed_list:
        msg = f"审批恢复决策「{decision}」不在审批节点「{node.display_name()}」允许的决策范围内"
        raise ValueError(msg)
    return {"decision": str(decision), "comment": str(comment or "")}


async def _compute_node(
    node: IRNode,
    state: WorkflowState,
    start_id: str,
    agents: AgentRegistry,
    tools: ToolRegistry,
    approval_mapping: Mapping[str, list[str]] | None = None,
    subgraph_context: Mapping[str, Any] | None = None,
    playbook_context: str = "",
    agent_pin_runner: AgentPinRunner | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    if node.type == "start":
        return dict(state.get("inputs") or {})
    if node.type == "agent":
        return await _run_agent_node(node, state, start_id, agents, playbook_context, agent_pin_runner=agent_pin_runner, run_id=run_id)
    if node.type == "tool":
        return await _run_tool_node(node, state, start_id, tools)
    if node.type in ("condition", "parallel_fork", "parallel_join"):
        return {"branch": choose_branch_handle(node, state, start_id)} if node.type == "condition" else {}
    if node.type in ("assign", "end"):
        key = "values" if node.type == "assign" else "outputs"
        mapping = node.config.get(key)
        resolved = _resolve_mapping(mapping if isinstance(mapping, Mapping) else {}, state, start_id)
        return {"__end_outputs__": resolved} if node.type == "end" else resolved
    return _run_approval_node(node, state, start_id, approval_mapping or {}, subgraph_context)


def _node_timeout(node: IRNode, agents: AgentRegistry, tools: ToolRegistry) -> float:
    if node.config.get("timeout_seconds") is not None:
        return float(node.config["timeout_seconds"])
    if node.type == "tool":
        tool_def = tools.get(str(node.config.get("tool_id") or ""))
        default_t = tool_def.timeout_seconds if tool_def else _DEFAULT_NODE_TIMEOUT
        return float(node.config.get("timeout_seconds") or default_t)
    if node.type == "agent":
        tpl = agents.get(str(node.config.get("agent_ref") or ""))
        return float(tpl.timeout_seconds if tpl else 120.0)
    return _DEFAULT_NODE_TIMEOUT


async def _safe_before_hook(hooks: NodeLifecycleHooks | None, ctx: NodeHookContext) -> str:
    """Run `before_node` hook, isolating non-bubble memory failures from node runs."""
    if hooks is None or ctx.node_type != "agent":
        return ""
    try:
        context = await hooks.before_node(ctx)
    except GraphBubbleUp:
        raise
    except Exception as exc:  # noqa: BLE001 - scene memory lookup must never fail a workflow node
        logger.warning("cross-track before_node hook failed for %s: %s", ctx.scene_id, exc)
        return ""
    return context if isinstance(context, str) else ""


def _wants_node_receipt(node: IRNode) -> bool:
    """Default node receipts to agent nodes only, plus explicit `cross_track_receipt` opt-in."""
    return node.type in ("agent", "subgraph") or node.config.get("cross_track_receipt") is True


async def _safe_after_hook(
    hooks: NodeLifecycleHooks | None,
    ctx: NodeHookContext,
    outcome: NodeOutcome,
    *,
    enabled: bool = True,
) -> dict[str, Any]:
    """Run `after_node` hook when enabled and return extra JSON-safe event metadata."""
    if hooks is None or not enabled:
        return {}
    try:
        extra = await hooks.after_node(ctx, outcome)
    except GraphBubbleUp:
        raise
    except Exception as exc:  # noqa: BLE001 - scene receipt failure must never change node outcome
        logger.warning("cross-track after_node hook failed for %s: %s", ctx.scene_id, exc)
        return {}
    return dict(extra) if isinstance(extra, Mapping) else {}


def _cleanup_hooks(hooks: NodeLifecycleHooks | None, ctx: NodeHookContext) -> None:
    """Invoke hook cleanup hook without ever failing node control flow."""
    if hooks is None or hooks.cleanup is None:
        return
    hooks.cleanup(ctx)


def _wrap_node(
    node: IRNode,
    *,
    start_id: str,
    agents: AgentRegistry,
    tools: ToolRegistry,
    on_event: NodeEventCallback | None,
    approval_mapping: Mapping[str, list[str]] | None = None,
    subgraph_context: Mapping[str, Any] | None = None,
    node_hooks: NodeLifecycleHooks | None = None,
    run_id: str | None = None,
    workflow_id: str = "",
    agent_pin_runner: AgentPinRunner | None = None,
) -> Callable[[WorkflowState], Awaitable[dict[str, Any]]]:
    timeout = _node_timeout(node, agents, tools)
    emitted_start = False

    async def run_node(state: WorkflowState) -> dict[str, Any]:
        nonlocal emitted_start
        started = time.monotonic()
        should_emit_start = node.type != "approval" or not emitted_start
        if node.type == "approval":
            emitted_start = True
        if on_event is not None and should_emit_start:
            await on_event(
                {
                    "kind": "node.started",
                    "node_id": node.id,
                    "title": node.display_name(),
                    "node_type": node.type,
                }
            )
        hook_ctx = NodeHookContext(
            run_id=run_id,
            workflow_id=workflow_id,
            node_id=node.id,
            node_type=node.type,
            title=node.display_name(),
            scene_id=node_scene_id(workflow_id or "workflow", node.id),
            inputs={},
        )
        playbook_context = await _safe_before_hook(node_hooks, hook_ctx)
        try:
            return await _execute_wrapped_node(
                node,
                state,
                hook_ctx=hook_ctx,
                playbook_context=playbook_context,
                node_timeout_seconds=timeout,
                start_id=start_id,
                agents=agents,
                tools=tools,
                approval_mapping=approval_mapping,
                subgraph_context=subgraph_context,
                node_hooks=node_hooks,
                on_event=on_event,
                started=started,
                agent_pin_runner=agent_pin_runner,
                run_id=run_id,
            )
        finally:
            _cleanup_hooks(node_hooks, hook_ctx)

    return run_node


async def _execute_wrapped_node(
    node: IRNode,
    state: WorkflowState,
    *,
    hook_ctx: NodeHookContext,
    playbook_context: str,
    node_timeout_seconds: float,
    start_id: str,
    agents: AgentRegistry,
    tools: ToolRegistry,
    approval_mapping: Mapping[str, list[str]] | None,
    subgraph_context: Mapping[str, Any] | None,
    node_hooks: NodeLifecycleHooks | None,
    on_event: NodeEventCallback | None,
    started: float,
    agent_pin_runner: AgentPinRunner | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Compute one node body, emit failure/completion hooks and events, then return state update."""
    receipt_enabled = _wants_node_receipt(node)
    injected = _agent_playbook_injected(node, agents, playbook_context)
    try:
        raw = await asyncio.wait_for(
            _compute_node(
                node,
                state,
                start_id,
                agents,
                tools,
                approval_mapping,
                subgraph_context,
                playbook_context,
                agent_pin_runner=agent_pin_runner,
                run_id=run_id,
            ),
            timeout=node_timeout_seconds,
        )
    except GraphBubbleUp:
        raise
    except Exception as exc:
        cause = TimeoutError(f"执行超时 (超过 timeout_seconds={node_timeout_seconds:g} 秒)") if isinstance(exc, TimeoutError) else exc
        wrapped = exc if isinstance(exc, NodeExecutionError) else NodeExecutionError(node.id, node.display_name(), cause)
        await _report_node_failure(
            node,
            hook_ctx,
            wrapped=wrapped,
            playbook_context=playbook_context,
            injected=injected,
            receipt_enabled=receipt_enabled,
            node_hooks=node_hooks,
            on_event=on_event,
            started=started,
        )
        raise wrapped from exc

    duration_ms = int((time.monotonic() - started) * 1000)
    output_for_event = raw.get("__end_outputs__") if node.type == "end" else raw
    extra_event = await _safe_after_hook(
        node_hooks,
        hook_ctx,
        NodeOutcome(
            outcome="success",
            output=output_for_event,
            duration_ms=duration_ms,
            playbook_context=playbook_context,
            playbook_injected=injected,
        ),
        enabled=receipt_enabled,
    )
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
                **extra_event,
            }
        )
    return update


async def _report_node_failure(
    node: IRNode,
    hook_ctx: NodeHookContext,
    *,
    wrapped: NodeExecutionError,
    playbook_context: str,
    injected: bool,
    receipt_enabled: bool,
    node_hooks: NodeLifecycleHooks | None,
    on_event: NodeEventCallback | None,
    started: float,
) -> None:
    """Wrap failure cause, record failure hook receipt, and emit `node.failed` event."""
    duration_ms = int((time.monotonic() - started) * 1000)
    await _safe_after_hook(
        node_hooks,
        hook_ctx,
        NodeOutcome(
            outcome="failure",
            error=str(wrapped),
            duration_ms=duration_ms,
            playbook_context=playbook_context,
            playbook_injected=injected,
        ),
        enabled=receipt_enabled,
    )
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


def _add_condition_router(builder: StateGraph, node: IRNode, edges: list[IREdge]) -> None:
    """Attach one `add_conditional_edges` router for a condition node."""
    mapping: dict[Hashable, str] = {str(edge.source_handle): edge.target for edge in edges if edge.source == node.id and edge.source_handle}

    def route(state: WorkflowState) -> str:
        output = (state.get("node_outputs") or {}).get(node.id)
        handle = output.get("branch") if isinstance(output, Mapping) else None
        return handle if isinstance(handle, str) and handle in mapping else DEFAULT_HANDLE

    builder.add_conditional_edges(node.id, route, mapping)


def _add_approval_router(builder: StateGraph, node: IRNode, edges: list[IREdge]) -> None:
    """Attach `add_conditional_edges` routing strictly on `approve`/`reject` handles."""
    mapping: dict[Hashable, str] = {
        str(edge.source_handle): edge.target for edge in edges if edge.source == node.id and edge.source_handle in APPROVAL_HANDLES
    }

    def route(state: WorkflowState) -> str:
        output = (state.get("node_outputs") or {}).get(node.id)
        decision = output.get("decision") if isinstance(output, Mapping) else None
        return str(decision) if decision in mapping else APPROVAL_HANDLES[0]

    builder.add_conditional_edges(node.id, route, mapping)


def _add_parallel_fork_router(builder: StateGraph, node: IRNode, edges: list[IREdge]) -> None:
    """Fan out unconditionally to every branch handle target in one superstep."""
    mapping: dict[Hashable, str] = {str(edge.source_handle): edge.target for edge in edges if edge.source == node.id and edge.source_handle}
    handles = sorted(str(h) for h in mapping)

    def route(_state: WorkflowState) -> list[str]:
        return list(handles)

    builder.add_conditional_edges(node.id, route, mapping)


def _add_parallel_join_barrier(builder: StateGraph, node: IRNode, edges: list[IREdge]) -> None:
    """Attach a LangGraph `waiting_edges` barrier joining all branch tail nodes.

    Individual `add_edge(tail, join)` edges are OR-triggers in LangGraph 1.3.6 and
    can fire `join` before a branch-internal convergence node finishes. Passing the
    full predecessor list installs a `NamedBarrierValue` channel that fires once
    after every listed branch tail (all guaranteed to run by validator) completes.
    """
    preds = sorted({edge.source for edge in edges if edge.target == node.id})
    builder.add_edge(preds, node.id)


def _approval_payload_mappings(ir: WorkflowIR, agents: AgentRegistry, tools: ToolRegistry) -> dict[str, dict[str, list[str]]]:
    node_ids = [n.id for n in ir.nodes]
    in_edges: dict[str, list[str]] = {nid: [] for nid in node_ids}
    out_edges: dict[str, list[str]] = {nid: [] for nid in node_ids}
    for edge in ir.edges:
        if edge.source in out_edges and edge.target in in_edges:
            out_edges[edge.source].append(edge.target)
            in_edges[edge.target].append(edge.source)
    start_id = next((n.id for n in ir.nodes if n.type == "start"), "")
    dominators = compute_dominators(out_edges, in_edges, node_ids, start_id)
    return {
        node.id: build_payload_mapping(ir, node, dominators, agent_registry=agents, tool_registry=tools)
        for node in ir.nodes
        if node.type == "approval"
    }


def _wrap_child_event_sink(
    node: IRNode,
    context: Mapping[str, Any],
    outer_sink: NodeEventCallback | None,
) -> NodeEventCallback | None:
    """Translate inner node callbacks into root-level `subgraph` node events."""
    if outer_sink is None:
        return None
    root_id = str(context["root_node_id"])
    root_title = str(context.get("root_title") or root_id)
    path = list(context.get("path") or ())

    async def forward(event: dict[str, Any]) -> None:
        kind = str(event.get("kind") or "")
        base: dict[str, Any] = {
            "node_id": root_id,
            "subgraph_node_id": root_id,
            "inner_node_id": node.id,
            "subgraph_node_path": path,
            "title": root_title,
            "node_type": "subgraph",
        }
        if kind == "node.started":
            await outer_sink({**base, "kind": "node.started"})
        elif kind == "node.failed":
            await outer_sink({**base, "kind": "node.failed", "error": event.get("error")})
        elif kind == "node.completed" and node.type == "end":
            update = {**base, "kind": "node.completed", "output": event.get("output")}
            if "duration_ms" in event:
                update["duration_ms"] = event["duration_ms"]
            await outer_sink(update)
        elif kind == "node.completed":
            await outer_sink({**base, "kind": "node.progress", "inner_title": node.display_name()})

    return forward


def _unique_internal_id(ir: WorkflowIR, base: str) -> str:
    used = {node.id for node in ir.nodes}
    candidate = base
    counter = 1
    while candidate in used:
        counter += 1
        candidate = f"{base}_{counter}"
    return candidate


def _make_subgraph_adapter(
    context: Mapping[str, Any],
    child_input_schema: Mapping[str, Any],
) -> Callable[[WorkflowState], Awaitable[dict[str, Any]]]:
    """Resolve parent `input_mapping` and isolate child `inputs`/`node_outputs`."""
    raw_mapping = context.get("input_mapping")
    mapping = raw_mapping if isinstance(raw_mapping, Mapping) else {}
    parent_start_id = str(context.get("parent_start_id") or "")

    async def adapt_inputs(state: WorkflowState) -> dict[str, Any]:
        resolved = _resolve_mapping(mapping, state, parent_start_id)
        try:
            jsonschema_validate(instance=resolved, schema=child_input_schema)
        except JsonSchemaError as exc:
            msg = f"子流程入参不符合目标 input_schema 要求: {exc.message}"
            cause = ValueError(msg)
            raise NodeExecutionError(str(context["mount_node_id"]), str(context.get("root_title") or ""), cause) from exc
        return {"inputs": resolved, "node_outputs": Overwrite(value={}), "result": {}}

    return adapt_inputs


def _make_subgraph_exit(
    context: Mapping[str, Any],
) -> Callable[[WorkflowState], Awaitable[dict[str, Any]]]:
    """Expose only the child `result` under the direct parent subgraph node id."""

    async def collect_output(state: WorkflowState) -> dict[str, Any]:
        result = state.get("result")
        output = dict(result) if isinstance(result, Mapping) else {}
        return {"node_outputs": Overwrite(value={str(context["mount_node_id"]): output})}

    return collect_output


def _child_context_for_mount(
    node: IRNode,
    ir: WorkflowIR,
    parent_context: Mapping[str, Any] | None,
    target_wf_id: str,
    pin: int,
) -> dict[str, Any]:
    """Build recursive context preserving root-level node identity and target pin."""
    root_id = str(parent_context["root_node_id"]) if parent_context else node.id
    root_title = str(parent_context["root_title"]) if parent_context else node.display_name()
    prior_path = list(parent_context.get("path") or ()) if parent_context else []
    return {
        "root_node_id": root_id,
        "root_title": root_title,
        "mount_node_id": node.id,
        "path": [*prior_path, node.id],
        "workflow_id": str(parent_context.get("workflow_id")) if parent_context else target_wf_id,
        "version": parent_context.get("version") if parent_context else pin,
        "input_mapping": node.config.get("input_mapping") or {},
        "parent_start_id": next((n.id for n in ir.nodes if n.type == "start"), ""),
    }


def _copy_snapshot_map(subgraph_versions: Mapping[str, Mapping[int, Mapping[str, Any]]] | None) -> dict[str, dict[int, Mapping[str, Any]]]:
    if subgraph_versions is None:
        return {}
    return {wf_id: dict(versions) for wf_id, versions in subgraph_versions.items()}


def _compile_subgraph_mount(
    node: IRNode,
    *,
    agents: AgentRegistry,
    tools: ToolRegistry,
    approver_registry: ApproverRoleRegistry | None,
    on_node_event: NodeEventCallback | None,
    context: Mapping[str, Any],
    snapshots: dict[str, dict[int, Mapping[str, Any]]],
    version_lookup: VersionLookup | None,
    check_deprecated: bool,
    node_hooks: NodeLifecycleHooks | None = None,
    run_id: str | None = None,
    agent_pin_runner: AgentPinRunner | None = None,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Compile target pin IR and return child compiled with inherited checkpointer."""
    target_wf_id = str(node.config.get("target_workflow_id") or "").strip()
    pin = cast("int", node.config["target_version"])
    snapshot = lookup_subgraph_version(snapshots, target_wf_id, pin, version_lookup)
    if snapshot is None:
        report = ValidationReport(
            valid=False,
            issues=[
                ValidationIssue(
                    code="subgraph_version_not_found",
                    node_id=node.id,
                    field_path="config.target_version",
                    message_zh=f"子流程「{node.display_name()}」目标版本 {target_wf_id} v{pin} 快照不存在, 无法编译",
                )
            ],
        )
        raise WorkflowIRValidationError(report)
    snapshots.setdefault(target_wf_id, {})[pin] = snapshot
    raw_child_ir = snapshot.get("ir_snapshot", snapshot)
    child_ir = raw_child_ir if isinstance(raw_child_ir, WorkflowIR) else WorkflowIR.model_validate(dict(raw_child_ir))
    return compile_workflow(
        child_ir,
        agent_registry=agents,
        tool_registry=tools,
        approver_registry=approver_registry,
        checkpointer=None,
        on_node_event=on_node_event,
        subgraph_versions=snapshots,
        version_lookup=version_lookup,
        check_deprecated=check_deprecated,
        node_hooks=node_hooks,
        run_id=run_id,
        agent_pin_runner=agent_pin_runner,
        _subgraph_context={**context, "child_input_schema": child_ir.input_schema},
    )


def _wrap_mount_receipt_sink(
    node: IRNode,
    *,
    workflow_id: str,
    run_id: str | None,
    node_hooks: NodeLifecycleHooks | None,
    outer_sink: NodeEventCallback | None,
) -> NodeEventCallback | None:
    """Observe translated root subgraph events to write one mount-node receipt."""
    if node_hooks is None and outer_sink is None:
        return None
    scene_id = node_scene_id(workflow_id, node.id)
    hook_ctx = NodeHookContext(
        run_id=run_id,
        workflow_id=workflow_id,
        node_id=node.id,
        node_type="subgraph",
        title=node.display_name(),
        scene_id=scene_id,
        inputs={},
    )
    finished = False

    async def sink(event: dict[str, Any]) -> None:
        nonlocal finished
        if outer_sink is not None:
            await outer_sink(event)
        kind = event.get("kind")
        if node_hooks is None or finished or kind not in ("node.completed", "node.failed"):
            return
        finished = True
        if kind == "node.completed":
            outcome = NodeOutcome(outcome="success", output=event.get("output") if isinstance(event.get("output"), Mapping) else None)
        else:
            outcome = NodeOutcome(outcome="failure", error=str(event.get("error") or "子流程执行失败"))
        await _safe_after_hook(node_hooks, hook_ctx, outcome, enabled=True)

    return sink


def _subgraph_boundary_ids(ir: WorkflowIR) -> tuple[str, str]:
    """Reserve non-colliding internal adapter and exit node ids."""
    return _unique_internal_id(ir, "__subgraph_input__"), _unique_internal_id(ir, "__subgraph_output__")


def compile_workflow(
    ir_input: WorkflowIR | Mapping[str, Any],
    *,
    agent_registry: AgentRegistry | None = None,
    tool_registry: ToolRegistry | None = None,
    approver_registry: ApproverRoleRegistry | None = None,
    checkpointer: BaseCheckpointSaver | bool | None = None,
    on_node_event: NodeEventCallback | None = None,
    subgraph_versions: Mapping[str, Mapping[int, Mapping[str, Any]]] | None = None,
    version_lookup: VersionLookup | None = None,
    check_deprecated: bool = True,
    node_hooks: NodeLifecycleHooks | None = None,
    run_id: str | None = None,
    agent_pin_runner: AgentPinRunner | None = None,
    _subgraph_context: Mapping[str, Any] | None = None,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Validate and compile Workflow IR into a checkpointer-backed StateGraph.

    Args:
        ir_input: `WorkflowIR` or mapping of the flat DAG.
        agent_registry: Pre-registered agent templates for `agent` nodes.
        tool_registry: Whitelist-registered business tools for `tool` nodes.
        approver_registry: Optional approver role registry for validation.
        checkpointer: Root checkpointer (defaults to `MemorySaver`); `False` is also
            accepted. Mounted subgraphs always compile with `checkpointer=None` so
            they inherit the outer checkpointer (LangGraph 1.3.6 measured: passing
            `False` disables checkpoint inheritance and re-runs pre-interrupt nodes).
        on_node_event: Optional async callback receiving node lifecycle events.
        subgraph_versions: Preloaded `{workflow_id: {pin_version: version_item}}`.
        version_lookup: Optional synchronous lookup for additional pin snapshots.
        check_deprecated: Reject deprecated pin versions on new compile (False on resume).
        node_hooks: Optional cross-track node lifecycle hooks (`before_node`
            injects scene playbook into model agent nodes; `after_node` writes
            scene receipts and event extras). Defaults to None (disabled).
        run_id: Optional platform run ID passed to `node_hooks` for receipt keys.
        agent_pin_runner: Optional callback executing `agent_pin` source nodes.

    Returns:
        Compiled LangGraph `StateGraph` ready for `ainvoke`/`astream`.

    Raises:
        WorkflowIRValidationError: If IR or pinned subgraph closure fails validation.
    """
    agents = agent_registry or default_agent_registry()
    tools = tool_registry or default_tool_registry()
    has_subgraph = any(
        isinstance(n, Mapping) and n.get("type") == "subgraph"
        for n in (ir_input.nodes if isinstance(ir_input, WorkflowIR) else ir_input.get("nodes", []))
    )
    effective_versions: Mapping[str, Mapping[int, Mapping[str, Any]]] | None = subgraph_versions
    if effective_versions is None and version_lookup is None and has_subgraph:
        effective_versions = {}
    report = validate_workflow(
        ir_input,
        agent_registry=agents,
        tool_registry=tools,
        approver_registry=approver_registry,
        subgraph_versions=effective_versions,
        version_lookup=version_lookup,
        check_deprecated=check_deprecated,
    )
    if not report.valid:
        raise WorkflowIRValidationError(report)
    ir = ir_input if isinstance(ir_input, WorkflowIR) else WorkflowIR.model_validate(dict(ir_input))
    start_node = next(node for node in ir.nodes if node.type == "start")
    snapshots = _copy_snapshot_map(subgraph_versions)

    approval_mappings = _approval_payload_mappings(ir, agents, tools)
    builder: Any = (
        StateGraph(cast("Any", WorkflowState), output_schema=cast("Any", _SubgraphOutputState))
        if _subgraph_context is not None
        else StateGraph(cast("Any", WorkflowState))
    )
    for node in ir.nodes:
        if node.type == "subgraph":
            mount_context = _child_context_for_mount(
                node, ir, _subgraph_context, str(node.config["target_workflow_id"]), int(node.config["target_version"])
            )
            mount_sink = _wrap_mount_receipt_sink(
                node,
                workflow_id=ir.workflow_id,
                run_id=run_id,
                node_hooks=node_hooks,
                outer_sink=on_node_event,
            )
            child_graph = _compile_subgraph_mount(
                node,
                agents=agents,
                tools=tools,
                approver_registry=approver_registry,
                on_node_event=mount_sink,
                context=mount_context,
                snapshots=snapshots,
                version_lookup=version_lookup,
                check_deprecated=check_deprecated,
                node_hooks=node_hooks,
                run_id=run_id,
                agent_pin_runner=agent_pin_runner,
            )
            builder.add_node(node.id, child_graph)
            continue
        node_event_sink = _wrap_child_event_sink(node, _subgraph_context, on_node_event) if _subgraph_context is not None else on_node_event
        runner = _wrap_node(
            node,
            start_id=start_node.id,
            agents=agents,
            tools=tools,
            on_event=node_event_sink,
            approval_mapping=approval_mappings.get(node.id),
            subgraph_context=_subgraph_context,
            node_hooks=node_hooks,
            run_id=run_id,
            workflow_id=ir.workflow_id,
            agent_pin_runner=agent_pin_runner,
        )
        builder.add_node(node.id, runner)
    if _subgraph_context is not None:
        adapter_id, exit_id = _subgraph_boundary_ids(ir)
        child_schema = _subgraph_context.get("child_input_schema")
        schema_map = child_schema if isinstance(child_schema, Mapping) else {}
        builder.add_node(adapter_id, _make_subgraph_adapter(_subgraph_context, schema_map))
        builder.add_node(exit_id, _make_subgraph_exit(_subgraph_context))
        builder.add_edge(START, adapter_id)
        _wire_graph_edges(builder, ir, start_node.id, start_source=adapter_id, end_target=exit_id)
        builder.add_edge(exit_id, END)
        return builder.compile(checkpointer=None)
    _wire_graph_edges(builder, ir, start_node.id)
    return builder.compile(checkpointer=checkpointer if checkpointer is not None else MemorySaver())


def _wire_graph_edges(
    builder: StateGraph,
    ir: WorkflowIR,
    start_id: str,
    *,
    start_source: str = START,
    end_target: str = END,
) -> None:
    """Wire static edges, conditional routers, and parallel join barriers."""
    nodes_by_id = {node.id: node for node in ir.nodes}
    builder.add_edge(start_source, start_id)
    for edge in ir.edges:
        source_type = nodes_by_id[edge.source].type if edge.source in nodes_by_id else ""
        target_type = nodes_by_id[edge.target].type if edge.target in nodes_by_id else ""
        if source_type not in ("condition", "approval", "parallel_fork") and target_type != "parallel_join":
            builder.add_edge(edge.source, edge.target)
    for node in ir.nodes:
        if node.type == "condition":
            _add_condition_router(builder, node, ir.edges)
        elif node.type == "approval":
            _add_approval_router(builder, node, ir.edges)
        elif node.type == "parallel_fork":
            _add_parallel_fork_router(builder, node, ir.edges)
        elif node.type == "parallel_join":
            _add_parallel_join_barrier(builder, node, ir.edges)
        if node.type == "end":
            builder.add_edge(node.id, end_target)
