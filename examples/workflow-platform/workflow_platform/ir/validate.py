"""Chinese-language static validator for the flat-DAG Workflow IR."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import ValidationError

from workflow_platform.ir.approval import APPROVAL_OUTPUT_SCHEMA, validate_approvals
from workflow_platform.ir.canonical import (
    build_variable_catalog,
    compute_ir_sha256,
)
from workflow_platform.ir.condition import (
    validate_condition_edges,
    validate_condition_node,
)
from workflow_platform.ir.dominator import (
    compute_dominators,
    dominator_upstream,
)
from workflow_platform.ir.parallel import parallel_extra_ref_scope, validate_parallels
from workflow_platform.ir.schema import (
    SUPPORTED_NODE_TYPES,
    SUPPORTED_VALUE_TYPES,
    TYPE_COMPAT,
    IRNode,
    ValidationIssue,
    ValidationReport,
    WorkflowIR,
    type_list,
)
from workflow_platform.ir.subgraph import (
    SnapshotMap,
    VersionLookup,
    subgraph_output_schema,
    validate_subgraph_node_config,
    validate_subgraph_references,
)
from workflow_platform.ir.topology import (
    find_cycle_members,
    reachable_nodes,
    topological_order,
)
from workflow_platform.ir.values import (
    TOKEN_RE,
    is_valid_placeholder,
    template_placeholders,
)
from workflow_platform.limits import DEFAULT_LIMITS, validate_agent_node_config, validate_workflow_limits
from workflow_platform.platform.canvas_agent_bridge import agent_pin_shape_issues, is_agent_pin_node, pin_output_schema
from workflow_platform.registry import (
    AgentRegistry,
    ApproverRoleRegistry,
    ToolRegistry,
    default_agent_registry,
    default_tool_registry,
)

_MIN_REF_PARTS = 2


class _IRValidator:
    """Stateful validator collecting structured Chinese findings."""

    def __init__(
        self,
        ir: WorkflowIR,
        agent_registry: AgentRegistry | None = None,
        tool_registry: ToolRegistry | None = None,
        approver_registry: ApproverRoleRegistry | None = None,
        *,
        subgraph_versions: SnapshotMap | None = None,
        version_lookup: VersionLookup | None = None,
        check_deprecated: bool = True,
    ) -> None:
        self.ir = ir
        self.approvers = approver_registry
        self.subgraph_versions = subgraph_versions
        self.version_lookup = version_lookup
        self.check_deprecated = check_deprecated
        self.agents = agent_registry or default_agent_registry()
        self.tools = tool_registry or default_tool_registry()
        self.issues: list[ValidationIssue] = []
        self.nodes: dict[str, IRNode] = {n.id: n for n in ir.nodes}
        self.out_edges: dict[str, list[str]] = {n.id: [] for n in ir.nodes}
        self.in_edges: dict[str, list[str]] = {n.id: [] for n in ir.nodes}
        self.dominators: dict[str, set[str]] = {n.id: {n.id} for n in ir.nodes}
        self.parallel_extra_scope: dict[str, set[str]] = {n.id: set() for n in ir.nodes}
        self.reachable: set[str] = set()
        self.start_nodes: list[IRNode] = [n for n in ir.nodes if n.type == "start"]

    def label(self, node_id: str) -> str:
        node = self.nodes.get(node_id)
        return node.display_name() if node else node_id

    def add(
        self,
        code: str,
        message_zh: str,
        *,
        node_id: str | None = None,
        field_path: str | None = None,
        suggestion_zh: str = "",
    ) -> None:
        self.issues.append(
            ValidationIssue(
                code=code,
                node_id=node_id,
                field_path=field_path,
                message_zh=message_zh,
                suggestion_zh=suggestion_zh,
            )
        )

    def run(self) -> ValidationReport:
        self._check_structure()
        self._check_topology()
        self.parallel_extra_scope = parallel_extra_ref_scope(self.ir, self.dominators)
        self._check_node_configs()
        validate_approvals(
            self.ir,
            dominators=self.dominators,
            add_issue=self.add,
            label=self.label,
            agent_registry=self.agents,
            tool_registry=self.tools,
            approver_registry=self.approvers,
        )
        validate_parallels(self.ir, add_issue=self.add, label=self.label)
        validate_subgraph_references(
            self.ir,
            add_issue=self.add,
            subgraph_versions=self.subgraph_versions,
            version_lookup=self.version_lookup,
            check_deprecated=self.check_deprecated,
        )
        validate_workflow_limits(self.ir, add_issue=self.add)
        unique: list[ValidationIssue] = []
        seen: set[tuple[str, str | None, str | None]] = set()
        for issue in self.issues:
            key = (issue.code, issue.node_id, issue.field_path)
            if key not in seen:
                seen.add(key)
                unique.append(issue)
        valid = not any(item.severity == "error" for item in unique)
        return ValidationReport(valid=valid, issues=unique)

    def _check_structure(self) -> None:
        if self.ir.schema_version != "1.0":
            self.add("unsupported_schema_version", f"工作流 schema_version 为「{self.ir.schema_version}」,当前仅支持「1.0」")
        if not self.ir.nodes:
            self.add("nodes_empty", "流程里还没有任何节点,请先从左侧添加开始节点")
            return
        ids = [n.id for n in self.ir.nodes]
        for node_id in {i for i in ids if ids.count(i) > 1}:
            self.add("duplicate_node_id", f"节点 ID「{node_id}」重复,每个节点必须有唯一 ID", node_id=node_id)
        for node in self.ir.nodes:
            if node.type not in SUPPORTED_NODE_TYPES:
                self.add(
                    "unsupported_node_type",
                    f"节点「{node.display_name()}」类型「{node.type}」暂不支持,请改用开始、AI 助手、工具、汇总、条件、审批、并行或结束节点",
                    node_id=node.id,
                )
        try:
            Draft202012Validator.check_schema(self.ir.input_schema)
        except SchemaError as exc:
            self.add("invalid_input_schema", f"入口输入参数定义(input_schema)不是合法 JSON Schema:{exc.message}")

    def _check_edges_and_degrees(self) -> None:
        for edge in self.ir.edges:
            if edge.source not in self.nodes or edge.target not in self.nodes:
                self.add("edge_unknown_node", f"连线「{edge.id}」指向了不存在的节点 ({edge.source} → {edge.target})")
                continue
            self.out_edges[edge.source].append(edge.target)
            self.in_edges[edge.target].append(edge.source)
            if edge.source == edge.target:
                self.add("self_loop", f"节点「{self.label(edge.source)}」不能连线到自己", node_id=edge.source)
        starts = [n for n in self.ir.nodes if n.type == "start"]
        ends = [n for n in self.ir.nodes if n.type == "end"]
        if len(starts) != 1:
            self.add("start_count", f"流程必须有且仅有 1 个「开始」节点, 当前有 {len(starts)} 个")
        if not ends:
            self.add("end_count", "流程至少需要一个「结束」节点")
        for node in self.ir.nodes:
            if node.type == "start" and self.in_edges[node.id]:
                self.add("start_incoming", f"开始节点「{node.display_name()}」不能有入边", node_id=node.id)
            if node.type == "end" and self.out_edges[node.id]:
                self.add("end_outgoing", f"结束节点「{node.display_name()}」不能有出边", node_id=node.id)
            if node.type != "end" and not self.out_edges[node.id]:
                self.add(
                    "missing_outgoing",
                    f"节点「{node.display_name()}」后面没有连接任何下游节点, 流程走不到结束",
                    node_id=node.id,
                    suggestion_zh="在画布上从该节点输出端口连一条线到下游节点或结束节点",
                )
        validate_condition_edges(self.ir, add_issue=self.add, label=self.label)

    def _check_topology(self) -> None:
        self._check_edges_and_degrees()
        node_ids = list(self.nodes)
        order = topological_order(self.out_edges, self.in_edges, node_ids)
        if order is None:
            cyclic = find_cycle_members(self.out_edges, node_ids)
            names = "、".join(self.label(nid) for nid in cyclic)
            self.add(
                "cycle_detected",
                f"流程存在循环连线 (回边), 涉及节点: {names}; 固定工作流不允许死循环, 请调整连线方向",
                suggestion_zh="断开指回前面节点的连线, 让流程按 DAG 顺序向结束节点前进",
            )
            return
        starts = self.start_nodes
        start_id = starts[0].id if len(starts) == 1 else ""
        self.dominators = compute_dominators(self.out_edges, self.in_edges, node_ids, start_id)
        self._check_reachability(starts)

    def _check_reachability(self, starts: list[IRNode]) -> None:
        if len(starts) != 1:
            return
        self.reachable = reachable_nodes(self.out_edges, starts[0].id)
        for node in self.ir.nodes:
            if node.id not in self.reachable:
                self.add(
                    "unreachable_node",
                    f"节点「{node.display_name()}」从开始节点走不到, 属于孤立分支",
                    node_id=node.id,
                    suggestion_zh="将该节点接入开始节点之后的连线, 或从画布删除",
                )

    def _output_schema_of(self, node: IRNode) -> dict[str, Any] | None:
        if is_agent_pin_node(node):
            return pin_output_schema()
        if node.type == "subgraph":
            schema = subgraph_output_schema(
                node,
                subgraph_versions=self.subgraph_versions,
                version_lookup=self.version_lookup,
            )
            return schema or {"type": "object"}
        if node.type == "approval" and node.output_schema is None:
            return APPROVAL_OUTPUT_SCHEMA
        if node.output_schema is not None:
            return node.output_schema
        if node.type == "agent":
            tpl = self.agents.get(str(node.config.get("agent_ref") or ""))
            return tpl.output_schema if tpl else None
        tool = self.tools.get(str(node.config.get("tool_id") or "")) if node.type == "tool" else None
        return tool.output_schema if tool else None

    def _check_node_configs(self) -> None:
        for node in self.ir.nodes:
            if node.type == "agent":
                self._check_agent_node(node)
            elif node.type == "tool":
                self._check_tool_node(node)
            elif node.type == "assign":
                values = node.config.get("values")
                if not isinstance(values, Mapping) or not values:
                    self.add("assign_values_invalid", f"汇总节点「{node.display_name()}」至少要配置一项赋值字段", node_id=node.id)
                else:
                    self._check_bindings(node, values, "values")
            elif node.type == "condition":
                validate_condition_node(node, check_value=self._check_flow_value, add_issue=self.add, label=self.label)
            elif node.type == "subgraph":
                validate_subgraph_node_config(
                    node,
                    self.ir,
                    add_issue=self.add,
                    check_flow_value=self._check_flow_value,
                    subgraph_versions=self.subgraph_versions,
                    version_lookup=self.version_lookup,
                )
            elif node.type == "end":
                outputs = node.config.get("outputs", {})
                if not isinstance(outputs, Mapping):
                    self.add("end_outputs_invalid", f"结束节点「{node.display_name()}」的 outputs 必须是对象", node_id=node.id)
                else:
                    self._check_bindings(node, outputs, "outputs")

    def _check_agent_node(self, node: IRNode) -> None:
        if is_agent_pin_node(node):
            for item in agent_pin_shape_issues(node):
                self.add(item["code"], item["message_zh"], node_id=node.id, field_path=item["field_path"])
            inputs = node.config.get("inputs")
            if isinstance(inputs, Mapping):
                self._check_bindings(node, inputs, "inputs")
            validate_agent_node_config(node.id, node.display_name(), node.config, add_issue=self.add)
            return
        ref = str(node.config.get("agent_ref") or "")
        tpl = self.agents.get(ref)
        if tpl is None:
            available = "、".join(sorted(self.agents.names())) or "(暂无已注册模板)"
            self.add(
                "unknown_agent_ref",
                f"AI 助手节点「{node.display_name()}」选择的模板「{ref}」不存在,可选模板:{available}",
                node_id=node.id,
                field_path="config.agent_ref",
            )
        inputs = node.config.get("inputs")
        if not isinstance(inputs, Mapping):
            self.add("inputs_invalid", f"AI 助手节点「{node.display_name()}」的输入映射 inputs 格式不正确", node_id=node.id)
            return
        if tpl is not None:
            self._check_required_inputs(node, inputs, tpl.input_schema.get("required", []), tpl.input_schema)
        self._check_bindings(node, inputs, "inputs")
        validate_agent_node_config(node.id, node.display_name(), node.config, add_issue=self.add)

    def _check_tool_node(self, node: IRNode) -> None:
        tool_id = str(node.config.get("tool_id") or "")
        tool = self.tools.get(tool_id)
        if tool is None:
            available = "、".join(sorted(self.tools.names())) or "(暂无已注册工具)"
            self.add(
                "unknown_tool",
                f"业务操作节点「{node.display_name()}」选择的工具「{tool_id}」未在后端白名单注册,可选工具:{available}",
                node_id=node.id,
                field_path="config.tool_id",
            )
        version = node.config.get("tool_version")
        if tool is not None and version is not None and version != tool.version:
            self.add(
                "tool_version_mismatch",
                f"节点「{node.display_name()}」引用的工具版本 {version} 与已注册版本 {tool.version} 不一致",
                node_id=node.id,
            )
        inputs = node.config.get("inputs")
        if not isinstance(inputs, Mapping):
            self.add("inputs_invalid", f"业务操作节点「{node.display_name()}」的输入映射 inputs 格式不正确", node_id=node.id)
            return
        if tool is not None:
            self._check_required_inputs(node, inputs, tool.input_schema.get("required", []), tool.input_schema)
        self._check_bindings(node, inputs, "inputs")

    def _check_required_inputs(self, node: IRNode, inputs: Mapping[str, Any], required: object, schema: Mapping[str, Any]) -> None:
        if not isinstance(required, list):
            return
        props = schema.get("properties")
        props_map = props if isinstance(props, Mapping) else {}
        for key in required:
            binding = inputs.get(key)
            missing = binding is None
            if isinstance(binding, Mapping) and binding.get("type") == "constant":
                missing = binding.get("content") in (None, "")
            label = key
            prop = props_map.get(key)
            if isinstance(prop, Mapping) and isinstance(prop.get("title"), str):
                label = f"{prop['title']}({key})"
            if missing:
                self.add(
                    "required_input_unbound",
                    f"节点「{node.display_name()}」的必填参数「{label}」还没有绑定变量或填写常量",
                    node_id=node.id,
                    field_path=f"config.inputs.{key}",
                    suggestion_zh="在该字段下拉框选择一个上游变量,或填入常量值",
                )

    def _check_bindings(self, node: IRNode, bindings: Mapping[str, Any], prefix: str) -> None:
        input_schema: Mapping[str, Any] = {}
        if node.type == "agent":
            tpl = self.agents.get(str(node.config.get("agent_ref") or ""))
            if tpl is not None:
                input_schema = tpl.input_schema
        elif node.type == "tool":
            tool = self.tools.get(str(node.config.get("tool_id") or ""))
            if tool is not None:
                input_schema = tool.input_schema
        props = input_schema.get("properties")
        props_map = props if isinstance(props, Mapping) else {}
        for key, spec in bindings.items():
            expected_types: list[str] = []
            prop = props_map.get(key)
            if isinstance(prop, Mapping):
                expected_types = type_list(prop.get("type"))
            self._check_flow_value(node, spec, f"{prefix}.{key}", expected_types)

    def _check_flow_value(self, node: IRNode, spec: object, field_path: str, expected_types: list[str]) -> None:
        if not isinstance(spec, Mapping):
            self.add("invalid_value", f"节点「{node.display_name()}」字段 {field_path} 的绑定格式不正确", node_id=node.id, field_path=field_path)
            return
        kind = spec.get("type")
        if kind == "expression":
            self.add(
                "expression_forbidden",
                f"节点「{node.display_name()}」字段 {field_path} 使用了脚本表达式(expression),平台禁止任意代码执行,请改用常量、引用变量或文本模板",
                node_id=node.id,
                field_path=field_path,
            )
            return
        if kind not in SUPPORTED_VALUE_TYPES:
            self.add(
                "invalid_value_type",
                f"节点「{node.display_name()}」字段 {field_path} 的变量类型「{kind}」不受支持(仅支持 constant/ref/template)",
                node_id=node.id,
                field_path=field_path,
            )
            return
        content = spec.get("content")
        if kind == "constant":
            return
        if kind == "ref":
            self._check_ref(node, content, field_path, expected_types)
        elif kind == "template":
            self._check_template(node, content, field_path)

    def _check_ref(self, node: IRNode, content: object, field_path: str, expected_types: list[str]) -> None:
        if not isinstance(content, list) or len(content) < _MIN_REF_PARTS or not all(isinstance(item, str) and item for item in content):
            self.add(
                "invalid_ref",
                f"节点「{node.display_name()}」字段 {field_path} 的引用格式应为 [节点ID, 字段名]",
                node_id=node.id,
                field_path=field_path,
            )
            return
        target_id = content[0]
        target_node = self.nodes.get(target_id)
        if target_node is None:
            self.add(
                "ref_unknown_node",
                f"节点「{node.display_name()}」字段 {field_path} 引用了不存在的节点「{target_id}」",
                node_id=node.id,
                field_path=field_path,
            )
            return
        self._check_ref_scope(node, target_id, field_path)
        if is_agent_pin_node(target_node):
            raw_props = pin_output_schema().get("properties")
            pin_props = raw_props if isinstance(raw_props, dict) else {}
            field_name = content[1]
            if isinstance(field_name, str) and field_name not in pin_props:
                self.add(
                    "ref_unknown_field",
                    f"节点「{node.display_name()}」引用的字段「{content[1]}」在 pin 节点「{target_node.display_name()}」输出中不存在"
                    "(仅支持 text、response)",
                    node_id=node.id,
                    field_path=field_path,
                )
                return
        actual_type = self._lookup_field_type(target_node, content[1:])
        if actual_type and expected_types and not (set(actual_type) & set().union(*[TYPE_COMPAT.get(t, {t}) for t in expected_types])):
            self.add(
                "ref_type_mismatch",
                (
                    f"节点「{node.display_name()}」字段 {field_path} 需要「{'/'.join(expected_types)}」类型,"
                    f"但引用变量「{target_node.display_name()}.{'.'.join(content[1:])}」是「{'/'.join(actual_type)}」类型"
                ),
                node_id=node.id,
                field_path=field_path,
                suggestion_zh="选择同类型的上游字段,或改用文本模板拼接",
            )

    def _lookup_field_type(self, target_node: IRNode, path: list[str]) -> list[str]:
        schema = self.ir.input_schema if target_node.type == "start" else self._output_schema_of(target_node)
        if schema is None:
            return []
        current: Mapping[str, Any] = schema
        for idx, segment in enumerate(path):
            props = current.get("properties")
            prop = props.get(segment) if isinstance(props, Mapping) else None
            if not isinstance(prop, Mapping):
                return []
            if idx == len(path) - 1:
                return type_list(prop.get("type"))
            current = prop
        return []

    def _check_ref_scope(self, node: IRNode, ref_node: str, field_path: str) -> None:
        allowed = dominator_upstream(self.dominators, node.id) | self.parallel_extra_scope.get(node.id, set())
        if ref_node not in allowed:
            self.add(
                "ref_not_upstream",
                f"节点「{node.display_name()}」不能引用「{self.label(ref_node)}」:该节点不是当前节点的支配上游(其他分支可能未经过它),只有必经上游才能安全引用",
                node_id=node.id,
                field_path=field_path,
                suggestion_zh="从变量选择器挑选必经支配上游字段,或在分支汇合处先用汇总节点统一产出",
            )

    def _check_template(self, node: IRNode, content: object, field_path: str) -> None:
        if not isinstance(content, str):
            self.add("template_invalid", f"节点「{node.display_name()}」字段 {field_path} 的模板必须是字符串", node_id=node.id, field_path=field_path)
            return
        tokens = list(TOKEN_RE.finditer(content))
        if content.count("{{") != len(tokens) or content.count("}}") != len(tokens):
            self.add("template_invalid", f"节点「{node.display_name()}」字段 {field_path} 的模板括号未闭合", node_id=node.id, field_path=field_path)
            return
        for token in tokens:
            expr = token.group(1).strip()
            if not is_valid_placeholder(expr):
                self.add(
                    "template_placeholder_forbidden",
                    (
                        f"节点「{node.display_name()}」字段 {field_path} 模板中的「{{{{{token.group(1)}}}}}」不是合法占位符,"
                        "只支持 {{节点.字段}},不支持函数调用或属性穿透"
                    ),
                    node_id=node.id,
                    field_path=field_path,
                )
        for ref_node in [expr.split(".")[0].strip() for expr in template_placeholders(content) if is_valid_placeholder(expr)]:
            if ref_node not in self.nodes:
                self.add(
                    "ref_unknown_node", f"节点「{node.display_name()}」模板引用了不存在的节点「{ref_node}」", node_id=node.id, field_path=field_path
                )
            else:
                self._check_ref_scope(node, ref_node, field_path)


def validate_workflow(
    ir_input: WorkflowIR | Mapping[str, Any],
    *,
    agent_registry: AgentRegistry | None = None,
    tool_registry: ToolRegistry | None = None,
    approver_registry: ApproverRoleRegistry | None = None,
    subgraph_versions: SnapshotMap | None = None,
    version_lookup: VersionLookup | None = None,
    check_deprecated: bool = True,
) -> ValidationReport:
    """Validate a Workflow IR and return a structured Chinese report.

    Args:
        ir_input: `WorkflowIR` model or raw mapping.
        agent_registry: Optional agent registry (defaults to built-in templates).
        tool_registry: Optional tool registry (defaults to built-in tools).
        approver_registry: Optional approver role registry.
        subgraph_versions: Optional preloaded `{workflow_id: {version: item}}` snapshots;
            when omitted, subgraph version existence/depth/cycle checks are skipped.
        version_lookup: Optional callable resolving `(workflow_id, version)` snapshots.
        check_deprecated: Reject `deprecated=True` target versions when checking snapshots.

    Returns:
        `ValidationReport` with `valid` and deduplicated Chinese `issues`.
    """
    try:
        ir = ir_input if isinstance(ir_input, WorkflowIR) else WorkflowIR.model_validate(dict(ir_input))
    except (ValidationError, TypeError, ValueError) as exc:
        issue = ValidationIssue(
            code="ir_schema_invalid",
            message_zh=f"工作流 IR 结构格式不正确:{str(exc).splitlines()[0][:200]}",
            suggestion_zh="检查 schema_version、workflow_id、nodes 和 edges 字段是否完整",
        )
        return ValidationReport(valid=False, issues=[issue])
    validator = _IRValidator(
        ir,
        agent_registry,
        tool_registry,
        approver_registry,
        subgraph_versions=subgraph_versions,
        version_lookup=version_lookup,
        check_deprecated=check_deprecated,
    )
    return validator.run()


__all__ = ["DEFAULT_LIMITS", "build_variable_catalog", "compute_ir_sha256", "validate_workflow"]
