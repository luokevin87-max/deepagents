"""Live Postgres tests for atomic claim leases, `resolved_by`, `kind`, and C1 isolation.

Only runs when `WORKFLOW_PLATFORM_TEST_PG_DSN` is explicitly set (never falls back to
`workflow_test`). Uses uuid-scoped rows and deletes its own rows on cleanup.
"""

from __future__ import annotations

import asyncio
import copy
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from workflow_platform.ir.template_data import INVOICE_APPROVAL_TEMPLATE_IR
from workflow_platform.server import PlatformSettings, create_app
from workflow_platform.storage.base import InterruptConflictError, utc_now_iso
from workflow_platform.storage.postgres import PostgresStorage

if TYPE_CHECKING:
    from httpx import Response

_DSN = os.environ.get("WORKFLOW_PLATFORM_TEST_PG_DSN")


def _pg_reachable(dsn: str | None) -> bool:
    if not dsn:
        return False
    try:
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
    except psycopg.Error:
        return False
    else:
        return True


pytestmark = pytest.mark.skipif(not _pg_reachable(_DSN), reason="WORKFLOW_PLATFORM_TEST_PG_DSN not set or unreachable")


async def _claim_via(storage: PostgresStorage, iid: str, request_id: str) -> tuple[bool, str | None]:
    try:
        _record, should = await storage.claim_interrupt(iid, decision="approve", comment="c", request_id=request_id)
    except InterruptConflictError as exc:
        return False, str(exc)
    else:
        return should, None


async def _make_interrupt(storage: PostgresStorage, iid: str, run_id: str, created_by: str) -> None:
    await storage.create_interrupt(
        {
            "interrupt_id": iid,
            "run_id": run_id,
            "node_id": "finance_approval",
            "title": "并发审批测试",
            "approver_role": "finance_lead",
            "payload": {"invoice_no": "PG-T18"},
            "status": "pending",
            "kind": "approval",
            "created_by": created_by,
            "created_at": utc_now_iso(),
        }
    )


def _backdate_lease(dsn: str, iid: str, seconds: int) -> None:
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE interrupts SET resume_started_at = NOW() - make_interval(secs => %s) WHERE interrupt_id = %s",
            (seconds, iid),
        )
        conn.commit()


def _delete_interrupts(dsn: str, iids: list[str]) -> None:
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM interrupts WHERE interrupt_id = ANY(%s)", (iids,))
        conn.commit()


def test_c2_pg_atomic_claim_leases_resolved_by_and_reaper() -> None:
    assert _DSN is not None
    s1, s2 = PostgresStorage(_DSN), PostgresStorage(_DSN)
    asyncio.run(s1.init())
    asyncio.run(s2.init())
    token = uuid.uuid4().hex[:12]
    iid1, iid2 = f"iid-t18-a-{token}", f"iid-t18-b-{token}"
    run_id = f"run-t18-{token}"
    try:
        asyncio.run(_make_interrupt(s1, iid1, run_id, "creator_pg_1"))
        fetched = asyncio.run(s2.get_interrupt(iid1))
        assert fetched is not None
        assert fetched["kind"] == "approval" and fetched["created_by"] == "creator_pg_1" and fetched["resolved_by"] is None

        # Concurrent first claim on two storage instances: exactly one wins.
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(lambda: asyncio.run(_claim_via(s1, iid1, "req-pg-1")))
            f2 = pool.submit(lambda: asyncio.run(_claim_via(s2, iid1, "req-pg-2")))
            r1, r2 = f1.result(), f2.result()
        outcomes = [r1, r2]
        winners = [o for o in outcomes if o[0] is True]
        losers = [o for o in outcomes if o[0] is False]
        assert len(winners) == 1 and len(losers) == 1, outcomes
        winning_req = "req-pg-1" if r1[0] else "req-pg-2"

        completed = asyncio.run(s1.complete_interrupt(iid1, decision="approve", comment="ok", resolved_by="user_pg_winner"))
        assert completed is not None and completed["resolved_by"] == "user_pg_winner"
        completed_again = asyncio.run(s2.complete_interrupt(iid1, decision="approve", comment="ok2", resolved_by="user_pg_other"))
        assert completed_again is not None and completed_again["resolved_by"] == "user_pg_winner"

        # Same non-empty request_id is idempotent from the other instance.
        idem, should_idem = asyncio.run(s2.claim_interrupt(iid1, decision="approve", comment="ok", request_id=winning_req))
        assert should_idem is False and idem is not None and idem["resolved_by"] == "user_pg_winner"

        # Expired lease can be reclaimed by the other instance with a new request_id.
        asyncio.run(_make_interrupt(s1, iid2, run_id, "creator_pg_2"))
        _rec, should_first = asyncio.run(s1.claim_interrupt(iid2, decision="approve", comment="", request_id="req-old"))
        assert should_first is True
        _backdate_lease(_DSN, iid2, 300)
        reclaimed, should_reclaim = asyncio.run(s2.claim_interrupt(iid2, decision="approve", comment="", request_id="req-new", lease_seconds=60.0))
        assert should_reclaim is True and reclaimed is not None and reclaimed["request_id"] == "req-new"

        # Reaper resets expired resuming back to pending.
        _backdate_lease(_DSN, iid2, 300)
        reaped = asyncio.run(s2.reap_stale_interrupts(lease_seconds=60.0))
        assert reaped >= 1
        after_reap = asyncio.run(s1.get_interrupt(iid2))
        assert after_reap is not None and after_reap["status"] == "pending"
    finally:
        _delete_interrupts(_DSN, [iid1, iid2])
        asyncio.run(s1.close())
        asyncio.run(s2.close())


def _cleanup_run(dsn: str, run_id: str) -> None:
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM interrupts WHERE run_id = %s", (run_id,))
        cur.execute("DELETE FROM run_events WHERE run_id = %s", (run_id,))
        cur.execute("SELECT thread_id FROM runs WHERE run_id = %s", (run_id,))
        row = cur.fetchone()
        if row and row[0]:
            cur.execute("DELETE FROM checkpoint_writes WHERE thread_id = %s", (row[0],))
            cur.execute("DELETE FROM checkpoint_blobs WHERE thread_id = %s", (row[0],))
            cur.execute("DELETE FROM checkpoints WHERE thread_id = %s", (row[0],))
        cur.execute("DELETE FROM runs WHERE run_id = %s", (run_id,))
        conn.commit()


def _race_two_apps(app1: TestClient, app2: TestClient, run_id: str, iid: str, token: str) -> tuple[Response, Response]:
    fin_a = {"X-User-Id": "user_finance_zhang"}
    fin_b = {"X-User-Id": "user_finance_wang"}

    def post_resume(client: TestClient, user: dict[str, str], req_id: str) -> Response:
        return client.post(
            f"/api/v1/runs/{run_id}/interrupts/{iid}/resume",
            json={"decision": "approve", "comment": "race", "request_id": req_id},
            headers=user,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        ra = pool.submit(post_resume, app1, fin_a, f"pg-req-a-{token}")
        rb = pool.submit(post_resume, app2, fin_b, f"pg-req-b-{token}")
        return ra.result(), rb.result()


def test_c1_c2_pg_full_resume_isolation_atomicity_and_cleanup() -> None:
    assert _DSN is not None
    token = uuid.uuid4().hex[:12]
    ir = copy.deepcopy(INVOICE_APPROVAL_TEMPLATE_IR)
    ir["workflow_id"] = f"wf_t18_pg_{token}"
    settings = PlatformSettings(database_url=_DSN, checkpointer_mode="postgres")
    run_id = ""
    try:
        with TestClient(create_app(settings)) as app1, TestClient(create_app(settings)) as app2:
            started = app1.post(
                f"/api/v1/workflows/{ir['workflow_id']}/runs",
                json={"ir": ir, "input": {"amount": 88000, "invoice_no": f"PG-{token}", "seller": "并发供应商"}},
                headers={"X-User-Id": "user_finance_zhang"},
            )
            assert started.status_code == 200, started.text
            run_id = started.json()["run_id"]

            deadline = time.monotonic() + 15
            detail: dict[str, Any] = {}
            while time.monotonic() < deadline:
                detail = app1.get(f"/api/v1/runs/{run_id}").json()
                if detail.get("status") == "interrupted":
                    break
                time.sleep(0.05)
            else:
                pytest.fail(f"PG run did not interrupt: {detail}")

            assert detail["created_by"] == "user_finance_zhang"
            iid = app1.get(f"/api/v1/runs/{run_id}/interrupts").json()["interrupts"][0]["interrupt_id"]

            # C1: finance interrupt invisible to dept manager and outsider, visible to other finance users.
            outsider = {"X-User-Id": "user_outsider"}
            dept = {"X-User-Id": "user_dept_li"}
            fin_b = {"X-User-Id": "user_finance_wang"}
            assert all(i["interrupt_id"] != iid for i in app1.get("/api/v1/interrupts", headers=dept).json()["interrupts"])
            assert all(i["interrupt_id"] != iid for i in app1.get("/api/v1/interrupts", headers=outsider).json()["interrupts"])
            assert any(i["interrupt_id"] == iid for i in app2.get("/api/v1/interrupts", headers=fin_b).json()["interrupts"])
            for denied in (outsider, dept):
                assert app1.post(f"/api/v1/runs/{run_id}/interrupts/{iid}/resume", json={"decision": "approve"}, headers=denied).status_code == 403

            # Two finance approvers race across two app instances sharing Postgres.
            resp_a, resp_b = _race_two_apps(app1, app2, run_id, iid, token)
            assert sorted([resp_a.status_code, resp_b.status_code]) == [200, 409], (resp_a.text, resp_b.text)
            winner = resp_a if resp_a.status_code == 200 else resp_b
            winner_user = "user_finance_zhang" if resp_a.status_code == 200 else "user_finance_wang"
            assert winner.json()["interrupt"]["resolved_by"] == winner_user
            assert winner.json()["status"] == "succeeded"
    finally:
        if run_id:
            _cleanup_run(_DSN, run_id)
