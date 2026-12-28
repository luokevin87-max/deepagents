"""Built-in linear template: 发票要素提取 → 查验 → 汇总."""

from __future__ import annotations

from typing import Any

INVOICE_TEMPLATE_IR: dict[str, Any] = {
    "schema_version": "1.0",
    "workflow_id": "invoice_minimal",
    "title": "发票要素提取 → 查验 → 汇总",
    "description": "演示开始、AI 助手要素提取、工具查验、结果汇总与结束的最小固定工作流。",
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
            "risk_level": {"type": "string"},
            "summary": {"type": "string"},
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
            "id": "summary",
            "type": "assign",
            "config": {
                "title": "结果汇总",
                "values": {
                    "invoice_no": {"type": "ref", "content": ["verify_invoice", "invoice_no"]},
                    "amount": {"type": "ref", "content": ["extract_invoice", "amount"]},
                    "verified": {"type": "ref", "content": ["verify_invoice", "verified"]},
                    "risk_level": {"type": "ref", "content": ["verify_invoice", "risk_level"]},
                    "summary": {
                        "type": "template",
                        "content": "发票 {{extract_invoice.invoice_no}}(金额 {{extract_invoice.amount}} 元)查验结果:{{verify_invoice.verified}}",
                    },
                },
            },
            "output_schema": {
                "type": "object",
                "properties": {
                    "invoice_no": {"type": "string"},
                    "amount": {"type": "number"},
                    "verified": {"type": "boolean"},
                    "risk_level": {"type": "string"},
                    "summary": {"type": "string"},
                },
            },
        },
        {
            "id": "end",
            "type": "end",
            "config": {
                "title": "结束",
                "outputs": {
                    "invoice_no": {"type": "ref", "content": ["summary", "invoice_no"]},
                    "amount": {"type": "ref", "content": ["summary", "amount"]},
                    "verified": {"type": "ref", "content": ["summary", "verified"]},
                    "risk_level": {"type": "ref", "content": ["summary", "risk_level"]},
                    "summary": {"type": "ref", "content": ["summary", "summary"]},
                },
            },
        },
    ],
    "edges": [
        {"id": "edge_start_extract", "source": "start", "target": "extract_invoice"},
        {"id": "edge_extract_verify", "source": "extract_invoice", "target": "verify_invoice"},
        {"id": "edge_verify_summary", "source": "verify_invoice", "target": "summary"},
        {"id": "edge_summary_end", "source": "summary", "target": "end"},
    ],
    "limits": {"run_timeout_seconds": 300, "max_node_executions": 50},
    "ui": {
        "positions": {
            "start": {"x": 40, "y": 200},
            "extract_invoice": {"x": 300, "y": 200},
            "verify_invoice": {"x": 580, "y": 200},
            "summary": {"x": 860, "y": 200},
            "end": {"x": 1140, "y": 200},
        }
    },
}
