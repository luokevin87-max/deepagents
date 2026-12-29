"""Offline unit tests for pinned `subgraph` IR, native mounting, interrupts, and isolation."""

from __future__ import annotations

import copy
import time
import uuid
from collections import Counter
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from workflow_platform.compiler import compile_workflow
from workflow_platform.ir.schema import SUPPORTED_NODE_TYPES, ValidationReport, WorkflowIRValidationError
from workflow_platform.ir.validate import build_variable_catalog, compute_ir_sha256, validate_workflow
from workflow_platform.registry import ToolDefinition, ToolRegistry
from workflow_platform.server import create_app
from workflow_platform.storage import InMemoryStorage


def _counting_tools(calls: Counter[str]) -> ToolRegistry:
    def run_step(inputs: dict[str, Any]) -> dict[str, Any]:
        tag = str(inputs.get("tag") or "step")
        calls[tag] += 1
        amount = inputs.get("amount")
        return {"tag": tag, "calls": calls[tag], "amount": amount, "echo": inputs.get("amount")}

    schema = {
        "type": "object",
        "properties": {
            "tag": {"type": "string"},
            "calls": {"type": "integer"},
            "amount": {"type": "number"},
            "echo": {"type": "number"},
        },
    }
    return ToolRegistry(
        [
            ToolDefinition(
                tool_id="count_step",
                title="计数步骤",
                input_schema={"type": "object", "properties": {"tag": {"type": "string"}, "amount": {"type": "number"}}},
                output_schema=schema,
                runner=run_step,
            )
        ]
    )


def _tool_node(node_id: str, tag: str, amount_ref: list[str] | None = None) -> dict[str, Any]:
    inputs: dict[str, Any] = {"tag": {"type": "constant", "content": tag}}
    if amount_ref is not None:
        inputs["amount"] = {"type": "ref", "content": amount_ref}
    return {
        "id": node_id,
        "type": "tool",
        "config": {"title": tag, "tool_id": "count_step", "inputs": inputs},
        "output_schema": {
            "type": "object",
            "properties": {"tag": {"type": "string"}, "calls": {"type": "integer"}, "amount": {"type": "number"}},
        },
    }


def _subgraph_node(
    node_id: str,
    target_wf_id: str,
    pin: object = 1,
    *,
    amount_ref: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": node_id,
        "type": "subgraph",
        "config": {
            "title": f"引用 {target_wf_id}",
            "target_workflow_id": target_wf_id,
            "target_version": pin,
            "input_mapping": {"amount": {"type": "ref", "content": amount_ref or ["start", "amount"]}},
        },
    }


def _child_ir(
    wf_id: str,
    *,
    marker: str = "v1",
    role: str = "finance_lead",
    nested_target: tuple[str, int] | None = None,
) -> dict[str, Any]:
    pre_id = f"{wf_id}_pre"
    tagger_id = f"{wf_id}_tagger"
    nodes: list[dict[str, Any]] = [
        {"id": "start", "type": "start", "config": {}},
        _tool_node(pre_id, f"{wf_id}_pre", ["start", "amount"]),
    ]
    if nested_target is not None:
        sg_node = _subgraph_node("sg_2", nested_target[0], nested_target[1], amount_ref=["start", "amount"])
        nodes.append(sg_node)
        nodes.append(
            {
                "id": "appr_after",
                "type": "approval",
                "config": {"title": f"{wf_id} 汇总审批", "approver_role": role, "payload_fields": ["amount"]},
            }
        )
    else:
        nodes.append(
            {
                "id": tagger_id,
                "type": "assign",
                "config": {"title": "子流程标记", "values": {"marker": {"type": "constant", "content": marker}}},
                "output_schema": {"type": "object", "properties": {"marker": {"type": "string"}}},
            }
        )
        nodes.append(
            {
                "id": "appr",
                "type": "approval",
                "config": {
                    "title": f"{wf_id} 财务审批",
                    "approver_role": role,
                    "payload_fields": ["amount", "marker"],
                },
            }
        )

    end_props = {
        "from": {"type": "string"},
        "route": {"type": "string"},
        "decision": {"type": "string"},
        "comment": {"type": "string"},
    }
    if nested_target is not None:
        ok_outputs = {
            "from": {"type": "ref", "content": ["sg_2", "from"]},
            "route": {"type": "constant", "content": "child1_approved"},
            "decision": {"type": "ref", "content": ["appr_after", "decision"]},
            "comment": {"type": "constant", "content": marker},
        }
        nodes[-1]["config"]["payload_fields"] = ["amount"]
        edges = [
            {"id": "e1", "source": "start", "target": pre_id},
            {"id": "e2", "source": pre_id, "target": "sg_2"},
            {"id": "e3", "source": "sg_2", "target": "appr_after"},
            {"id": "e4", "source": "appr_after", "target": "end", "source_handle": "approve"},
            {"id": "e5", "source": "appr_after", "target": "end_rej", "source_handle": "reject"},
        ]
    else:
        ok_outputs = {
            "from": {"type": "ref", "content": [tagger_id, "marker"]},
            "route": {"type": "constant", "content": "approved"},
            "decision": {"type": "ref", "content": ["appr", "decision"]},
            "comment": {"type": "ref", "content": ["appr", "comment"]},
        }
        edges = [
            {"id": "e1", "source": "start", "target": pre_id},
            {"id": "e2", "source": pre_id, "target": tagger_id},
            {"id": "e3", "source": tagger_id, "target": "appr"},
            {"id": "e4", "source": "appr", "target": "end", "source_handle": "approve"},
            {"id": "e5", "source": "appr", "target": "end_rej", "source_handle": "reject"},
        ]
    rej_outputs = {**ok_outputs, "route": {"type": "constant", "content": "rejected"}}
    nodes.extend(
        [
            {"id": "end", "type": "end", "config": {"outputs": ok_outputs}, "output_schema": {"type": "object", "properties": end_props}},
            {"id": "end_rej", "type": "end", "config": {"outputs": rej_outputs}},
        ]
    )
    return {
        "schema_version": "1.0",
        "workflow_id": wf_id,
        "title": f"子流程 {wf_id}",
        "input_schema": {
            "type": "object",
            "properties": {"amount": {"type": "number", "title": "金额"}},
            "required": ["amount"],
        },
        "output_schema": {"type": "object", "properties": end_props},
        "nodes": nodes,
        "edges": edges,
    }


def _outer_ir(pin: object = 1, target_wf: str = "child_wf", wf_id: str = "outer_wf") -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "workflow_id": wf_id,
        "title": "外层子流程引用",
        "input_schema": {
            "type": "object",
            "properties": {"amount": {"type": "number"}, "label": {"type": "string"}},
            "required": ["amount"],
        },
        "output_schema": {
            "type": "object",
            "properties": {"sub_from": {"type": "string"}, "route": {"type": "string"}, "decision": {"type": "string"}},
        },
        "nodes": [
            {"id": "start", "type": "start", "config": {}},
            _tool_node("outer_pre", "outer_pre", ["start", "amount"]),
            _subgraph_node("sub", target_wf, pin),
            {
                "id": "end",
                "type": "end",
                "config": {
                    "outputs": {
                        "sub_from": {"type": "ref", "content": ["sub", "from"]},
                        "route": {"type": "ref", "content": ["sub", "route"]},
                        "decision": {"type": "ref", "content": ["sub", "decision"]},
                    }
                },
            },
        ],
        "edges": [
            {"id": "e0", "source": "start", "target": "outer_pre"},
            {"id": "e1", "source": "outer_pre", "target": "sub"},
            {"id": "e2", "source": "sub", "target": "end"},
        ],
        "ui": {"positions": {"sub": {"x": 300, "y": 200}}},
    }


def _version_item(ir: dict[str, Any], version: int, *, deprecated: bool = False) -> dict[str, Any]:
    return {
        "workflow_id": ir["workflow_id"],
        "version": version,
        "version_label": f"v{version}",
        "title": ir.get("title") or ir["workflow_id"],
        "ir_snapshot": copy.deepcopy(ir),
        "deprecated": deprecated,
    }


def _codes(report: ValidationReport) -> set[str]:
    return {i.code for i in report.issues}


def _wait_status(client: TestClient, run_id: str, wanted: tuple[str, ...]) -> dict[str, Any]:
    deadline = time.time() + 10
    detail: dict[str, Any] = {}
    while time.time() < deadline:
        detail = client.get(f"/api/v1/runs/{run_id}").json()
        if detail.get("status") in wanted:
            return detail
        time.sleep(0.02)
    return detail


def _run_complete(client: TestClient, run_id: str) -> dict[str, Any]:
    detail = _wait_status(client, run_id, ("succeeded", "interrupted", "failed"))
    for _ in range(3):
        if detail["status"] != "interrupted":
            assert detail["status"] == "succeeded", detail
            return detail
        todos = client.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"]
        assert todos, detail
        resp = client.post(f"/api/v1/runs/{run_id}/interrupts/{todos[0]['interrupt_id']}/resume", json={"decision": "approve"})
        assert resp.status_code == 200, resp.text
        detail = resp.json()
    return detail


def _publish_via_api(client: TestClient, ir: dict[str, Any]) -> dict[str, Any]:
    wf_id = ir["workflow_id"]
    saved = client.put(f"/api/v1/workflows/{wf_id}/draft", json={"draft_ir": ir, "title": ir.get("title")})
    assert saved.status_code == 200, saved.text
    published = client.post(f"/api/v1/workflows/{wf_id}/publish", json={})
    assert published.status_code == 200, published.text
    return published.json()


@pytest.mark.parametrize("bad_pin", ["latest", "v1", "1", 0, -1, True, False, None, 1.5, 2.0])
def test_subgraph_target_version_rejects_non_strict_positive_int(bad_pin: object) -> None:
    ir = _outer_ir(pin=bad_pin)
    report = validate_workflow(ir)
    assert report.valid is False
    issues = [i for i in report.issues if i.code == "subgraph_version_pin_required"]
    assert issues and issues[0].node_id == "sub" and issues[0].field_path == "config.target_version"
    assert issues[0].message_zh and issues[0].suggestion_zh


def test_subgraph_static_validation_required_target_self_ref_and_input_scope() -> None:
    assert "subgraph" in SUPPORTED_NODE_TYPES
    for missing in (None, "", "   "):
        ir = _outer_ir()
        if missing is None:
            ir["nodes"][2]["config"].pop("target_workflow_id")
        else:
            ir["nodes"][2]["config"]["target_workflow_id"] = missing
        report = validate_workflow(ir)
        assert any(i.code == "subgraph_target_required" and i.field_path == "config.target_workflow_id" for i in report.issues)

    ir = _outer_ir()
    ir["nodes"][2]["config"].pop("target_version")
    assert "subgraph_version_pin_required" in _codes(validate_workflow(ir))

    self_ir = _outer_ir(target_wf="outer_wf")
    self_codes = _codes(validate_workflow(self_ir))
    assert "subgraph_self_reference" in self_codes and "subgraph_cycle" in self_codes

    assert validate_workflow(_outer_ir(pin=1), tool_registry=_counting_tools(Counter())).valid is True  # pure static

    bad_map = _outer_ir()
    bad_map["nodes"][2]["config"]["input_mapping"] = ["not-a-dict"]
    assert "subgraph_input_mapping_invalid" in _codes(validate_workflow(bad_map))

    # Parallel non-dominator upstream node must not be referenced from input_mapping.
    scope_ir = _outer_ir()
    scope_ir["nodes"].append(
        {
            "id": "other_branch",
            "type": "assign",
            "config": {"values": {"v": {"type": "constant", "content": 1}}},
            "output_schema": {"type": "object", "properties": {"v": {"type": "integer"}}},
        }
    )
    scope_ir["nodes"][2]["config"]["input_mapping"]["amount"] = {"type": "ref", "content": ["other_branch", "v"]}
    scope_ir["edges"].extend(
        [
            {"id": "b1", "source": "start", "target": "other_branch"},
            {"id": "b2", "source": "other_branch", "target": "sub"},
        ]
    )
    scope_report = validate_workflow(scope_ir)
    ref_issues = [i for i in scope_report.issues if i.code == "ref_not_upstream"]
    assert ref_issues and ref_issues[0].field_path == "input_mapping.amount"


def test_subgraph_snapshot_validation_types_and_variable_catalog() -> None:
    child = _child_ir("child_wf")
    snaps = {"child_wf": {1: _version_item(child, 1)}}
    type_ir = _outer_ir()
    type_ir["nodes"][2]["config"]["input_mapping"]["amount"] = {"type": "ref", "content": ["start", "label"]}
    report = validate_workflow(type_ir, subgraph_versions=snaps)
    assert "ref_type_mismatch" in _codes(report)

    catalog = build_variable_catalog(_outer_ir(), subgraph_versions=snaps)
    fields = {item["field"] for item in catalog["end"] if item["node_id"] == "sub"}
    assert {"from", "route", "decision", "comment"}.issubset(fields)
    assert all(item["node_id"] not in ("appr", "child_wf_tagger") for item in catalog["end"])


async def test_compile_workflow_requires_target_snapshots_and_accepts_bool_checkpointer() -> None:
    with pytest.raises(WorkflowIRValidationError) as exc_info:
        compile_workflow(_outer_ir())
    assert "subgraph_version_not_found" in _codes(exc_info.value.report)

    linear = _outer_ir()
    linear["nodes"] = [n for n in linear["nodes"] if n["type"] != "subgraph"]
    linear["edges"] = [{"id": "e0", "source": "start", "target": "outer_pre"}, {"id": "e2", "source": "outer_pre", "target": "end"}]
    linear["nodes"][-1]["config"]["outputs"] = {"v": {"type": "ref", "content": ["start", "amount"]}}
    graph = compile_workflow(linear, checkpointer=False, tool_registry=_counting_tools(Counter()))
    result = await graph.ainvoke({"inputs": {"amount": 5}, "node_outputs": {}, "meta": {}, "result": {}})
    assert result["result"] == {"v": 5}


@pytest.mark.parametrize(("decision", "expected_route"), [("approve", "approved"), ("reject", "rejected")])
async def test_native_subgraph_interrupt_bubbles_and_resumes_prior_nodes_once(decision: str, expected_route: str) -> None:
    calls: Counter[str] = Counter()
    tools = _counting_tools(calls)
    child = _child_ir("child_wf", marker="v1")
    snaps = {"child_wf": {1: _version_item(child, 1)}}
    events: list[dict[str, Any]] = []

    async def on_event(event: dict[str, Any]) -> None:
        events.append(event)

    graph = compile_workflow(_outer_ir(), tool_registry=tools, checkpointer=MemorySaver(), on_node_event=on_event, subgraph_versions=snaps)
    cfg = {"configurable": {"thread_id": f"sg-native-{uuid.uuid4().hex}"}}
    paused = await graph.ainvoke({"inputs": {"amount": 77}, "node_outputs": {}, "meta": {}, "result": {}}, config=cfg)
    assert "__interrupt__" in paused
    intr = paused["__interrupt__"][0]
    assert intr.value["kind"] == "approval" and intr.value["node_id"] == "appr"
    assert intr.value["inner_node_id"] == "appr" and intr.value["subgraph_node_id"] == "sub"
    assert intr.value["subgraph_workflow_id"] == "child_wf" and intr.value["subgraph_version"] == 1
    assert intr.value["payload"] == {"amount": 77, "marker": "v1"}
    assert "appr" not in paused["node_outputs"] and "sub" not in paused["node_outputs"]
    assert calls["outer_pre"] == 1 and calls["child_wf_pre"] == 1

    resumed = await graph.ainvoke(
        Command(resume={intr.id: {"interrupt_id": "plat-1", "decision": decision, "comment": "同意"}}),
        config=cfg,
    )
    assert "__interrupt__" not in resumed
    assert resumed["result"]["sub_from"] == "v1" and resumed["result"]["route"] == expected_route
    assert resumed["result"]["decision"] == decision
    assert resumed["node_outputs"]["sub"]["route"] == expected_route
    for inner_key in ("appr", "child_wf_pre", "child_wf_tagger", "start"):
        assert inner_key not in resumed["node_outputs"] or (inner_key == "start" and resumed["node_outputs"]["start"] == {"amount": 77})
    assert calls["outer_pre"] == 1 and calls["child_wf_pre"] == 1
    outer_sg_completed = [e for e in events if e["kind"] == "node.completed" and e["node_id"] == "sub"]
    assert len(outer_sg_completed) == 1 and outer_sg_completed[0]["output"]["route"] == expected_route


async def test_nested_subgraph_depth2_interrupt_bubbles_with_context() -> None:
    calls: Counter[str] = Counter()
    tools = _counting_tools(calls)
    child2 = _child_ir("child2_wf", marker="deep-v1")
    child1 = _child_ir("child1_wf", marker="mid", nested_target=("child2_wf", 1))
    snaps = {
        "child1_wf": {1: _version_item(child1, 1)},
        "child2_wf": {1: _version_item(child2, 1)},
    }
    outer = _outer_ir(target_wf="child1_wf")
    graph = compile_workflow(outer, tool_registry=tools, checkpointer=MemorySaver(), subgraph_versions=snaps)
    cfg = {"configurable": {"thread_id": f"sg-nest-{uuid.uuid4().hex}"}}
    paused = await graph.ainvoke({"inputs": {"amount": 55}, "node_outputs": {}, "meta": {}, "result": {}}, config=cfg)
    # First interrupt is child2's `appr` (child1 approval is downstream of sg_2).
    intr = paused["__interrupt__"][0]
    assert intr.value["subgraph_node_id"] == "sub" and intr.value["inner_node_id"] == "appr"
    assert intr.value["subgraph_node_path"] == ["sub", "sg_2"]
    resumed = await graph.ainvoke(
        Command(resume={intr.id: {"decision": "approve", "comment": "内层通过"}}),
        config=cfg,
    )
    # child1 then reaches its own `appr_after` approval.
    assert "__interrupt__" in resumed
    second = resumed["__interrupt__"][0]
    assert second.value["inner_node_id"] == "appr_after"
    final = await graph.ainvoke(
        Command(resume={second.id: {"decision": "approve", "comment": "外层子流程通过"}}),
        config=cfg,
    )
    assert "__interrupt__" not in final
    assert final["result"]["sub_from"] == "deep-v1"
    assert final["result"]["route"] == "child1_approved"
    assert calls["outer_pre"] == 1 and calls["child1_wf_pre"] == 1 and calls["child2_wf_pre"] == 1


def test_subgraph_http_todos_subgraph_context_resume_and_shared_node_ids() -> None:
    calls: Counter[str] = Counter()
    tools = _counting_tools(calls)
    storage = InMemoryStorage()
    with TestClient(create_app(storage=storage, tool_registry=tools)) as client:
        child = _child_ir("child_wf")
        _publish_via_api(client, child)
        outer_ir = _outer_ir(pin=1)
        run_resp = client.post("/api/v1/workflows/outer_wf/runs", json={"ir": outer_ir, "input": {"amount": 120}})
        assert run_resp.status_code == 200, run_resp.text
        run_id = run_resp.json()["run_id"]
        detail = _wait_status(client, run_id, ("interrupted", "failed"))
        assert detail["status"] == "interrupted", detail
        assert detail["node_states"]["sub"]["status"] == "waiting"
        assert set(detail["node_states"]) == {"start", "outer_pre", "sub", "end"}

        todos = client.get("/api/v1/interrupts?status=pending", params={"run_id": run_id}).json()["interrupts"]
        assert len(todos) == 1
        todo = todos[0]
        assert todo["approver_role"] == "finance_lead"
        assert todo["node_id"] == "sub" and todo["subgraph_node_id"] == "sub" and todo["inner_node_id"] == "appr"
        assert todo["subgraph_workflow_id"] == "child_wf" and todo["subgraph_version"] == 1
        assert todo["payload"] == {"amount": 120, "marker": "v1"}

        resumed = client.post(
            f"/api/v1/runs/{run_id}/interrupts/{todo['interrupt_id']}/resume",
            json={"decision": "approve", "comment": "放行"},
        )
        assert resumed.status_code == 200, resumed.text
        body = resumed.json()
        assert body["status"] == "succeeded" and body["output"]["sub_from"] == "v1"
        assert body["node_states"]["sub"]["status"] == "succeeded"
        assert body["node_states"]["sub"]["output"]["route"] == "approved"
        assert calls["outer_pre"] == 1 and calls["child_wf_pre"] == 1


def test_parallel_subgraph_multiple_interrupts_resume_independently_without_duplicates() -> None:
    calls: Counter[str] = Counter()
    tools = _counting_tools(calls)
    storage = InMemoryStorage()
    with TestClient(create_app(storage=storage, tool_registry=tools)) as client:
        _publish_via_api(client, _child_ir("child_a", marker="A"))
        _publish_via_api(client, _child_ir("child_b", marker="B"))
        parallel_ir: dict[str, Any] = {
            "schema_version": "1.0",
            "workflow_id": "parallel_sg_outer",
            "input_schema": {"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]},
            "nodes": [
                {"id": "start", "type": "start", "config": {}},
                {"id": "fork", "type": "parallel_fork", "config": {}},
                _subgraph_node("sub_a", "child_a", 1),
                _subgraph_node("sub_b", "child_b", 1),
                {"id": "join", "type": "parallel_join", "config": {}},
                {
                    "id": "end",
                    "type": "end",
                    "config": {
                        "outputs": {
                            "from_a": {"type": "ref", "content": ["sub_a", "from"]},
                            "from_b": {"type": "ref", "content": ["sub_b", "from"]},
                        }
                    },
                },
            ],
            "edges": [
                {"id": "e0", "source": "start", "target": "fork"},
                {"id": "f1", "source": "fork", "target": "sub_a", "source_handle": "branch_1"},
                {"id": "f2", "source": "fork", "target": "sub_b", "source_handle": "branch_2"},
                {"id": "j1", "source": "sub_a", "target": "join", "target_handle": "in_1"},
                {"id": "j2", "source": "sub_b", "target": "join", "target_handle": "in_2"},
                {"id": "e9", "source": "join", "target": "end"},
            ],
        }
        run_id = client.post("/api/v1/workflows/parallel_sg_outer/runs", json={"ir": parallel_ir, "input": {"amount": 30}}).json()["run_id"]
        detail = _wait_status(client, run_id, ("interrupted",))
        assert detail["node_states"]["sub_a"]["status"] == "waiting"
        assert detail["node_states"]["sub_b"]["status"] == "waiting"
        assert detail["node_states"]["sub_a"]["interrupt_id"] != detail["node_states"]["sub_b"]["interrupt_id"]
        pending = client.get(f"/api/v1/runs/{run_id}/interrupts").json()["interrupts"]
        assert len(pending) == 2

        first = pending[0]
        r1 = client.post(f"/api/v1/runs/{run_id}/interrupts/{first['interrupt_id']}/resume", json={"decision": "approve", "comment": "1"})
        assert r1.status_code == 200 and r1.json()["status"] == "interrupted"
        second_pending = client.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"]
        assert len(second_pending) == 1
        remaining = next(t for t in pending if t["interrupt_id"] != first["interrupt_id"])
        assert second_pending[0]["interrupt_id"] == remaining["interrupt_id"]

        r2 = client.post(f"/api/v1/runs/{run_id}/interrupts/{remaining['interrupt_id']}/resume", json={"decision": "approve", "comment": "2"})
        assert r2.status_code == 200 and r2.json()["status"] == "succeeded", r2.text
        assert r2.json()["output"] == {"from_a": "A", "from_b": "B"}
        assert calls["child_a_pre"] == 1 and calls["child_b_pre"] == 1


def test_subgraph_pin_immutable_across_child_v2_publish_and_version_switch() -> None:
    calls: Counter[str] = Counter()
    tools = _counting_tools(calls)
    with TestClient(create_app(storage=InMemoryStorage(), tool_registry=tools)) as client:
        child_v1 = _child_ir("child_wf", marker="v1")
        pub1 = _publish_via_api(client, child_v1)
        assert pub1["version"] == 1

        outer_pin1 = _outer_ir(pin=1)
        pub_outer = _publish_via_api(client, outer_pin1)
        assert pub_outer["version"] == 1

        # Interrupt one run on v1 before child v2 is published.
        paused_run = client.post(
            "/api/v1/workflows/outer_wf/runs",
            json={"input": {"amount": 10}, "mode": "published", "version": 1},
        ).json()["run_id"]
        assert _wait_status(client, paused_run, ("interrupted",))["status"] == "interrupted"

        child_v2 = _child_ir("child_wf", marker="v2")
        child_draft = client.get("/api/v1/workflows/child_wf/draft").json()
        put = client.put(
            "/api/v1/workflows/child_wf/draft",
            json={"draft_ir": child_v2, "expected_revision": child_draft["revision"]},
        )
        assert put.status_code == 200
        pub2 = client.post("/api/v1/workflows/child_wf/publish", json={}).json()
        assert pub2["version"] == 2

        # Published outer v1 and draft pin 1 both still run child v1 (complete child approvals).
        run_p1 = client.post("/api/v1/workflows/outer_wf/runs", json={"input": {"amount": 11}, "mode": "published", "version": 1}).json()["run_id"]
        out_p1 = _run_complete(client, run_p1)
        assert out_p1["output"]["sub_from"] == "v1" and out_p1["output"]["route"] == "approved"

        draft_pin1 = client.post("/api/v1/workflows/outer_wf/runs", json={"ir": outer_pin1, "input": {"amount": 12}}).json()["run_id"]
        out_d1 = _run_complete(client, draft_pin1)
        assert out_d1["output"]["sub_from"] == "v1"

        # Resume the earlier v1-pinned interrupted run: still executes child v1, no prior side effects repeated.
        todo = client.get(f"/api/v1/runs/{paused_run}/interrupts", params={"status": "pending"}).json()["interrupts"][0]
        assert todo["subgraph_version"] == 1 and todo["payload"]["marker"] == "v1"
        resumed = client.post(f"/api/v1/runs/{paused_run}/interrupts/{todo['interrupt_id']}/resume", json={"decision": "approve"})
        assert resumed.status_code == 200 and resumed.json()["output"]["sub_from"] == "v1"
        assert calls["child_wf_pre"] == 3  # paused + two v1 completions

        # Change outer pin to integer 2 -> child v2.
        outer_pin2 = _outer_ir(pin=2)
        run_p2 = client.post("/api/v1/workflows/outer_wf/runs", json={"ir": outer_pin2, "input": {"amount": 13}}).json()["run_id"]
        out_p2 = _run_complete(client, run_p2)
        assert out_p2["output"]["sub_from"] == "v2"
        assert calls["child_wf_pre"] == 4  # one v2 execution ran once


def test_subgraph_missing_version_and_deprecated_rejected_on_publish_validate_start() -> None:
    tools = _counting_tools(Counter())
    with TestClient(create_app(storage=InMemoryStorage(), tool_registry=tools)) as client:
        outer_ir = _outer_ir(pin=1)
        run_missing = client.post("/api/v1/workflows/outer_wf/runs", json={"ir": outer_ir, "input": {"amount": 10}})
        assert run_missing.status_code == 422
        report = run_missing.json()["validation_report"]
        not_found = [i for i in report["issues"] if i["code"] == "subgraph_version_not_found"]
        assert not_found and not_found[0]["node_id"] == "sub" and not_found[0]["field_path"] == "config.target_version"

        validated = client.post("/api/v1/workflows/outer_wf/validate", json={"ir": outer_ir})
        assert validated.status_code == 200 and validated.json()["valid"] is False
        assert "subgraph_version_not_found" in {i["code"] for i in validated.json()["issues"]}

        client.put("/api/v1/workflows/outer_wf/draft", json={"draft_ir": outer_ir})
        pub_missing = client.post("/api/v1/workflows/outer_wf/publish", json={})
        assert pub_missing.status_code == 422 and "subgraph_version_not_found" in {
            i["code"] for i in pub_missing.json()["validation_report"]["issues"]
        }

        _publish_via_api(client, _child_ir("child_wf", marker="v1"))
        # Pin version 2 when only version 1 is published is still missing.
        missing_v2 = client.post("/api/v1/workflows/outer_wf/runs", json={"ir": _outer_ir(pin=2), "input": {"amount": 10}})
        assert missing_v2.status_code == 422 and "subgraph_version_not_found" in {i["code"] for i in missing_v2.json()["validation_report"]["issues"]}

        # Valid pin v1 publishes fine, then deprecating v1 blocks new run/publish but not in-flight resume.
        _publish_via_api(client, outer_ir)
        active_run = client.post("/api/v1/workflows/outer_wf/runs", json={"input": {"amount": 20}}).json()["run_id"]
        assert _wait_status(client, active_run, ("interrupted",))["status"] == "interrupted"
        dep = client.post("/api/v1/workflows/child_wf/versions/1/deprecate", json={"deprecated": True})
        assert dep.status_code == 200 and dep.json()["deprecated"] is True

        blocked = client.post("/api/v1/workflows/outer_wf/runs", json={"ir": outer_ir, "input": {"amount": 21}})
        assert blocked.status_code == 422 and "subgraph_version_not_found" in {i["code"] for i in blocked.json()["validation_report"]["issues"]}
        val = client.post("/api/v1/workflows/outer_wf/validate", json={"ir": outer_ir}).json()
        assert val["valid"] is False and "已标记废弃" in next(i["message_zh"] for i in val["issues"] if i["code"] == "subgraph_version_not_found")

        revised = _outer_ir(pin=1)
        revised["title"] = "废弃后尝试重新发布"
        client.put("/api/v1/workflows/outer_wf/draft", json={"draft_ir": revised, "expected_revision": 1})
        pub_dep = client.post("/api/v1/workflows/outer_wf/publish", json={})
        assert pub_dep.status_code == 422

        todo = client.get(f"/api/v1/runs/{active_run}/interrupts", params={"status": "pending"}).json()["interrupts"][0]
        resumed = client.post(f"/api/v1/runs/{active_run}/interrupts/{todo['interrupt_id']}/resume", json={"decision": "approve"})
        assert resumed.status_code == 200 and resumed.json()["status"] == "succeeded"
        assert resumed.json()["output"]["sub_from"] == "v1"


def _linear_leaf_ir(wf_id: str) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "workflow_id": wf_id,
        "input_schema": {"type": "object", "properties": {"amount": {"type": "number"}}},
        "output_schema": {"type": "object", "properties": {"amount": {"type": "number"}}},
        "nodes": [
            {"id": "start", "type": "start", "config": {}},
            {"id": "end", "type": "end", "config": {"outputs": {"amount": {"type": "ref", "content": ["start", "amount"]}}}},
        ],
        "edges": [{"id": "e1", "source": "start", "target": "end"}],
    }


def _wrap_with_subgraph(wf_id: str, child_wf_id: str, pin: int = 1) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "workflow_id": wf_id,
        "input_schema": {"type": "object", "properties": {"amount": {"type": "number"}}},
        "output_schema": {"type": "object", "properties": {"amount": {"type": "number"}}},
        "nodes": [
            {"id": "start", "type": "start", "config": {}},
            _subgraph_node("sg", child_wf_id, pin),
            {"id": "end", "type": "end", "config": {"outputs": {"amount": {"type": "ref", "content": ["sg", "amount"]}}}},
        ],
        "edges": [{"id": "e1", "source": "start", "target": "sg"}, {"id": "e2", "source": "sg", "target": "end"}],
    }


async def test_subgraph_depth_three_allowed_depth_four_and_cycles_rejected() -> None:
    # Chain root(0) -> A(1) -> B(2) -> C(3): depth 3 allowed and executes.
    leaf_c = _linear_leaf_ir("wf_c")
    ir_b = _wrap_with_subgraph("wf_b", "wf_c", 1)
    ir_a = _wrap_with_subgraph("wf_a", "wf_b", 1)
    snaps_3 = {
        "wf_a": {1: _version_item(ir_a, 1)},
        "wf_b": {1: _version_item(ir_b, 1)},
        "wf_c": {1: _version_item(leaf_c, 1)},
    }
    root_d3 = _wrap_with_subgraph("root_d3", "wf_a", 1)
    assert validate_workflow(root_d3, subgraph_versions=snaps_3).valid is True
    graph = compile_workflow(root_d3, subgraph_versions=snaps_3, checkpointer=MemorySaver())
    out = await graph.ainvoke({"inputs": {"amount": 9}, "node_outputs": {}, "meta": {}, "result": {}}, config={"configurable": {"thread_id": "d3"}})
    assert out["result"] == {"amount": 9} and out["node_outputs"]["sg"] == {"amount": 9}

    # Chain root(0) -> A(1) -> B(2) -> C(3) -> D(4): depth 4 rejected.
    ir_c_with_d = _wrap_with_subgraph("wf_c", "wf_d", 1)
    leaf_d = _linear_leaf_ir("wf_d")
    snaps_4 = {
        "wf_a": {1: _version_item(ir_a, 1)},
        "wf_b": {1: _version_item(_wrap_with_subgraph("wf_b", "wf_c", 1), 1)},
        "wf_c": {1: _version_item(ir_c_with_d, 1)},
        "wf_d": {1: _version_item(leaf_d, 1)},
    }
    report4 = validate_workflow(root_d3, subgraph_versions=snaps_4)
    assert "subgraph_depth_exceeded" in _codes(report4)
    with pytest.raises(WorkflowIRValidationError):
        compile_workflow(root_d3, subgraph_versions=snaps_4)

    # Cycle A -> B -> A even with different pinned versions.
    a_v1 = _wrap_with_subgraph("cyc_a", "cyc_b", 1)
    b_v1 = _wrap_with_subgraph("cyc_b", "cyc_a", 1)
    cycle_snaps = {"cyc_a": {1: _version_item(a_v1, 1)}, "cyc_b": {1: _version_item(b_v1, 1)}}
    cyc_root = _wrap_with_subgraph("cyc_root", "cyc_a", 1)
    assert "subgraph_cycle" in _codes(validate_workflow(cyc_root, subgraph_versions=cycle_snaps))

    # A -> A self loop inside target version A also reported as cycle.
    a_self = _wrap_with_subgraph("self_a", "self_a", 1)
    self_snaps = {"self_a": {1: _version_item(a_self, 1)}}
    assert "subgraph_cycle" in _codes(validate_workflow(_wrap_with_subgraph("root_s", "self_a", 1), subgraph_versions=self_snaps))


def test_subgraph_depth_four_via_http_publish_and_run_rejected() -> None:
    with TestClient(create_app(storage=InMemoryStorage(), tool_registry=_counting_tools(Counter()))) as client:
        for wf_id, target in (("l4", None), ("l3", "l4"), ("l2", "l3"), ("l1", "l2")):
            ir = _linear_leaf_ir(wf_id) if target is None else _wrap_with_subgraph(wf_id, target, 1)
            _publish_via_api(client, ir)
        root_ir = _wrap_with_subgraph("http_depth_root", "l1", 1)
        # Relative to root_ir: l1 depth 1, l2 depth 2, l3 depth 3, l4 depth 4 -> reject.
        saved = client.put("/api/v1/workflows/http_depth_root/draft", json={"draft_ir": root_ir})
        assert saved.status_code == 200
        pub = client.post("/api/v1/workflows/http_depth_root/publish", json={})
        assert pub.status_code == 422 and "subgraph_depth_exceeded" in {i["code"] for i in pub.json()["validation_report"]["issues"]}
        run = client.post("/api/v1/workflows/http_depth_root/runs", json={"ir": root_ir, "input": {"amount": 1}})
        assert run.status_code == 422 and "subgraph_depth_exceeded" in {i["code"] for i in run.json()["validation_report"]["issues"]}


def test_subgraph_position_changes_do_not_affect_logical_hash() -> None:
    base = _outer_ir(pin=1)
    moved = copy.deepcopy(base)
    moved["ui"]["positions"]["sub"] = {"x": 9999, "y": -555}
    moved["nodes"][2]["ui"] = {"x": 123, "y": 456, "width": 320}
    assert compute_ir_sha256(base) == compute_ir_sha256(moved)
