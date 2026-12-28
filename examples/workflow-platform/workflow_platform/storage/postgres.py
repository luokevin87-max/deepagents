"""Postgres storage backend using `psycopg` (`workflow_drafts`/`runs`/`run_events`)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from workflow_platform.storage.base import DraftConflictError
from workflow_platform.storage.postgres_approvals import PostgresInterruptMixin

POSTGRES_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS workflow_drafts (
    workflow_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    draft_ir JSONB NOT NULL,
    revision INTEGER NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    status TEXT NOT NULL,
    input_json JSONB NOT NULL,
    output_json JSONB,
    error TEXT,
    node_states JSONB NOT NULL,
    started_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ,
    ir_snapshot JSONB,
    interrupt_id TEXT,
    updated_at TIMESTAMPTZ
);
ALTER TABLE runs ADD COLUMN IF NOT EXISTS ir_snapshot JSONB;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS interrupt_id TEXT;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS run_events (
    run_id TEXT NOT NULL,
    seq BIGINT NOT NULL,
    event_type TEXT NOT NULL,
    ts TIMESTAMPTZ NOT NULL,
    payload JSONB NOT NULL,
    PRIMARY KEY (run_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_run_events_run_seq ON run_events (run_id, seq);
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

_INSERT_DRAFT_SQL = (
    "INSERT INTO workflow_drafts (workflow_id, title, draft_ir, revision, updated_at) "
    "VALUES (%s, %s, %s, %s, now()) "
    "ON CONFLICT (workflow_id) DO UPDATE SET title=EXCLUDED.title, "
    "draft_ir=EXCLUDED.draft_ir, revision=EXCLUDED.revision, updated_at=EXCLUDED.updated_at "
    "RETURNING workflow_id, title, draft_ir, revision, updated_at"
)
_SELECT_DRAFT_ONE_SQL = "SELECT workflow_id, title, draft_ir, revision, updated_at FROM workflow_drafts WHERE workflow_id=%s"
_SELECT_DRAFTS_ALL_SQL = "SELECT workflow_id, title, draft_ir, revision, updated_at FROM workflow_drafts ORDER BY workflow_id"
_INSERT_RUN_SQL = (
    "INSERT INTO runs (run_id, thread_id, workflow_id, status, input_json, output_json, "
    "error, node_states, started_at, finished_at, ir_snapshot, interrupt_id, updated_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_RUN_SQL = (
    "SELECT run_id, thread_id, workflow_id, status, input_json, output_json, error, node_states, "
    "started_at, finished_at, ir_snapshot, interrupt_id, updated_at FROM runs WHERE run_id=%s"
)


def _iso(value: object) -> str | None:
    if value is None:
        return None
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _draft_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "workflow_id": row[0],
        "title": row[1],
        "draft_ir": row[2],
        "revision": row[3],
        "updated_at": _iso(row[4]),
    }


def _run_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "run_id": row[0],
        "thread_id": row[1],
        "workflow_id": row[2],
        "status": row[3],
        "input_json": row[4],
        "output_json": row[5],
        "error": row[6],
        "node_states": row[7],
        "started_at": _iso(row[8]),
        "finished_at": _iso(row[9]),
        "ir_snapshot": row[10],
        "interrupt_id": row[11],
        "updated_at": _iso(row[12]),
    }


class PostgresStorage(PostgresInterruptMixin):
    """Short-lived sync-`psycopg` transactions wrapped via `asyncio.to_thread`.

    Row locks (`FOR UPDATE`) serialize draft revision checks and per-run `seq`
    assignment atomically; SQL statements are fixed literals with parameters.
    """

    def __init__(self, database_url: str) -> None:
        """Store Postgres connection string."""
        self._dsn = database_url

    async def init(self) -> None:
        """Create tables and indexes if they do not exist."""
        await asyncio.to_thread(self._init_sync)

    def _init_sync(self) -> None:
        with psycopg.connect(self._dsn) as conn, conn.cursor() as cur:
            cur.execute(POSTGRES_SCHEMA_SQL)
            conn.commit()

    async def close(self) -> None:
        """No persistent pool to close (per-op connections)."""

    def _upsert_draft_sync(
        self,
        workflow_id: str,
        title: str | None,
        draft_ir: dict[str, Any],
        expected_revision: int | None,
    ) -> dict[str, Any]:
        with (
            psycopg.connect(self._dsn) as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            cur.execute(
                "SELECT revision, title FROM workflow_drafts WHERE workflow_id=%s FOR UPDATE",
                (workflow_id,),
            )
            existing = cur.fetchone()
            if existing is None:
                rev, final_title = 1, title or workflow_id
            else:
                rev = int(existing[0])
                if expected_revision is not None and rev != expected_revision:
                    msg = f"草稿已被他人修改 (当前 revision={rev}, 期望 {expected_revision}), 请刷新后合并修改"
                    raise DraftConflictError(msg)
                rev += 1
                final_title = title or str(existing[1])
            cur.execute(
                _INSERT_DRAFT_SQL,
                (workflow_id, final_title, Jsonb(draft_ir), rev),
            )
            row = cur.fetchone()
        if row is None:
            msg = "Postgres 草稿写入未返回记录"
            raise RuntimeError(msg)
        return _draft_row(row)

    async def create_draft(self, *, workflow_id: str, title: str, draft_ir: dict[str, Any]) -> dict[str, Any]:
        """Create (or initialize) a draft row in Postgres."""
        return await self.save_draft(workflow_id=workflow_id, title=title, draft_ir=draft_ir, expected_revision=None)

    async def list_drafts(self) -> list[dict[str, Any]]:
        """List all drafts from Postgres ordered by workflow id."""
        return await asyncio.to_thread(self._list_drafts_sync)

    def _list_drafts_sync(self) -> list[dict[str, Any]]:
        with psycopg.connect(self._dsn) as conn, conn.cursor() as cur:
            cur.execute(_SELECT_DRAFTS_ALL_SQL)
            return [_draft_row(r) for r in cur.fetchall()]

    async def get_draft(self, workflow_id: str) -> dict[str, Any] | None:
        """Fetch one draft from Postgres."""
        return await asyncio.to_thread(self._get_draft_sync, workflow_id)

    def _get_draft_sync(self, workflow_id: str) -> dict[str, Any] | None:
        with psycopg.connect(self._dsn) as conn, conn.cursor() as cur:
            cur.execute(_SELECT_DRAFT_ONE_SQL, (workflow_id,))
            row = cur.fetchone()
        return _draft_row(row) if row is not None else None

    async def save_draft(
        self,
        *,
        workflow_id: str,
        title: str | None,
        draft_ir: dict[str, Any],
        expected_revision: int | None,
    ) -> dict[str, Any]:
        """Upsert draft atomically with row-level optimistic locking."""
        return await asyncio.to_thread(self._upsert_draft_sync, workflow_id, title, draft_ir, expected_revision)

    async def create_run(self, record: dict[str, Any]) -> None:
        """Insert run row into Postgres."""
        await asyncio.to_thread(self._create_run_sync, record)

    def _create_run_sync(self, record: dict[str, Any]) -> None:
        with psycopg.connect(self._dsn) as conn, conn.cursor() as cur:
            cur.execute(
                _INSERT_RUN_SQL,
                (
                    record["run_id"],
                    record["thread_id"],
                    record["workflow_id"],
                    record["status"],
                    Jsonb(record["input_json"]),
                    Jsonb(record["output_json"]) if record["output_json"] is not None else None,
                    record["error"],
                    Jsonb(record["node_states"]),
                    record["started_at"],
                    record["finished_at"],
                    Jsonb(record["ir_snapshot"]) if record.get("ir_snapshot") is not None else None,
                    record.get("interrupt_id"),
                    record.get("updated_at") or record["started_at"],
                ),
            )
            conn.commit()

    async def get_run(self, run_id: str) -> dict[str, Any] | None:
        """Fetch run row from Postgres."""
        return await asyncio.to_thread(self._get_run_sync, run_id)

    def _get_run_sync(self, run_id: str) -> dict[str, Any] | None:
        with psycopg.connect(self._dsn) as conn, conn.cursor() as cur:
            cur.execute(_SELECT_RUN_SQL, (run_id,))
            row = cur.fetchone()
        return _run_row(row) if row is not None else None

    async def update_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        output_json: dict[str, Any] | None = None,
        error: str | None = None,
        node_states: dict[str, Any] | None = None,
        finished_at: str | None = None,
        interrupt_id: str | None = None,
    ) -> None:
        """Update provided run columns using literal SQL updates."""
        await asyncio.to_thread(
            self._update_run_sync,
            run_id,
            status,
            output_json,
            error,
            node_states,
            finished_at,
            interrupt_id,
        )

    def _update_run_sync(
        self,
        run_id: str,
        status: str | None,
        output_json: dict[str, Any] | None,
        error: str | None,
        node_states: dict[str, Any] | None,
        finished_at: str | None,
        interrupt_id: str | None,
    ) -> None:
        with (
            psycopg.connect(self._dsn) as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            if status is not None:
                cur.execute("UPDATE runs SET status=%s WHERE run_id=%s", (status, run_id))
            if output_json is not None:
                cur.execute("UPDATE runs SET output_json=%s WHERE run_id=%s", (Jsonb(output_json), run_id))
            if error is not None:
                cur.execute("UPDATE runs SET error=%s WHERE run_id=%s", (error, run_id))
            if node_states is not None:
                cur.execute("UPDATE runs SET node_states=%s WHERE run_id=%s", (Jsonb(node_states), run_id))
            if finished_at is not None:
                cur.execute("UPDATE runs SET finished_at=%s WHERE run_id=%s", (finished_at, run_id))
            if interrupt_id is not None:
                cur.execute("UPDATE runs SET interrupt_id=%s WHERE run_id=%s", (interrupt_id, run_id))

    def _append_event_sync(self, run_id: str, event_type: str, ts: str, data: dict[str, Any]) -> dict[str, Any]:
        with (
            psycopg.connect(self._dsn) as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            cur.execute("SELECT run_id FROM runs WHERE run_id=%s FOR UPDATE", (run_id,))
            if cur.fetchone() is None:
                msg = f"run {run_id!r} 不存在, 无法追加事件"
                raise KeyError(msg)
            cur.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM run_events WHERE run_id=%s",
                (run_id,),
            )
            seq_row = cur.fetchone()
            seq = int(seq_row[0]) if seq_row else 1
            cur.execute(
                "INSERT INTO run_events (run_id, seq, event_type, ts, payload) VALUES (%s, %s, %s, %s, %s)",
                (run_id, seq, event_type, ts, Jsonb(data)),
            )
        return {"seq": seq, "run_id": run_id, "ts": ts, "type": event_type, "data": data}

    async def append_event(self, run_id: str, *, event_type: str, ts: str, data: dict[str, Any]) -> dict[str, Any]:
        """Atomically append a run event with next `seq` inside row lock."""
        return await asyncio.to_thread(self._append_event_sync, run_id, event_type, ts, data)

    def _list_events_sync(self, run_id: str, after_seq: int) -> list[dict[str, Any]]:
        with psycopg.connect(self._dsn) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT seq, run_id, ts, event_type, payload FROM run_events WHERE run_id=%s AND seq>%s ORDER BY seq ASC",
                (run_id, after_seq),
            )
            return [
                {
                    "seq": int(r[0]),
                    "run_id": r[1],
                    "ts": _iso(r[2]),
                    "type": r[3],
                    "data": r[4],
                }
                for r in cur.fetchall()
            ]

    async def list_events(self, run_id: str, *, after_seq: int = 0) -> list[dict[str, Any]]:
        """List persisted run events after `after_seq` in sequence order."""
        return await asyncio.to_thread(self._list_events_sync, run_id, after_seq)
