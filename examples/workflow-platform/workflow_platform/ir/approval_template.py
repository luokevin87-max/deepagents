"""Built-in invoice approval template IR (`workflow_id: "invoice_approval"`)."""

from __future__ import annotations

from typing import Any

INVOICE_APPROVAL_TEMPLATE_IR: dict[str, Any] = {
    "schema_version": "1.0",
    "workflow_id": "invoice_approval",
    "title": "发票人工审批(大额财务主管审批)",
    "description": "小额免审直达汇总; 大额进入财务主管审批, approve 与 reject 分别进入通过/驳回归结, 禁止驳回回边。",
    "input_schema": {
        "type": "object",
        "properties": {
            "invoice_no": {"type": "string", "title": "发票号码"},
            "amount": {"type": "number", "title": "发票金额"},
            "seller": {"type": "string", "title": "销售方名称"},
        },
        "required": ["invoice_no", "amount"],
    },
    "output_schema": {
        "type": "object",
        "properties": {
            "invoice_no": {"type": "string"},
            "amount": {"type": "number"},
            "verified": {"type": "boolean"},
            "branch": {"type": "string"},
            "decision": {"type": "string"},
        },
    },
    "nodes": [
        {"id": "start", "type": "start", "config": {"title": "开始"}},
        {
            "id": "extract_invoice",
            "type": "agent",
            "config": {
                "title": "发票要素提取",
                "agent_ref": "invoice_extractor",
                "inputs": {
                    "invoice_no": {"type": "ref", "content": ["start", "invoice_no"]},
                    "amount": {"type": "ref", "content": ["start", "amount"]},
                    "seller": {"type": "ref", "content": ["start", "seller"]},
                },
            },
            "output_schema": {
                "type": "object",
                "properties": {
                    "invoice_no": {"type": "string", "title": "发票号码"},
                    "amount": {"type": "number", "title": "发票金额"},
                    "seller": {"type": "string", "title": "销售方"},
                    "category": {"type": "string", "title": "费用类别"},
                },
            },
        },
        {
            "id": "verify_invoice",
            "type": "tool",
            "config": {
                "title": "发票查验",
                "tool_id": "invoice_verify",
                "tool_version": "1.0.0",
                "inputs": {
                    "invoice_no": {"type": "ref", "content": ["extract_invoice", "invoice_no"]},
                    "amount": {"type": "ref", "content": ["extract_invoice", "amount"]},
                },
            },
            "output_schema": {
                "type": "object",
                "properties": {
                    "invoice_no": {"type": "string", "title": "发票号码"},
                    "verified": {"type": "boolean", "title": "查验通过"},
                    "risk_level": {"type": "string", "title": "风险等级"},
                },
            },
        },
        {
            "id": "amount_check",
            "type": "condition",
            "config": {
                "title": "金额分级",
                "branches": [
                    {
                        "handle": "high",
                        "label": "大额发票(≥5万)",
                        "combinator": "and",
                        "conditions": [
                            {
                                "left": {"type": "ref", "content": ["extract_invoice", "amount"]},
                                "op": "gte",
                                "right": {"type": "constant", "content": 50000},
                            }
                        ],
                    }
                ],
            },
            "output_schema": {
                "type": "object",
                "properties": {"branch": {"type": "string", "title": "命中分支"}},
            },
        },
        {
            "id": "finance_approval",
            "type": "approval",
            "config": {
                "title": "财务主管审批",
                "approver_role": "finance_lead",
                "payload_fields": ["invoice_no", "amount", "seller", "verified"],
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
        },
        {
            "id": "approved_summary",
            "type": "assign",
            "config": {
                "title": "审批通过结果",
                "values": {
                    "result": {"type": "constant", "content": "approved"},
                    "decision": {"type": "ref", "content": ["finance_approval", "decision"]},
                    "comment": {"type": "ref", "content": ["finance_approval", "comment"]},
                    "amount": {"type": "ref", "content": ["extract_invoice", "amount"]},
                },
            },
            "output_schema": {
                "type": "object",
                "properties": {
                    "result": {"type": "string"},
                    "decision": {"type": "string"},
                    "comment": {"type": "string"},
                    "amount": {"type": "number"},
                },
            },
        },
        {
            "id": "rejected_summary",
            "type": "assign",
            "config": {
                "title": "审批驳回结果",
                "values": {
                    "result": {"type": "constant", "content": "rejected"},
                    "decision": {"type": "ref", "content": ["finance_approval", "decision"]},
                    "comment": {"type": "ref", "content": ["finance_approval", "comment"]},
                    "amount": {"type": "ref", "content": ["extract_invoice", "amount"]},
                },
            },
            "output_schema": {
                "type": "object",
                "properties": {
                    "result": {"type": "string"},
                    "decision": {"type": "string"},
                    "comment": {"type": "string"},
                    "amount": {"type": "number"},
                },
            },
        },
        {
            "id": "auto_summary",
            "type": "assign",
            "config": {
                "title": "小额免审结果",
                "values": {
                    "result": {"type": "constant", "content": "auto_approved"},
                    "decision": {"type": "constant", "content": "approve"},
                    "amount": {"type": "ref", "content": ["extract_invoice", "amount"]},
                },
            },
            "output_schema": {
                "type": "object",
                "properties": {
                    "result": {"type": "string"},
                    "decision": {"type": "string"},
                    "amount": {"type": "number"},
                },
            },
        },
        {
            "id": "end",
            "type": "end",
            "config": {
                "title": "结束",
                "outputs": {
                    "invoice_no": {"type": "ref", "content": ["extract_invoice", "invoice_no"]},
                    "amount": {"type": "ref", "content": ["extract_invoice", "amount"]},
                    "verified": {"type": "ref", "content": ["verify_invoice", "verified"]},
                    "branch": {"type": "ref", "content": ["amount_check", "branch"]},
                },
            },
        },
    ],
    "edges": [
        {"id": "edge_start_extract", "source": "start", "target": "extract_invoice"},
        {"id": "edge_extract_verify", "source": "extract_invoice", "target": "verify_invoice"},
        {"id": "edge_verify_check", "source": "verify_invoice", "target": "amount_check"},
        {"id": "edge_check_high", "source": "amount_check", "target": "finance_approval", "source_handle": "high"},
        {"id": "edge_check_default", "source": "amount_check", "target": "auto_summary", "source_handle": "default"},
        {"id": "edge_approval_approve", "source": "finance_approval", "target": "approved_summary", "source_handle": "approve"},
        {"id": "edge_approval_reject", "source": "finance_approval", "target": "rejected_summary", "source_handle": "reject"},
        {"id": "edge_approved_end", "source": "approved_summary", "target": "end"},
        {"id": "edge_rejected_end", "source": "rejected_summary", "target": "end"},
        {"id": "edge_auto_end", "source": "auto_summary", "target": "end"},
    ],
    "limits": {"run_timeout_seconds": 300, "max_node_executions": 50},
    "ui": {
        "positions": {
            "start": {"x": 40, "y": 220},
            "extract_invoice": {"x": 280, "y": 220},
            "verify_invoice": {"x": 540, "y": 220},
            "amount_check": {"x": 800, "y": 220},
            "finance_approval": {"x": 1060, "y": 90},
            "approved_summary": {"x": 1340, "y": 10},
            "rejected_summary": {"x": 1340, "y": 180},
            "auto_summary": {"x": 1060, "y": 360},
            "end": {"x": 1620, "y": 220},
        }
    },
}
