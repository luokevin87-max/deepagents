"""Live Postgres integration tests for durable audit storage and concurrency.

Run with `WORKFLOW_PLATFORM_TEST_PG_DSN=postgresql://postgres:postgres@127.0.0.1:55432/workflow_t22`.
Tests refuse to touch any database other than `workflow_t22` and only delete their own rows.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict

from workflow_platform.ir.template_data import INVOICE_APPROVAL_TEMPLATE_IR
from workflow_platform.server import PlatformSettings, create_app
from workflow_platform.storage.audit_store import AuditStore
from workflow_platform.storage.postgres import PostgresStorage

DSN = os.environ.get("WORKFLOW_PLATFORM_TEST_PG_DSN", "")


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


def _cleanup_audit_rows(actor_prefix: str) -> None:
    with psycopg.connect(DSN) as conn:
        conn.execute("DELETE FROM audit_events WHERE actor_id LIKE %s", (f"{actor_prefix}%",))
        conn.commit()


async def _pg_scalar(sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    def _run() -> list[tuple[Any, ...]]:
        with psycopg.connect(DSN) as conn:
            return conn.execute(sql, params).fetchall()

    return await asyncio.to_thread(_run)


async def test_pg_audit_schema_has_identity_seq_and_init_is_repeatable() -> None:
    """Schema migration is idempotent and `audit_seq` is an identity column."""
    storage = PostgresStorage(DSN)
    store = AuditStore(storage)
    await store.init()
    await store.init()
    await store.close()
    rows = await _pg_scalar("SELECT is_identity FROM information_schema.columns WHERE table_name='audit_events' AND column_name='audit_seq'")
    assert rows and rows[0][0] == "YES"
    index_rows = await _pg_scalar("SELECT indexname FROM pg_indexes WHERE tablename='audit_events'")
    index_names = {str(r[0]) for r in index_rows}
    assert {"idx_audit_events_action_seq", "idx_audit_events_target_seq", "idx_audit_events_actor_seq"} <= index_names
    assert "idx_audit_events_target_ts" not in index_names
    assert "idx_audit_events_action_ts" not in index_names


async def test_pg_audit_50_concurrent_records_newest_first_cursor_and_close_guard() -> None:
    """50 concurrent writers lose/duplicate nothing; newest-first cursor pages work; close is final."""
    storage = PostgresStorage(DSN)
    store = AuditStore(storage)
    await store.init()
    prefix = f"t22_pg_audit_{uuid.uuid4().hex[:10]}"
    try:
        results = await asyncio.gather(
            *(
                store.record(
                    actor_id=f"{prefix}_{i % 3}",
                    action="draft.save" if i % 2 == 0 else "workflow.publish",
                    target_type="workflow",
                    target_id=f"{prefix}_wf_{i}",
                    version=i + 1,
                    detail={"idx": i},
                )
                for i in range(50)
            )
        )
        seqs = [int(r["audit_seq"]) for r in results]
        assert len(set(seqs)) == 50 and len({r["audit_id"] for r in results}) == 50

        mine = await store.list_events(actor_id=f"{prefix}_0", limit=50)
        assert mine == sorted(mine, key=lambda r: int(r["audit_seq"]), reverse=True)
        assert all(int(r["actor_id"].rsplit("_", 1)[-1]) == 0 for r in mine)
        assert len(mine) == 17  # i = 0, 3, ..., 48
        first_page = await store.list_events(actor_id=f"{prefix}_0", limit=10)
        next_page = await store.list_events(actor_id=f"{prefix}_0", limit=10, before_seq=first_page[-1]["audit_seq"])
        assert len(first_page) == 10 and len(next_page) == 7
        assert not ({r["audit_id"] for r in first_page} & {r["audit_id"] for r in next_page})
        assert int(first_page[0]["audit_seq"]) <= max(seqs)
    finally:
        await store.close()

    with pytest.raises(RuntimeError, match="已关闭"):
        await store.record(actor_id="x", action="draft.save", target_type="workflow", target_id="after_close")
    with pytest.raises(RuntimeError, match="已关闭"):
        await store.list_events()
    with pytest.raises(RuntimeError, match="已关闭"):
        await store.init()
    _cleanup_audit_rows(prefix)


def test_pg_audit_survives_app_restart_and_respects_audit_rbac() -> None:
    """Events written via HTTP on app1 are visible after closing and reopening app2."""
    prefix = f"t22_http_audit_{uuid.uuid4().hex[:10]}"
    wf_id = f"{prefix}_wf"
    actor = f"{prefix}_actor"
    settings = PlatformSettings(checkpointer_mode="postgres", database_url=DSN)
    try:
        with TestClient(create_app(settings=settings)) as client1:
            created = client1.post(
                "/api/v1/workflows",
                json={"workflow_id": wf_id, "draft_ir": INVOICE_APPROVAL_TEMPLATE_IR},
                headers={"X-User-Id": actor, "X-Permissions": "edit"},
            )
            assert created.status_code == 200, created.text
        with TestClient(create_app(settings=settings)) as client2:
            resp = client2.get("/api/v1/audit-events", params={"target_id": wf_id}, headers={"X-User-Role": "auditor"})
            assert resp.status_code == 200
            events = resp.json()["events"]
            assert len(events) == 1 and events[0]["action"] == "draft.create" and events[0]["actor_id"] == actor
            assert client2.get("/api/v1/audit-events", headers={"X-User-Role": "editor"}).status_code == 403
    finally:
        _cleanup_audit_rows(prefix)
        with psycopg.connect(DSN) as conn:
            conn.execute("DELETE FROM workflow_drafts WHERE workflow_id=%s", (wf_id,))
            conn.commit()
