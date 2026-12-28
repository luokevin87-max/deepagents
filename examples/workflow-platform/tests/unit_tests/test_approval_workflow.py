"""Offline unit tests for approval IR, interrupt/resume, storage, SSE, and cross-app recovery."""

from __future__ import annotations

import copy
import json
import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import psycopg
import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from workflow_platform.compiler import compile_workflow
from workflow_platform.ir.template_data import INVOICE_APPROVAL_TEMPLATE_IR, INVOICE_TEMPLATE_IR
from workflow_platform.ir.validate import build_variable_catalog, compute_ir_sha256, validate_workflow
from workflow_platform.registry import AgentRegistry, ApproverRoleRegistry, default_agent_registry, default_tool_registry
from workflow_platform.server import PlatformSettings, create_app

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from workflow_platform.executor.runner import WorkflowRunManager
    from workflow_platform.ir.schema import ValidationReport

from workflow_platform.storage import (
    POSTGRES_SCHEMA_SQL,
    DraftConflictError,
    InMemoryStorage,
    InterruptConflictError,
    PostgresStorage,
)

_BASE_INPUT = {"invoice_no": "INV-T14-1", "amount": 88000, "seller": "大额供应商"}


def _ir() -> dict[str, Any]:
    return copy.deepcopy(INVOICE_APPROVAL_TEMPLATE_IR)


def _codes(report: ValidationReport) -> set[str]:
    return {i.code for i in report.issues}


def test_approval_template_validates_and_catalog_contains_approval_output() -> None:
    ir = _ir()
    report = validate_workflow(ir)
    assert report.valid is True, report.model_dump()
    catalog = build_variable_catalog(ir)
    approval_fields = {item["field"] for item in catalog["finance_approval"]}
    assert {"amount", "invoice_no", "verified"}.issubset(approval_fields)
    assert "auto_summary" not in {item["node_id"] for item in catalog["finance_approval"]}
    assert {"decision", "comment"}.issubset({item["field"] for item in catalog["approved_summary"]})


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda ir: ir.update(edges=[e for e in ir["edges"] if e["id"] != "edge_approval_approve"]), "approval_handle_missing"),
        (lambda ir: ir.update(edges=[e for e in ir["edges"] if e["id"] != "edge_approval_reject"]), "approval_handle_missing"),
        (
            lambda ir: ir["edges"].append({"id": "extra_h", "source": "finance_approval", "target": "end", "source_handle": "other"}),
            "approval_handle_unknown",
        ),
        (lambda ir: ir["edges"].append({"id": "static_h", "source": "finance_approval", "target": "end"}), "approval_handle_required"),
        (
            lambda ir: ir["edges"].append({"id": "dup_app", "source": "finance_approval", "target": "auto_summary", "source_handle": "approve"}),
            "approval_duplicate_handle",
        ),
        (lambda ir: _approval_cfg(ir).update(approver_role=""), "approval_role_required"),
        (lambda ir: _approval_cfg(ir).pop("approver_role"), "approval_role_required"),
        (lambda ir: _approval_cfg(ir).update(approver_role="ghost_role"), "approval_role_unknown"),
        (lambda ir: _approval_cfg(ir).update(payload_fields=["auto_summary.result"]), "approval_payload_field_not_upstream"),
        (lambda ir: _approval_cfg(ir).update(payload_fields=[123]), "approval_payload_fields_invalid"),
        (lambda ir: _approval_cfg(ir).update(allowed_decisions=[]), "approval_decisions_invalid"),
        (lambda ir: _approval_cfg(ir).update(timeout_hours=0), "approval_timeout_invalid"),
    ],
)
def test_a1_approval_validation_errors_have_node_id_and_chinese(mutate: Callable[[dict[str, Any]], None], code: str) -> None:
    ir = _ir()
    mutate(ir)
    report = validate_workflow(ir)
    assert report.valid is False
    matching = [i for i in report.issues if i.code == code]
    assert matching, (code, report.model_dump())
    assert all(i.node_id == "finance_approval" for i in matching)
    assert all(i.message_zh.strip() for i in matching)


def _approval_cfg(ir: dict[str, Any]) -> dict[str, Any]:
    return next(n["config"] for n in ir["nodes"] if n["type"] == "approval")


def test_a1_approval_role_without_approvers_and_reject_cycle() -> None:
    ir = _ir()
    report = validate_workflow(ir, approver_registry=ApproverRoleRegistry({"finance_lead": []}))
    assert report.valid is False
    assert "approval_role_unknown" in _codes(report)
    assert any("无可审批人" in i.message_zh for i in report.issues if i.code == "approval_role_unknown")

    cyclic = _ir()
    next(e for e in cyclic["edges"] if e["id"] == "edge_approval_reject")["target"] = "extract_invoice"
    cyc_report = validate_workflow(cyclic)
    assert cyc_report.valid is False
    reject_issues = [i for i in cyc_report.issues if i.code == "approval_reject_cycle"]
    assert reject_issues and reject_issues[0].node_id == "finance_approval"
    assert "驳回" in reject_issues[0].message_zh and "上游" in reject_issues[0].message_zh

    with TestClient(create_app()) as client:
        resp = client.post("/api/v1/workflows/invoice_approval/validate", json={"ir": cyclic})
        assert resp.status_code == 200 and resp.json()["valid"] is False


def test_a2_approval_hash_ignores_ui_and_order_changes_on_role_or_payload() -> None:
    base = _ir()
    moved = _ir()
    moved["ui"]["positions"] = {k: {"x": 1, "y": 2} for k in moved["ui"]["positions"]}
    moved["nodes"].reverse()
    moved["edges"].reverse()
    assert compute_ir_sha256(base) == compute_ir_sha256(moved)

    role_changed = _ir()
    _approval_cfg(role_changed)["approver_role"] = "dept_manager"
    assert compute_ir_sha256(role_changed) != compute_ir_sha256(base)

    fields_changed = _ir()
    _approval_cfg(fields_changed)["payload_fields"] = ["amount"]
    assert compute_ir_sha256(fields_changed) != compute_ir_sha256(base)


def _counting_registries() -> tuple[AgentRegistry, Any, dict[str, int]]:
    calls = {"extract": 0, "verify": 0}
    agents = default_agent_registry()
    tools = default_tool_registry()
    orig_a = agents.get("invoice_extractor")
    orig_t = tools.get("invoice_verify")
    assert orig_a is not None and orig_t is not None

    def wrap(fn: Callable[..., Mapping[str, Any]], key: str) -> Callable[[Mapping[str, Any]], Mapping[str, Any]]:
        def run(payload: Mapping[str, Any]) -> Mapping[str, Any]:
            calls[key] += 1
            return fn(payload)

        return run

    agent_reg = AgentRegistry([replace(orig_a, runner=wrap(orig_a.runner, "extract"))])
    tool_reg = type(tools)([replace(orig_t, runner=wrap(orig_t.runner, "verify"))])
    return agent_reg, tool_reg, calls


@pytest.mark.parametrize(
    ("decision", "expected_node", "other_node"),
    [("approve", "approved_summary", "rejected_summary"), ("reject", "rejected_summary", "approved_summary")],
)
async def test_a4_graph_interrupt_resume_routes_branch_and_prior_nodes_run_once(decision: str, expected_node: str, other_node: str) -> None:
    agents, tools, calls = _counting_registries()
    events: list[dict[str, Any]] = []

    async def on_event(e: dict[str, Any]) -> None:
        events.append(e)

    graph = compile_workflow(_ir(), agent_registry=agents, tool_registry=tools, on_node_event=on_event)
    cfg = {"configurable": {"thread_id": f"t14-{decision}-{uuid.uuid4().hex}"}}
    initial = {"inputs": dict(_BASE_INPUT), "node_outputs": {}, "meta": {}, "result": {}}
    paused = await graph.ainvoke(initial, config=cfg)
    assert "__interrupt__" in paused
    intr_value = paused["__interrupt__"][0].value
    assert intr_value["kind"] == "approval" and intr_value["approver_role"] == "finance_lead"
    assert set(intr_value["payload"]) == set(_approval_cfg(_ir())["payload_fields"])
    assert intr_value["payload"]["amount"] == 88000
    assert "finance_approval" not in paused["node_outputs"]

    iid = str(uuid.uuid4())
    resumed = await graph.ainvoke(Command(resume={"interrupt_id": iid, "decision": decision, "comment": "主管批注"}), config=cfg)
    assert "__interrupt__" not in resumed
    assert resumed["node_outputs"]["finance_approval"] == {"decision": decision, "comment": "主管批注"}
    assert expected_node in resumed["node_outputs"] and other_node not in resumed["node_outputs"]
    assert calls == {"extract": 1, "verify": 1}
    for nid in ("extract_invoice", "verify_invoice", "amount_check"):
        assert sum(1 for e in events if e["kind"] == "node.started" and e["node_id"] == nid) == 1
    assert sum(1 for e in events if e["kind"] == "node.completed" and e["node_id"] == "finance_approval") == 1


async def test_a4_sequential_two_approvals_can_pause_and_resume_twice() -> None:
    ir: dict[str, Any] = {
        "schema_version": "1.0",
        "workflow_id": "double_approval",
        "input_schema": {"type": "object", "properties": {"amount": {"type": "number"}}},
        "nodes": [
            {"id": "start", "type": "start", "config": {}},
            {
                "id": "a1",
                "type": "approval",
                "config": {"approver_role": "dept_manager", "payload_fields": ["amount"]},
            },
            {
                "id": "a2",
                "type": "approval",
                "config": {"approver_role": "finance_lead", "payload_fields": ["amount"]},
            },
            {"id": "end_ok", "type": "end", "config": {"outputs": {"amount": {"type": "ref", "content": ["start", "amount"]}}}},
            {"id": "end_rej", "type": "end", "config": {"outputs": {"amount": {"type": "ref", "content": ["start", "amount"]}}}},
        ],
        "edges": [
            {"id": "e0", "source": "start", "target": "a1"},
            {"id": "e1", "source": "a1", "target": "a2", "source_handle": "approve"},
            {"id": "e2", "source": "a1", "target": "end_rej", "source_handle": "reject"},
            {"id": "e3", "source": "a2", "target": "end_ok", "source_handle": "approve"},
            {"id": "e4", "source": "a2", "target": "end_rej", "source_handle": "reject"},
        ],
    }
    assert validate_workflow(ir).valid is True
    graph = compile_workflow(ir, checkpointer=MemorySaver())
    cfg = {"configurable": {"thread_id": f"double-{uuid.uuid4().hex}"}}
    first = await graph.ainvoke({"inputs": {"amount": 9}, "node_outputs": {}, "meta": {}, "result": {}}, config=cfg)
    assert first["__interrupt__"][0].value["node_id"] == "a1"
    second = await graph.ainvoke(Command(resume={"decision": "approve", "comment": "c1"}), config=cfg)
    assert second["__interrupt__"][0].value["node_id"] == "a2"
    final = await graph.ainvoke(Command(resume={"decision": "reject", "comment": "c2"}), config=cfg)
    assert final["node_outputs"]["a1"]["decision"] == "approve"
    assert final["node_outputs"]["a2"] == {"decision": "reject", "comment": "c2"}
    assert "end_rej" in final["node_outputs"] and "end_ok" not in final["node_outputs"]


def _wait_run_status(client: TestClient, run_id: str, wanted: tuple[str, ...]) -> dict[str, Any]:
    deadline = time.time() + 10
    detail: dict[str, Any] = {}
    while time.time() < deadline:
        detail = client.get(f"/api/v1/runs/{run_id}").json()
        if detail.get("status") in wanted:
            return detail
        time.sleep(0.02)
    return detail


def test_small_amount_skips_approval_without_interrupt() -> None:
    with TestClient(create_app()) as client:
        started = client.post(
            "/api/v1/workflows/invoice_approval/runs",
            json={"input": {"invoice_no": "INV-S", "amount": 100, "seller": "小供应商"}},
        ).json()
        detail = _wait_run_status(client, started["run_id"], ("succeeded", "failed"))
        assert detail["status"] == "succeeded", detail
        assert "finance_approval" not in [nid for nid, s in detail["node_states"].items() if s["status"] == "succeeded"]
        assert client.get("/api/v1/interrupts?status=pending", params={"run_id": started["run_id"]}).json()["interrupts"] == []


def _assert_resume_error_codes(client: TestClient, run_id: str, iid: str) -> None:
    # Cross-run mismatch returns 404 and keeps todo pending.
    assert client.post(f"/api/v1/runs/other-run/interrupts/{iid}/resume", json={"decision": "approve"}).status_code == 404
    assert client.post(f"/api/v1/runs/{run_id}/interrupts/{iid}/resume", json={"decision": "maybe"}).status_code == 400


def _assert_duplicate_resume_semantics(client: TestClient, run_id: str, iid: str, body: dict[str, Any]) -> None:
    again = client.post(f"/api/v1/runs/{run_id}/interrupts/{iid}/resume", json=body)
    assert again.status_code == 200 and again.json()["idempotent"] is True
    conflict = client.post(f"/api/v1/runs/{run_id}/interrupts/{iid}/resume", json={"decision": "reject", "request_id": "other-req"})
    assert conflict.status_code == 409


@pytest.mark.parametrize(
    ("decision", "target", "other"),
    [("approve", "approved_summary", "rejected_summary"), ("reject", "rejected_summary", "approved_summary")],
)
def test_http_approval_pause_todo_resume_sse_seq_and_request_id_idempotency(decision: str, target: str, other: str) -> None:
    storage = InMemoryStorage()
    with TestClient(create_app(storage=storage)) as client:
        bad_role_ir = _ir()
        _approval_cfg(bad_role_ir)["approver_role"] = "unknown_role"
        invalid = client.post("/api/v1/workflows/invoice_approval/runs", json={"ir": bad_role_ir, "input": _BASE_INPUT})
        assert invalid.status_code == 422

        started = client.post("/api/v1/workflows/invoice_approval/runs", json={"ir": _ir(), "input": _BASE_INPUT})
        assert started.status_code == 200
        run_id = started.json()["run_id"]
        detail = _wait_run_status(client, run_id, ("interrupted",))
        assert detail["status"] == "interrupted"
        assert detail["node_states"]["finance_approval"]["status"] == "waiting"
        assert detail["node_states"][target]["status"] == "pending"

        todos = client.get("/api/v1/interrupts?status=pending").json()["interrupts"]
        mine = [t for t in todos if t["run_id"] == run_id]
        assert len(mine) == 1
        todo = mine[0]
        iid = todo["interrupt_id"]
        uuid.UUID(iid)
        assert set(todo["payload"]) == {"invoice_no", "amount", "seller", "verified"}
        assert client.get(f"/api/v1/runs/{run_id}/interrupts").json()["interrupts"][0]["interrupt_id"] == iid

        cut_seq = 0
        with client.stream("GET", f"/api/v1/runs/{run_id}/stream") as resp:
            assert resp.status_code == 200
            for line in resp.iter_lines():
                if line.startswith("id: "):
                    cut_seq = int(line[4:])
                elif line.startswith("data: ") and json.loads(line[6:])["type"] == "interrupt":
                    break
        assert cut_seq > 0

        _assert_resume_error_codes(client, run_id, iid)

        body = {"decision": decision, "comment": "同意放行" if decision == "approve" else "不合规驳回", "request_id": f"req-{decision}"}
        resumed = client.post(f"/api/v1/runs/{run_id}/interrupts/{iid}/resume", json=body)
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["status"] == "succeeded"
        assert resumed.json()["node_outputs"]["finance_approval"]["decision"] == decision
        assert target in resumed.json()["node_outputs"] and other not in resumed.json()["node_outputs"]

        _assert_duplicate_resume_semantics(client, run_id, iid, body)

        # Replay from before interrupt sees interrupt then run.resumed..run.completed, continuous seq.
        replayed = list(_read_sse_envelopes(client, run_id, after_seq=cut_seq - 1))
        assert replayed[0]["type"] == "interrupt"
        assert replayed[1]["type"] == "run.resumed" and replayed[-1]["type"] == "run.completed"
        seqs = [e["seq"] for e in replayed]
        assert seqs == list(range(cut_seq, cut_seq + len(replayed)))
        all_events = asyncio_events(client, run_id)
        started_counts = {
            nid: sum(1 for e in all_events if e["type"] == "node.started" and e["data"]["node_id"] == nid)
            for nid in ("start", "extract_invoice", "verify_invoice", "amount_check", target, "end")
        }
        assert all(v == 1 for v in started_counts.values()), started_counts
        assert all(e["type"] != "node.started" or e["data"]["node_id"] != other for e in replayed)
        assert not any(e["type"] == "node.completed" and e["data"]["node_id"] == other for e in replayed)
        assert client.get(f"/api/v1/interrupts?status=pending&run_id={run_id}").json()["interrupts"] == []


def test_resume_failure_rolls_back_to_pending_and_same_request_id_can_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    with TestClient(create_app()) as client:
        run_id = client.post("/api/v1/workflows/invoice_approval/runs", json={"ir": _ir(), "input": _BASE_INPUT}).json()["run_id"]
        _wait_run_status(client, run_id, ("interrupted",))
        iid = client.get(f"/api/v1/runs/{run_id}/interrupts").json()["interrupts"][0]["interrupt_id"]
        manager: WorkflowRunManager = client.app.state.runner
        orig_compile = manager._compile_for_run
        attempts = {"n": 0}

        def flaky(*args: object, **kwargs: object) -> object:
            attempts["n"] += 1
            if attempts["n"] == 1:
                msg = "临时 Postgres 连接抖动"
                raise RuntimeError(msg)
            return orig_compile(*args, **kwargs)

        monkeypatch.setattr(manager, "_compile_for_run", flaky)
        req = {"decision": "approve", "comment": "重试批注", "request_id": "req-retry-1"}
        first = client.post(f"/api/v1/runs/{run_id}/interrupts/{iid}/resume", json=req)
        assert first.status_code == 500 and "可重试" in first.json()["detail"]
        assert client.get(f"/api/v1/runs/{run_id}").json()["status"] == "interrupted"
        stored = client.get(f"/api/v1/interrupts?status=all&run_id={run_id}").json()["interrupts"][0]
        assert stored["status"] == "pending" and "临时 Postgres" in stored["resume_error"]

        second = client.post(f"/api/v1/runs/{run_id}/interrupts/{iid}/resume", json=req)
        assert second.status_code == 200 and second.json()["status"] == "succeeded"
        started_nodes = [e["data"]["node_id"] for e in asyncio_events(client, run_id) if e["type"] == "node.started"]
        assert started_nodes.count("extract_invoice") == 1


def asyncio_events(client: TestClient, run_id: str) -> list[dict[str, Any]]:
    return list(_read_sse_envelopes(client, run_id))


def _read_sse_envelopes(client: TestClient, run_id: str, after_seq: int = 0) -> Iterator[dict[str, Any]]:
    with client.stream("GET", f"/api/v1/runs/{run_id}/stream", headers={"Last-Event-ID": str(after_seq)}) as resp:
        for line in resp.iter_lines():
            if line.startswith("data: "):
                yield json.loads(line[6:])


def test_offline_two_app_instances_share_memory_checkpointer_and_storage_resume_after_restart() -> None:
    shared_storage = InMemoryStorage()
    shared_saver = MemorySaver()
    settings = PlatformSettings(checkpointer_mode="memory")
    run_id = ""
    iid = ""
    with TestClient(create_app(settings, storage=shared_storage, checkpointer=shared_saver)) as c1:
        saved = c1.put("/api/v1/workflows/invoice_approval/draft", json={"draft_ir": _ir()})
        assert saved.status_code == 200
        run_id = c1.post("/api/v1/workflows/invoice_approval/runs", json={"input": _BASE_INPUT}).json()["run_id"]
        detail = _wait_run_status(c1, run_id, ("interrupted",))
        assert detail["status"] == "interrupted"
        iid = c1.get("/api/v1/interrupts?status=pending").json()["interrupts"][0]["interrupt_id"]

    with TestClient(create_app(settings, storage=shared_storage, checkpointer=shared_saver)) as c2:
        assert c2.get(f"/api/v1/runs/{run_id}").json()["status"] == "interrupted"
        # Mutate draft after pause; old run must still follow its pinned ir_snapshot.
        modified = _ir()
        modified["title"] = "改过的草稿"
        c2.put("/api/v1/workflows/invoice_approval/draft", json={"draft_ir": modified, "expected_revision": 1})
        assert c2.get("/api/v1/workflows/invoice_approval/draft").json()["revision"] == 2
        pending = c2.get("/api/v1/interrupts?status=pending").json()["interrupts"]
        assert any(t["interrupt_id"] == iid for t in pending)
        resumed = c2.post(
            f"/api/v1/runs/{run_id}/interrupts/{iid}/resume",
            json={"decision": "reject", "comment": "重启后驳回", "request_id": "req-after-restart"},
        )
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["status"] == "succeeded"
        assert "rejected_summary" in resumed.json()["node_outputs"]
        assert "approved_summary" not in resumed.json()["node_outputs"]
        events = asyncio_events(c2, run_id)
        seqs = [e["seq"] for e in events]
        assert seqs == list(range(1, len(events) + 1))
        assert sum(1 for e in events if e["type"] == "node.started" and e["data"]["node_id"] == "extract_invoice") == 1
        assert sum(1 for e in events if e["type"] == "node.started" and e["data"]["node_id"] == "finance_approval") == 1


async def test_storage_interrupt_state_machine_and_postgres_sql_fake(monkeypatch: pytest.MonkeyPatch) -> None:
    storage = InMemoryStorage()
    rec = {
        "interrupt_id": "int-1",
        "run_id": "r-int",
        "node_id": "finance_approval",
        "title": "审批",
        "approver_role": "finance_lead",
        "payload": {"amount": 10},
        "status": "pending",
        "created_at": datetime.now(UTC).isoformat(),
    }
    await storage.create_interrupt(rec)
    claimed, ok = await storage.claim_interrupt("int-1", decision="approve", comment="x", request_id="q1")
    assert ok is True and claimed is not None and claimed["status"] == "resuming"
    await storage.release_interrupt("int-1", error="net down")
    assert (await storage.get_interrupt("int-1"))["status"] == "pending"
    _, ok2 = await storage.claim_interrupt("int-1", decision="approve", comment="x", request_id="q1")
    assert ok2 is True
    done = await storage.complete_interrupt("int-1", decision="approve", comment="x")
    assert done is not None and done["status"] == "resolved" and done["resolved_at"]
    idem, ok3 = await storage.claim_interrupt("int-1", decision="approve", comment="x", request_id="q1")
    assert ok3 is False and idem["decision"] == "approve"
    with pytest.raises(InterruptConflictError):
        await storage.claim_interrupt("int-1", decision="reject", comment="", request_id="q2")

    # Postgres SQL smoke via fake psycopg.
    row = (
        "int-pg",
        "r-pg",
        "finance_approval",
        "审批",
        "finance_lead",
        {"amount": 1},
        "pending",
        None,
        None,
        None,
        None,
        None,
        datetime(2026, 1, 1, tzinfo=UTC),
        None,
    )
    claimed_row = (*row[:6], "resuming", "approve", "ok", "q-pg", *row[9:])
    cur = MagicMock()
    cur.fetchone.side_effect = [row, claimed_row, row]
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = False
    conn.cursor.return_value = cur
    cur.__enter__.return_value = cur
    cur.__exit__.return_value = False
    monkeypatch.setattr(psycopg, "connect", MagicMock(return_value=conn))
    pg = PostgresStorage("postgresql://example/db")
    claimed_pg, ok_pg = await pg.claim_interrupt("int-pg", decision="approve", comment="ok", request_id="q-pg")
    assert ok_pg is True and claimed_pg["status"] == "resuming"
    sql_calls = [c.args[0] for c in cur.execute.call_args_list]
    assert any("FOR UPDATE" in s for s in sql_calls) and any("status='resuming'" in s for s in sql_calls)

    assert "CREATE TABLE IF NOT EXISTS interrupts" in POSTGRES_SCHEMA_SQL
    cur.fetchone.side_effect = None
    cur.fetchone.return_value = None
    await pg.create_run(
        {
            "run_id": "r-new",
            "thread_id": "t-new",
            "workflow_id": "wf",
            "status": "pending",
            "input_json": {},
            "output_json": None,
            "error": None,
            "node_states": {},
            "ir_snapshot": INVOICE_TEMPLATE_IR,
            "started_at": "2026-01-01T00:00:00+00:00",
            "finished_at": None,
        }
    )
    run_insert = next(c for c in cur.execute.call_args_list if "INSERT INTO runs" in c.args[0])
    assert run_insert.args[1][10] is not None


async def test_draft_conflict_still_enforced() -> None:
    s = InMemoryStorage()
    await s.save_draft(workflow_id="wf", title=None, draft_ir=_ir(), expected_revision=None)
    with pytest.raises(DraftConflictError):
        await s.save_draft(workflow_id="wf", title=None, draft_ir=_ir(), expected_revision=99)
