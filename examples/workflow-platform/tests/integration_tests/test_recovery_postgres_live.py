"""Live Postgres integration tests for startup recovery and single-instance advisory lock.

Requires `WORKFLOW_PLATFORM_TEST_PG_DSN` pointing to `workflow_t22`; skips otherwise.
Only runs/threads created with the test prefix are cleaned up afterwards.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import MemorySaver
from psycopg.conninfo import conninfo_to_dict

from workflow_platform.server import PlatformSettings, create_app
from workflow_platform.storage.base import utc_now_iso
from workflow_platform.storage.postgres import PostgresStorage

DSN = os.environ.get("WORKFLOW_PLATFORM_TEST_PG_DSN", "")
_INVOICE_INPUT = {"invoice_no": "INV-PG-REC-1", "amount": 90000, "seller": "重启供应商"}


def _allowed_dsn() -> bool:
    if not DSN:
        return False
    try:
        with psycopg.connect(DSN, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
        return conninfo_to_dict(DSN).get("dbname") == "workflow_t22"
    except psycopg.Error:
        return False


pytestmark = pytest.mark.skipif(not _allowed_dsn(), reason="Set WORKFLOW_PLATFORM_TEST_PG_DSN to reachable workflow_t22")


def _settings() -> PlatformSettings:
    return PlatformSettings(checkpointer_mode="postgres", database_url=DSN, single_instance_lock=True)


def _wait_status(client: TestClient, run_id: str, wanted: tuple[str, ...], timeout: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = client.get(f"/api/v1/runs/{run_id}").json()
        if last.get("status") in wanted:
            return last
        time.sleep(0.05)
    msg = f"run {run_id} did not reach {wanted}: {last}"
    raise AssertionError(msg)


def _seed_run(run_id: str, status: str, node_states: dict[str, Any], *, dynamic: bool = False) -> str:
    thread_id = f"t22-thread-{run_id}"
    record = {
        "run_id": run_id,
        "thread_id": thread_id,
        "workflow_id": f"wf_{run_id}",
        "status": status,
        "input_json": {},
        "output_json": None,
        "error": None,
        "node_states": node_states,
        "ir_snapshot": {"kind": "dynamic", "meta": {"phases": list(node_states)}} if dynamic else None,
        "interrupt_id": None,
        "started_at": utc_now_iso(),
        "updated_at": utc_now_iso(),
        "finished_at": None,
    }
    storage = PostgresStorage(DSN)
    asyncio.run(storage.create_run(record))
    return thread_id


def _cleanup_runs(run_ids: list[str]) -> None:
    if not run_ids:
        return
    with psycopg.connect(DSN) as conn:
        threads = [str(r[0]) for r in conn.execute("SELECT thread_id FROM runs WHERE run_id = ANY(%s)", (run_ids,)).fetchall()]
        for rid in run_ids:
            conn.execute("DELETE FROM run_events WHERE run_id=%s", (rid,))
            conn.execute("DELETE FROM interrupts WHERE run_id=%s", (rid,))
        conn.execute("DELETE FROM runs WHERE run_id = ANY(%s)", (run_ids,))
        for table in ("checkpoint_writes", "checkpoints", "checkpoint_blobs"):
            conn.execute(f"DELETE FROM {table} WHERE thread_id = ANY(%s)", (threads,))  # noqa: S608 - fixed names
        conn.commit()


def test_orphan_running_and_pending_fail_after_pg_restart_with_replayable_event() -> None:
    """Orphan running/pending runs are failed on startup and emit replayable `run.failed`."""
    prefix = f"t22_orph_{uuid.uuid4().hex[:8]}"
    run_ids = [f"{prefix}_run", f"{prefix}_pend"]
    try:
        for rid, st in ((run_ids[0], "running"), (run_ids[1], "pending")):
            _seed_run(rid, st, {"n1": {"status": "running"}}, dynamic=rid.endswith("_run"))
        with TestClient(create_app(settings=_settings())) as client:
            for rid in run_ids:
                detail = client.get(f"/api/v1/runs/{rid}").json()
                assert detail["status"] == "failed" and detail["finished_at"]
                assert all(v["status"] != "running" for v in detail["node_states"].values())
                with client.stream("GET", f"/api/v1/runs/{rid}/stream") as stream:
                    frames = list(stream.iter_lines())
                assert any("event: run.failed" in line for line in frames)
    finally:
        _cleanup_runs(run_ids)


def test_pg_checkpoint_interrupt_restores_and_resumes_without_reexecuting_prior_node() -> None:
    """Paused approval survives close+reopen, recovers stale resuming lease, and resumes once."""
    run_ids: list[str] = []
    thread_ids: list[str] = []
    storage = PostgresStorage(DSN)
    try:
        with TestClient(create_app(settings=_settings())) as client1:
            start = client1.post("/api/v1/workflows/invoice_approval/runs", json={"input": _INVOICE_INPUT}).json()
            run_id = start["run_id"]
            run_ids.append(run_id)
            thread_ids.append(start["thread_id"])
            before = _wait_status(client1, run_id, ("interrupted",))
            iid = client1.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"][0]["interrupt_id"]
            exec_before = before["node_states"]["extract_invoice"].get("exec_count", 0)

        # Simulate crash while a fresh resume lease was held (status running + resuming).
        async def _crash_state() -> None:
            await storage.claim_interrupt(iid, decision="approve", comment="崩溃前", request_id="pg-crash-req", lease_seconds=3600)
            await storage.update_run(run_id, status="running")

        asyncio.run(_crash_state())
        with TestClient(create_app(settings=_settings())) as client2:
            detail = client2.get(f"/api/v1/runs/{run_id}").json()
            assert detail["status"] == "interrupted"
            pending = client2.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"]
            assert [p["interrupt_id"] for p in pending] == [iid]
            resp = client2.post(
                f"/api/v1/runs/{run_id}/interrupts/{iid}/resume",
                json={"decision": "approve", "comment": "重启恢复后批准", "request_id": "pg-after-restart"},
                headers={"X-User-Role": "finance_lead"},
            )
            assert resp.status_code == 200, resp.text
            final = _wait_status(client2, run_id, ("succeeded", "failed"))
            assert final["status"] == "succeeded", final
            assert final["node_states"]["extract_invoice"].get("exec_count", 0) == exec_before
    finally:
        _cleanup_runs(run_ids)
        with psycopg.connect(DSN) as conn:
            for tid in thread_ids:
                for table in ("checkpoints", "checkpoint_writes", "checkpoint_blobs"):
                    conn.execute(f"DELETE FROM {table} WHERE thread_id=%s", (tid,))  # noqa: S608 - fixed table names
            conn.commit()


def test_pg_storage_with_fresh_memory_saver_fails_pending_without_checkpoint() -> None:
    """Persistent PG storage + lost MemorySaver checkpoint marks run failed with checkpoint_missing."""
    run_ids: list[str] = []
    try:
        with TestClient(create_app(settings=_settings(), checkpointer=MemorySaver())) as client1:
            run_id = client1.post("/api/v1/workflows/invoice_approval/runs", json={"input": _INVOICE_INPUT}).json()["run_id"]
            run_ids.append(run_id)
            _wait_status(client1, run_id, ("interrupted",))
        with TestClient(create_app(settings=_settings(), checkpointer=MemorySaver())) as client2:
            detail = client2.get(f"/api/v1/runs/{run_id}").json()
            assert detail["status"] == "failed" and "checkpoint_missing" in detail["error"]
            assert client2.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"] == []
    finally:
        _cleanup_runs(run_ids)


def test_dynamic_launch_interrupt_restored_without_fake_node_key_and_resumable() -> None:
    """Dynamic launch approval restores on restart with no `workflow_launch` node_state key."""
    prefix = f"t22_dynrec_{uuid.uuid4().hex[:8]}"
    run_ids: list[str] = []
    script = f'const meta = {{ name: "{prefix}", description: "recovery test", phases: ["准备"] }};\nphase("准备");\nreturn {{ ok: true }};\n'
    try:
        with TestClient(create_app(settings=_settings())) as client1:
            reg = client1.post("/api/v1/dynamic-workflows", json={"script": script, "owner": "tester", "risk": "low", "approved": True})
            assert reg.status_code == 200, reg.text
            started = client1.post(f"/api/v1/dynamic-workflows/{prefix}/runs", json={"input": {}, "require_launch_approval": True})
            assert started.status_code == 200, started.text
            run_id = started.json()["run_id"]
            run_ids.append(run_id)
            assert _wait_status(client1, run_id, ("interrupted",))["status"] == "interrupted"
            phases_before = set(client1.get(f"/api/v1/runs/{run_id}").json()["node_states"].keys())

        with TestClient(create_app(settings=_settings())) as client2:
            detail = client2.get(f"/api/v1/runs/{run_id}").json()
            assert detail["status"] == "interrupted"
            assert set(detail["node_states"].keys()) == phases_before
            assert "workflow_launch" not in detail["node_states"]
            iid = client2.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"][0]["interrupt_id"]
            resume = client2.post(
                f"/api/v1/runs/{run_id}/interrupts/{iid}/resume",
                json={"decision": "reject", "comment": "重启后驳回启动"},
                headers={"X-User-Role": "dept_manager"},
            )
            assert resume.status_code == 200, resume.text
            final = _wait_status(client2, run_id, ("cancelled", "failed", "succeeded"))
            assert final["status"] == "cancelled", final
    finally:
        _cleanup_runs(run_ids)
        with psycopg.connect(DSN) as conn:
            for table in ("dynamic_interrupt_meta", "dynamic_run_meta", "dynamic_root_costs"):
                if table == "dynamic_root_costs":
                    conn.execute("DELETE FROM dynamic_root_costs WHERE run_id = ANY(%s)", (run_ids,))
                else:
                    conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (run_ids,))  # noqa: S608 - fixed names
            conn.execute("DELETE FROM dynamic_workflow_assets WHERE name=%s", (prefix,))
            conn.commit()


def test_second_instance_rejected_by_advisory_lock_without_touching_running_run() -> None:
    """While instance 1 holds lock, instance 2 fails startup and leaves running run untouched."""
    prefix = f"t22_lock_{uuid.uuid4().hex[:8]}"
    sentinel_id = f"{prefix}_sentinel"
    run_ids = [sentinel_id]
    try:
        with TestClient(create_app(settings=_settings())) as client1:
            _seed_run(sentinel_id, "running", {"n1": {"status": "running"}})
            with pytest.raises(RuntimeError, match="advisory lock"), TestClient(create_app(settings=_settings())):
                pass
            after = client1.get(f"/api/v1/runs/{sentinel_id}").json()
            assert after["status"] == "running"
            assert client1.get("/api/v1/health").status_code == 200
        # After instance 1 exits, lock is released and a fresh instance can start cleanly.
        with TestClient(create_app(settings=_settings())) as client3:
            assert client3.get("/api/v1/health").status_code == 200
    finally:
        _cleanup_runs(run_ids)
