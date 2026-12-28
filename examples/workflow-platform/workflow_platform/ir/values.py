"""Resolution of `constant` / `ref` / `template` values against run state."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

TOKEN_RE = re.compile(r"\{\{([^{}]*)\}\}")
PLACEHOLDER_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\s*$")


def parse_placeholder(expr: str) -> tuple[str, list[str]] | None:
    """Parse strict `node.field` placeholder, or return `None` if invalid."""
    if "__" in expr or "(" in expr or ")" in expr:
        return None
    match = PLACEHOLDER_RE.match(expr)
    if match is None:
        return None
    return match.group(1), match.group(2).split(".")


def is_valid_placeholder(expr: str) -> bool:
    """Check strict `node.field` placeholder syntax (no calls or dunder access)."""
    return parse_placeholder(expr) is not None


def template_placeholders(content: str) -> list[str]:
    """Return raw inner expressions of `{{ ... }}` tokens."""
    return [match.group(1).strip() for match in TOKEN_RE.finditer(content)]


def template_ref_nodes(content: str) -> list[str]:
    """Return valid node ids referenced by placeholders in a template string."""
    nodes: list[str] = []
    for expr in template_placeholders(content):
        parsed = parse_placeholder(expr)
        if parsed is not None and parsed[0] not in nodes:
            nodes.append(parsed[0])
    return nodes


def _dig(value: object, path: list[str], *, source_label: str) -> object:
    current = value
    for segment in path:
        if isinstance(current, Mapping) and segment in current:
            current = current[segment]
        elif isinstance(current, list) and segment.isdigit() and int(segment) < len(current):
            current = current[int(segment)]
        else:
            msg = f"找不到上游字段引用: {source_label}.{'.'.join(path)} (字段 {segment!r} 不存在)"
            raise ValueError(msg)
    return current


def resolve_ref(content: list[str], state: Mapping[str, Any], start_node_id: str) -> object:
    """Resolve a `ref` path like `["node_a", "amount"]` against graph state."""
    node_id = content[0]
    rest = content[1:]
    if node_id == start_node_id:
        base: object = state.get("inputs") or {}
    else:
        outputs = state.get("node_outputs") or {}
        if node_id not in outputs:
            msg = f"引用节点「{node_id}」尚未产生输出, 无法读取其变量"
            raise ValueError(msg)
        base = outputs[node_id]
    return _dig(base, rest, source_label=node_id) if rest else base


def _to_text(value: object) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def render_template(content: str, state: Mapping[str, Any], start_node_id: str) -> str:
    """Substitute validated `{{ node.field }}` tokens without executing code."""
    result = content
    for match in TOKEN_RE.finditer(content):
        expr = match.group(1).strip()
        parsed = parse_placeholder(expr)
        if parsed is None:
            msg = f"模板包含非法占位符「{{{{{match.group(1)}}}}}」, 只支持 {{节点.字段}}"
            raise ValueError(msg)
        node_id, field_path = parsed
        value = resolve_ref([node_id, *field_path], state, start_node_id)
        result = result.replace(match.group(0), _to_text(value))
    return result


def resolve_flow_value(spec: Mapping[str, Any], state: Mapping[str, Any], start_node_id: str) -> object:
    """Resolve one `IFlowValue` dict (`constant`/`ref`/`template`)."""
    kind = spec.get("type")
    content = spec.get("content")
    if kind == "constant":
        return content
    if kind == "ref":
        if not isinstance(content, list) or not content:
            msg = "引用变量 (ref) 必须填写非空的节点字段路径"
            raise ValueError(msg)
        return resolve_ref([str(item) for item in content], state, start_node_id)
    if kind == "template":
        if not isinstance(content, str):
            msg = "文本模板 (template) 内容必须是字符串"
            raise ValueError(msg)
        return render_template(content, state, start_node_id)
    msg = f"不支持的变量类型「{kind}」, 仅允许常量、引用变量或文本模板"
    raise ValueError(msg)
