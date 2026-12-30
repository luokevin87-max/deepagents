"""Single-transaction Postgres implementations of atomic chat resume and approval operations."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, LiteralString, cast

from psycopg.errors import UniqueViolation

from workflow_platform.platform.store_base import (
    AgentDraftConflictError,
    AgentStoreNotFoundError,
    ThreadBusyError,
)
from workflow_platform.platform.store_schema import TABLE_COLUMNS, row_to_dict

if TYPE_CHECKING:
    from collections.abc import Sequence

    import psycopg
    from psycopg_pool import ConnectionPool

    from workflow_platform.platform.store_pg import PlatformStorePG


def _exec_rows(cur: psycopg.Cursor[tuple[Any, ...]], query: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
    cur.execute(cast("LiteralString", query), params)
    return list(cur.fetchall())


def _exec_stmt(cur: psycopg.Cursor[tuple[Any, ...]], query: str, params: tuple[Any, ...]) -> int:
    cur.execute(cast("LiteralString", query), params)
    return cur.rowcount


def _query_dicts(cur: psycopg.Cursor[tuple[Any, ...]], table: str, where: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    cols = ", ".join(TABLE_COLUMNS[table])
    rows = _exec_rows(cur, f"SELECT {cols} FROM {table} {where}", params)  # noqa: S608 - fixed schema
    return [d for r in rows if (d := row_to_dict(table, r)) is not None]


def _as_dt(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


def _approvals_for_run(cur: psycopg.Cursor[tuple[Any, ...]], run_id: str) -> list[dict[str, Any]]:
    return _query_dicts(cur, "agent_approvals", "WHERE run_id=%s ORDER BY created_at ASC, lg_interrupt_id ASC", (run_id,))


def _existing_claim_result(cur: psycopg.Cursor[tuple[Any, ...]], request_id: str, run_id: str, thread_id: str) -> dict[str, Any] | None:
    rows = _exec_rows(cur, "SELECT run_id, thread_id, kind FROM agent_run_requests WHERE request_id=%s", (request_id,))
    if not rows:
        return None
    if str(rows[0][0]) != run_id or str(rows[0][1]) != thread_id or str(rows[0][2]) != "resume":
        raise AgentDraftConflictError
    runs = _query_dicts(cur, "agent_chat_runs", "WHERE run_id=%s", (run_id,))
    if not runs:
        raise AgentStoreNotFoundError
    return {"idempotent": True, "run_id": run_id, "run": runs[0], "approvals": _approvals_for_run(cur, run_id)}


def _lock_and_validate_claim(cur: psycopg.Cursor[tuple[Any, ...]], run_id: str, thread_id: str, ids: list[str]) -> None:
    runs = _query_dicts(cur, "agent_chat_runs", "WHERE run_id=%s FOR UPDATE", (run_id,))
    if not runs or str(runs[0]["thread_id"]) != thread_id:
        raise AgentStoreNotFoundError
    if runs[0]["status"] != "interrupted":
        raise ThreadBusyError
    rows = _query_dicts(cur, "agent_approvals", "WHERE run_id=%s AND status IN ('pending','resuming') FOR UPDATE", (run_id,))
    row_ids = {str(r["lg_interrupt_id"]) for r in rows}
    if not ids or len(set(ids)) != len(ids) or row_ids != set(ids):
        raise AgentDraftConflictError
    now = datetime.now(UTC)
    for row in rows:
        if row["status"] == "resuming":
            lease = _as_dt(row.get("lease_until"))
            if lease is None or lease > now:
                raise ThreadBusyError


def _claim_sync(
    pool: ConnectionPool,
    run_id: str,
    thread_id: str,
    request_id: str,
    ids: list[str],
    lease_seconds: float,
) -> dict[str, Any]:
    with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        existing = _existing_claim_result(cur, request_id, run_id, thread_id)
        if existing is not None:
            return existing
        _lock_and_validate_claim(cur, run_id, thread_id, ids)
        lease_until = datetime.now(UTC) + timedelta(seconds=lease_seconds)
        for iid in ids:
            _exec_stmt(
                cur,
                "UPDATE agent_approvals SET status='resuming', request_id=%s, lease_until=%s, resolved_at=NULL WHERE lg_interrupt_id=%s",
                (request_id, lease_until, iid),
            )
        changed = _exec_stmt(cur, "UPDATE agent_chat_runs SET status='running' WHERE run_id=%s AND status='interrupted'", (run_id,))
        if changed != 1:
            raise ThreadBusyError
        _exec_stmt(
            cur, "INSERT INTO agent_run_requests (request_id, run_id, thread_id, kind) VALUES (%s,%s,%s,'resume')", (request_id, run_id, thread_id)
        )
        updated = _query_dicts(cur, "agent_chat_runs", "WHERE run_id=%s", (run_id,))
        claimed = _query_dicts(
            cur,
            "agent_approvals",
            "WHERE run_id=%s AND request_id=%s AND status='resuming' ORDER BY created_at ASC, lg_interrupt_id ASC",
            (run_id, request_id),
        )
        if not updated:
            raise AgentStoreNotFoundError
        return {"idempotent": False, "run_id": run_id, "run": updated[0], "approvals": claimed}


def _release_sync(pool: ConnectionPool, run_id: str, request_id: str, *, restore_interrupted: bool) -> int:
    with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        released = _exec_stmt(
            cur,
            "UPDATE agent_approvals SET status='pending', lease_until=NULL, resolved_at=NULL, request_id=NULL "
            "WHERE run_id=%s AND status='resuming' AND request_id=%s",
            (run_id, request_id),
        )
        if restore_interrupted:
            _exec_stmt(cur, "UPDATE agent_chat_runs SET status='interrupted', finished_at=NULL WHERE run_id=%s AND status='running'", (run_id,))
        _exec_stmt(cur, "DELETE FROM agent_run_requests WHERE request_id=%s AND run_id=%s", (request_id, run_id))
        return released


def _reap_sync(pool: ConnectionPool, now_dt: datetime) -> int:
    with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        expired = _exec_rows(
            cur,
            "SELECT lg_interrupt_id, run_id, request_id FROM agent_approvals "
            "WHERE status='resuming' AND lease_until IS NOT NULL AND lease_until < %s FOR UPDATE",
            (now_dt,),
        )
        if not expired:
            return 0
        ids = [str(r[0]) for r in expired]
        _exec_stmt(
            cur,
            "UPDATE agent_approvals SET status='pending', lease_until=NULL, request_id=NULL WHERE lg_interrupt_id = ANY(%s)",
            (ids,),
        )
        req_by_run: dict[str, list[str]] = {}
        for _iid, rid, req_id in expired:
            bucket = req_by_run.setdefault(str(rid), [])
            if req_id:
                bucket.append(str(req_id))
        for run_id, req_ids in req_by_run.items():
            if _exec_rows(cur, "SELECT 1 FROM agent_approvals WHERE run_id=%s AND status='resuming' LIMIT 1", (run_id,)):
                continue
            _exec_stmt(cur, "UPDATE agent_chat_runs SET status='interrupted' WHERE run_id=%s AND status='running'", (run_id,))
            if req_ids:
                _exec_stmt(
                    cur,
                    "DELETE FROM agent_run_requests WHERE run_id=%s AND kind='resume' AND request_id = ANY(%s)",
                    (run_id, sorted(set(req_ids))),
                )
        return len(ids)


class PGAtomicMixin:
    """Mixin adding atomic resume/approval methods backed by single PG transactions."""

    async def claim_chat_resume(
        self: PlatformStorePG,
        *,
        run_id: str,
        thread_id: str,
        request_id: str,
        lg_interrupt_ids: Sequence[str],
        lease_seconds: float = 60.0,
    ) -> dict[str, Any]:
        """Claim all specified interrupted approvals atomically or leave zero changes."""
        pool = await asyncio.to_thread(self._ensure_pool_sync)
        try:
            return await asyncio.to_thread(_claim_sync, pool, run_id, thread_id, request_id, list(lg_interrupt_ids), lease_seconds)
        except UniqueViolation as exc:
            raise AgentDraftConflictError from exc

    async def release_chat_resume_claim(self: PlatformStorePG, run_id: str, request_id: str, *, restore_interrupted: bool = True) -> int:
        """Release a claim's approvals, restore interrupted status, and delete request mapping."""
        pool = await asyncio.to_thread(self._ensure_pool_sync)
        return await asyncio.to_thread(_release_sync, pool, run_id, request_id, restore_interrupted=restore_interrupted)

    async def reap_expired_agent_approval_leases(self: PlatformStorePG, *, now: datetime | None = None) -> int:
        """Reap expired `resuming` leases and restore stalled `running` runs to `interrupted`."""
        now_dt = now or datetime.now(UTC)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=UTC)
        pool = await asyncio.to_thread(self._ensure_pool_sync)
        return await asyncio.to_thread(_reap_sync, pool, now_dt)

    async def cancel_pending_agent_approvals(self: PlatformStorePG, run_id: str, *, resolved_by: str = "") -> int:
        """Cancel all `pending` approvals of `run_id` in one transaction."""
        now_dt = datetime.now(UTC)

        def _cancel(pool: ConnectionPool) -> int:
            with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
                return _exec_stmt(
                    cur,
                    "UPDATE agent_approvals SET status='cancelled', resolved_at=%s, resolved_by=%s, lease_until=NULL "
                    "WHERE run_id=%s AND status='pending'",
                    (now_dt, resolved_by, run_id),
                )

        pool = await asyncio.to_thread(self._ensure_pool_sync)
        return await asyncio.to_thread(_cancel, pool)
