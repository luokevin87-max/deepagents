"""Live Postgres integration tests for parallel execution, seq, and run cancel."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import threading
import time
import uuid
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from workflow_platform.ir.template_data import (
    INVOICE_APPROVAL_TEMPLATE_IR,
    INVOICE_TEMPLATE_IR,
    PARALLEL_INVOICE_TEMPLATE_IR,
)
from workflow_platform.registry import ToolDefinition, ToolRegistry, default_tool_registry
from workflow_platform.server import PlatformSettings, create_app

if TYPE_CHECKING:
    from collections.abc import Mapping

    from workflow_platform.storage import PostgresStorage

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


def _wait_run(client: TestClient, run_id: str, wanted: tuple[str, ...], timeout: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    detail: dict[str, Any] = {}
    while time.monotonic() < deadline:
        detail = client.get(f"/api/v1/runs/{run_id}").json()
        if detail.get("status") in wanted:
            return detail
        time.sleep(0.05)
    pytest.fail(f"Run {run_id} did not reach {wanted} in time, last={detail}")


def _pg_seqs(run_id: str) -> list[int]:
    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        cur.execute("SELECT seq FROM run_events WHERE run_id=%s ORDER BY seq ASC", (run_id,))
        return [int(r[0]) for r in cur.fetchall()]


async def test_pg_parallel_run_outputs_and_concurrent_event_writers_unique_seq() -> None:
    settings = PlatformSettings(checkpointer_mode="postgres", database_url=DSN)
    with TestClient(create_app(settings)) as client:
        wf_id = f"pg_par_{uuid.uuid4().hex[:8]}"
        ir = copy.deepcopy(PARALLEL_INVOICE_TEMPLATE_IR)
        ir["workflow_id"] = wf_id
        run_id = client.post(
            f"/api/v1/workflows/{wf_id}/runs", json={"ir": ir, "input": {"invoice_no": "INV-PG-P", "amount": 70000, "seller": "PG"}}
        ).json()["run_id"]
        detail = _wait_run(client, run_id, ("succeeded", "failed"))
        assert detail["status"] == "succeeded", detail
        assert detail["node_outputs"]["tax_review"]["verified"] is True
        assert detail["node_outputs"]["budget_review"]["budget_ok"] is True
        assert detail["node_states"]["tax_review"]["exec_count"] == 1
        assert detail["node_states"]["budget_review"]["exec_count"] == 1
        assert detail["node_states"]["reviews_join"]["exec_count"] == 1

        seqs = _pg_seqs(run_id)
        assert seqs == list(range(1, len(seqs) + 1))

        storage: PostgresStorage = client.app.state.storage
        base_n = len(seqs)
        envelopes = await asyncio.gather(
            *(storage.append_event(run_id, event_type="node.completed", ts="2026-12-29T00:00:00Z", data={"concurrent": i}) for i in range(40))
        )
        assigned = sorted(int(e["seq"]) for e in envelopes)
        assert assigned == list(range(base_n + 1, base_n + 41))
        assert _pg_seqs(run_id) == list(range(1, base_n + 41))


def test_pg_cancel_pending_approval_persists_cancelled_and_resume_409_after_restart() -> None:
    settings = PlatformSettings(checkpointer_mode="postgres", database_url=DSN)
    wf_id = f"pg_cancel_{uuid.uuid4().hex[:8]}"
    ir = copy.deepcopy(INVOICE_APPROVAL_TEMPLATE_IR)
    ir["workflow_id"] = wf_id
    app1 = create_app(settings)
    with TestClient(app1) as client1:
        run_id = client1.post(
            f"/api/v1/workflows/{wf_id}/runs", json={"ir": ir, "input": {"invoice_no": "INV-PG-C", "amount": 95000, "seller": "PG"}}
        ).json()["run_id"]
        _wait_run(client1, run_id, ("interrupted",))
        iid = client1.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"][0]["interrupt_id"]
        cut_seq = _pg_seqs(run_id)[-1]

        cancelled = client1.post(f"/api/v1/runs/{run_id}/cancel")
        assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
        with psycopg.connect(DSN) as conn, conn.cursor() as cur:
            cur.execute("SELECT status FROM interrupts WHERE interrupt_id=%s", (iid,))
            row = cur.fetchone()
            assert row is not None and row[0] == "cancelled"

    with TestClient(create_app(settings)) as client2:
        detail = client2.get(f"/api/v1/runs/{run_id}").json()
        assert detail["status"] == "cancelled"
        assert client2.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"] == []
        for req_id in ("pg-req-old", "pg-req-new"):
            resume = client2.post(
                f"/api/v1/runs/{run_id}/interrupts/{iid}/resume",
                json={"decision": "approve", "request_id": req_id},
            )
            assert resume.status_code == 409

        with client2.stream("GET", f"/api/v1/runs/{run_id}/stream", headers={"Last-Event-ID": str(cut_seq)}) as resp:
            envs = [json.loads(line[6:]) for line in resp.iter_lines() if line.startswith("data: ")]
        assert len(envs) == 1 and envs[0]["type"] == "run.cancelled"

        again = client2.post(f"/api/v1/runs/{run_id}/cancel")
        assert again.status_code == 200 and again.json().get("idempotent") is True
        with psycopg.connect(DSN) as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM run_events WHERE run_id=%s AND event_type='run.cancelled'", (run_id,))
            count_row = cur.fetchone()
            assert count_row is not None and int(count_row[0]) == 1
        assert _pg_seqs(run_id) == list(range(1, len(_pg_seqs(run_id)) + 1))

        # Completed runs on Postgres reject cancel with 409.
        ok_ir = copy.deepcopy(INVOICE_TEMPLATE_IR)
        ok_ir["workflow_id"] = f"{wf_id}_ok"
        ok_run = client2.post(
            f"/api/v1/workflows/{ok_ir['workflow_id']}/runs", json={"ir": ok_ir, "input": {"invoice_no": "INV-OK", "amount": 10, "seller": "S"}}
        ).json()["run_id"]
        _wait_run(client2, ok_run, ("succeeded",))
        assert client2.post(f"/api/v1/runs/{ok_run}/cancel").status_code == 409


async def test_pg_parallel_branch_node_timeout_fails_cleanly() -> None:
    cancelled_flag = threading.Event()

    async def slow_branch(_inputs: Mapping[str, Any]) -> dict[str, Any]:
        try:
            await asyncio.sleep(20)
        finally:
            cancelled_flag.set()
        return {"budget_ok": True}

    base_tool = default_tool_registry().get("invoice_verify")
    assert base_tool is not None
    tools = ToolRegistry(
        [
            base_tool,
            ToolDefinition(
                tool_id="slow_budget_pg",
                title="慢预算工具",
                input_schema={"type": "object"},
                output_schema={"type": "object"},
                runner=slow_branch,
            ),
        ]
    )
    ir = copy.deepcopy(PARALLEL_INVOICE_TEMPLATE_IR)
    ir["workflow_id"] = f"pg_par_to_{uuid.uuid4().hex[:8]}"
    budget = next(n for n in ir["nodes"] if n["id"] == "budget_review")
    budget["type"] = "tool"
    budget["config"] = {"tool_id": "slow_budget_pg", "inputs": {}, "timeout_seconds": 0.15}
    budget["output_schema"] = {"type": "object", "properties": {"budget_ok": {"type": "boolean"}}}

    settings = PlatformSettings(checkpointer_mode="postgres", database_url=DSN)
    with TestClient(create_app(settings, tool_registry=tools)) as client:
        run_id = client.post(
            f"/api/v1/workflows/{ir['workflow_id']}/runs", json={"ir": ir, "input": {"invoice_no": "INV-PG-TO", "amount": 200, "seller": "PG"}}
        ).json()["run_id"]
        detail = _wait_run(client, run_id, ("failed",), timeout=10.0)
        assert detail["status"] == "failed"
        assert detail["node_states"]["budget_review"]["status"] == "failed"
        assert "timeout_seconds" in detail["error"] or "超时" in detail["error"]
        seqs = _pg_seqs(run_id)
        assert seqs == list(range(1, len(seqs) + 1))
    assert await asyncio.to_thread(cancelled_flag.wait, 2.0)
