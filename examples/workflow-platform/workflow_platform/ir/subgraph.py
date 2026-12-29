"""Subgraph node pin contract, reference-graph checks, and snapshot preloading."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, TypeGuard

from workflow_platform.ir.schema import IRNode, WorkflowIR, type_list

if TYPE_CHECKING:
    from workflow_platform.storage.base import PlatformStorage

MAX_SUBGRAPH_DEPTH = 3
"""Maximum nested `subgraph` reference depth (root workflow is depth 0)."""

SnapshotMap = Mapping[str, Mapping[int, Mapping[str, Any]]]
VersionLookup = Callable[[str, int], Mapping[str, Any] | None]
IssueAdder = Callable[..., None]
FlowValueChecker = Callable[[IRNode, object, str, list[str]], None]


def is_pinned_version(value: object) -> TypeGuard[int]:
    """Return True only for strict positive integers (`bool` and `"latest"` rejected)."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def lookup_subgraph_version(
    subgraph_versions: SnapshotMap | None,
    target_workflow_id: str,
    target_version: int,
    version_lookup: VersionLookup | None = None,
) -> Mapping[str, Any] | None:
    """Look up one immutable version item from mapping or callback resolver."""
    if version_lookup is not None:
        return version_lookup(target_workflow_id, target_version)
    if subgraph_versions is None:
        return None
    versions = subgraph_versions.get(target_workflow_id)
    if versions is None:
        return None
    return versions.get(target_version)


def _snapshot_ir(snapshot: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    if snapshot is None:
        return None
    raw = snapshot.get("ir_snapshot", snapshot)
    return raw if isinstance(raw, Mapping) else None


def target_input_schema(
    node: IRNode,
    *,
    subgraph_versions: SnapshotMap | None = None,
    version_lookup: VersionLookup | None = None,
) -> Mapping[str, Any]:
    """Return target version's `input_schema` for binding type checks."""
    target_id = node.config.get("target_workflow_id")
    version = node.config.get("target_version")
    if not isinstance(target_id, str) or not is_pinned_version(version):
        return {}
    snapshot = lookup_subgraph_version(subgraph_versions, target_id, int(version), version_lookup)
    ir = _snapshot_ir(snapshot)
    schema = ir.get("input_schema") if ir is not None else None
    return schema if isinstance(schema, Mapping) else {}


def subgraph_output_schema(
    node: IRNode,
    *,
    subgraph_versions: SnapshotMap | None = None,
    version_lookup: VersionLookup | None = None,
) -> dict[str, Any] | None:
    """Derive a `subgraph` node's output schema from override or pinned snapshot."""
    if node.output_schema is not None:
        return node.output_schema
    target_id = node.config.get("target_workflow_id")
    version = node.config.get("target_version")
    if isinstance(target_id, str) and is_pinned_version(version):
        snapshot = lookup_subgraph_version(subgraph_versions, target_id, int(version), version_lookup)
        ir = _snapshot_ir(snapshot)
        schema = ir.get("output_schema") if ir is not None else None
        if isinstance(schema, Mapping) and schema:
            return dict(schema)
    return None


def _expected_types(schema: Mapping[str, Any], key: str) -> list[str]:
    props = schema.get("properties")
    prop = props.get(key) if isinstance(props, Mapping) else None
    return type_list(prop.get("type")) if isinstance(prop, Mapping) else []


def validate_subgraph_node_config(
    node: IRNode,
    ir: WorkflowIR,
    *,
    add_issue: IssueAdder,
    check_flow_value: FlowValueChecker,
    subgraph_versions: SnapshotMap | None = None,
    version_lookup: VersionLookup | None = None,
) -> None:
    """Validate one `subgraph` node's static config and `input_mapping` bindings."""
    raw_target = node.config.get("target_workflow_id")
    target = raw_target.strip() if isinstance(raw_target, str) else ""
    if not target:
        add_issue(
            "subgraph_target_required",
            f"子流程节点「{node.display_name()}」必须选择目标子流程 (target_workflow_id)",
            node_id=node.id,
            field_path="config.target_workflow_id",
            suggestion_zh="从已发布子流程列表中选择一个目标工作流",
        )
    elif target == ir.workflow_id:
        msg_self = f"子流程节点「{node.display_name()}」引用了当前工作流自身「{target}」, 禁止自引用"
        add_issue(
            "subgraph_self_reference",
            msg_self,
            node_id=node.id,
            field_path="config.target_workflow_id",
            suggestion_zh="改选其他已发布子流程, 不要把流程自身作为子流程引用",
        )
        add_issue(
            "subgraph_cycle",
            msg_self,
            node_id=node.id,
            field_path="config.target_workflow_id",
        )

    version = node.config.get("target_version")
    if not is_pinned_version(version):
        add_issue(
            "subgraph_version_pin_required",
            (f"子流程节点「{node.display_name()}」的 target_version 必须固定为具体已发布版本正整数,当前值 {version!r} 不允许(不支持跟随最新 latest)"),
            node_id=node.id,
            field_path="config.target_version",
            suggestion_zh="在版本下拉框选择一个明确的已发布版本号(如 1 或 2), 不要填 latest",
        )

    mapping = node.config.get("input_mapping")
    if not isinstance(mapping, Mapping):
        add_issue(
            "subgraph_input_mapping_invalid",
            f"子流程节点「{node.display_name()}」的输入映射 input_mapping 必须是对象(key 为子流程入参名)",
            node_id=node.id,
            field_path="config.input_mapping",
        )
        return
    schema = target_input_schema(node, subgraph_versions=subgraph_versions, version_lookup=version_lookup)
    required = schema.get("required")
    if isinstance(required, list):
        for req_key in required:
            spec = mapping.get(req_key)
            missing = spec is None or (isinstance(spec, Mapping) and spec.get("type") == "constant" and spec.get("content") in (None, ""))
            if missing:
                add_issue(
                    "required_input_unbound",
                    f"子流程节点「{node.display_name()}」的必填参数「{req_key}」还没有绑定变量或填写常量",
                    node_id=node.id,
                    field_path=f"config.input_mapping.{req_key}",
                    suggestion_zh="为子流程必填入参绑定上游变量或填写非空常量",
                )
    for key, spec in mapping.items():
        field_path = f"config.input_mapping.{key}"
        if not isinstance(spec, Mapping):
            add_issue(
                "subgraph_input_mapping_invalid",
                f"子流程节点「{node.display_name()}」参数「{key}」的绑定必须是 constant/ref/template 对象",
                node_id=node.id,
                field_path=field_path,
            )
            continue
        check_flow_value(node, spec, f"input_mapping.{key}", _expected_types(schema, str(key)))


def _check_reference_edge(
    node_cfg: Mapping[str, Any],
    *,
    depth: int,
    wf_path: tuple[str, ...],
    add_issue: IssueAdder,
    node_id: str,
    subgraph_versions: SnapshotMap | None,
    version_lookup: VersionLookup | None,
    check_deprecated: bool,
) -> tuple[Mapping[str, Any], str] | None:
    """Validate one reference edge and return `(target_ir, target_id)` if traversable."""
    target_raw = node_cfg.get("target_workflow_id")
    version = node_cfg.get("target_version")
    target = target_raw.strip() if isinstance(target_raw, str) else ""
    if not target or not is_pinned_version(version):
        return None
    pin = int(version)
    label = str(node_cfg.get("title") or node_id)
    if target in wf_path:
        chain = " → ".join((*wf_path, target))
        add_issue(
            "subgraph_cycle",
            f"子流程「{label}」形成循环引用 ({chain}), 子流程引用不允许闭环(即使 pin 不同版本也不允许)",
            node_id=node_id,
            field_path="config.target_workflow_id",
            suggestion_zh="断开循环引用链, 调整为单向有向无环的子流程依赖",
        )
        return None
    next_depth = depth + 1
    if next_depth > MAX_SUBGRAPH_DEPTH:
        add_issue(
            "subgraph_depth_exceeded",
            (f"子流程「{label}」引用的「{target}」v{pin} 嵌套深度为 {next_depth},超过最大允许深度 {MAX_SUBGRAPH_DEPTH}(根流程深度为 0)"),
            node_id=node_id,
            field_path="config.target_version",
            suggestion_zh="减少子流程嵌套层数, 让引用链最多到第 3 层子流程",
        )
        return None
    snapshot = lookup_subgraph_version(subgraph_versions, target, pin, version_lookup)
    target_ir = _snapshot_ir(snapshot)
    if snapshot is None or target_ir is None:
        add_issue(
            "subgraph_version_not_found",
            f"子流程「{label}」引用的目标工作流「{target}」已发布版本 v{pin} 不存在(未发布该版本)",
            node_id=node_id,
            field_path="config.target_version",
            suggestion_zh="先发布目标子流程, 或改选已存在的已发布版本号",
        )
        return None
    if check_deprecated and snapshot.get("deprecated") is True:
        add_issue(
            "subgraph_version_not_found",
            f"子流程「{label}」引用的「{target}」v{pin} 已标记废弃(deprecated), 状态不正常不能用于新发布或新运行",
            node_id=node_id,
            field_path="config.target_version",
            suggestion_zh="改用未废弃的正常版本, 或先在版本管理中恢复该版本",
        )
        return None
    return target_ir, target


def _reference_nodes(ir: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw_nodes = ir.get("nodes")
    if not isinstance(raw_nodes, list):
        return []
    return [n for n in raw_nodes if isinstance(n, Mapping) and n.get("type") == "subgraph"]


def _walk_references(
    ir: Mapping[str, Any],
    *,
    depth: int,
    wf_path: tuple[str, ...],
    expanded: set[tuple[str, int]],
    add_issue: IssueAdder,
    subgraph_versions: SnapshotMap | None,
    version_lookup: VersionLookup | None,
    check_deprecated: bool,
) -> None:
    """DFS through pinned reference edges with cycle guard and depth cap."""
    for node in _reference_nodes(ir):
        node_id = str(node.get("id") or "")
        raw_cfg = node.get("config")
        node_cfg: Mapping[str, Any] = raw_cfg if isinstance(raw_cfg, Mapping) else {}
        edge = _check_reference_edge(
            node_cfg,
            depth=depth,
            wf_path=wf_path,
            add_issue=add_issue,
            node_id=node_id,
            subgraph_versions=subgraph_versions,
            version_lookup=version_lookup,
            check_deprecated=check_deprecated,
        )
        if edge is None:
            continue
        target_ir, target = edge
        pair = (target, int(node_cfg["target_version"]))
        if pair in expanded:
            continue
        expanded.add(pair)
        target_wf_id = str(target_ir.get("workflow_id") or target)
        _walk_references(
            target_ir,
            depth=depth + 1,
            wf_path=(*wf_path, target_wf_id),
            expanded=expanded,
            add_issue=add_issue,
            subgraph_versions=subgraph_versions,
            version_lookup=version_lookup,
            check_deprecated=check_deprecated,
        )


def validate_subgraph_references(
    ir: WorkflowIR,
    *,
    add_issue: IssueAdder,
    subgraph_versions: SnapshotMap | None = None,
    version_lookup: VersionLookup | None = None,
    check_deprecated: bool = True,
) -> None:
    """Validate pinned version existence, deprecated state, depth, and cycles."""
    if subgraph_versions is None and version_lookup is None:
        return
    raw_nodes = [n for n in ir.nodes if n.type == "subgraph"]
    if not raw_nodes:
        return
    root = ir.model_dump(mode="json")
    _walk_references(
        root,
        depth=0,
        wf_path=(ir.workflow_id,),
        expanded=set(),
        add_issue=add_issue,
        subgraph_versions=subgraph_versions,
        version_lookup=version_lookup,
        check_deprecated=check_deprecated,
    )


async def load_subgraph_snapshots(
    ir_input: WorkflowIR | Mapping[str, Any],
    storage: PlatformStorage,
    *,
    max_load_depth: int = MAX_SUBGRAPH_DEPTH + 1,
) -> dict[str, dict[int, dict[str, Any]]]:
    """Preload pinned version snapshots recursively up to depth 4 (detects depth 4).

    Never calls `get_latest_version`: every fetch uses the exact pinned integer
    `target_version`, so later publishes or `deprecated` toggles do not drift pins.
    """
    root = ir_input.model_dump(mode="json") if isinstance(ir_input, WorkflowIR) else dict(ir_input)
    snapshots: dict[str, dict[int, dict[str, Any]]] = {}
    queue: list[tuple[Mapping[str, Any], int]] = [(root, 0)]
    queued: set[tuple[int, str, int]] = set()
    while queue:
        current_ir, depth = queue.pop(0)
        if depth >= max_load_depth:
            continue
        for node in _reference_nodes(current_ir):
            raw_cfg = node.get("config")
            cfg: Mapping[str, Any] = raw_cfg if isinstance(raw_cfg, Mapping) else {}
            target_raw = cfg.get("target_workflow_id")
            pin = cfg.get("target_version")
            if not isinstance(target_raw, str) or not target_raw.strip() or not is_pinned_version(pin):
                continue
            target, version = target_raw.strip(), pin
            item = await storage.get_version(target, version)
            if item is None:
                continue
            snapshots.setdefault(target, {})[version] = item
            next_depth = depth + 1
            token = (next_depth, target, version)
            child_ir = item.get("ir_snapshot")
            if next_depth < max_load_depth and isinstance(child_ir, Mapping) and token not in queued:
                queued.add(token)
                queue.append((child_ir, next_depth))
    return snapshots
