"""Live Postgres integration tests for AsyncPostgresSaver, persistence, and A8 restart resume."""

from __future__ import annotations

import copy
import json
import os
import time
import uuid
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from workflow_platform.ir.template_data import INVOICE_APPROVAL_TEMPLATE_IR
from workflow_platform.server import PlatformSettings, create_app

DSN = os.environ.get("WORKFLOW_PLATFORM_TEST_PG_DSN") or "postgresql://postgres:postgres@127.0.0.1:55432/workflow_test"


def _pg_reachable() -> bool:
    try:
        with psycopg.connect(DSN, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
    except psycopg.Error:
        return False
    else:
        return True


pytestmark = pytest.mark.skipif(not _pg_reachable(), reason=f"Postgres not reachable at configured DSN ({DSN})")


def _wait_interrupted(client: TestClient, run_id: str) -> dict[str, Any]:
    deadline = time.time() + 20
    detail: dict[str, Any] = {}
    while time.time() < deadline:
        detail = client.get(f"/api/v1/runs/{run_id}").json()
        if detail.get("status") == "interrupted":
            return detail
        if detail.get("status") == "failed":
            pytest.fail(f"Run failed before approval interrupt: {detail}")
        time.sleep(0.05)
    pytest.fail(f"Run did not reach interrupted status in time: {detail}")


def _read_until_interrupt_seq(client: TestClient, run_id: str) -> tuple[int, dict[str, Any]]:
    last_seq = 0
    with client.stream("GET", f"/api/v1/runs/{run_id}/stream", headers={"Last-Event-ID": "0"}) as resp:
        assert resp.status_code == 200
        for line in resp.iter_lines():
            if line.startswith("id: "):
                last_seq = int(line[4:])
            elif line.startswith("data: "):
                env = json.loads(line[6:])
                if env["type"] == "interrupt":
                    return last_seq, env
    pytest.fail("SSE stream ended before delivering interrupt event")


def _start_paused_in_app1(settings: PlatformSettings, wf_id: str, ir: dict[str, Any], run_input: dict[str, Any]) -> tuple[str, str, int, str]:
    with TestClient(create_app(settings)) as client1:
        assert isinstance(client1.app.state.checkpointer, AsyncPostgresSaver)
        draft_resp = client1.put(f"/api/v1/workflows/{wf_id}/draft", json={"draft_ir": ir, "title": ir["title"]})
        assert draft_resp.status_code == 200 and draft_resp.json()["revision"] == 1

        started = client1.post(f"/api/v1/workflows/{wf_id}/runs", json={"input": run_input})
        assert started.status_code == 200, started.text
        handle = started.json()
        run_id, thread_id = handle["run_id"], handle["thread_id"]

        detail1 = _wait_interrupted(client1, run_id)
        assert detail1["node_states"]["finance_approval"]["status"] == "waiting"
        assert detail1["ir_snapshot"]["workflow_id"] == wf_id

        interrupt_seq, interrupt_env = _read_until_interrupt_seq(client1, run_id)
        assert interrupt_env["data"]["approver_role"] == "finance_lead"
        assert set(interrupt_env["data"]["payload"]) == {"invoice_no", "amount", "seller", "verified"}
        return run_id, thread_id, interrupt_seq, interrupt_env["data"]["interrupt_id"]


def _verify_checkpoint_rows(thread_id: str, minimum_rows: int = 0) -> int:
    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM checkpoints WHERE thread_id=%s", (thread_id,))
        row = cur.fetchone()
    count = int(row[0]) if row else 0
    assert count > minimum_rows, f"Expected Postgres checkpoints rows > {minimum_rows} for thread {thread_id}, got {count}"
    return count


def _verify_resumed_postgres_rows(
    run_id: str,
    iid: str,
    *,
    decision: str,
    comment: str,
    req_id: str,
    interrupt_seq: int,
    target_node: str,
    other_node: str,
) -> None:
    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        cur.execute("SELECT event_type, seq, payload FROM run_events WHERE run_id=%s ORDER BY seq ASC", (run_id,))
        rows = cur.fetchall()
        cur.execute("SELECT status, decision, comment, request_id, resolved_at FROM interrupts WHERE interrupt_id=%s", (iid,))
        int_row = cur.fetchone()

    assert int_row is not None
    assert int_row[0] == "resolved" and int_row[1] == decision and int_row[2] == comment
    assert int_row[3] == req_id and int_row[4] is not None

    seqs = [int(r[1]) for r in rows]
    assert seqs == list(range(1, len(seqs) + 1)), "run_events seq must be continuous without reuse"
    events = [{"type": r[0], "seq": int(r[1]), "data": r[2]} for r in rows]
    resume_events = [e for e in events if e["type"] == "run.resumed"]
    assert len(resume_events) == 1 and resume_events[0]["seq"] > interrupt_seq
    assert sum(1 for e in events if e["type"] == "interrupt") == 1
    assert sum(1 for e in events if e["type"] == "run.completed") == 1
    assert not any(e["type"] == "run.failed" for e in events)

    for upstream in ("start", "extract_invoice", "verify_invoice", "amount_check"):
        started_n = sum(1 for e in events if e["type"] == "node.started" and e["data"].get("node_id") == upstream)
        assert started_n == 1, f"{upstream} must start exactly once, got {started_n}"
    for approval_only in ("finance_approval", target_node, "end"):
        assert sum(1 for e in events if e["type"] == "node.started" and e["data"].get("node_id") == approval_only) == 1
    assert not any(e["type"] == "node.started" and e["data"].get("node_id") == other_node for e in events)


def _verify_sse_replay_after_interrupt(client2: TestClient, run_id: str, interrupt_seq: int) -> None:
    replayed_types: list[str] = []
    replayed_seqs: list[int] = []
    with client2.stream("GET", f"/api/v1/runs/{run_id}/stream", headers={"Last-Event-ID": str(interrupt_seq)}) as resp:
        for line in resp.iter_lines():
            if line.startswith("data: "):
                env = json.loads(line[6:])
                replayed_types.append(env["type"])
                replayed_seqs.append(int(env["seq"]))
    assert replayed_types[0] == "run.resumed" and replayed_types[-1] == "run.completed"
    assert replayed_seqs == list(range(interrupt_seq + 1, interrupt_seq + 1 + len(replayed_seqs)))


@pytest.mark.parametrize(
    ("decision", "target_node", "other_node"),
    [("approve", "approved_summary", "rejected_summary"), ("reject", "rejected_summary", "approved_summary")],
)
def test_a8_postgres_restart_resume_real_checkpointer_tables_and_seq(decision: str, target_node: str, other_node: str) -> None:
    wf_id = f"invoice_approval_itest_{uuid.uuid4().hex[:10]}"
    ir = copy.deepcopy(INVOICE_APPROVAL_TEMPLATE_IR)
    ir["workflow_id"] = wf_id
    ir["title"] = f"集成测试审批模板 {wf_id}"
    settings = PlatformSettings(checkpointer_mode="postgres", database_url=DSN)
    amount = 96000 if decision == "approve" else 125000
    run_input = {"invoice_no": f"INV-PG-{uuid.uuid4().hex[:6]}", "amount": amount, "seller": "PG集成供应商"}

    run_id, thread_id, interrupt_seq, iid = _start_paused_in_app1(settings, wf_id, ir, run_input)
    cp_count = _verify_checkpoint_rows(thread_id)

    # app1 fully closed above (lifespan exited, AsyncPostgresSaver closed). Open fresh app2.
    with TestClient(create_app(settings)) as client2:
        detail2 = client2.get(f"/api/v1/runs/{run_id}").json()
        assert detail2["status"] == "interrupted" and detail2["thread_id"] == thread_id
        draft2 = client2.get(f"/api/v1/workflows/{wf_id}/draft").json()
        assert draft2["draft_ir"]["nodes"] == ir["nodes"]

        pending = client2.get("/api/v1/interrupts", params={"status": "pending", "approver_role": "finance_lead"}).json()["interrupts"]
        matching = [item for item in pending if item["run_id"] == run_id]
        assert len(matching) == 1 and matching[0]["interrupt_id"] == iid
        assert matching[0]["payload"] == {"invoice_no": run_input["invoice_no"], "amount": amount, "seller": run_input["seller"], "verified": True}

        modified = copy.deepcopy(ir)
        modified["title"] = "草稿后来改过"
        put2 = client2.put(f"/api/v1/workflows/{wf_id}/draft", json={"draft_ir": modified, "expected_revision": 1})
        assert put2.status_code == 200 and put2.json()["revision"] == 2

        comment = f"{decision} 重启后审批意见"
        req_id = f"req-pg-{uuid.uuid4().hex}"
        resume_url = f"/api/v1/runs/{run_id}/interrupts/{iid}/resume"
        resumed = client2.post(resume_url, json={"decision": decision, "comment": comment, "request_id": req_id})
        assert resumed.status_code == 200, resumed.text
        body = resumed.json()
        assert body["status"] == "succeeded", body
        assert body["node_states"][target_node]["status"] == "succeeded"
        assert body["node_states"][other_node]["status"] != "succeeded"
        assert body["node_outputs"]["finance_approval"] == {"decision": decision, "comment": comment}
        assert body["output"]["amount"] == amount

        idem = client2.post(resume_url, json={"decision": decision, "comment": comment, "request_id": req_id})
        assert idem.status_code == 200 and idem.json().get("idempotent") is True
        assert _verify_checkpoint_rows(thread_id, minimum_rows=cp_count - 1) > 0

        _verify_resumed_postgres_rows(
            run_id,
            iid,
            decision=decision,
            comment=comment,
            req_id=req_id,
            interrupt_seq=interrupt_seq,
            target_node=target_node,
            other_node=other_node,
        )
        _verify_sse_replay_after_interrupt(client2, run_id, interrupt_seq)
