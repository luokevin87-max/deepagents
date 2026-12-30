"""Postgres implementation of the platform relational store protocol."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, LiteralString, TypeVar, cast

from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from workflow_platform.platform.store_base import (
    AgentDraftConflictError,
    AgentRunConflictError,
    AgentStoreNotFoundError,
    PlatformStore,
    ThreadBusyError,
)
from workflow_platform.platform.store_pg_approvals import (
    insert_agent_approval_row,
    list_agent_approval_rows,
    update_agent_approval_row,
)
from workflow_platform.platform.store_pg_atomic import PGAtomicMixin
from workflow_platform.platform.store_pg_requests import insert_run_request_row
from workflow_platform.platform.store_schema import PLATFORM_DDL_SQL, PLATFORM_TABLE_NAMES, TABLE_COLUMNS

__all__ = ["PLATFORM_DDL_SQL", "PLATFORM_TABLE_NAMES", "PlatformStorePG"]

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    import psycopg

T = TypeVar("T")
_JSON_COLS = frozenset({"spec", "config", "meta", "spec_snapshot", "input", "data", "action_requests", "review_configs", "payload", "decisions"})
_DRAFT_RETURN = "agent_id, revision, spec, spec_sha256, updated_by, created_at, updated_at"


def _fetch_one(cur: psycopg.Cursor[tuple[Any, ...]], query: str, params: tuple[Any, ...]) -> tuple[Any, ...] | None:
    cur.execute(cast("LiteralString", query), params)
    return cur.fetchone()


def _fetch_many(cur: psycopg.Cursor[tuple[Any, ...]], query: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
    cur.execute(cast("LiteralString", query), params)
    return list(cur.fetchall())


def _run_stmt(cur: psycopg.Cursor[tuple[Any, ...]], query: str, params: tuple[Any, ...]) -> int:
    cur.execute(cast("LiteralString", query), params)
    return cur.rowcount


def _cols(table: str) -> str:
    return ", ".join(TABLE_COLUMNS[table])


def _sha_of(spec: dict[str, Any]) -> str:
    raw = json.dumps(spec, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _convert(value: object, col: str) -> object:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, str) and col in _JSON_COLS:
        return json.loads(value)
    return value


def _row_dict(table: str, row: tuple[Any, ...] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {col: _convert(val, col) for col, val in zip(TABLE_COLUMNS[table], row, strict=True)}


def _row_list(table: str, rows: list[tuple[Any, ...]]) -> list[dict[str, Any]]:
    return [item for row in rows if (item := _row_dict(table, row)) is not None]


def _filtered_where(pairs: tuple[tuple[str, object | None], ...]) -> tuple[str, tuple[Any, ...]]:
    clauses, params = ["TRUE"], []
    for col, val in pairs:
        if val is not None:
            clauses.append(f"{col}=%s")
            params.append(val)
    return "WHERE " + " AND ".join(clauses), tuple(params)


class PlatformStorePG(PGAtomicMixin, PlatformStore):
    """Sync `psycopg` connection pool offloaded with `asyncio.to_thread`."""

    def __init__(self, database_url: str) -> None:
        """Store DSN and initialize lazy pool holder."""
        self._dsn = database_url
        self._pool: ConnectionPool | None = None
        self._pool_guard = threading.Lock()
        self._closed = False

    def _ensure_pool_sync(self) -> ConnectionPool:
        with self._pool_guard:
            if self._closed:
                msg = "PlatformStorePG 已关闭"
                raise RuntimeError(msg)
            if self._pool is None:
                pool = ConnectionPool(
                    self._dsn,
                    min_size=2,
                    max_size=10,
                    open=False,
                    timeout=15.0,
                    check=ConnectionPool.check_connection,
                    kwargs={"autocommit": False},
                )
                pool.open(wait=True, timeout=15.0)
                self._pool = pool
            return self._pool

    def _fetch_one_sync(self, table: str, where: str, params: tuple[Any, ...]) -> dict[str, Any] | None:
        pool = self._ensure_pool_sync()
        with pool.connection() as conn, conn.cursor() as cur:
            row = _fetch_one(cur, f"SELECT {_cols(table)} FROM {table} {where}", params)  # noqa: S608 - static schema fragments, values parameterized
            return _row_dict(table, row)

    def _fetch_all_sync(self, table: str, where: str, params: tuple[Any, ...], order: str, limit: int | None = None) -> list[dict[str, Any]]:
        pool = self._ensure_pool_sync()
        sql = f"SELECT {_cols(table)} FROM {table} {where} {order}" + (" LIMIT %s" if limit is not None else "")  # noqa: S608 - static schema fragments, values parameterized
        full_params = (*params, limit) if limit is not None else params
        with pool.connection() as conn, conn.cursor() as cur:
            return _row_list(table, _fetch_many(cur, sql, full_params))

    async def _execute_tx(self, fn: Callable[[psycopg.Cursor[tuple[Any, ...]]], T]) -> T:
        """Run `fn` in a committed transaction on a worker thread."""

        def _run() -> T:
            with self._ensure_pool_sync().connection() as conn, conn.transaction(), conn.cursor() as cur:
                return fn(cur)

        return await asyncio.to_thread(_run)

    async def init(self) -> None:
        """Create new platform tables and indexes idempotently."""

        def _apply() -> None:
            with self._pool_guard:
                self._closed = False
            with self._ensure_pool_sync().connection() as conn:
                conn.execute(PLATFORM_DDL_SQL)
                conn.commit()

        await asyncio.to_thread(_apply)

    async def close(self) -> None:
        """Close and clear the shared connection pool."""

        def _close() -> None:
            with self._pool_guard:
                pool, self._pool = self._pool, None
                self._closed = True
            if pool is not None:
                pool.close()

        await asyncio.to_thread(_close)

    async def create_draft(self, *, agent_id: str, spec: dict[str, Any], updated_by: str = "") -> dict[str, Any]:
        """Insert revision 1 draft or raise `AgentDraftConflictError`."""
        row = await self._execute_tx(
            lambda cur: _fetch_one(
                cur,
                "INSERT INTO agent_drafts (agent_id, revision, spec, spec_sha256, updated_by) VALUES (%s,1,%s,%s,%s) "  # noqa: S608 - static schema fragments, values parameterized
                f"ON CONFLICT (agent_id) DO NOTHING RETURNING {_DRAFT_RETURN}",
                (agent_id, Jsonb(spec), _sha_of(spec), updated_by),
            )
        )
        result = _row_dict("agent_drafts", row)
        if result is None:
            raise AgentDraftConflictError
        return result

    async def get_draft(self, agent_id: str) -> dict[str, Any] | None:
        """Fetch draft by id."""
        return await asyncio.to_thread(self._fetch_one_sync, "agent_drafts", "WHERE agent_id=%s", (agent_id,))

    async def save_draft(self, *, agent_id: str, spec: dict[str, Any], expected_revision: int, updated_by: str = "") -> dict[str, Any]:
        """Atomically bump draft revision when expected revision matches."""
        row = _row_dict(
            "agent_drafts",
            await self._execute_tx(
                lambda cur: _fetch_one(
                    cur,
                    "UPDATE agent_drafts SET spec=%s, spec_sha256=%s, updated_by=%s, revision=revision+1, updated_at=now() "  # noqa: S608 - static schema fragments, values parameterized
                    f"WHERE agent_id=%s AND revision=%s RETURNING {_DRAFT_RETURN}",
                    (Jsonb(spec), _sha_of(spec), updated_by, agent_id, expected_revision),
                )
            ),
        )
        if row is not None:
            return row
        if await self.get_draft(agent_id) is None:
            raise AgentStoreNotFoundError
        raise AgentDraftConflictError

    async def list_drafts(self) -> list[dict[str, Any]]:
        """List drafts sorted by agent id."""
        return await asyncio.to_thread(self._fetch_all_sync, "agent_drafts", "", (), "ORDER BY agent_id")

    async def delete_draft(self, agent_id: str) -> None:
        """Delete draft by id."""
        await self._execute_tx(lambda cur: _run_stmt(cur, "DELETE FROM agent_drafts WHERE agent_id=%s", (agent_id,)))

    def _version_sync(self, agent_id: str, version: int, spec: dict[str, Any], meta: tuple[str, ...]) -> tuple[Any, ...] | None:
        cols = _cols("agent_versions")
        sha = _sha_of(spec)
        with self._ensure_pool_sync().connection() as conn, conn.transaction(), conn.cursor() as cur:
            found = _fetch_one(cur, f"SELECT {cols} FROM agent_versions WHERE agent_id=%s AND spec_sha256=%s", (agent_id, sha))  # noqa: S608 - static schema fragments, values parameterized
            if found is not None:
                return found
            row = _fetch_one(
                cur,
                f"INSERT INTO agent_versions ({cols}) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,false,now()) "  # noqa: S608 - static schema fragments, values parameterized
                f"ON CONFLICT (agent_id, version) DO NOTHING RETURNING {cols}",
                (agent_id, version, Jsonb(spec), sha, *meta),
            )
            if row is not None:
                return row
            found = _fetch_one(cur, f"SELECT {cols} FROM agent_versions WHERE agent_id=%s AND spec_sha256=%s", (agent_id, sha))  # noqa: S608 - static schema fragments, values parameterized
            if found is not None:
                return found
            raise AgentDraftConflictError

    async def insert_agent_version(
        self,
        *,
        agent_id: str,
        version: int,
        spec: dict[str, Any],
        status: str = "staging",
        owner: str = "",
        risk_level: str = "low",
        change_note: str = "",
        published_by: str = "",
        yaml_commit_sha: str = "",
    ) -> dict[str, Any]:
        """Insert immutable version idempotently by `(agent_id, spec_sha256)`."""
        meta = (status, owner, risk_level, change_note, published_by, yaml_commit_sha)
        try:
            row = await asyncio.to_thread(self._version_sync, agent_id, version, spec, meta)
            result = _row_dict("agent_versions", row)
        except UniqueViolation:
            result = None
        if result is None:
            result = await asyncio.to_thread(
                self._fetch_one_sync, "agent_versions", "WHERE agent_id=%s AND spec_sha256=%s", (agent_id, _sha_of(spec))
            )
        if result is None:
            raise AgentStoreNotFoundError
        return result

    async def get_agent_version(self, agent_id: str, version: int) -> dict[str, Any] | None:
        """Fetch version by composite key."""
        return await asyncio.to_thread(self._fetch_one_sync, "agent_versions", "WHERE agent_id=%s AND version=%s", (agent_id, version))

    async def get_latest_agent_version(self, agent_id: str, *, include_deprecated: bool = False) -> dict[str, Any] | None:
        """Fetch newest version optionally excluding deprecated rows."""
        where = "WHERE agent_id=%s" + ("" if include_deprecated else " AND deprecated=FALSE")
        rows = await asyncio.to_thread(self._fetch_all_sync, "agent_versions", where, (agent_id,), "ORDER BY version DESC", 1)
        return rows[0] if rows else None

    async def list_agent_versions(self, agent_id: str, *, include_deprecated: bool = True) -> list[dict[str, Any]]:
        """List versions newest first."""
        where = "WHERE agent_id=%s" + ("" if include_deprecated else " AND deprecated=FALSE")
        return await asyncio.to_thread(self._fetch_all_sync, "agent_versions", where, (agent_id,), "ORDER BY version DESC")

    async def update_agent_version_status(self, agent_id: str, version: int, status: str) -> dict[str, Any]:
        """Update status and deprecated flag only."""
        await self._execute_tx(
            lambda cur: _run_stmt(
                cur,
                "UPDATE agent_versions SET status=%s, deprecated=%s WHERE agent_id=%s AND version=%s",
                (status, status in ("deprecated", "offline"), agent_id, version),
            )
        )
        row = await self.get_agent_version(agent_id, version)
        if row is None:
            raise AgentStoreNotFoundError
        return row

    async def upsert_runtime_assistant(self, *, assistant_id: str, graph_id: str = "agent_factory", config: dict[str, Any]) -> dict[str, Any]:
        """Upsert assistant projection."""
        row = await self._execute_tx(
            lambda cur: _fetch_one(
                cur,
                "INSERT INTO runtime_assistants (assistant_id, graph_id, config) VALUES (%s,%s,%s) "
                "ON CONFLICT (assistant_id) DO UPDATE SET graph_id=EXCLUDED.graph_id, config=EXCLUDED.config "
                "RETURNING assistant_id, graph_id, config, created_at",
                (assistant_id, graph_id, Jsonb(config)),
            )
        )
        result = _row_dict("runtime_assistants", row)
        if result is None:
            raise AgentStoreNotFoundError
        return result

    async def get_runtime_assistant(self, assistant_id: str) -> dict[str, Any] | None:
        """Fetch assistant by id."""
        return await asyncio.to_thread(self._fetch_one_sync, "runtime_assistants", "WHERE assistant_id=%s", (assistant_id,))

    async def list_runtime_assistants(self) -> list[dict[str, Any]]:
        """List assistants sorted by id."""
        return await asyncio.to_thread(self._fetch_all_sync, "runtime_assistants", "", (), "ORDER BY assistant_id")

    async def delete_runtime_assistant(self, assistant_id: str) -> None:
        """Delete assistant by id."""
        await self._execute_tx(lambda cur: _run_stmt(cur, "DELETE FROM runtime_assistants WHERE assistant_id=%s", (assistant_id,)))

    async def create_agent_thread(
        self,
        *,
        thread_id: str,
        agent_id: str,
        agent_version: int,
        user_id: str = "",
        scene_id: str = "",
        title: str = "",
        meta: dict[str, Any] | None = None,
        spec_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Insert a conversation thread."""
        row = await self._execute_tx(
            lambda cur: _fetch_one(
                cur,
                "INSERT INTO agent_threads (thread_id, agent_id, agent_version, user_id, scene_id, title, meta, spec_snapshot) "  # noqa: S608 - static schema fragments, values parameterized
                f"VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (thread_id) DO NOTHING RETURNING {_cols('agent_threads')}",
                (thread_id, agent_id, agent_version, user_id, scene_id, title, Jsonb(meta or {}), Jsonb(spec_snapshot or {})),
            )
        )
        result = _row_dict("agent_threads", row) or await self.get_agent_thread(thread_id)
        if result is None:
            raise AgentStoreNotFoundError
        return result

    async def get_agent_thread(self, thread_id: str) -> dict[str, Any] | None:
        """Fetch thread by id."""
        return await asyncio.to_thread(self._fetch_one_sync, "agent_threads", "WHERE thread_id=%s", (thread_id,))

    async def list_agent_threads(self, *, user_id: str | None = None, agent_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        """List threads with optional filters."""
        where, params = _filtered_where((("user_id", user_id), ("agent_id", agent_id)))
        return await asyncio.to_thread(self._fetch_all_sync, "agent_threads", where, params, "ORDER BY updated_at DESC", limit)

    async def touch_agent_thread(self, thread_id: str) -> None:
        """Update thread updated_at."""
        await self._execute_tx(lambda cur: _run_stmt(cur, "UPDATE agent_threads SET updated_at=now() WHERE thread_id=%s", (thread_id,)))

    async def create_chat_run(
        self, *, run_id: str, thread_id: str, agent_id: str, agent_version: int, request_id: str, input_data: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Insert a pending run, mapping partial and request unique violations."""
        try:
            row = await self._execute_tx(
                lambda cur: _fetch_one(
                    cur,
                    "INSERT INTO agent_chat_runs (run_id, thread_id, agent_id, agent_version, status, request_id, input) "  # noqa: S608 - static schema fragments, values parameterized
                    f"VALUES (%s,%s,%s,%s,'pending',%s,%s) RETURNING {_cols('agent_chat_runs')}",
                    (run_id, thread_id, agent_id, agent_version, request_id, Jsonb(input_data or {})),
                )
            )
            result = _row_dict("agent_chat_runs", row)
            if result is not None:
                return result
        except UniqueViolation as exc:
            constraint = exc.diag.constraint_name or ""
            if "pkey" in constraint:
                raise AgentRunConflictError from exc
            if "active_thread" in constraint:
                raise ThreadBusyError from exc
            existing = await self.get_chat_run_by_request(thread_id, request_id)
            if existing is not None:
                return existing
        raise AgentStoreNotFoundError

    async def get_chat_run(self, run_id: str) -> dict[str, Any] | None:
        """Fetch chat run by id."""
        return await asyncio.to_thread(self._fetch_one_sync, "agent_chat_runs", "WHERE run_id=%s", (run_id,))

    async def get_chat_run_by_request(self, thread_id: str, request_id: str) -> dict[str, Any] | None:
        """Fetch chat run by idempotency key."""
        return await asyncio.to_thread(self._fetch_one_sync, "agent_chat_runs", "WHERE thread_id=%s AND request_id=%s", (thread_id, request_id))

    async def list_chat_runs(self, *, thread_id: str | None = None, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """List chat runs filtered by thread and/or status."""
        where, params = _filtered_where((("thread_id", thread_id), ("status", status)))
        return await asyncio.to_thread(self._fetch_all_sync, "agent_chat_runs", where, params, "ORDER BY created_at DESC", limit)

    async def update_chat_run_status(
        self,
        run_id: str,
        status: str,
        *,
        error: str | None = None,
        expected_status: str | None = None,
        total_tokens: int | None = None,
        cost_usd: float | None = None,
    ) -> bool:
        """Conditionally update run status with optional optimistic source status."""
        count = await self._execute_tx(
            lambda cur: _run_stmt(
                cur,
                "UPDATE agent_chat_runs SET status=%s, error=COALESCE(%s,error), total_tokens=COALESCE(%s,total_tokens), "
                "cost_usd=COALESCE(%s,cost_usd), started_at=CASE WHEN started_at IS NULL AND %s='running' THEN now() ELSE started_at END, "
                "finished_at=CASE WHEN %s IN ('succeeded','failed','cancelled') AND finished_at IS NULL THEN now() ELSE finished_at END "
                "WHERE run_id=%s AND (%s::text IS NULL OR status=%s)",
                (status, error, total_tokens, cost_usd, status, status, run_id, expected_status, expected_status),
            )
        )
        return count == 1

    async def append_chat_event(self, *, run_id: str, seq: int, thread_id: str, event_type: str, data: dict[str, Any]) -> dict[str, Any]:
        """Insert event `(run_id, seq)` and return canonical envelope."""
        row = await self._execute_tx(
            lambda cur: _fetch_one(
                cur,
                f"INSERT INTO agent_chat_events (run_id, seq, thread_id, type, data) VALUES (%s,%s,%s,%s,%s) RETURNING {_cols('agent_chat_events')}",  # noqa: S608 - static schema fragments, values parameterized
                (run_id, seq, thread_id, event_type, Jsonb(data)),
            )
        )
        raw = _row_dict("agent_chat_events", row)
        if raw is None:
            raise AgentStoreNotFoundError
        return {key: raw[key] for key in ("run_id", "seq", "type", "data", "ts")}

    async def list_chat_events(self, run_id: str, after_seq: int = 0, limit: int | None = None) -> list[dict[str, Any]]:
        """List 5-key event envelopes in ascending seq order after `after_seq`."""
        rows = await asyncio.to_thread(
            self._fetch_all_sync, "agent_chat_events", "WHERE run_id=%s AND seq>%s", (run_id, after_seq), "ORDER BY seq ASC", limit
        )
        return [{key: row[key] for key in ("run_id", "seq", "type", "data", "ts")} for row in rows]

    async def insert_agent_run_request(self, *, request_id: str, run_id: str, thread_id: str, kind: str) -> dict[str, Any]:
        """Insert idempotent request mapping and read back."""
        return await insert_run_request_row(self, request_id=request_id, run_id=run_id, thread_id=thread_id, kind=kind)

    async def get_agent_run_request(self, request_id: str) -> dict[str, Any] | None:
        """Fetch request mapping by request id."""
        return await asyncio.to_thread(self._fetch_one_sync, "agent_run_requests", "WHERE request_id=%s", (request_id,))

    async def _query_approvals(self, where: str, params: tuple[Any, ...], order: str, limit: int) -> list[dict[str, Any]]:
        """Run explicit-column approval query for helper delegation."""
        return await asyncio.to_thread(self._fetch_all_sync, "agent_approvals", where, params, order, limit)

    async def insert_agent_approval(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Insert approval record ignoring conflicting interrupt ids."""
        return await insert_agent_approval_row(self, record)

    async def get_agent_approval(self, lg_interrupt_id: str) -> dict[str, Any] | None:
        """Fetch approval by interrupt id."""
        return await asyncio.to_thread(self._fetch_one_sync, "agent_approvals", "WHERE lg_interrupt_id=%s", (lg_interrupt_id,))

    async def list_agent_approvals(
        self,
        *,
        status: str | None = None,
        run_id: str | None = None,
        thread_id: str | None = None,
        agent_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """List approvals with optional filters."""
        return await list_agent_approval_rows(self, status=status, run_id=run_id, thread_id=thread_id, agent_id=agent_id, limit=limit)

    async def update_agent_approval(
        self,
        lg_interrupt_id: str,
        *,
        status: str,
        expected_status: str | None = None,
        decisions: list[dict[str, Any]] | None = None,
        request_id: str | None = None,
        lease_until: datetime | None = None,
        resolved_by: str | None = None,
    ) -> bool:
        """Conditionally update approval fields and resolution timestamp."""
        return await update_agent_approval_row(
            self,
            lg_interrupt_id,
            status=status,
            expected_status=expected_status,
            decisions=decisions,
            request_id=request_id,
            lease_until=lease_until,
            resolved_by=resolved_by,
        )
