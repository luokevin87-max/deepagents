"""Built-in parallel template: 发票要素提取 → 并行查验与预算 → 汇总."""

from typing import Any

PARALLEL_INVOICE_TEMPLATE_IR: dict[str, Any] = {
    "schema_version": "1.0",
    "workflow_id": "invoice_parallel",
    "title": "发票并行审核(税务查验 ∥ 预算核对)",
    "description": "演示 parallel_fork 双分支扇出与 parallel_join 后支配汇合,汇合后汇总各分支独立 node_outputs。",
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
            "verified": {"type": "boolean"},
            "budget_ok": {"type": "boolean"},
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
                    "category": {"type": "string", "title": "费用类别"},
                },
            },
        },
        {
            "id": "reviews_fork",
            "type": "parallel_fork",
            "config": {"title": "并行审核开始"},
        },
        {
            "id": "tax_review",
            "type": "tool",
            "config": {
                "title": "税务真伪查验",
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
            "id": "budget_review",
            "type": "assign",
            "config": {
                "title": "预算额度核对",
                "values": {
                    "budget_ok": {"type": "constant", "content": True},
                    "amount": {"type": "ref", "content": ["extract_invoice", "amount"]},
                    "budget_note": {"type": "template", "content": "金额 {{extract_invoice.amount}} 元已核对部门预算"},
                },
            },
            "output_schema": {
                "type": "object",
                "properties": {
                    "budget_ok": {"type": "boolean", "title": "预算通过"},
                    "amount": {"type": "number", "title": "预算金额"},
                    "budget_note": {"type": "string", "title": "预算说明"},
                },
            },
        },
        {
            "id": "reviews_join",
            "type": "parallel_join",
            "config": {"title": "并行审核汇合"},
        },
        {
            "id": "summary",
            "type": "assign",
            "config": {
                "title": "并行结果汇总",
                "values": {
                    "invoice_no": {"type": "ref", "content": ["extract_invoice", "invoice_no"]},
                    "verified": {"type": "ref", "content": ["tax_review", "verified"]},
                    "budget_ok": {"type": "ref", "content": ["budget_review", "budget_ok"]},
                    "summary": {
                        "type": "template",
                        "content": "发票 {{extract_invoice.invoice_no}} 查验={{tax_review.verified}} 预算通过={{budget_review.budget_ok}}",
                    },
                },
            },
            "output_schema": {
                "type": "object",
                "properties": {
                    "invoice_no": {"type": "string"},
                    "verified": {"type": "boolean"},
                    "budget_ok": {"type": "boolean"},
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
                    "verified": {"type": "ref", "content": ["summary", "verified"]},
                    "budget_ok": {"type": "ref", "content": ["summary", "budget_ok"]},
                    "summary": {"type": "ref", "content": ["summary", "summary"]},
                },
            },
        },
    ],
    "edges": [
        {"id": "edge_start_extract", "source": "start", "target": "extract_invoice"},
        {"id": "edge_extract_fork", "source": "extract_invoice", "target": "reviews_fork"},
        {"id": "edge_fork_tax", "source": "reviews_fork", "target": "tax_review", "source_handle": "branch_1"},
        {"id": "edge_fork_budget", "source": "reviews_fork", "target": "budget_review", "source_handle": "branch_2"},
        {"id": "edge_tax_join", "source": "tax_review", "target": "reviews_join", "target_handle": "in_1"},
        {"id": "edge_budget_join", "source": "budget_review", "target": "reviews_join", "target_handle": "in_2"},
        {"id": "edge_join_summary", "source": "reviews_join", "target": "summary"},
        {"id": "edge_summary_end", "source": "summary", "target": "end"},
    ],
    "limits": {"run_timeout_seconds": 300, "max_node_executions": 50},
    "ui": {
        "positions": {
            "start": {"x": 40, "y": 220},
            "extract_invoice": {"x": 280, "y": 220},
            "reviews_fork": {"x": 540, "y": 220},
            "tax_review": {"x": 800, "y": 110},
            "budget_review": {"x": 800, "y": 330},
            "reviews_join": {"x": 1060, "y": 220},
            "summary": {"x": 1320, "y": 220},
            "end": {"x": 1580, "y": 220},
        },
    },
}
