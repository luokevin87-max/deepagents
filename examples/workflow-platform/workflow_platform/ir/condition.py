"""Condition branch DSL: validation, edge handle checks, and pure routing."""

from __future__ import annotations

import operator
import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from typing_extensions import TypeIs

from workflow_platform.ir.schema import IRNode
from workflow_platform.ir.values import resolve_flow_value

if TYPE_CHECKING:
    from workflow_platform.ir.schema import IREdge, WorkflowIR

DEFAULT_HANDLE = "default"
"""Implicit fallback handle evaluated after all configured branches."""

CONDITION_HANDLE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
CONDITION_OPS = frozenset({"eq", "neq", "gt", "gte", "lt", "lte", "in", "contains", "is_empty", "not_empty"})
UNARY_OPS = frozenset({"is_empty", "not_empty"})
COMBINATORS = frozenset({"and", "or"})
MAX_BRANCHES = 20

IssueAdder = Callable[..., None]
ValueChecker = Callable[[IRNode, object, str, list[str]], None]
_LabelFn = Callable[[str], str]


def _is_number(value: object) -> TypeIs[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_empty(value: object) -> bool:
    return value is None or value in ("", [], {})


def _compare_order(left: object, op: str, right: object) -> bool:
    func = {"gt": operator.gt, "gte": operator.ge, "lt": operator.lt, "lte": operator.le}[op]
    if _is_number(left) and _is_number(right):
        return bool(func(float(left), float(right)))
    if isinstance(left, str) and isinstance(right, str):
        return bool(func(left, right))
    msg = f"条件比较运算符「{op}」要求两侧同为数字或同为字符串"
    raise ValueError(msg)


def _compare_in(left: object, right: object) -> bool:
    if isinstance(right, (str, list, tuple, set, dict)):
        try:
            return str(left) in right if isinstance(right, str) else left in right
        except TypeError as exc:
            msg = "条件运算符「in」的左侧值与右侧列表元素类型不匹配"
            raise ValueError(msg) from exc
    msg = "条件运算符「in」的右侧必须是列表或字符串"
    raise ValueError(msg)


def _compare_contains(left: object, right: object) -> bool:
    if isinstance(left, (str, list, tuple, set, dict)):
        try:
            return str(right) in left if isinstance(left, str) else right in left
        except TypeError as exc:
            msg = "条件运算符「contains」的右侧值与左侧列表元素类型不匹配"
            raise ValueError(msg) from exc
    msg = "条件运算符「contains」的左侧必须是列表或字符串"
    raise ValueError(msg)


def _compare(left: object, op: str, right: object) -> bool:
    if op in UNARY_OPS:
        return _is_empty(left) if op == "is_empty" else not _is_empty(left)
    if op == "eq":
        return float(left) == float(right) if _is_number(left) and _is_number(right) else left == right
    if op == "neq":
        return float(left) != float(right) if _is_number(left) and _is_number(right) else left != right
    if op in {"gt", "gte", "lt", "lte"}:
        return _compare_order(left, op, right)
    if op == "in":
        return _compare_in(left, right)
    return _compare_contains(left, right)


def evaluate_condition_rule(conditions: list[Mapping[str, Any]], combinator: str, state: Mapping[str, Any], start_id: str) -> bool:
    """Evaluate one condition branch against current run state without code exec."""
    results: list[bool] = []
    for item in conditions:
        op = str(item.get("op") or "")
        left = resolve_flow_value(item.get("left") or {}, state, start_id)
        right = None if op in UNARY_OPS else resolve_flow_value(item.get("right") or {}, state, start_id)
        results.append(_compare(left, op, right))
    if not results:
        return False
    return all(results) if combinator == "and" else any(results)


def choose_branch_handle(node: IRNode, state: Mapping[str, Any], start_id: str) -> str:
    """Return the first matching branch handle, or `default` when none match."""
    branches = node.config.get("branches")
    if isinstance(branches, list):
        for branch in branches:
            if not isinstance(branch, Mapping):
                continue
            conditions = branch.get("conditions")
            combinator = str(branch.get("combinator") or "and")
            if not isinstance(conditions, list):
                continue
            if evaluate_condition_rule(conditions, combinator, state, start_id):
                return str(branch.get("handle") or DEFAULT_HANDLE)
    return DEFAULT_HANDLE


def _validate_branch_row(
    node: IRNode,
    row: object,
    row_path: str,
    *,
    check_value: ValueChecker,
    add_issue: IssueAdder,
) -> None:
    if not isinstance(row, Mapping):
        add_issue("condition_row_invalid", f"条件分支节点「{node.display_name()}」的 {row_path} 必须是对象", node_id=node.id, field_path=row_path)
        return
    op = row.get("op")
    if op not in CONDITION_OPS:
        add_issue(
            "condition_op_invalid",
            f"条件分支节点「{node.display_name()}」的 {row_path}.op 不支持运算符「{op}」",
            node_id=node.id,
            field_path=f"{row_path}.op",
        )
    check_value(node, row.get("left"), f"{row_path}.left", [])
    if op not in UNARY_OPS:
        check_value(node, row.get("right"), f"{row_path}.right", [])


def _validate_branch(
    node: IRNode,
    branch: object,
    index: int,
    seen_handles: set[str],
    *,
    check_value: ValueChecker,
    add_issue: IssueAdder,
) -> None:
    prefix = f"config.branches[{index}]"
    name = node.display_name()
    if not isinstance(branch, Mapping):
        add_issue("condition_branch_invalid", f"条件分支节点「{name}」的 {prefix} 必须是对象", node_id=node.id, field_path=prefix)
        return
    handle = branch.get("handle")
    if not isinstance(handle, str) or not CONDITION_HANDLE_RE.fullmatch(handle) or handle == DEFAULT_HANDLE:
        add_issue(
            "condition_handle_invalid",
            f"条件分支节点「{name}」的分支 {prefix}.handle 必须是非 default 的英文标识",
            node_id=node.id,
            field_path=f"{prefix}.handle",
        )
    elif handle in seen_handles:
        add_issue("condition_duplicate_handle", f"条件分支节点「{name}」的分支标识「{handle}」重复", node_id=node.id, field_path=f"{prefix}.handle")
    else:
        seen_handles.add(handle)
    if branch.get("combinator", "and") not in COMBINATORS:
        add_issue(
            "condition_combinator_invalid",
            f"条件分支节点「{name}」的 {prefix}.combinator 仅支持 and 或 or",
            node_id=node.id,
            field_path=f"{prefix}.combinator",
        )
    conditions = branch.get("conditions")
    if not isinstance(conditions, list) or not conditions:
        add_issue("condition_rows_invalid", f"条件分支「{handle}」至少要配置一行比较条件", node_id=node.id, field_path=f"{prefix}.conditions")
        return
    for row_index, row in enumerate(conditions):
        _validate_branch_row(node, row, f"{prefix}.conditions[{row_index}]", check_value=check_value, add_issue=add_issue)


def validate_condition_node(
    node: IRNode,
    *,
    check_value: ValueChecker,
    add_issue: IssueAdder,
    label: _LabelFn,
) -> None:
    """Validate `condition.branches` config, bound values, and handle uniqueness."""
    del label
    branches = node.config.get("branches")
    if not isinstance(branches, list) or not branches:
        add_issue(
            "condition_branches_invalid",
            f"条件分支节点「{node.display_name()}」至少要配置一个条件分支,并保留'其他情况'默认分支",
            node_id=node.id,
            field_path="config.branches",
            suggestion_zh="添加一个条件行,指定上游变量、比较运算符与目标值",
        )
        return
    if len(branches) > MAX_BRANCHES:
        add_issue(
            "condition_branches_too_many",
            f"条件分支节点「{node.display_name()}」最多支持 {MAX_BRANCHES} 个条件分支",
            node_id=node.id,
            field_path="config.branches",
        )
    handle_seen: set[str] = set()
    for index, branch in enumerate(branches):
        _validate_branch(node, branch, index, handle_seen, check_value=check_value, add_issue=add_issue)


def _check_condition_edge(
    edge: IREdge,
    nodes: Mapping[str, IRNode],
    by_source: dict[str, list[str]],
    seen_edges: set[tuple[str, str, str]],
    *,
    add_issue: IssueAdder,
    label: _LabelFn,
) -> None:
    handle = edge.source_handle
    source_node = nodes[edge.source]
    if source_node.type == "condition":
        if not isinstance(handle, str) or not handle:
            add_issue(
                "condition_handle_required",
                f"条件分支节点「{label(edge.source)}」的所有连线都必须从命名分支端口出发,不允许静态边绕开端口",
                node_id=edge.source,
                field_path="edges",
            )
            return
        by_source[edge.source].append(handle)
    elif handle is not None and source_node.type not in ("approval", "parallel_fork"):
        add_issue(
            "unexpected_source_handle", f"普通节点「{label(edge.source)}」的连线不能带分支端口「{handle}」", node_id=edge.source, field_path="edges"
        )
    key = (edge.source, edge.target, handle or "")
    if key in seen_edges:
        add_issue("duplicate_edge", f"节点「{label(edge.source)}」到「{label(edge.target)}」存在重复连线", node_id=edge.source, field_path="edges")
    seen_edges.add(key)


def _check_condition_handles(node: IRNode, handles: list[str], *, add_issue: IssueAdder, label: _LabelFn) -> None:
    raw_branches = node.config.get("branches")
    branch_list = raw_branches if isinstance(raw_branches, list) else []
    declared = {str(b.get("handle")) for b in branch_list if isinstance(b, Mapping) and isinstance(b.get("handle"), str)}
    if DEFAULT_HANDLE not in handles:
        add_issue(
            "condition_default_missing",
            f"条件分支节点「{label(node.id)}」还缺少'其他情况'默认分支,流程遇到不满足条件的单据会无路可走",
            node_id=node.id,
            field_path="edges",
            suggestion_zh="从「其他情况」(default)端口连一条线到下游节点或结束节点",
        )
    for handle in sorted(set(handles)):
        if handle != DEFAULT_HANDLE and handle not in declared:
            add_issue(
                "condition_unknown_handle",
                f"条件分支节点「{label(node.id)}」存在未在分支配置中声明的端口「{handle}」",
                node_id=node.id,
                field_path="config.branches",
            )
        if handles.count(handle) > 1:
            add_issue(
                "condition_duplicate_handle",
                f"条件分支节点「{label(node.id)}」的端口「{handle}」连接了多条出边,每个分支端口只能连一个下游",
                node_id=node.id,
                field_path="edges",
            )
    for handle in sorted(declared - set(handles)):
        add_issue(
            "condition_branch_unconnected",
            f"条件分支节点「{label(node.id)}」的分支「{handle}」还没有连到下游节点",
            node_id=node.id,
            field_path="edges",
        )


def validate_condition_edges(ir: WorkflowIR, *, add_issue: IssueAdder, label: _LabelFn) -> None:
    """Validate handle semantics on every edge of the flat DAG."""
    by_source: dict[str, list[str]] = {node.id: [] for node in ir.nodes}
    nodes = {node.id: node for node in ir.nodes}
    seen_edges: set[tuple[str, str, str]] = set()
    for edge in ir.edges:
        if edge.source in nodes and edge.target in nodes:
            _check_condition_edge(edge, nodes, by_source, seen_edges, add_issue=add_issue, label=label)
    for node in ir.nodes:
        if node.type == "condition":
            _check_condition_handles(node, by_source.get(node.id, []), add_issue=add_issue, label=label)
