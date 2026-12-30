"""Pre-built Chinese business templates: invoice, contract clause review, expense reimbursement."""

from __future__ import annotations

import copy
from typing import Any

from workflow_platform.ir.approval_template import INVOICE_APPROVAL_TEMPLATE_IR


def _extract_node(node_id: str, title: str, agent_ref: str, fields: list[str], props: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": node_id,
        "type": "agent",
        "config": {
            "title": title,
            "agent_ref": agent_ref,
            "inputs": {f: {"type": "ref", "content": ["start", f]} for f in fields},
        },
        "output_schema": {"type": "object", "properties": props},
    }


def _check_node(
    node_id: str,
    title: str,
    tool_id: str,
    agent_id: str,
    id_field: str,
    out_props: dict[str, Any],
) -> dict[str, Any]:
    return {
        "id": node_id,
        "type": "tool",
        "config": {
            "title": title,
            "tool_id": tool_id,
            "tool_version": "1.0.0",
            "inputs": {
                id_field: {"type": "ref", "content": [agent_id, id_field]},
                "amount": {"type": "ref", "content": [agent_id, "amount"]},
            },
        },
        "output_schema": {"type": "object", "properties": out_props},
    }


def _condition_node(agent_id: str, tool_id: str, flag_field: str, threshold: int, label: str) -> dict[str, Any]:
    amount_cond = {
        "left": {"type": "ref", "content": [agent_id, "amount"]},
        "op": "gte",
        "right": {"type": "constant", "content": threshold},
    }
    flag_cond = {
        "left": {"type": "ref", "content": [tool_id, flag_field]},
        "op": "eq",
        "right": {"type": "constant", "content": False},
    }
    return {
        "id": "amount_check",
        "type": "condition",
        "config": {
            "title": "金额与合规分级",
            "branches": [
                {
                    "handle": "high",
                    "label": label,
                    "combinator": "or",
                    "conditions": [amount_cond, flag_cond],
                }
            ],
        },
        "output_schema": {"type": "object", "properties": {"branch": {"type": "string", "title": "命中分支"}}},
    }


def _approval_node(node_id: str, title: str, role: str, payload_fields: list[str]) -> dict[str, Any]:
    return {
        "id": node_id,
        "type": "approval",
        "config": {
            "title": title,
            "approver_role": role,
            "payload_fields": payload_fields,
            "allowed_decisions": ["approve", "reject"],
            "timeout_hours": 24,
        },
        "output_schema": {
            "type": "object",
            "properties": {
                "decision": {"type": "string", "title": "审批决策"},
                "comment": {"type": "string", "title": "审批意见"},
            },
        },
    }


def _end_node(
    node_id: str,
    title: str,
    values: dict[str, Any],
) -> dict[str, Any]:
    bool_keys, num_keys = ("compliant", "verified"), ("amount",)
    props = {key: {"type": "boolean" if key in bool_keys else ("number" if key in num_keys else "string")} for key in values}
    return {
        "id": node_id,
        "type": "end",
        "config": {"title": title, "outputs": values},
        "output_schema": {"type": "object", "properties": props},
    }


def _const(value: object) -> dict[str, Any]:
    return {"type": "constant", "content": value}


def _ref(*path: str) -> dict[str, Any]:
    return {"type": "ref", "content": list(path)}


def _terminal_nodes(approval_id: str, agent_id: str, tool_id: str, id_field: str, flag_field: str) -> list[dict[str, Any]]:
    common = {"amount": _ref(agent_id, "amount"), "branch": _ref("amount_check", "branch")}
    common[id_field] = _ref(agent_id, id_field)
    common[flag_field] = _ref(tool_id, flag_field)
    approved = {**common, "result": _const("approved"), "decision": _ref(approval_id, "decision"), "comment": _ref(approval_id, "comment")}
    rejected = {**common, "result": _const("rejected"), "decision": _ref(approval_id, "decision"), "comment": _ref(approval_id, "comment")}
    auto = {
        **common,
        "result": _const("auto_approved"),
        "decision": _const("approve"),
        "comment": _const("金额低于阈值且校验合规, 自动免审通过"),
    }
    return [
        _end_node("approved_end", "审批通过结束", approved),
        _end_node("rejected_end", "审批驳回结束", rejected),
        _end_node("auto_end", "免审通过结束", auto),
    ]


def _edges(agent_id: str, tool_id: str, approval_id: str) -> list[dict[str, Any]]:
    links = [
        ("edge_start_agent", "start", agent_id, None),
        ("edge_agent_tool", agent_id, tool_id, None),
        ("edge_tool_check", tool_id, "amount_check", None),
        ("edge_check_high", "amount_check", approval_id, "high"),
        ("edge_check_default", "amount_check", "auto_end", "default"),
        ("edge_approval_approve", approval_id, "approved_end", "approve"),
        ("edge_approval_reject", approval_id, "rejected_end", "reject"),
    ]
    return [{"id": eid, "source": src, "target": dst, **({"source_handle": handle} if handle else {})} for eid, src, dst, handle in links]


def _review_ir(spec: dict[str, Any]) -> dict[str, Any]:
    agent_id, tool_id, approval_id = spec["agent_id"], spec["tool_id"], spec["approval_id"]
    nodes = [
        {"id": "start", "type": "start", "config": {"title": "开始"}},
        _extract_node(agent_id, spec["agent_title"], spec["agent_ref"], spec["input_fields"], spec["agent_props"]),
        _check_node(tool_id, spec["tool_title"], spec["tool_id_code"], agent_id, spec["id_field"], spec["tool_props"]),
        _condition_node(agent_id, tool_id, spec["flag_field"], spec["threshold"], spec["branch_label"]),
        _approval_node(approval_id, spec["approval_title"], spec["approver_role"], spec["payload_fields"]),
        *_terminal_nodes(approval_id, agent_id, tool_id, spec["id_field"], spec["flag_field"]),
    ]
    positions = {
        "start": (40, 220),
        agent_id: (280, 220),
        tool_id: (540, 220),
        "amount_check": (800, 220),
        approval_id: (1060, 90),
        "approved_end": (1340, 10),
        "rejected_end": (1340, 190),
        "auto_end": (1060, 360),
    }
    end_props = {key: {"type": typ} for key, typ in spec["end_types"].items()}
    end_props.update({key: {"type": "string"} for key in ("result", "decision", "comment", "branch")})
    end_props["amount"] = {"type": "number"}
    return {
        "schema_version": "1.0",
        "workflow_id": spec["workflow_id"],
        "title": spec["title"],
        "description": spec["description"],
        "input_schema": {"type": "object", "properties": spec["input_properties"], "required": spec["input_fields"]},
        "output_schema": {"type": "object", "properties": end_props},
        "nodes": nodes,
        "edges": _edges(agent_id, tool_id, approval_id),
        "limits": {"run_timeout_seconds": 300, "max_node_executions": 50},
        "ui": {"positions": {nid: {"x": x, "y": y} for nid, (x, y) in positions.items()}},
    }


CONTRACT_CLAUSE_REVIEW_TEMPLATE_IR: dict[str, Any] = _review_ir(
    {
        "workflow_id": "contract_clause_review",
        "title": "合同条款复核",
        "description": "提取合同要素并筛查条款风险; 金额低于 10 万且合规免审, 10 万及以上或条款不合规进入总经理复核。",
        "input_properties": {
            "contract_no": {"type": "string", "title": "合同编号"},
            "amount": {"type": "number", "title": "合同金额"},
            "seller": {"type": "string", "title": "相对方名称"},
        },
        "input_fields": ["contract_no", "amount", "seller"],
        "agent_id": "extract_contract",
        "agent_title": "合同要素提取",
        "agent_ref": "contract_clause_extractor",
        "agent_props": {
            "contract_no": {"type": "string", "title": "合同编号"},
            "amount": {"type": "number", "title": "合同金额"},
            "seller": {"type": "string", "title": "相对方名称"},
            "clause_summary": {"type": "string", "title": "条款摘要"},
        },
        "tool_id": "check_contract",
        "tool_title": "合同风险筛查",
        "tool_id_code": "contract_risk_check",
        "id_field": "contract_no",
        "flag_field": "compliant",
        "tool_props": {
            "contract_no": {"type": "string", "title": "合同编号"},
            "compliant": {"type": "boolean", "title": "条款合规"},
            "risk_level": {"type": "string", "title": "风险等级"},
        },
        "threshold": 100000,
        "branch_label": "大额或条款风险(≥10万/不合规)",
        "approval_id": "gm_approval",
        "approval_title": "总经理合同复核",
        "approver_role": "general_manager",
        "payload_fields": ["contract_no", "amount", "seller", "compliant"],
        "end_types": {"contract_no": "string", "compliant": "boolean"},
    }
)

EXPENSE_REIMBURSEMENT_TEMPLATE_IR: dict[str, Any] = _review_ir(
    {
        "workflow_id": "expense_reimbursement",
        "title": "费用报销审批",
        "description": "提取报销单要素并校验报销制度; 低于 1 万且票据合规自动通过, 1 万及以上或票据不合规由部门经理审批。",
        "input_properties": {
            "expense_no": {"type": "string", "title": "报销单号"},
            "amount": {"type": "number", "title": "报销金额"},
            "applicant": {"type": "string", "title": "报销人"},
        },
        "input_fields": ["expense_no", "amount", "applicant"],
        "agent_id": "extract_expense",
        "agent_title": "报销要素提取",
        "agent_ref": "expense_extractor",
        "agent_props": {
            "expense_no": {"type": "string", "title": "报销单号"},
            "amount": {"type": "number", "title": "报销金额"},
            "applicant": {"type": "string", "title": "报销人"},
            "category": {"type": "string", "title": "费用类别"},
        },
        "tool_id": "check_policy",
        "tool_title": "报销制度校验",
        "tool_id_code": "expense_policy_check",
        "id_field": "expense_no",
        "flag_field": "verified",
        "tool_props": {
            "expense_no": {"type": "string", "title": "报销单号"},
            "verified": {"type": "boolean", "title": "票据合规"},
            "policy_result": {"type": "string", "title": "制度校验结果"},
        },
        "threshold": 10000,
        "branch_label": "大额或票据异常(≥1万/不合规)",
        "approval_id": "dept_approval",
        "approval_title": "部门经理报销审批",
        "approver_role": "dept_manager",
        "payload_fields": ["expense_no", "amount", "applicant", "verified"],
        "end_types": {"expense_no": "string", "verified": "boolean"},
    }
)

HARDENING_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "key": "invoice_approval",
        "title": "发票审核",
        "workflow_id": "invoice_approval",
        "description": "提取发票号码、金额与销售方并查验真伪; 金额低于 5 万元免审直达, 5 万元及以上提交财务主管审批。",
        "description_zh": "提取发票号码、金额与销售方并查验真伪; 金额低于 5 万元免审直达, 5 万元及以上提交财务主管审批。",
        "threshold_amount": 50000,
        "approver_role": "finance_lead",
        "approver_label_zh": "财务主管",
        "input_fields": [
            {"name": "invoice_no", "title": "发票号码", "type": "string", "required": True},
            {"name": "amount", "title": "发票金额", "type": "number", "required": True},
            {"name": "seller", "title": "销售方名称", "type": "string", "required": True},
        ],
        "branch_rules_zh": [
            "amount >= 50000: 进入 finance_lead (财务主管) 审批, "
            "通过走 approved_summary (result=approved), 驳回走 rejected_summary (result=rejected)",
            "amount < 50000: 走 default 免审分支, auto_summary 产出 result=auto_approved; "
            "最终 run 的 end output 字段为 invoice_no/amount/verified/branch",
            "invoice_no 以 INVALID 开头时 verified=false, 但原 IR 免审判断仅按金额阈值; seller (销售方) 为必填项",
        ],
        "operation_guide_zh": (
            "入口路径: 工作台顶部「模板」下拉选择「发票审核」或点击「加载发票审批模板」。 "
            "字段示例: 填写 invoice_no=INV-2026-001 (发票号码), amount=80000 (金额), "
            "seller=示例供应商 (销售方, 必填, 试运行表单可编辑)。 "
            "金额阈值与审批角色: amount >= 50000 进入 finance_lead (财务主管) 审批, "
            "amount < 50000 走 default 免审分支直达 auto_summary。 "
            "通过/驳回结果查看: 审批结果与汇总说明在 approved_summary / rejected_summary / auto_summary 对应汇总节点的 output "
            "(含 result=approved/rejected/auto_approved 与 decision/comment, "
            "见 node_states 中该节点 output; 驳回为 result=rejected 并保留真实 decision/comment); "
            "最终 run 的 end output 字段为 invoice_no/amount/verified/branch (不含 result), "
            "审批结论请按 branch 或汇总节点 output 读取。 "
            "防错提示: invoice_no 以 INVALID 开头(含 INVALID 前缀)会体现在查验字段 verified=false, "
            "但原发票 IR 免审判断仅按金额阈值 (<5 万仍走免审分支), "
            "如需查验异常强制审批可使用合同/报销模板同类 OR 条件规则或另发新版本发票流程; 请勿把含税金额误填为未税金额。"
        ),
        "ir": INVOICE_APPROVAL_TEMPLATE_IR,
    },
    {
        "key": "contract_clause_review",
        "title": "合同条款复核",
        "workflow_id": "contract_clause_review",
        "description": "提取合同编号、金额与相对方并筛查条款风险; 低于 10 万且合规免审, 10 万及以上或不合规提交总经理复核。",
        "description_zh": "提取合同编号、金额与相对方并筛查条款风险; 低于 10 万且合规免审, 10 万及以上或不合规提交总经理复核。",
        "threshold_amount": 100000,
        "approver_role": "general_manager",
        "approver_label_zh": "总经理",
        "input_fields": [
            {"name": "contract_no", "title": "合同编号", "type": "string", "required": True},
            {"name": "amount", "title": "合同金额", "type": "number", "required": True},
            {"name": "seller", "title": "相对方名称", "type": "string", "required": True},
        ],
        "branch_rules_zh": [
            "合同金额 < 100000 元且 compliant=true: default 分支免审通过 (auto_approved)",
            "合同金额 >= 100000 元或 compliant=false: high 分支进入总经理合同复核, 输出 approved 或 rejected",
        ],
        "operation_guide_zh": (
            "入口路径: 工作台「模板」下拉选择「合同条款复核」。 "
            "字段示例: contract_no=HT-2026-001, amount=5000, seller=华东供应商(合同编号以 RISK 开头会判定 compliant=false)。 "
            "金额阈值与审批角色: >= 100000 元或 compliant=false 进入总经理 general_manager 复核, 其余免审。 "
            "通过/驳回含义: 审批中心通过后 result=approved; 驳回后 result=rejected 并附审批意见 comment。 "
            "防错提示: 即使金额仅 5000 元, 只要编号触发 RISK 不合规也会强制进入总经理审批, 切勿误以为小额必免审。"
        ),
        "ir": CONTRACT_CLAUSE_REVIEW_TEMPLATE_IR,
    },
    {
        "key": "expense_reimbursement",
        "title": "费用报销审批",
        "workflow_id": "expense_reimbursement",
        "description": "提取报销单号、金额与报销人并校验报销制度; 低于 1 万且合规自动通过, 1 万及以上或不合规由部门经理审批。",
        "description_zh": "提取报销单号、金额与报销人并校验报销制度; 低于 1 万且合规自动通过, 1 万及以上或不合规由部门经理审批。",
        "threshold_amount": 10000,
        "approver_role": "dept_manager",
        "approver_label_zh": "部门经理",
        "input_fields": [
            {"name": "expense_no", "title": "报销单号", "type": "string", "required": True},
            {"name": "amount", "title": "报销金额", "type": "number", "required": True},
            {"name": "applicant", "title": "报销人", "type": "string", "required": True},
        ],
        "branch_rules_zh": [
            "报销金额 < 10000 元且 verified=true: default 分支免审通过 (auto_approved)",
            "报销金额 >= 10000 元或 verified=false: high 分支进入部门经理审批, 输出 approved 或 rejected",
        ],
        "operation_guide_zh": (
            "入口路径: 工作台「模板」下拉选择「费用报销审批」。 "
            "字段示例: expense_no=BX-2026-001, amount=8000, applicant=张三(报销单号以 INVALID 开头会判定 verified=false)。 "
            "金额阈值与审批角色: >= 10000 元或 verified=false 进入部门经理 dept_manager 审批, 其余自动通过。 "
            "通过/驳回含义: 批准后 result=approved 进入报销付款依据, 驳回后 result=rejected 需员工整改重提。 "
            "防错提示: 低额但票据无效(INVALID)仍会挂起待审, 请确认 expense_no 与发票原件一致。"
        ),
        "ir": EXPENSE_REIMBURSEMENT_TEMPLATE_IR,
    },
)


def builtin_business_templates() -> list[dict[str, Any]]:
    """Return deep copies of the preset Chinese business template catalog."""
    return copy.deepcopy(list(HARDENING_TEMPLATES))


def get_business_template(key: str) -> dict[str, Any] | None:
    """Return one preset business template metadata item by key or workflow_id."""
    for item in HARDENING_TEMPLATES:
        if item["key"] == key or item["workflow_id"] == key:
            return copy.deepcopy(item)
    return None
