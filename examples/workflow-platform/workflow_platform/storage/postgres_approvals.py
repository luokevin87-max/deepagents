"""Postgres persistence helpers for the `interrupts` approval table."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import psycopg
from psycopg.types.json import Jsonb

if TYPE_CHECKING:
    import threading
    from collections.abc import Generator

    from psycopg_pool import ConnectionPool

from workflow_platform.storage.base import assert_interrupt_claimable, utc_now_iso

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
    resolved_at TIMESTAMPTZ,
    resolved_by TEXT,
    kind TEXT NOT NULL DEFAULT 'approval',
    created_by TEXT,
    interrupt_meta JSONB
);
CREATE INDEX IF NOT EXISTS idx_interrupts_status_run ON interrupts (status, run_id);
ALTER TABLE interrupts ADD COLUMN IF NOT EXISTS resolved_by TEXT;
ALTER TABLE interrupts ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'approval';
ALTER TABLE interrupts ADD COLUMN IF NOT EXISTS created_by TEXT;
ALTER TABLE interrupts ADD COLUMN IF NOT EXISTS interrupt_meta JSONB;
"""

_INTERRUPT_COLS = (
    "interrupt_id, run_id, node_id, title, approver_role, payload, status, decision, comment, "
    "request_id, resume_started_at, resume_error, created_at, resolved_at, resolved_by, kind, created_by, interrupt_meta"
)
_SELECT_ONE = f"SELECT {_INTERRUPT_COLS} FROM interrupts WHERE interrupt_id=%s"  # noqa: S608 - static column list
_SELECT_FILTERED = (
    f"SELECT {_INTERRUPT_COLS} FROM interrupts "  # noqa: S608 - static column list
    "WHERE (%s::text IS NULL OR status=%s) AND (%s::text IS NULL OR run_id=%s) "
    "AND (%s::text IS NULL OR approver_role=%s) ORDER BY created_at ASC, interrupt_id ASC"
)
_INSERT = (
    f"INSERT INTO interrupts ({_INTERRUPT_COLS}) "  # noqa: S608 - static column list
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
_LOCK_ONE = f"SELECT {_INTERRUPT_COLS} FROM interrupts WHERE interrupt_id=%s FOR UPDATE"  # noqa: S608 - static column list


def _ts(value: object) -> str | None:
    if value is None:
        return None
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _at(row: tuple[Any, ...], idx: int) -> object:
    return row[idx] if len(row) > idx else None


def _row_to_dict(row: tuple[Any, ...] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    item: dict[str, Any] = {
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
        "resolved_by": _at(row, 14),
        "kind": _at(row, 15) or "approval",
        "created_by": _at(row, 16),
    }
    meta = _at(row, 17)
    if isinstance(meta, dict):
        for key, value in meta.items():
            item.setdefault(str(key), value)
    return item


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
        record.get("resolved_by"),
        record.get("kind") or "approval",
        record.get("created_by"),
        Jsonb(record.get("interrupt_meta") or {}),
    )


class PostgresInterruptMixin:
    """Mixin providing transactional `interrupts` methods to `PostgresStorage`."""

    _dsn: str
    _pool: ConnectionPool | None = None
    _pool_guard: threading.Lock

    @contextmanager
    def _connection(self) -> Generator[psycopg.Connection[tuple[Any, ...]]]:
        """Borrow a pool connection when initialized with pooling, else direct connect."""
        pool = self._pool
        if pool is None:
            with psycopg.connect(self._dsn) as conn:
                yield conn
        else:
            with pool.connection() as conn:
                yield conn

    async def create_interrupt(self, record: dict[str, Any]) -> dict[str, Any]:
        """Insert a new interrupt row."""
        return await asyncio.to_thread(self._create_interrupt_sync, record)

    def _create_interrupt_sync(self, record: dict[str, Any]) -> dict[str, Any]:
        with self._connection() as conn, conn.cursor() as cur:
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
        with self._connection() as conn, conn.cursor() as cur:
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
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(_SELECT_FILTERED, (status, status, run_id, run_id, approver_role, approver_role))
            return [d for r in cur.fetchall() if (d := _row_to_dict(r)) is not None]

    async def claim_interrupt(
        self,
        interrupt_id: str,
        *,
        decision: str,
        comment: str,
        request_id: str | None,
        lease_seconds: float = 60.0,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Atomically claim `pending` or lease-expired `resuming` interrupt under row lock."""
        return await asyncio.to_thread(
            self._claim_interrupt_sync,
            interrupt_id,
            decision,
            comment,
            request_id,
            lease_seconds,
        )

    def _claim_interrupt_sync(
        self,
        interrupt_id: str,
        decision: str,
        comment: str,
        request_id: str | None,
        lease_seconds: float,
    ) -> tuple[dict[str, Any] | None, bool]:
        with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute(_LOCK_ONE, (interrupt_id,))
            current = _row_to_dict(cur.fetchone())
            if current is None:
                return None, False
            if assert_interrupt_claimable(current, request_id=request_id, lease_seconds=lease_seconds):
                return current, False
            started = utc_now_iso()
            cur.execute(
                "UPDATE interrupts SET status='resuming', decision=%s, comment=%s, request_id=%s, "
                "resume_started_at=%s, resume_error=NULL WHERE interrupt_id=%s",
                (decision, comment, request_id, started, interrupt_id),
            )
            cur.execute(_SELECT_ONE, (interrupt_id,))
            return _row_to_dict(cur.fetchone()), True

    async def complete_interrupt(
        self,
        interrupt_id: str,
        *,
        decision: str,
        comment: str,
        resolved_by: str | None = None,
    ) -> dict[str, Any] | None:
        """Mark interrupt resolved after graph advance and store first `resolved_by`."""
        return await asyncio.to_thread(self._complete_interrupt_sync, interrupt_id, decision, comment, resolved_by)

    def _complete_interrupt_sync(
        self,
        interrupt_id: str,
        decision: str,
        comment: str,
        resolved_by: str | None,
    ) -> dict[str, Any] | None:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE interrupts SET status='resolved', decision=%s, comment=%s, resolved_at=%s, "
                "resolved_by=COALESCE(resolved_by, %s) WHERE interrupt_id=%s",
                (decision, comment, utc_now_iso(), resolved_by, interrupt_id),
            )
            conn.commit()
        return self._get_interrupt_sync(interrupt_id)

    async def release_interrupt(self, interrupt_id: str, *, error: str) -> None:
        """Revert failed claim back to `pending` so retry is possible."""
        await asyncio.to_thread(self._release_interrupt_sync, interrupt_id, error)

    def _release_interrupt_sync(self, interrupt_id: str, error: str) -> None:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE interrupts SET status='pending', resume_started_at=NULL, resume_error=%s WHERE interrupt_id=%s AND status='resuming'",
                (error, interrupt_id),
            )
            conn.commit()

    async def reap_stale_interrupts(self, *, lease_seconds: float = 60.0) -> int:
        """Reset lease-expired `resuming` rows back to `pending` and return affected count."""
        return await asyncio.to_thread(self._reap_stale_interrupts_sync, lease_seconds)

    def _reap_stale_interrupts_sync(self, lease_seconds: float) -> int:
        cutoff = datetime.now(UTC) - timedelta(seconds=lease_seconds)
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE interrupts SET status='pending', resume_started_at=NULL, "
                "resume_error=COALESCE(resume_error, %s) "
                "WHERE status='resuming' AND (resume_started_at IS NULL OR resume_started_at <= %s)",
                ("恢复租约超时, 已自动回收为待审批", cutoff),
            )
            count = cur.rowcount
            conn.commit()
        return int(count)

    async def cancel_pending_interrupts(self, run_id: str) -> list[dict[str, Any]]:
        """Mark a run's `pending`/`resuming` interrupts `cancelled` in one transaction."""
        return await asyncio.to_thread(self._cancel_pending_interrupts_sync, run_id)

    def _cancel_pending_interrupts_sync(self, run_id: str) -> list[dict[str, Any]]:
        with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute(
                f"UPDATE interrupts SET status='cancelled', resolved_at=%s "  # noqa: S608 - static columns
                f"WHERE run_id=%s AND status IN ('pending', 'resuming') RETURNING {_INTERRUPT_COLS}",
                (utc_now_iso(), run_id),
            )
            return [d for r in cur.fetchall() if (d := _row_to_dict(r)) is not None]
