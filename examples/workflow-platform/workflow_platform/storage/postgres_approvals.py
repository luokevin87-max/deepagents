"""Postgres persistence helpers for the `interrupts` approval table."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from workflow_platform.storage.base import InterruptConflictError, utc_now_iso

INTERRUPTS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS interrupts (
    interrupt_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    title TEXT NOT NULL,
    approver_role TEXT NOT NULL,
    payload JSONB NOT NULL,
    status TEXT NOT NULL,
    decision TEXT,
    comment TEXT,
    request_id TEXT,
    resume_started_at TIMESTAMPTZ,
    resume_error TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    resolved_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_interrupts_status_run ON interrupts (status, run_id);
"""

_SELECT_ONE = (
    "SELECT interrupt_id, run_id, node_id, title, approver_role, payload, status, decision, comment, "
    "request_id, resume_started_at, resume_error, created_at, resolved_at FROM interrupts WHERE interrupt_id=%s"
)
_SELECT_FILTERED = (
    "SELECT interrupt_id, run_id, node_id, title, approver_role, payload, status, decision, comment, "
    "request_id, resume_started_at, resume_error, created_at, resolved_at FROM interrupts "
    "WHERE (%s::text IS NULL OR status=%s) AND (%s::text IS NULL OR run_id=%s) "
    "AND (%s::text IS NULL OR approver_role=%s) ORDER BY created_at ASC, interrupt_id ASC"
)
_INSERT = (
    "INSERT INTO interrupts (interrupt_id, run_id, node_id, title, approver_role, payload, status, decision, comment, "
    "request_id, resume_started_at, resume_error, created_at, resolved_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
_LOCK_ONE = (
    "SELECT interrupt_id, run_id, node_id, title, approver_role, payload, status, decision, comment, "
    "request_id, resume_started_at, resume_error, created_at, resolved_at FROM interrupts WHERE interrupt_id=%s FOR UPDATE"
)


def _ts(value: object) -> str | None:
    if value is None:
        return None
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _row_to_dict(row: tuple[Any, ...] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "interrupt_id": row[0],
        "run_id": row[1],
        "node_id": row[2],
        "title": row[3],
        "approver_role": row[4],
        "payload": row[5],
        "status": row[6],
        "decision": row[7],
        "comment": row[8],
        "request_id": row[9],
        "resume_started_at": _ts(row[10]),
        "resume_error": row[11],
        "created_at": _ts(row[12]),
        "resolved_at": _ts(row[13]),
    }


def _record_params(record: dict[str, Any]) -> tuple[object, ...]:
    return (
        record["interrupt_id"],
        record["run_id"],
        record["node_id"],
        record["title"],
        record["approver_role"],
        Jsonb(record["payload"]),
        record.get("status", "pending"),
        record.get("decision"),
        record.get("comment"),
        record.get("request_id"),
        record.get("resume_started_at"),
        record.get("resume_error"),
        record["created_at"],
        record.get("resolved_at"),
    )


class PostgresInterruptMixin:
    """Mixin providing transactional `interrupts` methods to `PostgresStorage`."""

    _dsn: str

    async def create_interrupt(self, record: dict[str, Any]) -> dict[str, Any]:
        """Insert a new interrupt row."""
        return await asyncio.to_thread(self._create_interrupt_sync, record)

    def _create_interrupt_sync(self, record: dict[str, Any]) -> dict[str, Any]:
        with psycopg.connect(self._dsn) as conn, conn.cursor() as cur:
            cur.execute(_INSERT, _record_params(record))
            conn.commit()
        created = self._get_interrupt_sync(record["interrupt_id"])
        if created is None:
            msg = "Postgres interrupts 写入后读取失败"
            raise RuntimeError(msg)
        return created

    async def get_interrupt(self, interrupt_id: str) -> dict[str, Any] | None:
        """Fetch interrupt by primary key."""
        return await asyncio.to_thread(self._get_interrupt_sync, interrupt_id)

    def _get_interrupt_sync(self, interrupt_id: str) -> dict[str, Any] | None:
        with psycopg.connect(self._dsn) as conn, conn.cursor() as cur:
            cur.execute(_SELECT_ONE, (interrupt_id,))
            return _row_to_dict(cur.fetchone())

    async def list_interrupts(
        self,
        *,
        status: str | None = None,
        run_id: str | None = None,
        approver_role: str | None = None,
    ) -> list[dict[str, Any]]:
        """List interrupts filtered by status/run/role."""
        return await asyncio.to_thread(self._list_interrupts_sync, status, run_id, approver_role)

    def _list_interrupts_sync(self, status: str | None, run_id: str | None, approver_role: str | None) -> list[dict[str, Any]]:
        with psycopg.connect(self._dsn) as conn, conn.cursor() as cur:
            cur.execute(_SELECT_FILTERED, (status, status, run_id, run_id, approver_role, approver_role))
            return [d for r in cur.fetchall() if (d := _row_to_dict(r)) is not None]

    async def claim_interrupt(
        self,
        interrupt_id: str,
        *,
        decision: str,
        comment: str,
        request_id: str | None,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Atomically claim `pending` interrupt; idempotent on matching `request_id`."""
        return await asyncio.to_thread(self._claim_interrupt_sync, interrupt_id, decision, comment, request_id)

    def _claim_interrupt_sync(self, interrupt_id: str, decision: str, comment: str, request_id: str | None) -> tuple[dict[str, Any] | None, bool]:
        with psycopg.connect(self._dsn) as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute(_LOCK_ONE, (interrupt_id,))
            current = _row_to_dict(cur.fetchone())
            if current is None:
                return None, False
            if current["status"] == "resolved":
                if request_id is not None and current.get("request_id") == request_id:
                    return current, False
                msg = "该审批待办已处理, 不能重复提交不同请求"
                raise InterruptConflictError(msg)
            if current["status"] != "pending":
                msg = f"该审批待办当前状态为 {current['status']}, 正在处理或已取消, 请稍后刷新"
                raise InterruptConflictError(msg)
            started = utc_now_iso()
            cur.execute(
                "UPDATE interrupts SET status='resuming', decision=%s, comment=%s, request_id=%s, "
                "resume_started_at=%s, resume_error=NULL WHERE interrupt_id=%s",
                (decision, comment, request_id, started, interrupt_id),
            )
            cur.execute(_SELECT_ONE, (interrupt_id,))
            return _row_to_dict(cur.fetchone()), True

    async def complete_interrupt(self, interrupt_id: str, *, decision: str, comment: str) -> dict[str, Any] | None:
        """Mark interrupt resolved after graph advance succeeds."""
        return await asyncio.to_thread(self._complete_interrupt_sync, interrupt_id, decision, comment)

    def _complete_interrupt_sync(self, interrupt_id: str, decision: str, comment: str) -> dict[str, Any] | None:
        with psycopg.connect(self._dsn) as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE interrupts SET status='resolved', decision=%s, comment=%s, resolved_at=%s WHERE interrupt_id=%s",
                (decision, comment, utc_now_iso(), interrupt_id),
            )
            conn.commit()
        return self._get_interrupt_sync(interrupt_id)

    async def release_interrupt(self, interrupt_id: str, *, error: str) -> None:
        """Revert failed claim back to `pending` so retry is possible."""
        await asyncio.to_thread(self._release_interrupt_sync, interrupt_id, error)

    def _release_interrupt_sync(self, interrupt_id: str, error: str) -> None:
        with psycopg.connect(self._dsn) as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE interrupts SET status='pending', resume_started_at=NULL, resume_error=%s WHERE interrupt_id=%s AND status='resuming'",
                (error, interrupt_id),
            )
            conn.commit()

    async def cancel_pending_interrupts(self, run_id: str) -> list[dict[str, Any]]:
        """Mark a run's `pending`/`resuming` interrupts `cancelled` in one transaction."""
        return await asyncio.to_thread(self._cancel_pending_interrupts_sync, run_id)

    def _cancel_pending_interrupts_sync(self, run_id: str) -> list[dict[str, Any]]:
        with psycopg.connect(self._dsn) as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute(
                "UPDATE interrupts SET status='cancelled', resolved_at=%s "
                "WHERE run_id=%s AND status IN ('pending', 'resuming') "
                "RETURNING interrupt_id, run_id, node_id, title, approver_role, payload, status, decision, comment, "
                "request_id, resume_started_at, resume_error, created_at, resolved_at",
                (utc_now_iso(), run_id),
            )
            return [d for r in cur.fetchall() if (d := _row_to_dict(r)) is not None]
