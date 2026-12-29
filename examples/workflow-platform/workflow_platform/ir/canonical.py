"""Canonical logical IR hash and upstream variable catalog builders."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from workflow_platform.ir.approval import APPROVAL_OUTPUT_SCHEMA
from workflow_platform.ir.dominator import compute_dominators, dominator_upstream
from workflow_platform.ir.parallel import parallel_extra_ref_scope
from workflow_platform.ir.schema import WorkflowIR
from workflow_platform.ir.topology import topological_order
from workflow_platform.registry import (
    AgentRegistry,
    ToolRegistry,
    default_agent_registry,
    default_tool_registry,
)


def _output_schema_of(
    ir: WorkflowIR,
    node_id: str,
    agents: AgentRegistry,
    tools: ToolRegistry,
) -> dict[str, Any] | None:
    node = next((n for n in ir.nodes if n.id == node_id), None)
    if node is None:
        return None
    schema: dict[str, Any] | None = None
    if node.type == "start":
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
    return schema


def _field_type_text(schema: dict[str, Any] | None, field_name: str) -> str:
    props = (schema or {}).get("properties")
    prop = props.get(field_name) if isinstance(props, Mapping) else None
    raw_type = prop.get("type") if isinstance(prop, Mapping) else None
    if isinstance(raw_type, str):
        return raw_type
    if isinstance(raw_type, list):
        return "/".join(str(t) for t in raw_type)
    return "any"


def compute_ir_sha256(ir_input: WorkflowIR | Mapping[str, Any]) -> str:
    """Compute canonical logical SHA-256 ignoring UI coordinates and ordering.

    Returns:
        Hex SHA-256 digest of the normalized semantic IR.
    """
    ir = ir_input if isinstance(ir_input, WorkflowIR) else WorkflowIR.model_validate(dict(ir_input))
    payload = ir.model_dump(mode="json")
    payload.pop("ui", None)
    clean_nodes = []
    for node in payload.get("nodes", []):
        item = dict(node)
        item.pop("ui", None)
        clean_nodes.append(item)
    payload["nodes"] = sorted(clean_nodes, key=lambda item: item.get("id", ""))
    payload["edges"] = sorted(
        payload.get("edges", []),
        key=lambda item: (
            item.get("source", ""),
            item.get("target", ""),
            item.get("source_handle") or "",
            item.get("target_handle") or "",
        ),
    )
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_variable_catalog(
    ir_input: WorkflowIR | Mapping[str, Any],
    *,
    agent_registry: AgentRegistry | None = None,
    tool_registry: ToolRegistry | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Build upstream-only variable options per node for frontend selectors.

    Returns:
        Mapping of node id to available `{node_id, node_title, field, type, label}` items.
    """
    ir = ir_input if isinstance(ir_input, WorkflowIR) else WorkflowIR.model_validate(dict(ir_input))
    agents = agent_registry or default_agent_registry()
    tools = tool_registry or default_tool_registry()
    node_ids = [n.id for n in ir.nodes]
    in_edges: dict[str, list[str]] = {nid: [] for nid in node_ids}
    out_edges: dict[str, list[str]] = {nid: [] for nid in node_ids}
    for edge in ir.edges:
        if edge.source in out_edges and edge.target in in_edges:
            out_edges[edge.source].append(edge.target)
            in_edges[edge.target].append(edge.source)
    order = topological_order(out_edges, in_edges, node_ids) or node_ids
    start_id = next((n.id for n in ir.nodes if n.type == "start"), "")
    dominators = compute_dominators(out_edges, in_edges, node_ids, start_id)
    extra_scope = parallel_extra_ref_scope(ir, dominators)
    by_id = {n.id: n for n in ir.nodes}
    catalog: dict[str, list[dict[str, Any]]] = {}
    for node in ir.nodes:
        anc = dominator_upstream(dominators, node.id) | extra_scope.get(node.id, set())
        options: list[dict[str, Any]] = []
        for upstream_id in [nid for nid in order if nid in anc]:
            upstream = by_id[upstream_id]
            schema = _output_schema_of(ir, upstream_id, agents, tools)
            props = (schema or {}).get("properties") or {}
            if not isinstance(props, Mapping):
                continue
            for field_name in props:
                ftype = _field_type_text(schema, field_name)
                options.append(
                    {
                        "node_id": upstream_id,
                        "node_title": upstream.display_name(),
                        "field": field_name,
                        "type": ftype,
                        "label": f"{upstream.display_name()}.{field_name} ({ftype})",
                    }
                )
        catalog[node.id] = options
    return catalog
