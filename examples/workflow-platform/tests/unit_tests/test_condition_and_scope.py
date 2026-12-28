"""Unit tests for condition routing, dominator scope, cycle handles, and canonical hash."""

from __future__ import annotations

import copy
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from workflow_platform.compiler import compile_workflow
from workflow_platform.ir.condition import DEFAULT_HANDLE, choose_branch_handle, evaluate_condition_rule
from workflow_platform.ir.dominator import compute_dominators, dominator_upstream
from workflow_platform.ir.schema import IRNode, ValidationReport, WorkflowIRValidationError
from workflow_platform.ir.template_data import CONDITION_INVOICE_TEMPLATE_IR
from workflow_platform.ir.validate import build_variable_catalog, compute_ir_sha256, validate_workflow
from workflow_platform.registry import AgentRegistry, ToolRegistry, default_agent_registry, default_tool_registry
from workflow_platform.server import create_app

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping


def _clone_condition_ir() -> dict[str, Any]:
    return copy.deepcopy(CONDITION_INVOICE_TEMPLATE_IR)


def _codes(report: ValidationReport) -> set[str]:
    return {issue.code for issue in report.issues}


def _initial_state(inputs: dict[str, Any]) -> dict[str, Any]:
    return {"inputs": inputs, "node_outputs": {}, "meta": {"run_id": "r-cond"}, "result": {}}


async def _run_condition(amount: float) -> tuple[dict[str, Any], list[str], dict[str, int]]:
    events: list[dict[str, Any]] = []
    calls: dict[str, int] = {}

    async def on_event(event: dict[str, Any]) -> None:
        events.append(event)

    ir = _clone_condition_ir()
    agents = default_agent_registry()
    tools = default_tool_registry()
    orig_agent = agents.get("invoice_extractor")
    orig_tool = tools.get("invoice_verify")
    assert orig_agent is not None and orig_tool is not None

    def count_agent(payload: Mapping[str, Any]) -> Mapping[str, Any]:
        calls["extract"] = calls.get("extract", 0) + 1
        return orig_agent.runner(payload)

    def count_tool(payload: Mapping[str, Any]) -> Mapping[str, Any]:
        calls["verify"] = calls.get("verify", 0) + 1
        return orig_tool.runner(payload)

    agent_reg = AgentRegistry([replace(orig_agent, runner=count_agent)])
    tool_reg = ToolRegistry([replace(orig_tool, runner=count_tool)])

    graph = compile_workflow(ir, agent_registry=agent_reg, tool_registry=tool_reg, on_node_event=on_event)
    final = await graph.ainvoke(
        _initial_state({"invoice_no": "INV-COND-1", "amount": amount, "seller": "测试公司"}),
        config={"configurable": {"thread_id": f"cond-{amount}"}},
    )
    completed = [e["node_id"] for e in events if e["kind"] == "node.completed"]
    return final, completed, calls


async def test_condition_small_amount_takes_only_default_branch() -> None:
    state, completed, calls = await _run_condition(1280)
    assert completed == ["start", "extract_invoice", "verify_invoice", "amount_check", "summary", "end"]
    assert "high_summary" not in state["node_outputs"]
    assert state["node_outputs"]["amount_check"]["branch"] == "default"
    assert state["result"]["branch"] == "default"
    assert "常规流程" in state["node_outputs"]["summary"]["summary"]
    assert "default" in state["result"]["summary"]
    assert calls == {"extract": 1, "verify": 1}


async def test_condition_large_amount_takes_only_high_branch() -> None:
    state, completed, calls = await _run_condition(60000)
    assert completed == ["start", "extract_invoice", "verify_invoice", "amount_check", "high_summary", "end"]
    assert "summary" not in state["node_outputs"]
    assert state["node_outputs"]["high_summary"]["risk_level"] == "high"
    assert state["result"]["branch"] == "high"
    assert "重点复核" in state["result"]["summary"] or "重点复核" in state["node_outputs"]["high_summary"]["summary"]
    assert calls == {"extract": 1, "verify": 1}


async def test_condition_threshold_boundary_50000_goes_high() -> None:
    _, completed, _ = await _run_condition(50000)
    assert "high_summary" in completed and "summary" not in completed


def test_condition_branch_order_and_default_fallback() -> None:
    node = IRNode.model_validate(
        {
            "id": "cond",
            "type": "condition",
            "config": {
                "branches": [
                    {
                        "handle": "second_priority",
                        "conditions": [
                            {
                                "left": {"type": "ref", "content": ["extract_invoice", "amount"]},
                                "op": "gte",
                                "right": {"type": "constant", "content": 10},
                            }
                        ],
                    },
                    {
                        "handle": "first_in_array_but_second_match",
                        "conditions": [
                            {
                                "left": {"type": "ref", "content": ["extract_invoice", "amount"]},
                                "op": "gte",
                                "right": {"type": "constant", "content": 1},
                            }
                        ],
                    },
                ]
            },
        }
    )
    state = {"inputs": {}, "node_outputs": {"extract_invoice": {"amount": 20}}}
    assert choose_branch_handle(node, state, "start") == "second_priority"
    state_small = {"inputs": {}, "node_outputs": {"extract_invoice": {"amount": 5}}}
    assert choose_branch_handle(node, state_small, "start") == "first_in_array_but_second_match"
    state_zero = {"inputs": {}, "node_outputs": {"extract_invoice": {"amount": 0}}}
    assert choose_branch_handle(node, state_zero, "start") == DEFAULT_HANDLE


@pytest.mark.parametrize(
    ("left", "op", "right", "expected"),
    [
        (5, "eq", 5.0, True),
        (5, "neq", 6, True),
        (7, "gt", 5, True),
        (5, "gte", 5, True),
        (3, "lt", 5, True),
        (5, "lte", 5, True),
        ("vip", "in", ["vip", "svip"], True),
        ("高危", "in", "低风险/正常", False),
        ("发票有误", "contains", "有误", True),
        ([1, 2], "contains", 2, True),
        ("", "is_empty", None, True),
        ([], "is_empty", None, True),
        ("ok", "not_empty", None, True),
    ],
)
def test_condition_operators(left: object, op: str, right: object, expected: object) -> None:
    conditions = [{"left": {"type": "constant", "content": left}, "op": op, "right": {"type": "constant", "content": right}}]
    assert evaluate_condition_rule(conditions, "and", {}, "start") is expected


def test_condition_combinator_or() -> None:
    conditions = [
        {"left": {"type": "constant", "content": 1}, "op": "gt", "right": {"type": "constant", "content": 10}},
        {"left": {"type": "constant", "content": 1}, "op": "eq", "right": {"type": "constant", "content": 1}},
    ]
    assert evaluate_condition_rule(conditions, "or", {}, "start") is True
    assert evaluate_condition_rule(conditions, "and", {}, "start") is False


def _diamond_ir() -> dict[str, Any]:
    """Start -> cond(high/default) -> b_high/b_low -> merge -> end (sibling branches join)."""
    return {
        "schema_version": "1.0",
        "workflow_id": "diamond_scope",
        "input_schema": {
            "type": "object",
            "properties": {"amount": {"type": "number"}, "invoice_no": {"type": "string"}},
            "required": ["amount"],
        },
        "nodes": [
            {"id": "start", "type": "start", "config": {}},
            {
                "id": "cond",
                "type": "condition",
                "output_schema": {"type": "object", "properties": {"branch": {"type": "string"}}},
                "config": {
                    "title": "条件判断",
                    "branches": [
                        {
                            "handle": "high",
                            "conditions": [
                                {
                                    "left": {"type": "ref", "content": ["start", "amount"]},
                                    "op": "gte",
                                    "right": {"type": "constant", "content": 100},
                                }
                            ],
                        }
                    ],
                },
            },
            {"id": "b_high", "type": "assign", "config": {"title": "大额分支", "values": {"tag": {"type": "constant", "content": "H"}}}},
            {"id": "b_low", "type": "assign", "config": {"title": "小额分支", "values": {"tag": {"type": "constant", "content": "L"}}}},
            {
                "id": "merge",
                "type": "assign",
                "config": {"title": "汇合汇总", "values": {"ok": {"type": "constant", "content": True}}},
            },
            {"id": "end", "type": "end", "config": {"outputs": {"amount": {"type": "ref", "content": ["start", "amount"]}}}},
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "cond"},
            {"id": "e2", "source": "cond", "target": "b_high", "source_handle": "high"},
            {"id": "e3", "source": "cond", "target": "b_low", "source_handle": "default"},
            {"id": "e4", "source": "b_high", "target": "merge"},
            {"id": "e5", "source": "b_low", "target": "merge"},
            {"id": "e6", "source": "merge", "target": "end"},
        ],
    }


def test_dominator_set_and_catalog_exclude_mutually_exclusive_branches() -> None:
    ir = _diamond_ir()
    report = validate_workflow(ir)
    assert report.valid is True, report.model_dump()
    out_edges = {n["id"]: [] for n in ir["nodes"]}
    in_edges = {n["id"]: [] for n in ir["nodes"]}
    for e in ir["edges"]:
        out_edges[e["source"]].append(e["target"])
        in_edges[e["target"]].append(e["source"])
    dom = compute_dominators(out_edges, in_edges, list(out_edges), "start")
    assert dominator_upstream(dom, "merge") == {"start", "cond"}
    assert dominator_upstream(dom, "b_high") == {"start", "cond"}
    assert "b_low" not in dominator_upstream(dom, "merge")

    catalog = build_variable_catalog(ir)
    merge_sources = {item["node_id"] for item in catalog["merge"]}
    assert merge_sources == {"start", "cond"}
    assert "tag" not in {item["field"] for item in catalog["merge"]}
    assert {item["node_id"] for item in catalog["b_high"]} == {"start", "cond"}


def test_non_dominator_ancestor_reference_is_rejected_with_chinese_message() -> None:
    ir = _diamond_ir()
    # `b_high` IS an ordinary ancestor of `merge`, but not a dominator (path via b_low bypasses it).
    ir["nodes"][4]["config"]["values"]["bad_tag"] = {"type": "ref", "content": ["b_high", "tag"]}
    # Sibling branch node reference.
    ir["nodes"][2]["config"]["values"]["bad_sibling"] = {"type": "ref", "content": ["b_low", "tag"]}
    report = validate_workflow(ir)
    assert report.valid is False
    scope_issues = [i for i in report.issues if i.code == "ref_not_upstream"]
    by_field = {i.field_path: i for i in scope_issues}
    assert "values.bad_tag" in by_field
    assert "values.bad_sibling" in by_field
    assert "支配上游" in by_field["values.bad_tag"].message_zh
    assert by_field["values.bad_tag"].node_id == "merge"


@pytest.mark.parametrize(
    ("mutate", "expected_code"),
    [
        (
            lambda ir: ir.update(edges=[e for e in ir["edges"] if e["id"] != "edge_check_default"]),
            "condition_default_missing",
        ),
        (
            lambda ir: ir["edges"].append({"id": "static_bypass", "source": "amount_check", "target": "end"}),
            "condition_handle_required",
        ),
        (
            lambda ir: ir["edges"].append({"id": "dup_high", "source": "amount_check", "target": "end", "source_handle": "high"}),
            "condition_duplicate_handle",
        ),
        (
            lambda ir: ir["edges"].append({"id": "unknown_h", "source": "amount_check", "target": "end", "source_handle": "ghost"}),
            "condition_unknown_handle",
        ),
        (
            lambda ir: ir["nodes"][3]["config"]["branches"].append(
                {
                    "handle": "medium",
                    "conditions": [{"left": {"type": "constant", "content": 1}, "op": "eq", "right": {"type": "constant", "content": 1}}],
                }
            ),
            "condition_branch_unconnected",
        ),
        (
            lambda ir: ir["edges"].append({"id": "ordinary_handle", "source": "start", "target": "verify_invoice", "source_handle": "x"}),
            "unexpected_source_handle",
        ),
        (
            lambda ir: ir["nodes"][3]["config"]["branches"].append(copy.deepcopy(ir["nodes"][3]["config"]["branches"][0])),
            "condition_duplicate_handle",
        ),
        (
            lambda ir: ir["nodes"][3]["config"]["branches"][0].update(handle="default"),
            "condition_handle_invalid",
        ),
        (
            lambda ir: ir["nodes"][3]["config"].update(branches=[]),
            "condition_branches_invalid",
        ),
        (
            lambda ir: ir["nodes"][3]["config"]["branches"][0]["conditions"][0].update(op="regex_match"),
            "condition_op_invalid",
        ),
        (
            lambda ir: ir["nodes"][3]["config"]["branches"][0].update(combinator="xor"),
            "condition_combinator_invalid",
        ),
        (
            lambda ir: ir["nodes"][-1]["config"]["outputs"].update(s_ref={"type": "ref", "content": ["summary", "summary"]}),
            "ref_not_upstream",
        ),
        (
            lambda ir: ir["nodes"][-1]["config"]["outputs"].update(h_ref={"type": "ref", "content": ["high_summary", "summary"]}),
            "ref_not_upstream",
        ),
    ],
)
def test_condition_validation_rules(mutate: Callable[[dict[str, Any]], None], expected_code: str) -> None:
    ir = _clone_condition_ir()
    mutate(ir)
    report = validate_workflow(ir)
    assert report.valid is False
    assert expected_code in _codes(report), (expected_code, report.model_dump())
    for issue in report.issues:
        if issue.code == expected_code:
            assert issue.message_zh.strip()
    with pytest.raises(WorkflowIRValidationError):
        compile_workflow(ir)


def test_condition_ir_sha256_canonical_rules() -> None:
    base = _clone_condition_ir()
    moved = _clone_condition_ir()
    for nid in moved["ui"]["positions"]:
        moved["ui"]["positions"][nid] = {"x": 1, "y": 2}
    for node in moved["nodes"]:
        node["ui"] = {"position": {"x": 999, "y": 999}}
    moved["nodes"] = list(reversed(moved["nodes"]))
    moved["edges"] = list(reversed(moved["edges"]))
    assert compute_ir_sha256(base) == compute_ir_sha256(moved)

    reordered_branches = _clone_condition_ir()
    reordered_branches["nodes"][3]["config"]["branches"].append(
        {
            "handle": "urgent",
            "label": "紧急",
            "conditions": [
                {"left": {"type": "ref", "content": ["extract_invoice", "amount"]}, "op": "gt", "right": {"type": "constant", "content": 100000}}
            ],
        }
    )
    reordered_branches["edges"].append({"id": "e_urgent", "source": "amount_check", "target": "end", "source_handle": "urgent"})
    hash_one = compute_ir_sha256(reordered_branches)
    flipped = copy.deepcopy(reordered_branches)
    flipped["nodes"][3]["config"]["branches"].reverse()
    assert compute_ir_sha256(flipped) != hash_one

    threshold_changed = _clone_condition_ir()
    threshold_changed["nodes"][3]["config"]["branches"][0]["conditions"][0]["right"]["content"] = 99999
    assert compute_ir_sha256(threshold_changed) != compute_ir_sha256(base)


def test_condition_template_api_validate_and_run_highlight_only_visited_path() -> None:
    app = create_app()
    with TestClient(app) as client:
        cond_resp = client.get("/api/v1/templates/condition")
        assert cond_resp.status_code == 200
        assert cond_resp.json()["ir"]["workflow_id"] == "invoice_condition"
        inv_resp = client.get("/api/v1/templates/invoice")
        assert inv_resp.json()["ir"]["workflow_id"] == "invoice_minimal"

        report = client.post("/api/v1/workflows/invoice_condition/validate", json={}).json()
        assert report["valid"] is True
        end_node_ids = {item["node_id"] for item in report["variable_catalog"]["end"]}
        assert "amount_check" in end_node_ids and "summary" not in end_node_ids and "high_summary" not in end_node_ids

        start_resp = client.post(
            "/api/v1/workflows/invoice_condition/runs",
            json={"input": {"invoice_no": "INV-API-9", "amount": 1280, "seller": "小额供应商"}},
        )
        assert start_resp.status_code == 200, start_resp.text
        run_id = start_resp.json()["run_id"]
        deadline = time.time() + 15
        detail: dict[str, Any] = {}
        while time.time() < deadline:
            detail = client.get(f"/api/v1/runs/{run_id}").json()
            if detail.get("status") in ("succeeded", "failed"):
                break
            time.sleep(0.05)
        assert detail["status"] == "succeeded", detail
        visited = {nid for nid, st in detail["node_states"].items() if st.get("status") == "succeeded"}
        assert "summary" in visited and "high_summary" not in visited
        assert detail["output"]["branch"] == "default"
