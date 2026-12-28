"""Pure DAG topology helpers (Kahn order, cycle detection, ancestors)."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable


def topological_order(out_edges: dict[str, list[str]], in_edges: dict[str, list[str]], node_ids: Iterable[str]) -> list[str] | None:
    """Return topological node order via Kahn's algorithm, or `None` on cycle.

    Returns:
        Ordered node ids when acyclic, `None` if any cycle exists.
    """
    ids = list(node_ids)
    indegree = {nid: len(set(in_edges.get(nid, []))) for nid in ids}
    queue = [nid for nid in ids if indegree[nid] == 0]
    order: list[str] = []
    while queue:
        current = queue.pop(0)
        order.append(current)
        for child in out_edges.get(current, []):
            if child not in indegree:
                continue
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)
    return order if len(order) == len(ids) else None


def find_cycle_members(out_edges: dict[str, list[str]], node_ids: Iterable[str]) -> list[str]:
    """Return node ids participating in the first found directed cycle.

    Returns:
        Ordered node ids on a cycle path (empty when graph is a DAG).
    """
    visiting: set[str] = set()
    done: set[str] = set()
    stack_nodes: list[str] = []

    def dfs(node_id: str) -> list[str] | None:
        visiting.add(node_id)
        stack_nodes.append(node_id)
        for child in out_edges.get(node_id, []):
            if child in done:
                continue
            if child in visiting:
                return stack_nodes[stack_nodes.index(child) :]
            found = dfs(child)
            if found is not None:
                return found
        stack_nodes.pop()
        visiting.discard(node_id)
        done.add(node_id)
        return None

    for nid in node_ids:
        if nid not in done:
            found = dfs(nid)
            if found is not None:
                return found
    return []


def compute_ancestors(in_edges: dict[str, list[str]], node_ids: Iterable[str]) -> dict[str, set[str]]:
    """Compute transitive upstream ancestor ids for each node.

    Returns:
        Mapping of node id to set of ancestor node ids.
    """
    result: dict[str, set[str]] = {}
    for nid in node_ids:
        seen: set[str] = set()
        stack = list(in_edges.get(nid, []))
        while stack:
            parent = stack.pop()
            if parent not in seen:
                seen.add(parent)
                stack.extend(in_edges.get(parent, []))
        result[nid] = seen
    return result


def reachable_nodes(out_edges: dict[str, list[str]], start_id: str) -> set[str]:
    """Compute all node ids reachable from `start_id` via outgoing edges.

    Returns:
        Set of reachable node ids including `start_id`.
    """
    reached: set[str] = set()
    queue = [start_id]
    while queue:
        current = queue.pop(0)
        if current in reached:
            continue
        reached.add(current)
        queue.extend(out_edges.get(current, []))
    return reached
