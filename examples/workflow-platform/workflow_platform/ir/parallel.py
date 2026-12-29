"""Parallel `parallel_fork` / `parallel_join` topology validation and variable scope.

Uses DAG post-dominance and reachability algorithms (no string heuristics):
a fork's join must be its immediate post-dominator, every branch path must pass
through that join, branch regions cannot overlap or be entered/left externally,
and two forks may not merge into one shared join.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from workflow_platform.ir.topology import topological_order

if TYPE_CHECKING:
    from workflow_platform.ir.schema import IREdge, IRNode, WorkflowIR

FORK_HANDLE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
MIN_BRANCHES = 2
DEFAULT_FORK_HANDLES = ("branch_1", "branch_2")
DEFAULT_JOIN_HANDLES = ("in_1", "in_2")

IssueAdder = Callable[..., None]
LabelFn = Callable[[str], str]


@dataclass(frozen=True)
class ParallelRegion:
    """One fork's branch region ending at its immediate post-dominator join."""

    fork_id: str
    join_id: str
    branch_entries: tuple[str, ...]
    region_nodes: frozenset[str]
    guaranteed_nodes: frozenset[str]


def _adjacency(ir: WorkflowIR) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    ids = {n.id for n in ir.nodes}
    out_edges: dict[str, list[str]] = {n.id: [] for n in ir.nodes}
    in_edges: dict[str, list[str]] = {n.id: [] for n in ir.nodes}
    for edge in ir.edges:
        if edge.source in ids and edge.target in ids:
            out_edges[edge.source].append(edge.target)
            in_edges[edge.target].append(edge.source)
    return out_edges, in_edges


def _can_reach_avoiding(out_edges: Mapping[str, list[str]], start_id: str, target_id: str, blocked_id: str | None = None) -> bool:
    if blocked_id == start_id:
        return False
    queue = [start_id]
    seen = {start_id}
    while queue:
        current = queue.pop(0)
        for child in out_edges.get(current, []):
            if child == blocked_id or child in seen:
                continue
            if child == target_id:
                return True
            seen.add(child)
            queue.append(child)
    return False


def _post_dominates(out_edges: Mapping[str, list[str]], exit_ids: set[str], src: str, cand: str) -> bool:
    if src == cand:
        return True
    avoided = _reachable_avoiding(out_edges, src, cand)
    if avoided & exit_ids:
        return False
    return _can_reach_avoiding(out_edges, src, cand)


def _reachable_avoiding(out_edges: Mapping[str, list[str]], start_id: str, blocked_id: str) -> set[str]:
    reached = {start_id}
    queue = [start_id]
    while queue:
        current = queue.pop(0)
        for child in out_edges.get(current, []):
            if child != blocked_id and child not in reached:
                reached.add(child)
                queue.append(child)
    return reached


def immediate_post_dominator(out_edges: Mapping[str, list[str]], exit_ids: set[str], node_id: str) -> str | None:
    """Return the closest post-dominator of `node_id` in a DAG, or `None`."""
    if node_id in exit_ids:
        return None
    strict = sorted(c for c in out_edges if c != node_id and _post_dominates(out_edges, exit_ids, node_id, c))
    for candidate in strict:
        if all(other == candidate or _can_reach_avoiding(out_edges, candidate, other) for other in strict):
            return candidate
    return strict[0] if strict else None


def _branch_region(out_edges: Mapping[str, list[str]], fork_id: str, join_id: str, entries: tuple[str, ...]) -> set[str]:
    region: set[str] = set()
    queue = [t for t in entries if t not in (fork_id, join_id)]
    while queue:
        current = queue.pop(0)
        if current in region or current in (fork_id, join_id):
            continue
        region.add(current)
        queue.extend(out_edges.get(current, []))
    return region


def _guaranteed_nodes(out_edges: Mapping[str, list[str]], join_id: str, entries: tuple[str, ...], region: set[str]) -> set[str]:
    guaranteed: set[str] = set()
    for node_id in region:
        reaching = [entry for entry in entries if entry == node_id or _can_reach_avoiding(out_edges, entry, node_id)]
        if reaching and all(not _can_reach_avoiding(out_edges, entry, join_id, blocked_id=node_id) for entry in reaching):
            guaranteed.add(node_id)
    return guaranteed


def discover_parallel_regions(ir: WorkflowIR) -> dict[str, ParallelRegion]:
    """Discover fork -> (immediate post-dominator join, branch region) pairs on a DAG."""
    node_ids = [n.id for n in ir.nodes]
    by_id = {n.id: n for n in ir.nodes}
    out_edges, in_edges = _adjacency(ir)
    if topological_order(out_edges, in_edges, node_ids) is None:
        return {}
    exit_ids = {nid for nid in node_ids if by_id[nid].type == "end" or not out_edges[nid]}
    regions: dict[str, ParallelRegion] = {}
    for node in ir.nodes:
        if node.type != "parallel_fork":
            continue
        join_id = immediate_post_dominator(out_edges, exit_ids, node.id)
        if join_id is None or by_id[join_id].type != "parallel_join":
            continue
        entries = tuple(dict.fromkeys(edge.target for edge in ir.edges if edge.source == node.id and edge.target in by_id))
        region_nodes = _branch_region(out_edges, node.id, join_id, entries)
        guaranteed = _guaranteed_nodes(out_edges, join_id, entries, region_nodes)
        regions[node.id] = ParallelRegion(
            fork_id=node.id,
            join_id=join_id,
            branch_entries=entries,
            region_nodes=frozenset(region_nodes),
            guaranteed_nodes=frozenset(guaranteed),
        )
    return regions


def parallel_extra_ref_scope(ir: WorkflowIR, dominators: Mapping[str, set[str]]) -> dict[str, set[str]]:
    """Return post-join nodes' extra allowed branch outputs (nodes guaranteed to run).

    Inside a parallel branch (before its join), no extra outputs are allowed: only
    strict dominators apply. Downstream of a fork's join, outputs of branch nodes
    that every path through that branch must execute are safe to reference.
    """
    extra: dict[str, set[str]] = {n.id: set() for n in ir.nodes}
    for region in discover_parallel_regions(ir).values():
        for node in ir.nodes:
            if node.id in (region.fork_id, region.join_id) or node.id in region.region_nodes:
                continue
            if region.join_id in dominators.get(node.id, set()):
                extra[node.id].update(region.guaranteed_nodes - {node.id})
    return extra


def _check_fork_handles(fork: IRNode, fork_edges: list[IREdge], add_issue: IssueAdder) -> None:
    name = f"{fork.display_name()}({fork.id})"
    handles = [e.source_handle for e in fork_edges]
    if any(not isinstance(h, str) or not FORK_HANDLE_RE.fullmatch(h) for h in handles):
        add_issue(
            "parallel_fork_handle_required",
            f"并行开始节点「{name}」的所有出边都必须从命名分支端口(如 branch_1、branch_2)出发",
            node_id=fork.id,
            field_path="edges",
        )
    valid_handles = [h for h in handles if isinstance(h, str) and h]
    if len(set(valid_handles)) < len(valid_handles):
        add_issue(
            "parallel_fork_duplicate_handle",
            f"并行开始节点「{name}」的分支端口 handle 不能重复,每个分支端口只能连一条线",
            node_id=fork.id,
            field_path="edges",
        )


def _check_fork_ports_and_targets(
    fork: IRNode,
    fork_edges: list[IREdge],
    by_id: Mapping[str, IRNode],
    *,
    add_issue: IssueAdder,
    label: LabelFn,
) -> None:
    name = f"{fork.display_name()}({fork.id})"
    if len(fork_edges) < MIN_BRANCHES:
        add_issue(
            "parallel_fork_out_degree",
            f"并行开始节点「{name}」至少需要连接 2 条分支(当前 {len(fork_edges)} 条),才能并行执行",
            node_id=fork.id,
            field_path="edges",
        )
    targets = [e.target for e in fork_edges]
    if len(set(targets)) < len(targets):
        add_issue(
            "parallel_fork_duplicate_target",
            f"并行开始节点「{name}」的多条分支不能连向同一个首节点,每个分支必须从不同节点出发",
            node_id=fork.id,
            field_path="edges",
        )
    _check_fork_handles(fork, fork_edges, add_issue)
    for target_id in sorted(set(targets)):
        target = by_id.get(target_id)
        if target is not None and target.type in ("end", "parallel_join", "parallel_fork"):
            add_issue(
                "parallel_fork_bypass",
                f"并行开始节点「{name}」的分支不能直接连到「{label(target_id)}」({target.type}),必须经分支节点执行后再汇入并行汇合",
                node_id=fork.id,
                field_path="edges",
            )


def _check_join_in_degree(joins: list[IRNode], in_edges: Mapping[str, list[str]], *, add_issue: IssueAdder) -> None:
    for join in joins:
        preds = set(in_edges.get(join.id, []))
        if len(preds) < MIN_BRANCHES:
            add_issue(
                "parallel_join_in_degree",
                f"并行汇合节点「{join.display_name()}({join.id})」至少需要 2 条来自不同分支的入边(当前 {len(preds)} 个上游)",
                node_id=join.id,
                field_path="edges",
            )


def _check_branch_boundaries(
    region: ParallelRegion,
    by_id: Mapping[str, IRNode],
    out_edges: Mapping[str, list[str]],
    in_edges: Mapping[str, list[str]],
    *,
    add_issue: IssueAdder,
    label: LabelFn,
) -> None:
    region_set = set(region.region_nodes)
    for entry in dict.fromkeys(region.branch_entries):
        if not _can_reach_avoiding(out_edges, entry, region.join_id):
            add_issue(
                "parallel_branch_not_converged",
                f"并行分支首节点「{label(entry)}」无法到达汇合节点「{label(region.join_id)}」,所有分支最终必须到达同一个 parallel_join",
                node_id=entry,
                field_path="edges",
            )
    for node_id in sorted(region_set):
        _check_region_node_boundary(region, node_id, by_id[node_id], out_edges, in_edges, add_issue=add_issue, label=label)


def _check_region_node_boundary(
    region: ParallelRegion,
    node_id: str,
    node: IRNode,
    out_edges: Mapping[str, list[str]],
    in_edges: Mapping[str, list[str]],
    *,
    add_issue: IssueAdder,
    label: LabelFn,
) -> None:
    region_set = set(region.region_nodes)
    if node.type in ("parallel_fork", "parallel_join"):
        add_issue(
            "parallel_nested_region",
            f"并行分支内部节点「{label(node_id)}」不能是嵌套的并行开始/汇合节点(MVP 不支持并行区域嵌套)",
            node_id=node_id,
            field_path="edges",
        )
    external_preds = sorted(p for p in set(in_edges[node_id]) if p not in region_set and p != region.fork_id)
    if external_preds:
        add_issue(
            "parallel_branch_external_entry",
            f"分支内部节点「{label(node_id)}」存在来自并行区域外部的入边({', '.join(label(p) for p in external_preds)}),不能绕过并行开始",
            node_id=node_id,
            field_path="edges",
        )
    external_succs = sorted(v for v in set(out_edges[node_id]) if v not in region_set and v != region.join_id)
    if external_succs:
        add_issue(
            "parallel_branch_external_edge",
            f"分支内部节点「{label(node_id)}」存在绕过并行汇合连向外部节点({', '.join(label(v) for v in external_succs)})的连线",
            node_id=node_id,
            field_path="edges",
        )


def _check_join_predecessors(region: ParallelRegion, in_edges: Mapping[str, list[str]], *, add_issue: IssueAdder, label: LabelFn) -> None:
    region_set = set(region.region_nodes)
    bad_preds = sorted(p for p in set(in_edges.get(region.join_id, [])) if p not in region_set)
    for pred in bad_preds:
        add_issue(
            "parallel_join_external_predecessor",
            f"并行汇合节点「{label(region.join_id)}」的入边「{label(pred)} → {label(region.join_id)}」"
            f"不属于并行开始「{label(region.fork_id)}」的分支内部",
            node_id=region.join_id,
            field_path="edges",
        )
    non_guaranteed = sorted(p for p in set(in_edges.get(region.join_id, [])) if p in region_set and p not in region.guaranteed_nodes)
    for pred in non_guaranteed:
        add_issue(
            "parallel_join_conditional_predecessor",
            f"并行汇合节点「{label(region.join_id)}」的直接上游「{label(pred)}」不是所在分支的必经尾部节点,直接连入会导致汇合等待未走到的分支",
            node_id=region.join_id,
            field_path="edges",
            suggestion_zh="在分支内部先用一个公共汇总节点合并互斥分支结果,再连到 parallel_join",
        )


def _check_fork_join_ownership(
    ir: WorkflowIR,
    regions: Mapping[str, ParallelRegion],
    by_id: Mapping[str, IRNode],
    out_edges: Mapping[str, list[str]],
    in_edges: Mapping[str, list[str]],
    *,
    add_issue: IssueAdder,
    label: LabelFn,
) -> None:
    join_owners: dict[str, str] = {}
    checked_joins: set[str] = set()
    for fork in ir.nodes:
        if fork.type != "parallel_fork":
            continue
        region = regions.get(fork.id)
        if region is None:
            add_issue(
                "parallel_fork_missing_join",
                (
                    f"并行开始节点「{label(fork.id)}({fork.id})」的分支未汇聚到同一个直接后支配 parallel_join,"
                    "不能提前连到结束节点或并行区域外的外部节点"
                ),
                node_id=fork.id,
                field_path="edges",
                suggestion_zh="让每个分支内部节点的出边都汇入同一个 parallel_join,再由 parallel_join 连向下游或结束节点",
            )
            continue
        if region.join_id in join_owners and join_owners[region.join_id] != fork.id:
            add_issue(
                "parallel_join_multiple_forks",
                f"并行汇合节点「{label(region.join_id)}」同时被多个并行开始({label(join_owners[region.join_id])}、{label(fork.id)})共用,请使用各自独立的汇合节点",
                node_id=region.join_id,
                field_path="edges",
            )
            continue
        join_owners[region.join_id] = fork.id
        if region.join_id not in checked_joins:
            checked_joins.add(region.join_id)
            _check_join_predecessors(region, in_edges, add_issue=add_issue, label=label)
            _check_branch_boundaries(region, by_id, out_edges, in_edges, add_issue=add_issue, label=label)
    for join in by_id.values():
        if join.type == "parallel_join" and join.id not in join_owners:
            add_issue(
                "parallel_join_no_fork",
                f"并行汇合节点「{label(join.id)}({join.id})」不属于任何一个并行开始的直接后支配汇合,入边必须来自同一个 parallel_fork 的分支",
                node_id=join.id,
                field_path="edges",
            )


def validate_parallels(ir: WorkflowIR, *, add_issue: IssueAdder, label: LabelFn) -> None:
    """Validate all `parallel_fork` and `parallel_join` nodes and their regions.

    Emits Chinese `ValidationIssue` records with `node_id` and `field_path` so the
    canvas can highlight and focus faulty parallel nodes or edges.
    """
    has_parallel = any(n.type in ("parallel_fork", "parallel_join") for n in ir.nodes)
    if not has_parallel:
        return
    by_id = {n.id: n for n in ir.nodes}
    out_edges, in_edges = _adjacency(ir)
    forks = [n for n in ir.nodes if n.type == "parallel_fork"]
    joins = [n for n in ir.nodes if n.type == "parallel_join"]
    edges_by_fork: dict[str, list[IREdge]] = {n.id: [] for n in forks}
    for edge in ir.edges:
        if edge.source in edges_by_fork and edge.target in by_id:
            edges_by_fork[edge.source].append(edge)
    for fork in forks:
        _check_fork_ports_and_targets(fork, edges_by_fork[fork.id], by_id, add_issue=add_issue, label=label)
    _check_join_in_degree(joins, in_edges, add_issue=add_issue)
    if topological_order(out_edges, in_edges, list(by_id)) is None:
        return
    regions = discover_parallel_regions(ir)
    _check_fork_join_ownership(ir, regions, by_id, out_edges, in_edges, add_issue=add_issue, label=label)
