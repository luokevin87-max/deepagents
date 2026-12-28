"""Unit tests for Workflow IR values, Chinese validator, and StateGraph compiler."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

import pytest
from langgraph.checkpoint.memory import MemorySaver

from workflow_platform.compiler import NodeExecutionError, compile_workflow
from workflow_platform.ir.schema import ValidationReport, WorkflowIRValidationError
from workflow_platform.ir.template_data import INVOICE_TEMPLATE_IR
from workflow_platform.ir.validate import (
    build_variable_catalog,
    compute_ir_sha256,
    validate_workflow,
)
from workflow_platform.ir.values import resolve_flow_value
from workflow_platform.registry import (
    ToolDefinition,
    ToolRegistry,
)


def _clone_ir() -> dict[str, Any]:
    return copy.deepcopy(INVOICE_TEMPLATE_IR)


def _codes(report: ValidationReport) -> set[str]:
    return {issue.code for issue in report.issues}


def test_invoice_template_validates_and_compiles_with_memory_saver() -> None:
    report = validate_workflow(INVOICE_TEMPLATE_IR)
    assert report.valid is True, report.model_dump()
    graph = compile_workflow(INVOICE_TEMPLATE_IR)
    assert isinstance(graph.checkpointer, MemorySaver)


async def test_compile_executes_and_resolves_all_flow_value_kinds() -> None:
    events: list[dict[str, Any]] = []

    async def on_event(event: dict[str, Any]) -> None:
        events.append(event)

    graph = compile_workflow(INVOICE_TEMPLATE_IR, on_node_event=on_event)
    state = await graph.ainvoke(
        {
            "inputs": {"invoice_no": "INV-100", "amount": 321.5, "seller": "测试供应商"},
            "node_outputs": {},
            "meta": {"run_id": "r-unit"},
            "result": {},
        },
        config={"configurable": {"thread_id": "wf-unit-t1"}},
    )
    assert state["result"] == {
        "invoice_no": "INV-100",
        "amount": 321.5,
        "verified": True,
        "risk_level": "low",
        "summary": "发票 INV-100(金额 321.5 元)查验结果:true",
    }
    assert set(state["node_outputs"]) == {
        "start",
        "extract_invoice",
        "verify_invoice",
        "summary",
        "end",
    }
    expected_pairs = [
        (f"{kind}:{node_id}",)
        for node_id in ("start", "extract_invoice", "verify_invoice", "summary", "end")
        for kind in ("node.started", "node.completed")
    ]
    actual = [(f"{e['kind']}:{e['node_id']}",) for e in events]
    assert actual == expected_pairs

    const_val = resolve_flow_value(
        {"type": "constant", "content": 42},
        {"inputs": {}, "node_outputs": {}},
        "start",
    )
    ref_val = resolve_flow_value(
        {"type": "ref", "content": ["extract_invoice", "amount"]},
        state,
        "start",
    )
    tpl_val = resolve_flow_value(
        {"type": "template", "content": "号码={{ extract_invoice.invoice_no }} / 金额={{ extract_invoice.amount }}"},
        state,
        "start",
    )
    assert const_val == 42
    assert ref_val == 321.5
    assert tpl_val == "号码=INV-100 / 金额=321.5"


@pytest.mark.parametrize(
    ("mutate", "expected_code"),
    [
        (lambda ir: ir["nodes"].append(dict(ir["nodes"][1])), "duplicate_node_id"),
        (lambda ir: ir["nodes"][2]["config"].update(tool_id="ghost_tool"), "unknown_tool"),
        (lambda ir: ir["nodes"][1]["config"].update(agent_ref="ghost_agent"), "unknown_agent_ref"),
        (lambda ir: ir["nodes"][2]["config"]["inputs"].pop("invoice_no"), "required_input_unbound"),
        (
            lambda ir: ir["edges"].append({"id": "back_edge", "source": "summary", "target": "extract_invoice"}),
            "cycle_detected",
        ),
        (
            lambda ir: ir["nodes"].append({"id": "orphan_end", "type": "end", "config": {"outputs": {}}}),
            "unreachable_node",
        ),
        (
            lambda ir: ir["edges"].append({"id": "to_start", "source": "summary", "target": "start"}),
            "start_incoming",
        ),
        (
            lambda ir: ir["edges"].append({"id": "from_end", "source": "end", "target": "verify_invoice"}),
            "end_outgoing",
        ),
        (
            lambda ir: ir.update(edges=[e for e in ir["edges"] if e["id"] != "edge_summary_end"]),
            "missing_outgoing",
        ),
        (
            lambda ir: ir["nodes"][2]["config"]["inputs"].update(invoice_no={"type": "ref", "content": ["summary", "invoice_no"]}),
            "ref_not_upstream",
        ),
        (
            lambda ir: ir["nodes"][3]["config"]["values"].update(extra={"type": "ref", "content": ["ghost", "field"]}),
            "ref_unknown_node",
        ),
        (
            lambda ir: ir["nodes"][2]["config"]["inputs"].update(amount={"type": "ref", "content": ["start", "invoice_no"]}),
            "ref_type_mismatch",
        ),
        (
            lambda ir: ir["nodes"][3]["config"]["values"].update(bad={"type": "template", "content": "{{extract_invoice.__class__}}"}),
            "template_placeholder_forbidden",
        ),
        (
            lambda ir: ir["nodes"][3]["config"]["values"].update(bad={"type": "expression", "content": "1+1"}),
            "expression_forbidden",
        ),
        (lambda ir: ir.update(input_schema={"type": "not-a-real-type"}), "invalid_input_schema"),
        (lambda ir: ir["limits"].update(max_node_executions=0), "limits_invalid"),
        (lambda ir: ir["limits"].update(run_timeout_seconds=-10), "limits_invalid"),
        (lambda ir: ir.update(nodes=[]), "nodes_empty"),
    ],
)
def test_chinese_validation_reports_locate_faults(mutate: Callable[[dict[str, Any]], None], expected_code: str) -> None:
    ir = _clone_ir()
    mutate(ir)
    report = validate_workflow(ir)
    assert report.valid is False
    assert expected_code in _codes(report), (expected_code, report.model_dump())
    matching = [i for i in report.issues if i.code == expected_code]
    assert all(i.message_zh.strip() for i in matching)
    with pytest.raises(WorkflowIRValidationError):
        compile_workflow(ir)


def test_ir_sha256_ignores_positions_and_array_order() -> None:
    base = _clone_ir()
    moved = _clone_ir()
    moved["ui"]["positions"]["start"] = {"x": 999, "y": 888}
    moved["nodes"] = list(reversed(moved["nodes"]))
    moved["edges"] = list(reversed(moved["edges"]))
    assert compute_ir_sha256(base) == compute_ir_sha256(moved)

    changed = _clone_ir()
    changed["nodes"][3]["config"]["values"]["summary"]["content"] = "改了模板"
    assert compute_ir_sha256(base) != compute_ir_sha256(changed)


def test_variable_catalog_only_contains_upstream_fields() -> None:
    catalog = build_variable_catalog(INVOICE_TEMPLATE_IR)
    extract_fields = {item["field"] for item in catalog["extract_invoice"]}
    assert extract_fields == {"invoice_no", "amount", "seller"}
    verify_nodes = {item["node_id"] for item in catalog["verify_invoice"]}
    assert verify_nodes == {"start", "extract_invoice"}
    end_fields = {item["field"] for item in catalog["end"]}
    assert "verified" in end_fields and "invoice_no" in end_fields


async def test_tool_runtime_schema_failure_stops_downstream_and_emits_node_failed() -> None:
    calls: list[str] = []

    def boom(_inputs: Mapping[str, Any]) -> Mapping[str, Any]:
        calls.append("boom")
        msg = "发票台账服务连接超时"
        raise RuntimeError(msg)

    tools = ToolRegistry(
        [
            ToolDefinition(
                tool_id="invoice_verify",
                title="发票真伪查验",
                input_schema={"type": "object", "properties": {"invoice_no": {"type": "string"}}, "required": ["invoice_no"]},
                output_schema={"type": "object"},
                runner=boom,
            )
        ]
    )
    events: list[dict[str, Any]] = []

    async def on_event(event: dict[str, Any]) -> None:
        events.append(event)

    graph = compile_workflow(
        INVOICE_TEMPLATE_IR,
        tool_registry=tools,
        on_node_event=on_event,
    )
    with pytest.raises(NodeExecutionError, match="发票台账服务连接超时") as exc_info:
        await graph.ainvoke(
            {"inputs": {"invoice_no": "INV-7", "amount": 50, "seller": "甲"}, "node_outputs": {}, "meta": {}, "result": {}},
            config={"configurable": {"thread_id": "wf-fail-node"}},
        )

    assert exc_info.value.node_id == "verify_invoice"
    kinds = [(e["kind"], e.get("node_id")) for e in events]
    assert ("node.failed", "verify_invoice") in kinds
    assert ("node.started", "summary") not in kinds
    assert ("node.started", "end") not in kinds
    assert calls == ["boom"]
