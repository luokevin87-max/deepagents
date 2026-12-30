"""Postgres storage backend using `psycopg` (`workflow_drafts`/`runs`/`run_events`)."""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

    import psycopg

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from workflow_platform.storage.base import DraftConflictError, utc_now_iso
from workflow_platform.storage.postgres_approvals import PostgresInterruptMixin

POSTGRES_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS workflow_drafts (
    workflow_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    draft_ir JSONB NOT NULL,
    revision INTEGER NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    updated_by TEXT
);
ALTER TABLE workflow_drafts ADD COLUMN IF NOT EXISTS updated_by TEXT;
CREATE TABLE IF NOT EXISTS workflow_versions (
    workflow_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    ir_snapshot JSONB NOT NULL,
    ir_sha256 TEXT NOT NULL,
    published_by TEXT NOT NULL,
    published_at TIMESTAMPTZ NOT NULL,
    change_note TEXT,
    validation_report JSONB,
    deprecated BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (workflow_id, version)
);
CREATE INDEX IF NOT EXISTS idx_workflow_versions_wf_version ON workflow_versions (workflow_id, version DESC);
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
    updated_at TIMESTAMPTZ,
    mode TEXT NOT NULL DEFAULT 'draft',
    version INTEGER,
    draft_revision INTEGER,
    ir_sha256 TEXT,
    created_by TEXT
);
ALTER TABLE runs ADD COLUMN IF NOT EXISTS ir_snapshot JSONB;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS interrupt_id TEXT;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS mode TEXT NOT NULL DEFAULT 'draft';
ALTER TABLE runs ADD COLUMN IF NOT EXISTS version INTEGER;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS draft_revision INTEGER;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS ir_sha256 TEXT;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS created_by TEXT;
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

_INSERT_DRAFT_SQL = (
    "INSERT INTO workflow_drafts (workflow_id, title, draft_ir, revision, updated_at, updated_by) "
    "VALUES (%s, %s, %s, %s, now(), %s) "
    "ON CONFLICT (workflow_id) DO UPDATE SET title=EXCLUDED.title, "
    "draft_ir=EXCLUDED.draft_ir, revision=EXCLUDED.revision, updated_at=EXCLUDED.updated_at, updated_by=EXCLUDED.updated_by "
    "RETURNING workflow_id, title, draft_ir, revision, updated_at, updated_by"
)
_SELECT_DRAFT_ONE_SQL = "SELECT workflow_id, title, draft_ir, revision, updated_at, updated_by FROM workflow_drafts WHERE workflow_id=%s"
_SELECT_DRAFTS_ALL_SQL = "SELECT workflow_id, title, draft_ir, revision, updated_at, updated_by FROM workflow_drafts ORDER BY workflow_id"
_INSERT_RUN_SQL = (
    "INSERT INTO runs (run_id, thread_id, workflow_id, status, input_json, output_json, "
    "error, node_states, started_at, finished_at, ir_snapshot, interrupt_id, updated_at, "
    "mode, version, draft_revision, ir_sha256, created_by) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_RUN_SQL = (
    "SELECT run_id, thread_id, workflow_id, status, input_json, output_json, error, node_states, "
    "started_at, finished_at, ir_snapshot, interrupt_id, updated_at, mode, version, draft_revision, ir_sha256, "
    "created_by FROM runs WHERE run_id=%s"
)
_INSERT_VERSION_SQL = (
    "INSERT INTO workflow_versions (workflow_id, version, title, ir_snapshot, ir_sha256, published_by, published_at, "
    "change_note, validation_report, deprecated) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, FALSE) "
    "RETURNING workflow_id, version, title, ir_snapshot, ir_sha256, published_by, published_at, change_note, validation_report, deprecated"
)
_VERSION_RETURNING_COLS = (
    "workflow_id, version, title, ir_snapshot, ir_sha256, published_by, published_at, change_note, validation_report, deprecated"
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
        "updated_by": row[5],
    }


def _version_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "workflow_id": row[0],
        "version": int(row[1]),
        "version_label": f"v{int(row[1])}",
        "title": row[2],
        "ir_snapshot": row[3],
        "ir_sha256": row[4],
        "published_by": row[5],
        "published_at": _iso(row[6]),
        "change_note": row[7],
        "validation_report": row[8],
        "deprecated": bool(row[9]),
    }


_RUN_CREATED_BY_INDEX = 17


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
        "mode": row[13],
        "version": row[14],
        "draft_revision": row[15],
        "ir_sha256": row[16],
        "created_by": row[_RUN_CREATED_BY_INDEX] if len(row) > _RUN_CREATED_BY_INDEX else None,
    }


class PostgresStorage(PostgresInterruptMixin):
    """Pooled sync-`psycopg` transactions wrapped via `asyncio.to_thread`.

    Row locks (`FOR UPDATE`) serialize draft revision checks and per-run `seq`
    assignment atomically; SQL statements are fixed literals with parameters.
    """

    def __init__(self, database_url: str, *, use_pool: bool = False) -> None:
        """Store Postgres DSN; `use_pool=True` enables a shared pool opened by `init()`."""
        self._dsn = database_url
        self._use_pool = use_pool
        self._pool: ConnectionPool | None = None
        self._pool_guard = threading.Lock()

    def _ensure_pool_sync(self) -> None:
        with self._pool_guard:
            if self._pool is None:
                pool = ConnectionPool(
                    self._dsn,
                    min_size=8,
                    max_size=24,
                    open=False,
                    timeout=15.0,
                    check=ConnectionPool.check_connection,
                    kwargs={"autocommit": False},
                )
                pool.open(wait=True, timeout=15.0)
                self._pool = pool

    @property
    def database_url(self) -> str:
        """Return the read-only Postgres connection string."""
        return self._dsn

    async def list_runs(self, *, statuses: Sequence[str] | None = None) -> list[dict[str, Any]]:
        """List run records optionally filtered by status, newest started first."""
        return await asyncio.to_thread(self._list_runs_sync, tuple(statuses) if statuses is not None else None)

    def _list_runs_sync(self, statuses: tuple[str, ...] | None) -> list[dict[str, Any]]:
        base_sql = (
            "SELECT run_id, thread_id, workflow_id, status, input_json, output_json, error, node_states, "
            "started_at, finished_at, ir_snapshot, interrupt_id, updated_at, mode, version, draft_revision, ir_sha256, "
            "created_by FROM runs"
        )
        with self._connection() as conn, conn.cursor() as cur:
            if statuses:
                placeholders = ", ".join(["%s"] * len(statuses))
                cur.execute(f"{base_sql} WHERE status IN ({placeholders}) ORDER BY started_at DESC", statuses)
            else:
                cur.execute(f"{base_sql} ORDER BY started_at DESC")
            return [_run_row(row) for row in cur.fetchall()]

    async def init(self) -> None:
        """Create tables and indexes if they do not exist."""
        await asyncio.to_thread(self._init_sync)

    def _init_sync(self) -> None:
        if self._use_pool:
            self._ensure_pool_sync()
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(POSTGRES_SCHEMA_SQL)
            conn.commit()

    async def close(self) -> None:
        """Close the shared connection pool; subsequent init() reopens it cleanly."""
        await asyncio.to_thread(self._close_pool_sync)

    def _close_pool_sync(self) -> None:
        with self._pool_guard:
            pool = self._pool
            self._pool = None
        if pool is not None:
            pool.close()

    def _upsert_draft_sync(
        self,
        workflow_id: str,
        title: str | None,
        draft_ir: dict[str, Any],
        expected_revision: int | None,
        updated_by: str | None = None,
    ) -> dict[str, Any]:
        with (
            self._connection() as conn,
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
                (workflow_id, final_title, Jsonb(draft_ir), rev, updated_by or "local-user"),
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
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(_SELECT_DRAFTS_ALL_SQL)
            return [_draft_row(r) for r in cur.fetchall()]

    async def get_draft(self, workflow_id: str) -> dict[str, Any] | None:
        """Fetch one draft from Postgres."""
        return await asyncio.to_thread(self._get_draft_sync, workflow_id)

    def _get_draft_sync(self, workflow_id: str) -> dict[str, Any] | None:
        with self._connection() as conn, conn.cursor() as cur:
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
        updated_by: str | None = None,
    ) -> dict[str, Any]:
        """Upsert draft atomically with row-level optimistic locking."""
        return await asyncio.to_thread(self._upsert_draft_sync, workflow_id, title, draft_ir, expected_revision, updated_by)

    async def create_version(
        self,
        *,
        workflow_id: str,
        ir_snapshot: dict[str, Any],
        ir_sha256: str,
        published_by: str,
        change_note: str | None = None,
        validation_report: dict[str, Any] | None = None,
        title: str | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Insert immutable version atomically under a per-workflow advisory lock."""
        args = (workflow_id, ir_snapshot, ir_sha256, published_by, change_note, validation_report, title, expected_revision)
        return await asyncio.to_thread(self._create_version_sync, *args)

    def _create_version_sync(
        self,
        workflow_id: str,
        ir_snapshot: dict[str, Any],
        ir_sha256: str,
        published_by: str,
        change_note: str | None,
        validation_report: dict[str, Any] | None,
        title: str | None,
        expected_revision: int | None,
    ) -> dict[str, Any]:
        with (
            self._connection() as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (workflow_id,))
            self._check_draft_revision_sync(cur, workflow_id, expected_revision)
            cur.execute("SELECT COALESCE(MAX(version), 0) + 1 FROM workflow_versions WHERE workflow_id=%s", (workflow_id,))
            num_row = cur.fetchone()
            next_version = int(num_row[0]) if num_row else 1
            cur.execute(
                _INSERT_VERSION_SQL,
                (
                    workflow_id,
                    next_version,
                    title if title is not None else str(ir_snapshot.get("title") or workflow_id),
                    Jsonb(ir_snapshot),
                    ir_sha256,
                    published_by,
                    utc_now_iso(),
                    change_note,
                    Jsonb(validation_report) if validation_report is not None else None,
                ),
            )
            row = cur.fetchone()
        if row is None:
            msg = "Postgres 版本写入未返回记录"
            raise RuntimeError(msg)
        return _version_row(row)

    def _check_draft_revision_sync(self, cur: psycopg.Cursor[tuple[Any, ...]], workflow_id: str, expected_revision: int | None) -> None:
        if expected_revision is None:
            return
        cur.execute("SELECT revision FROM workflow_drafts WHERE workflow_id=%s", (workflow_id,))
        row = cur.fetchone()
        current = int(row[0]) if row is not None else None
        if current != expected_revision:
            msg = f"草稿已被他人修改 (当前 revision={current}, 期望 {expected_revision}), 请刷新后合并修改"
            raise DraftConflictError(msg)

    async def get_version(self, workflow_id: str, version: int) -> dict[str, Any] | None:
        """Fetch one immutable version row by composite primary key."""
        return await asyncio.to_thread(self._get_version_sync, workflow_id, version)

    def _get_version_sync(self, workflow_id: str, version: int) -> dict[str, Any] | None:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_VERSION_RETURNING_COLS} FROM workflow_versions WHERE workflow_id=%s AND version=%s",  # noqa: S608 — static literal columns
                (workflow_id, version),
            )
            row = cur.fetchone()
        return _version_row(row) if row is not None else None

    async def get_latest_version(self, workflow_id: str, *, include_deprecated: bool = False) -> dict[str, Any] | None:
        """Fetch highest `version` (excluding deprecated unless `include_deprecated`)."""
        return await asyncio.to_thread(self._get_latest_version_sync, workflow_id, include_deprecated=include_deprecated)

    def _get_latest_version_sync(self, workflow_id: str, *, include_deprecated: bool) -> dict[str, Any] | None:
        base_sql = f"SELECT {_VERSION_RETURNING_COLS} FROM workflow_versions WHERE workflow_id=%s"  # noqa: S608 — static literal columns
        sql = f"{base_sql} ORDER BY version DESC LIMIT 1" if include_deprecated else f"{base_sql} AND deprecated=FALSE ORDER BY version DESC LIMIT 1"
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(sql, (workflow_id,))
            row = cur.fetchone()
        return _version_row(row) if row is not None else None

    async def list_versions(self, workflow_id: str, *, include_deprecated: bool = True) -> list[dict[str, Any]]:
        """List versions newest-first (includes deprecated by default)."""
        return await asyncio.to_thread(self._list_versions_sync, workflow_id, include_deprecated=include_deprecated)

    def _list_versions_sync(self, workflow_id: str, *, include_deprecated: bool) -> list[dict[str, Any]]:
        base_sql = f"SELECT {_VERSION_RETURNING_COLS} FROM workflow_versions WHERE workflow_id=%s"  # noqa: S608 — static literal columns
        sql = f"{base_sql} ORDER BY version DESC" if include_deprecated else f"{base_sql} AND deprecated=FALSE ORDER BY version DESC"
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(sql, (workflow_id,))
            return [_version_row(r) for r in cur.fetchall()]

    async def deprecate_version(self, workflow_id: str, version: int, *, deprecated: bool = True) -> dict[str, Any] | None:
        """Update only the `deprecated` flag, leaving snapshot and hash untouched."""
        return await asyncio.to_thread(self._deprecate_version_sync, workflow_id, version, deprecated=deprecated)

    def _deprecate_version_sync(self, workflow_id: str, version: int, *, deprecated: bool) -> dict[str, Any] | None:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"UPDATE workflow_versions SET deprecated=%s WHERE workflow_id=%s AND version=%s RETURNING {_VERSION_RETURNING_COLS}",  # noqa: S608 — static literal columns
                (deprecated, workflow_id, version),
            )
            row = cur.fetchone()
            conn.commit()
        return _version_row(row) if row is not None else None

    async def create_run(self, record: dict[str, Any]) -> None:
        """Insert run row into Postgres."""
        await asyncio.to_thread(self._create_run_sync, record)

    def _create_run_sync(self, record: dict[str, Any]) -> None:
        with self._connection() as conn, conn.cursor() as cur:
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
                    record.get("mode") or "draft",
                    record.get("version"),
                    record.get("draft_revision"),
                    record.get("ir_sha256"),
                    record.get("created_by") or "local-user",
                ),
            )
            conn.commit()

    async def get_run(self, run_id: str) -> dict[str, Any] | None:
        """Fetch run row from Postgres."""
        return await asyncio.to_thread(self._get_run_sync, run_id)

    def _get_run_sync(self, run_id: str) -> dict[str, Any] | None:
        with self._connection() as conn, conn.cursor() as cur:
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
            self._connection() as conn,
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
            self._connection() as conn,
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
        with self._connection() as conn, conn.cursor() as cur:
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
