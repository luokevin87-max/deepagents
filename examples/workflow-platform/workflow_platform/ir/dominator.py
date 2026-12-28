"""Dominator analysis for flat-DAG workflow variable scoping."""

from __future__ import annotations

from typing import TYPE_CHECKING

from workflow_platform.ir.topology import reachable_nodes, topological_order

if TYPE_CHECKING:
    from collections.abc import Iterable


def compute_dominators(
    out_edges: dict[str, list[str]],
    in_edges: dict[str, list[str]],
    node_ids: Iterable[str],
    start_id: str,
) -> dict[str, set[str]]:
    """Compute the dominator set of every node reachable from `start_id`.

    A node `d` dominates `n` when every path from `start_id` to `n` passes
    through `d`. Only dominator upstream nodes may be referenced by a node's
    `ref`/`template` bindings, so sibling branches cannot read each other's
    outputs and post-merge nodes cannot read branch-local fields.

    Returns:
        Mapping of node id to its dominator set (including the node itself).
    """
    ids = list(node_ids)
    if start_id not in ids:
        return {nid: {nid} for nid in ids}
    reachable = reachable_nodes(out_edges, start_id)
    order = topological_order(out_edges, in_edges, ids)
    iteration_order = [nid for nid in (order or ids) if nid in reachable]
    dom: dict[str, set[str]] = {nid: (set(reachable) if nid != start_id else {start_id}) for nid in reachable}
    changed = True
    while changed:
        changed = False
        for nid in iteration_order:
            if nid == start_id:
                continue
            preds = [p for p in in_edges.get(nid, []) if p in reachable]
            next_dom = set.intersection(*(dom[p] for p in preds)) | {nid} if preds else {nid}
            if next_dom != dom[nid]:
                dom[nid] = next_dom
                changed = True
    for nid in ids:
        dom.setdefault(nid, {nid})
    return dom


def dominator_upstream(dominators: dict[str, set[str]], node_id: str) -> set[str]:
    """Return strict dominator upstream ids (excluding the node itself)."""
    return set(dominators.get(node_id, set())) - {node_id}
