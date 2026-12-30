"""Operation audit store with Postgres and in-memory backends."""

from __future__ import annotations

import asyncio
import copy
import threading
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from workflow_platform.storage import PostgresStorage
from workflow_platform.storage.base import utc_now_iso

if TYPE_CHECKING:
    from workflow_platform.storage.base import PlatformStorage

AUDIT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS audit_events (
    audit_id TEXT PRIMARY KEY,
    ts TIMESTAMPTZ NOT NULL,
    actor_id TEXT NOT NULL,
    action TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    version TEXT,
    detail JSONB NOT NULL
);
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS audit_seq BIGINT GENERATED ALWAYS AS IDENTITY;
CREATE UNIQUE INDEX IF NOT EXISTS idx_audit_events_seq ON audit_events (audit_seq);
CREATE INDEX IF NOT EXISTS idx_audit_events_action_seq ON audit_events (action, audit_seq DESC);
CREATE INDEX IF NOT EXISTS idx_audit_events_target_seq ON audit_events (target_id, audit_seq DESC);
CREATE INDEX IF NOT EXISTS idx_audit_events_actor_seq ON audit_events (actor_id, audit_seq DESC);
DROP INDEX IF EXISTS idx_audit_events_target_ts;
DROP INDEX IF EXISTS idx_audit_events_action_ts;
"""

_SELECT_COLS = "audit_seq, audit_id, ts, actor_id, action, target_type, target_id, version, detail"
_INSERT_COLS = "audit_id, ts, actor_id, action, target_type, target_id, version, detail"
_INSERT_SQL = f"INSERT INTO audit_events ({_INSERT_COLS}) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"  # noqa: S608 - static columns
_SELECT_BASE = f"SELECT {_SELECT_COLS} FROM audit_events"  # noqa: S608 - static columns
_LIST_SQL = (
    f"{_SELECT_BASE} WHERE (%s::text IS NULL OR action=%s) AND (%s::text IS NULL OR target_id=%s) "
    "AND (%s::text IS NULL OR actor_id=%s) AND (%s::bigint IS NULL OR audit_seq < %s) "
    "ORDER BY audit_seq DESC LIMIT %s"
)


def _iso(value: object) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _row_to_event(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "audit_seq": int(row[0]),
        "audit_id": str(row[1]),
        "ts": _iso(row[2]),
        "actor_id": str(row[3]),
        "action": str(row[4]),
        "target_type": str(row[5]),
        "target_id": str(row[6]),
        "version": str(row[7]) if row[7] is not None else None,
        "detail": dict(row[8] or {}),
    }


def _matches(item: dict[str, Any], action: str | None, target_id: str | None, actor_id: str | None, before_seq: int | None) -> bool:
    if before_seq is not None and int(item["audit_seq"]) >= before_seq:
        return False
    return (
        (action is None or item["action"] == action)
        and (target_id is None or item["target_id"] == target_id)
        and (actor_id is None or item["actor_id"] == actor_id)
    )


class AuditStore:
    """Persist and query operation audit events on Postgres or in memory."""

    def __init__(self, storage: PlatformStorage) -> None:
        """Bind to platform storage; Postgres backends use their public `database_url`."""
        self._dsn = storage.database_url if isinstance(storage, PostgresStorage) else None
        self._pool: ConnectionPool | None = None
        self._pool_guard = threading.Lock()
        self._closed = False
        self._lock = asyncio.Lock()
        self._events: dict[str, dict[str, Any]] = {}
        self._next_seq = 0

    def _ensure_pool(self) -> ConnectionPool:
        with self._pool_guard:
            if self._closed:
                msg = "AuditStore 已关闭, 不能重新打开连接池"
                raise RuntimeError(msg)
            if self._pool is None and self._dsn:
                self._pool = ConnectionPool(
                    self._dsn,
                    min_size=6,
                    max_size=20,
                    open=False,
                    check=ConnectionPool.check_connection,
                    kwargs={"autocommit": True},
                )
                self._pool.open(wait=True, timeout=15.0)
            if self._pool is None:
                msg = "AuditStore Postgres 连接池不可用"
                raise RuntimeError(msg)
            return self._pool

    def _ensure_open(self) -> None:
        if self._closed:
            msg = "AuditStore 已关闭, 不能继续使用 (init/record/list_events 均不可用)"
            raise RuntimeError(msg)

    async def init(self) -> None:
        """Create owned `audit_events` table and indexes on Postgres."""
        self._ensure_open()
        if self._dsn:
            await asyncio.to_thread(self._init_pg_sync)

    def _init_pg_sync(self) -> None:
        pool = self._ensure_pool()
        with pool.connection() as conn:
            conn.execute(AUDIT_SCHEMA_SQL)

    async def close(self) -> None:
        """Close the Postgres connection pool permanently; never reopen after close."""
        with self._pool_guard:
            self._closed = True
            pool = self._pool
            self._pool = None
        if pool is not None:
            await asyncio.to_thread(pool.close)

    async def record(
        self,
        *,
        actor_id: str,
        action: str,
        target_type: str,
        target_id: str,
        version: str | int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append one immutable audit event and return the stored record.

        Raises:
            RuntimeError: When a closed `AuditStore` (Postgres or in-memory) is used after `close()`.
        """
        self._ensure_open()
        event: dict[str, Any] = {
            "audit_id": uuid.uuid4().hex,
            "ts": utc_now_iso(),
            "actor_id": str(actor_id or "unknown"),
            "action": action,
            "target_type": target_type,
            "target_id": str(target_id),
            "version": None if version is None else str(version),
            "detail": copy.deepcopy(detail or {}),
        }
        if self._dsn:
            event["audit_seq"] = await asyncio.to_thread(self._record_pg, event)
            return copy.deepcopy(event)
        async with self._lock:
            self._next_seq += 1
            event["audit_seq"] = self._next_seq
            self._events[event["audit_id"]] = copy.deepcopy(event)
        return copy.deepcopy(event)

    def _record_pg(self, event: dict[str, Any]) -> int:
        pool = self._ensure_pool()
        with pool.connection() as conn:
            row = conn.execute(
                f"{_INSERT_SQL} RETURNING audit_seq",
                (
                    event["audit_id"],
                    event["ts"],
                    event["actor_id"],
                    event["action"],
                    event["target_type"],
                    event["target_id"],
                    event["version"],
                    Jsonb(event["detail"]),
                ),
            ).fetchone()
        if row is None:
            msg = "审计写入未返回 audit_seq"
            raise RuntimeError(msg)
        return int(row[0])

    async def list_events(
        self,
        *,
        action: str | None = None,
        target_id: str | None = None,
        actor_id: str | None = None,
        before_seq: int | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Return newest-first matching events (`audit_seq` descending) with optional `before_seq` cursor."""
        self._ensure_open()
        capped = max(1, min(int(limit), 1000))
        if self._dsn:
            return await asyncio.to_thread(self._list_pg, action, target_id, actor_id, before_seq, capped)
        async with self._lock:
            items = [item for item in self._events.values() if _matches(item, action, target_id, actor_id, before_seq)]
        items.sort(key=lambda item: int(item["audit_seq"]), reverse=True)
        return copy.deepcopy(items[:capped])

    def _list_pg(
        self,
        action: str | None,
        target_id: str | None,
        actor_id: str | None,
        before_seq: int | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        pool = self._ensure_pool()
        params = (action, action, target_id, target_id, actor_id, actor_id, before_seq, before_seq, limit)
        with pool.connection() as conn:
            cur = conn.execute(_LIST_SQL, params)
            return [_row_to_event(tuple(row)) for row in cur.fetchall()]
