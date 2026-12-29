"""Unit tests for `parallel_fork`/`parallel_join` IR, scope, compiler, and resume."""

from __future__ import annotations

import asyncio
import copy
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

import pytest
from langgraph.types import Command

from workflow_platform.compiler import compile_workflow
from workflow_platform.ir.schema import ValidationReport, WorkflowIRValidationError
from workflow_platform.ir.template_data import PARALLEL_INVOICE_TEMPLATE_IR
from workflow_platform.ir.validate import build_variable_catalog, compute_ir_sha256, validate_workflow
from workflow_platform.registry import ToolDefinition, ToolRegistry, default_approver_registry


def _mini_ir() -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "workflow_id": "mini_parallel",
        "title": "最小并行测试流",
        "input_schema": {
            "type": "object",
            "properties": {"seed": {"type": "string", "title": "种子"}, "amount": {"type": "number", "title": "金额"}},
        },
        "output_schema": {"type": "object"},
        "nodes": [
            {"id": "start", "type": "start", "config": {"title": "开始"}},
            {"id": "fork", "type": "parallel_fork", "config": {"title": "并行开始"}},
            {
                "id": "b1",
                "type": "assign",
                "config": {"title": "分支一赋值", "values": {"x": {"type": "constant", "content": 1}}},
                "output_schema": {"type": "object", "properties": {"x": {"type": "integer"}}},
            },
            {
                "id": "b2",
                "type": "assign",
                "config": {"title": "分支二赋值", "values": {"y": {"type": "constant", "content": 2}}},
                "output_schema": {"type": "object", "properties": {"y": {"type": "integer"}}},
            },
            {"id": "join", "type": "parallel_join", "config": {"title": "并行汇合"}},
            {
                "id": "summary",
                "type": "assign",
                "config": {
                    "title": "汇合后汇总",
                    "values": {
                        "a": {"type": "ref", "content": ["b1", "x"]},
                        "b": {"type": "ref", "content": ["b2", "y"]},
                    },
                },
                "output_schema": {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}},
            },
            {
                "id": "end",
                "type": "end",
                "config": {"title": "结束", "outputs": {"result": {"type": "ref", "content": ["summary", "a"]}}},
            },
        ],
        "edges": [
            {"id": "e0", "source": "start", "target": "fork"},
            {"id": "e1", "source": "fork", "target": "b1", "source_handle": "branch_1"},
            {"id": "e2", "source": "fork", "target": "b2", "source_handle": "branch_2"},
            {"id": "e3", "source": "b1", "target": "join", "target_handle": "in_1"},
            {"id": "e4", "source": "b2", "target": "join", "target_handle": "in_2"},
            {"id": "e5", "source": "join", "target": "summary"},
            {"id": "e6", "source": "summary", "target": "end"},
        ],
        "limits": {"run_timeout_seconds": 60, "max_node_executions": 30},
        "ui": {"positions": {"fork": {"x": 10, "y": 20}}},
    }


def _codes(report: ValidationReport) -> set[str]:
    return {item.code for item in report.issues}


def _edge(ir: dict[str, Any], edge_id: str) -> dict[str, Any]:
    return next(e for e in ir["edges"] if e["id"] == edge_id)


def _node(ir: dict[str, Any], node_id: str) -> dict[str, Any]:
    return next(n for n in ir["nodes"] if n["id"] == node_id)


def _assert_chinese_parallel_issues(report: ValidationReport, node_ids: set[str]) -> None:
    assert report.valid is False
    assert report.issues
    for issue in report.issues:
        if issue.code.startswith("parallel_"):
            assert issue.node_id in node_ids
            assert issue.field_path
            assert issue.message_zh.strip()


def test_parallel_template_validates_hashes_and_catalog() -> None:
    ir = copy.deepcopy(PARALLEL_INVOICE_TEMPLATE_IR)
    report = validate_workflow(ir)
    assert report.valid is True, report.model_dump()

    moved = copy.deepcopy(ir)
    moved["ui"]["positions"]["tax_review"] = {"x": 9999, "y": 8888}
    moved["nodes"].reverse()
    moved["edges"].reverse()
    assert compute_ir_sha256(ir) == compute_ir_sha256(moved)

    handle_changed = copy.deepcopy(ir)
    _edge(handle_changed, "edge_fork_tax")["source_handle"] = "branch_custom"
    assert compute_ir_sha256(ir) != compute_ir_sha256(handle_changed)

    limits_changed = copy.deepcopy(ir)
    limits_changed["limits"]["max_node_executions"] = 99
    assert compute_ir_sha256(ir) != compute_ir_sha256(limits_changed)

    catalog = build_variable_catalog(ir)
    branch_nodes = {item["node_id"] for item in catalog["tax_review"]}
    assert "budget_review" not in branch_nodes
    assert "summary" not in branch_nodes
    assert "extract_invoice" in branch_nodes
    summary_nodes = {item["node_id"] for item in catalog["summary"]}
    assert {"tax_review", "budget_review", "extract_invoice", "start"}.issubset(summary_nodes)


async def test_mini_parallel_ir_compiles_and_runs_once_per_node() -> None:
    ir = _mini_ir()
    assert validate_workflow(ir).valid is True
    state = await _invoke(ir)
    assert state["node_outputs"]["b1"] == {"x": 1}
    assert state["node_outputs"]["b2"] == {"y": 2}
    assert state["node_outputs"]["summary"] == {"a": 1, "b": 2}
    assert state["result"] == {"result": 1}


async def _invoke(ir: dict[str, Any], input_overrides: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    graph = compile_workflow(ir, **kwargs)
    return await graph.ainvoke(
        {"inputs": {"seed": "s", "amount": 10, **(input_overrides or {})}, "node_outputs": {}, "meta": {"run_id": "r-mini"}, "result": {}},
        config={"configurable": {"thread_id": f"th-{time.monotonic_ns()}"}},
    )


@pytest.mark.parametrize(
    ("mutate", "expected_code", "expected_node"),
    [
        (lambda ir: ir.update(edges=[e for e in ir["edges"] if e["id"] != "e2"]), "parallel_fork_out_degree", "fork"),
        (lambda ir: _edge(ir, "e2").update(target="b1"), "parallel_fork_duplicate_target", "fork"),
        (lambda ir: _edge(ir, "e1").pop("source_handle"), "parallel_fork_handle_required", "fork"),
        (lambda ir: _edge(ir, "e2").update(source_handle="branch_1"), "parallel_fork_duplicate_handle", "fork"),
        (lambda ir: _edge(ir, "e1").update(target="end"), "parallel_fork_bypass", "fork"),
        (lambda ir: _edge(ir, "e1").update(target="join"), "parallel_fork_bypass", "fork"),
        (lambda ir: ir["edges"].append({"id": "extra_bad", "source": "fork", "target": "end"}), "parallel_fork_handle_required", "fork"),
        (
            lambda ir: (
                ir["nodes"].append({"id": "external", "type": "assign", "config": {"values": {"k": {"type": "constant", "content": 9}}}}),
                ir["edges"].append({"id": "bypass_ext", "source": "b1", "target": "external"}),
                ir["edges"].append({"id": "ext_end", "source": "external", "target": "end"}),
            ),
            "parallel_fork_missing_join",
            "fork",
        ),
        (lambda ir: ir["edges"].append({"id": "b1_end", "source": "b1", "target": "end"}), "parallel_fork_missing_join", "fork"),
        (lambda ir: ir["edges"].append({"id": "ext_in", "source": "start", "target": "b1"}), "parallel_branch_external_entry", "b1"),
        (lambda ir: ir.update(edges=[e for e in ir["edges"] if e["id"] != "e4"]), "parallel_join_in_degree", "join"),
        (lambda ir: ir["edges"].append({"id": "ext_join", "source": "start", "target": "join"}), "parallel_join_external_predecessor", "join"),
        (lambda ir: ir["edges"].append({"id": "cycle_back", "source": "summary", "target": "fork"}), "cycle_detected", None),
    ],
)
def test_parallel_topology_faults_report_chinese_and_node_id(
    mutate: Callable[[dict[str, Any]], None], expected_code: str, expected_node: str | None
) -> None:
    ir = _mini_ir()
    mutate(ir)
    report = validate_workflow(ir)
    _assert_chinese_parallel_issues(report, {n["id"] for n in ir["nodes"]})
    matching = [i for i in report.issues if i.code == expected_code]
    assert matching, (expected_code, report.model_dump())
    if expected_node is not None:
        assert all(i.node_id == expected_node for i in matching)
    with pytest.raises(WorkflowIRValidationError):
        compile_workflow(ir)


def test_orphan_join_multiple_forks_and_nested_parallel_rejected() -> None:
    orphan_join_ir = {
        "schema_version": "1.0",
        "workflow_id": "orphan_join",
        "input_schema": {"type": "object"},
        "nodes": [
            {"id": "start", "type": "start", "config": {}},
            {"id": "a", "type": "assign", "config": {"values": {"v": {"type": "constant", "content": 1}}}},
            {"id": "b", "type": "assign", "config": {"values": {"v": {"type": "constant", "content": 2}}}},
            {"id": "j", "type": "parallel_join", "config": {}},
            {"id": "end", "type": "end", "config": {"outputs": {}}},
        ],
        "edges": [
            {"id": "s_a", "source": "start", "target": "a"},
            {"id": "s_b", "source": "start", "target": "b"},
            {"id": "a_j", "source": "a", "target": "j"},
            {"id": "b_j", "source": "b", "target": "j"},
            {"id": "j_e", "source": "j", "target": "end"},
        ],
    }
    report = validate_workflow(orphan_join_ir)
    assert "parallel_join_no_fork" in _codes(report)
    assert any(i.code == "parallel_join_no_fork" and i.node_id == "j" for i in report.issues)

    shared = _mini_ir()
    # Second fork fed by start, branches c1/c2 also feeding `join`.
    shared["nodes"].extend(
        [
            {"id": "fork2", "type": "parallel_fork", "config": {}},
            {"id": "c1", "type": "assign", "config": {"values": {"v": {"type": "constant", "content": 3}}}},
            {"id": "c2", "type": "assign", "config": {"values": {"v": {"type": "constant", "content": 4}}}},
        ]
    )
    shared["edges"].extend(
        [
            {"id": "s_f2", "source": "start", "target": "fork2"},
            {"id": "f2_c1", "source": "fork2", "target": "c1", "source_handle": "branch_1"},
            {"id": "f2_c2", "source": "fork2", "target": "c2", "source_handle": "branch_2"},
            {"id": "c1_j", "source": "c1", "target": "join"},
            {"id": "c2_j", "source": "c2", "target": "join"},
        ]
    )
    shared_report = validate_workflow(shared)
    assert "parallel_join_multiple_forks" in _codes(shared_report) or "parallel_join_external_predecessor" in _codes(shared_report)

    nested = _mini_ir()
    nested["nodes"].extend(
        [
            {"id": "nfork", "type": "parallel_fork", "config": {}},
            {"id": "n1", "type": "assign", "config": {"values": {"v": {"type": "constant", "content": 5}}}},
            {"id": "n2", "type": "assign", "config": {"values": {"v": {"type": "constant", "content": 6}}}},
        ]
    )
    _edge(nested, "e1")["target"] = "nfork"
    nested["edges"].extend(
        [
            {"id": "nf_n1", "source": "nfork", "target": "n1", "source_handle": "branch_1"},
            {"id": "nf_n2", "source": "nfork", "target": "n2", "source_handle": "branch_2"},
            {"id": "n1_j", "source": "n1", "target": "join"},
            {"id": "n2_j", "source": "n2", "target": "join"},
        ]
    )
    nested_report = validate_workflow(nested)
    assert "parallel_nested_region" in _codes(nested_report) or "parallel_join_multiple_forks" in _codes(nested_report)


def test_parallel_variable_scope_excludes_sibling_and_includes_merged_branch_outputs() -> None:
    ir = _mini_ir()
    catalog = build_variable_catalog(ir)
    assert {o["node_id"] for o in catalog["b1"]} == {"start"}
    assert {o["node_id"] for o in catalog["summary"]} >= {"start", "b1", "b2"}
    assert "summary" not in {o["node_id"] for o in catalog["b1"]}

    sibling_ref = _mini_ir()
    _node(sibling_ref, "b1")["config"]["values"]["sibling"] = {"type": "ref", "content": ["b2", "y"]}
    report = validate_workflow(sibling_ref)
    assert "ref_not_upstream" in _codes(report)
    assert any(i.code == "ref_not_upstream" and i.node_id == "b1" for i in report.issues)

    future_ref = _mini_ir()
    _node(future_ref, "b1")["config"]["values"]["future"] = {"type": "ref", "content": ["summary", "a"]}
    assert "ref_not_upstream" in _codes(validate_workflow(future_ref))


def _branch_condition_ir() -> dict[str, Any]:
    ir = _mini_ir()
    ir["nodes"] = [n for n in ir["nodes"] if n["id"] != "b1"]
    _node(ir, "summary")["config"]["values"] = {
        "a": {"type": "ref", "content": ["btail", "done"]},
        "b": {"type": "ref", "content": ["b2", "y"]},
    }
    ir["nodes"].extend(
        [
            {
                "id": "cond",
                "type": "condition",
                "config": {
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
                    ]
                },
            },
            {"id": "h1", "type": "assign", "config": {"values": {"h": {"type": "constant", "content": "H"}}}},
            {"id": "d1", "type": "assign", "config": {"values": {"d": {"type": "constant", "content": "D"}}}},
            {
                "id": "btail",
                "type": "assign",
                "config": {"values": {"done": {"type": "constant", "content": "merged"}}},
                "output_schema": {"type": "object", "properties": {"done": {"type": "string"}}},
            },
        ]
    )
    _edge(ir, "e1")["target"] = "cond"
    ir["edges"] = [e for e in ir["edges"] if e["id"] != "e3"]
    ir["edges"].extend(
        [
            {"id": "cond_h", "source": "cond", "target": "h1", "source_handle": "high"},
            {"id": "cond_d", "source": "cond", "target": "d1", "source_handle": "default"},
            {"id": "h_bt", "source": "h1", "target": "btail"},
            {"id": "d_bt", "source": "d1", "target": "btail"},
            {"id": "bt_j", "source": "btail", "target": "join"},
        ]
    )
    return ir


@pytest.mark.parametrize("amount", [500, 10])
async def test_condition_inside_parallel_branch_converges_to_tail_and_join_once(amount: int) -> None:
    ir = _branch_condition_ir()
    report = validate_workflow(ir)
    assert report.valid is True, report.model_dump()
    catalog = build_variable_catalog(ir)
    assert "btail" in {o["node_id"] for o in catalog["summary"]}
    assert "h1" not in {o["node_id"] for o in catalog["summary"]}
    assert "d1" not in {o["node_id"] for o in catalog["summary"]}

    bad_ref = copy.deepcopy(ir)
    _node(bad_ref, "summary")["config"]["values"]["leak"] = {"type": "ref", "content": ["h1", "h"]}
    assert "ref_not_upstream" in _codes(validate_workflow(bad_ref))

    events: list[dict[str, Any]] = []

    async def on_event(e: dict[str, Any]) -> None:
        events.append(e)

    state = await _invoke(ir, {"amount": amount}, on_node_event=on_event)
    assert state["node_outputs"]["btail"] == {"done": "merged"}
    assert ("h1" in state["node_outputs"]) != ("d1" in state["node_outputs"])
    completed = [e["node_id"] for e in events if e["kind"] == "node.completed"]
    assert completed.count("join") == 1
    assert completed.count("btail") == 1
    assert completed.count("b2") == 1
    assert completed.index("join") > completed.index("btail")


async def test_join_waits_for_different_duration_branches_and_runs_exactly_once() -> None:
    intervals: dict[str, tuple[float, float]] = {}
    order: list[str] = []

    def make_runner(name: str, delay: float) -> Callable[[Mapping[str, Any]], Awaitable[dict[str, Any]]]:
        async def run(_inputs: Mapping[str, Any]) -> dict[str, Any]:
            start = time.monotonic()
            await asyncio.sleep(delay)
            end = time.monotonic()
            intervals[name] = (start, end)
            order.append(name)
            return {"tag": name}

        return run

    tools = ToolRegistry(
        [
            ToolDefinition(
                tool_id="branch_a",
                title="分支A",
                input_schema={"type": "object", "properties": {}},
                output_schema={"type": "object", "properties": {"tag": {"type": "string"}}},
                runner=make_runner("a", 0.05),
            ),
            ToolDefinition(
                tool_id="branch_b",
                title="分支B",
                input_schema={"type": "object", "properties": {}},
                output_schema={"type": "object", "properties": {"tag": {"type": "string"}}},
                runner=make_runner("b", 0.2),
            ),
        ]
    )
    ir = _mini_ir()
    ir["nodes"] = [n for n in ir["nodes"] if n["id"] not in ("b1", "b2", "summary")]
    ir["nodes"].insert(
        2,
        {
            "id": "b1",
            "type": "tool",
            "config": {"tool_id": "branch_a", "inputs": {}},
            "output_schema": {"type": "object", "properties": {"tag": {"type": "string"}}},
        },
    )
    ir["nodes"].insert(
        3,
        {
            "id": "b2",
            "type": "tool",
            "config": {"tool_id": "branch_b", "inputs": {}},
            "output_schema": {"type": "object", "properties": {"tag": {"type": "string"}}},
        },
    )
    ir["edges"] = [e for e in ir["edges"] if e["id"] in ("e0", "e1", "e2")]
    ir["edges"].extend(
        [
            {"id": "b1_j", "source": "b1", "target": "join"},
            {"id": "b2_j", "source": "b2", "target": "join"},
            {"id": "j_e", "source": "join", "target": "end"},
        ]
    )
    _node(ir, "end")["config"]["outputs"] = {
        "tag_a": {"type": "ref", "content": ["b1", "tag"]},
        "tag_b": {"type": "ref", "content": ["b2", "tag"]},
    }
    assert validate_workflow(ir, tool_registry=tools).valid is True

    join_times: list[float] = []
    events: list[dict[str, Any]] = []

    async def on_event(e: dict[str, Any]) -> None:
        events.append(e)
        if e["node_id"] == "join" and e["kind"] == "node.started":
            join_times.append(time.monotonic())

    graph = compile_workflow(ir, tool_registry=tools, on_node_event=on_event)
    started = time.monotonic()
    state = await graph.ainvoke(
        {"inputs": {"seed": "s", "amount": 10}, "node_outputs": {}, "meta": {}, "result": {}},
        config={"configurable": {"thread_id": "join-timing-1"}},
    )
    elapsed = time.monotonic() - started

    a_start, a_end = intervals["a"]
    b_start, b_end = intervals["b"]
    # Branches overlapped in time (b started before a finished despite a's 50ms sleep).
    assert min(b_start, a_start) < min(a_end, b_end)
    assert b_start < a_end or a_start < b_end
    assert len(join_times) == 1
    assert join_times[0] >= a_end and join_times[0] >= b_end
    assert order == ["a", "b"]
    assert elapsed >= 0.15
    assert state["node_outputs"]["b1"] == {"tag": "a"}
    assert state["node_outputs"]["b2"] == {"tag": "b"}
    assert sum(1 for e in events if e["kind"] == "node.completed" and e["node_id"] == "join") == 1


async def test_sequential_non_overlapping_parallel_regions_validate_and_run() -> None:
    ir = _mini_ir()
    # Append a second fork-join pair after `summary` before `end`.
    ir["edges"] = [e for e in ir["edges"] if e["id"] != "e6"]
    ir["nodes"].extend(
        [
            {"id": "fork2", "type": "parallel_fork", "config": {}},
            {"id": "c1", "type": "assign", "config": {"values": {"c": {"type": "constant", "content": 10}}}},
            {"id": "c2", "type": "assign", "config": {"values": {"d": {"type": "constant", "content": 20}}}},
            {"id": "join2", "type": "parallel_join", "config": {}},
        ]
    )
    ir["edges"].extend(
        [
            {"id": "s_f2", "source": "summary", "target": "fork2"},
            {"id": "f2_c1", "source": "fork2", "target": "c1", "source_handle": "branch_1"},
            {"id": "f2_c2", "source": "fork2", "target": "c2", "source_handle": "branch_2"},
            {"id": "c1_j2", "source": "c1", "target": "join2"},
            {"id": "c2_j2", "source": "c2", "target": "join2"},
            {"id": "j2_end", "source": "join2", "target": "end"},
        ]
    )
    _node(ir, "end")["config"]["outputs"]["c"] = {"type": "ref", "content": ["c1", "c"]}
    report = validate_workflow(ir)
    assert report.valid is True, report.model_dump()
    state = await _invoke(ir)
    assert state["node_outputs"]["c1"] == {"c": 10} and state["node_outputs"]["c2"] == {"d": 20}


async def test_parallel_branches_before_approval_run_exactly_once_across_resume() -> None:
    counts = {"a": 0, "b": 0}
    both_started = asyncio.Event()
    started_flags = {"a": False, "b": False}

    async def branch_run(tag: str, inputs: dict[str, Any]) -> dict[str, Any]:
        counts[tag] += 1
        started_flags[tag] = True
        if all(started_flags.values()):
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=1.0)
        await asyncio.sleep(0.02 if tag == "a" else 0.06)
        return {"branch_tag": tag, "amount": inputs.get("amount")}

    tools = ToolRegistry(
        [
            ToolDefinition(
                tool_id="par_a",
                title="并行A",
                input_schema={"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]},
                output_schema={"type": "object", "properties": {"branch_tag": {"type": "string"}}},
                runner=lambda inp: branch_run("a", dict(inp)),
            ),
            ToolDefinition(
                tool_id="par_b",
                title="并行B",
                input_schema={"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]},
                output_schema={"type": "object", "properties": {"branch_tag": {"type": "string"}}},
                runner=lambda inp: branch_run("b", dict(inp)),
            ),
        ]
    )
    ir = {
        "schema_version": "1.0",
        "workflow_id": "parallel_approval",
        "input_schema": {
            "type": "object",
            "properties": {"invoice_no": {"type": "string"}, "amount": {"type": "number"}},
            "required": ["invoice_no", "amount"],
        },
        "nodes": [
            {"id": "start", "type": "start", "config": {"title": "开始"}},
            {"id": "fork", "type": "parallel_fork", "config": {"title": "并行开始"}},
            {
                "id": "task_a",
                "type": "tool",
                "config": {"tool_id": "par_a", "inputs": {"amount": {"type": "ref", "content": ["start", "amount"]}}},
                "output_schema": {"type": "object", "properties": {"branch_tag": {"type": "string"}}},
            },
            {
                "id": "task_b",
                "type": "tool",
                "config": {"tool_id": "par_b", "inputs": {"amount": {"type": "ref", "content": ["start", "amount"]}}},
                "output_schema": {"type": "object", "properties": {"branch_tag": {"type": "string"}}},
            },
            {"id": "join", "type": "parallel_join", "config": {"title": "并行汇合"}},
            {
                "id": "ap",
                "type": "approval",
                "config": {"approver_role": "finance_lead", "payload_fields": ["invoice_no"], "allowed_decisions": ["approve", "reject"]},
            },
            {"id": "ok_end", "type": "end", "config": {"outputs": {"r": {"type": "ref", "content": ["task_a", "branch_tag"]}}}},
            {"id": "no_end", "type": "end", "config": {"outputs": {"r": {"type": "ref", "content": ["task_b", "branch_tag"]}}}},
        ],
        "edges": [
            {"id": "s_f", "source": "start", "target": "fork"},
            {"id": "f_a", "source": "fork", "target": "task_a", "source_handle": "branch_1"},
            {"id": "f_b", "source": "fork", "target": "task_b", "source_handle": "branch_2"},
            {"id": "a_j", "source": "task_a", "target": "join"},
            {"id": "b_j", "source": "task_b", "target": "join"},
            {"id": "j_ap", "source": "join", "target": "ap"},
            {"id": "ap_ok", "source": "ap", "target": "ok_end", "source_handle": "approve"},
            {"id": "ap_no", "source": "ap", "target": "no_end", "source_handle": "reject"},
        ],
        "limits": {"run_timeout_seconds": 60, "max_node_executions": 50},
    }
    assert validate_workflow(ir, tool_registry=tools, approver_registry=default_approver_registry()).valid is True
    events: list[dict[str, Any]] = []

    async def on_event(e: dict[str, Any]) -> None:
        events.append(e)

    graph = compile_workflow(ir, tool_registry=tools, on_node_event=on_event)
    cfg = {"configurable": {"thread_id": "par-ap-thread-1"}}
    paused = await graph.ainvoke(
        {"inputs": {"invoice_no": "INV-P", "amount": 66000}, "node_outputs": {}, "meta": {}, "result": {}},
        config=cfg,
    )
    assert "__interrupt__" in paused
    assert counts == {"a": 1, "b": 1}
    assert paused["node_outputs"]["join"] == {}

    resumed = await graph.ainvoke(Command(resume={"decision": "approve", "comment": "同意"}), config=cfg)
    assert "__interrupt__" not in resumed
    assert resumed["result"] == {"r": "a"}
    assert counts == {"a": 1, "b": 1}
    for nid in ("fork", "task_a", "task_b", "join"):
        assert sum(1 for e in events if e["kind"] == "node.started" and e["node_id"] == nid) == 1, nid
        assert sum(1 for e in events if e["kind"] == "node.completed" and e["node_id"] == nid) == 1, nid


def test_join_rejects_conditional_direct_predecessor_instead_of_hanging() -> None:
    ir = _branch_condition_ir()
    ir["nodes"] = [n for n in ir["nodes"] if n["id"] != "btail"]
    ir["edges"] = [e for e in ir["edges"] if e["id"] not in ("h_bt", "d_bt", "bt_j")]
    ir["edges"].append({"id": "h_direct_j", "source": "h1", "target": "join"})
    ir["edges"].append({"id": "d_direct_j", "source": "d1", "target": "join"})
    _node(ir, "summary")["config"]["values"] = {
        "b": {"type": "ref", "content": ["b2", "y"]},
    }
    report = validate_workflow(ir)
    assert report.valid is False
    matching = [i for i in report.issues if i.code == "parallel_join_conditional_predecessor"]
    assert matching and all(i.node_id == "join" and i.field_path == "edges" for i in matching)
    assert all("必经尾部" in i.message_zh for i in matching)
