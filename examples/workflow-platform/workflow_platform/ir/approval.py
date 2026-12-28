"""Approval multi-port node contract: config/edge validation and payload mapping."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from workflow_platform.ir.dominator import dominator_upstream
from workflow_platform.ir.topology import reachable_nodes, topological_order
from workflow_platform.ir.values import resolve_ref
from workflow_platform.registry import (
    ApproverRoleRegistry,
    default_agent_registry,
    default_approver_registry,
    default_tool_registry,
)

if TYPE_CHECKING:
    from workflow_platform.ir.schema import IRNode, WorkflowIR
    from workflow_platform.registry import AgentRegistry, ToolRegistry

APPROVE_HANDLE = "approve"
REJECT_HANDLE = "reject"
APPROVAL_HANDLES = (APPROVE_HANDLE, REJECT_HANDLE)
DEFAULT_APPROVER_ROLE = "finance_lead"
APPROVAL_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "title": "审批决策"},
        "comment": {"type": "string", "title": "审批意见"},
    },
}

IssueAdder = Callable[..., None]
LabelFn = Callable[[str], str]


def _schema_props(
    ir: WorkflowIR,
    node_id: str,
    by_id: Mapping[str, IRNode],
    agents: AgentRegistry,
    tools: ToolRegistry,
) -> Mapping[str, Any]:
    node = by_id[node_id]
    schema: dict[str, Any] | None
    if node_id == next((n.id for n in ir.nodes if n.type == "start"), ""):
        schema = ir.input_schema
    elif node.output_schema is not None:
        schema = node.output_schema
    elif node.type == "approval":
        schema = APPROVAL_OUTPUT_SCHEMA
    elif node.type == "agent":
        tpl = agents.get(str(node.config.get("agent_ref") or ""))
        schema = tpl.output_schema if tpl else None
    elif node.type == "tool":
        tool = tools.get(str(node.config.get("tool_id") or ""))
        schema = tool.output_schema if tool else None
    else:
        schema = None
    props = (schema or {}).get("properties")
    return props if isinstance(props, Mapping) else {}


def _ordered_upstream(
    ir: WorkflowIR,
    node_id: str,
    dominators: Mapping[str, set[str]],
) -> list[str]:
    node_ids = [n.id for n in ir.nodes]
    in_edges: dict[str, list[str]] = {nid: [] for nid in node_ids}
    out_edges: dict[str, list[str]] = {nid: [] for nid in node_ids}
    for edge in ir.edges:
        if edge.source in out_edges and edge.target in in_edges:
            out_edges[edge.source].append(edge.target)
            in_edges[edge.target].append(edge.source)
    order = topological_order(out_edges, in_edges, node_ids) or node_ids
    allowed = dominator_upstream(dict(dominators), node_id)
    return [nid for nid in order if nid in allowed]


def build_payload_mapping(
    ir: WorkflowIR,
    node: IRNode,
    dominators: Mapping[str, set[str]],
    *,
    agent_registry: AgentRegistry,
    tool_registry: ToolRegistry,
) -> dict[str, list[str]]:
    """Map declared `payload_fields` strings to `[upstream_node_id, field]` refs.

    Supports plain field names (`"amount"`, resolved to the nearest dominator
    upstream provider) and qualified names (`"extract_invoice.amount"`).
    """
    raw_fields = node.config.get("payload_fields")
    fields = [item for item in raw_fields if isinstance(item, str)] if isinstance(raw_fields, list) else []
    by_id = {n.id: n for n in ir.nodes}
    pairs: list[tuple[str, str]] = []
    for upstream_id in _ordered_upstream(ir, node.id, dominators):
        pairs.extend((upstream_id, str(field_name)) for field_name in _schema_props(ir, upstream_id, by_id, agent_registry, tool_registry))
    mapping: dict[str, list[str]] = {}
    for item in fields:
        if "." in item:
            nid, fname = item.split(".", 1)
            if (nid, fname) in pairs:
                mapping[item] = [nid, fname]
            continue
        matches = [(nid, fname) for nid, fname in pairs if fname == item]
        if matches:
            chosen = matches[-1]
            mapping[item] = [chosen[0], chosen[1]]
    return mapping


def build_payload_for_node(
    payload_mapping: Mapping[str, list[str]],
    state: Mapping[str, Any],
    start_id: str,
) -> dict[str, Any]:
    """Resolve mapped payload fields against graph state without extra keys."""
    return {key: resolve_ref(list(ref), state, start_id) for key, ref in payload_mapping.items()}


def _validate_approval_config(
    node: IRNode,
    ir: WorkflowIR,
    dominators: Mapping[str, set[str]],
    add_issue: IssueAdder,
    approvers: ApproverRoleRegistry,
    agents: AgentRegistry,
    tools: ToolRegistry,
) -> None:
    role = node.config.get("approver_role")
    if not isinstance(role, str) or not role.strip():
        add_issue(
            "approval_role_required",
            f"审批节点「{node.display_name()}」({node.id}) 必须指定审批角色 approver_role",
            node_id=node.id,
            field_path="config.approver_role",
            suggestion_zh="选择财务主管 finance_lead 或其他已配置的审批角色",
        )
    else:
        users = approvers.approvers_for(role.strip())
        if not users:
            add_issue(
                "approval_role_unknown",
                f"审批节点「{node.display_name()}」({node.id}) 的审批角色「{role}」未注册或角色下无可审批人",
                node_id=node.id,
                field_path="config.approver_role",
                suggestion_zh="改用已有可审批人的角色,或在角色注册表中为该角色配置审批人",
            )
    raw_fields = node.config.get("payload_fields", [])
    if not isinstance(raw_fields, list) or any(not isinstance(f, str) or not f.strip() for f in raw_fields):
        add_issue(
            "approval_payload_fields_invalid",
            f"审批节点「{node.display_name()}」({node.id}) 的 payload_fields 必须是非空字符串组成的列表",
            node_id=node.id,
            field_path="config.payload_fields",
        )
    else:
        mapping = build_payload_mapping(ir, node, dominators, agent_registry=agents, tool_registry=tools)
        missing = [item for item in raw_fields if item not in mapping]
        if missing:
            add_issue(
                "approval_payload_field_not_upstream",
                f"审批节点「{node.display_name()}」({node.id}) 的展示字段「{'、'.join(missing)}」不在支配上游可用变量目录中",
                node_id=node.id,
                field_path="config.payload_fields",
                suggestion_zh="只勾选变量目录里必经支配上游提供的字段,或调整连线顺序",
            )
    decisions = node.config.get("allowed_decisions", list(APPROVAL_HANDLES))
    if not isinstance(decisions, list) or not decisions or any(d not in APPROVAL_HANDLES for d in decisions):
        add_issue(
            "approval_decisions_invalid",
            f"审批节点「{node.display_name()}」({node.id}) 的 allowed_decisions 只能是 approve/reject 的非空子集",
            node_id=node.id,
            field_path="config.allowed_decisions",
        )
    timeout_hours = node.config.get("timeout_hours")
    if timeout_hours is not None and (isinstance(timeout_hours, bool) or not isinstance(timeout_hours, (int, float)) or timeout_hours <= 0):
        add_issue(
            "approval_timeout_invalid",
            f"审批节点「{node.display_name()}」({node.id}) 的 timeout_hours 必须是大于 0 的数字",
            node_id=node.id,
            field_path="config.timeout_hours",
        )


def _check_handle_counts(node_id: str, handles: list[str], add_issue: IssueAdder, label: LabelFn) -> None:
    for handle in APPROVAL_HANDLES:
        count = handles.count(handle)
        if count == 0:
            add_issue(
                "approval_handle_missing",
                f"审批节点「{label(node_id)}」({node_id}) 缺少 {handle} 端口出边,approve 和 reject 两个端口都必须各连一条线",
                node_id=node_id,
                field_path="edges",
            )
        elif count > 1:
            add_issue(
                "approval_duplicate_handle",
                f"审批节点「{label(node_id)}」({node_id}) 的 {handle} 端口连接了多条出边,每个端口只能连一条",
                node_id=node_id,
                field_path="edges",
            )


def _validate_approval_edges(ir: WorkflowIR, add_issue: IssueAdder, label: LabelFn) -> None:
    by_source: dict[str, list[str]] = {n.id: [] for n in ir.nodes if n.type == "approval"}
    node_ids = {n.id for n in ir.nodes}
    adjacency: dict[str, list[str]] = {n.id: [] for n in ir.nodes}
    for edge in ir.edges:
        if edge.source in adjacency:
            adjacency[edge.source].append(edge.target)
    for edge in ir.edges:
        if edge.source not in by_source or edge.target not in node_ids:
            continue
        handle = edge.source_handle
        if not isinstance(handle, str) or not handle:
            add_issue(
                "approval_handle_required",
                f"审批节点「{label(edge.source)}」({edge.source}) 不允许静态无名出边,必须从 approve/reject 端口连线",
                node_id=edge.source,
                field_path="edges",
            )
            continue
        by_source[edge.source].append(handle)
        if handle not in APPROVAL_HANDLES:
            add_issue(
                "approval_handle_unknown",
                f"审批节点「{label(edge.source)}」({edge.source}) 的端口「{handle}」非法,仅允许 approve 或 reject",
                node_id=edge.source,
                field_path="edges",
            )
        if handle == REJECT_HANDLE and edge.source in reachable_nodes(adjacency, edge.target):
            add_issue(
                "approval_reject_cycle",
                f"审批驳回线不能连回上游形成死循环:审批节点「{label(edge.source)}」({edge.source}) 的 reject 端口请连到驳回结束/通知节点",
                node_id=edge.source,
                field_path="edges",
                suggestion_zh="断开驳回到上游的回边,让 reject 指向驳回通知或结束节点",
            )
    for node_id, handles in by_source.items():
        _check_handle_counts(node_id, handles, add_issue, label)


def validate_approvals(
    ir: WorkflowIR,
    *,
    dominators: Mapping[str, set[str]],
    add_issue: IssueAdder,
    label: LabelFn,
    approver_registry: ApproverRoleRegistry | None = None,
    agent_registry: AgentRegistry | None = None,
    tool_registry: ToolRegistry | None = None,
) -> None:
    """Validate all approval nodes, handles, role assignees, and payload scope."""
    approval_nodes = [n for n in ir.nodes if n.type == "approval"]
    if not approval_nodes:
        return
    agents = agent_registry or default_agent_registry()
    tools = tool_registry or default_tool_registry()
    approvers = approver_registry or default_approver_registry()
    _validate_approval_edges(ir, add_issue, label)
    for node in approval_nodes:
        _validate_approval_config(node, ir, dominators, add_issue, approvers, agents, tools)
