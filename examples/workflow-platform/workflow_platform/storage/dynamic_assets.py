"""Persistence for dynamic workflow assets, run lineage/usage, and root cost settlement.

Uses its own tables on Postgres (or an in-memory store protected by an
`asyncio.Lock` for in-memory deployments) so it does not alter the core
`runs`/`interrupts` schemas.
"""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

import psycopg
from psycopg.types.json import Jsonb

from workflow_platform.storage import PostgresStorage
from workflow_platform.storage.base import utc_now_iso

if TYPE_CHECKING:
    from workflow_platform.storage.base import PlatformStorage

DYNAMIC_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS dynamic_workflow_assets (
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    asset_id TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    script TEXT NOT NULL,
    meta JSONB NOT NULL,
    roster JSONB NOT NULL,
    owner TEXT NOT NULL,
    risk TEXT NOT NULL,
    approval_required BOOLEAN NOT NULL DEFAULT TRUE,
    launch_approver_role TEXT NOT NULL DEFAULT 'dept_manager',
    interrupt_approver_role TEXT NOT NULL DEFAULT 'finance_lead',
    budget JSONB,
    created_by TEXT NOT NULL DEFAULT 'local-user',
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (name, version),
    UNIQUE (name, sha256)
);
CREATE TABLE IF NOT EXISTS dynamic_run_meta (
    run_id TEXT PRIMARY KEY,
    parent_run_id TEXT,
    root_run_id TEXT NOT NULL,
    asset_name TEXT NOT NULL,
    asset_version INTEGER NOT NULL,
    asset_sha256 TEXT NOT NULL,
    input_tokens BIGINT NOT NULL DEFAULT 0,
    output_tokens BIGINT NOT NULL DEFAULT 0,
    total_tokens BIGINT NOT NULL DEFAULT 0,
    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    subagents JSONB NOT NULL DEFAULT '[]'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_dynamic_run_meta_root ON dynamic_run_meta (root_run_id);
CREATE TABLE IF NOT EXISTS dynamic_interrupt_meta (
    interrupt_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    langgraph_interrupt_id TEXT,
    approval_kind TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dynamic_root_costs (
    root_run_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    cost_usd DOUBLE PRECISION NOT NULL,
    total_tokens BIGINT NOT NULL,
    settled BOOLEAN NOT NULL DEFAULT FALSE,
    settled_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS dynamic_task_cache (
    thread_id TEXT NOT NULL,
    cache_key TEXT NOT NULL,
    phase_title TEXT,
    result_json JSONB NOT NULL,
    PRIMARY KEY (thread_id, cache_key)
);
"""

_ASSET_COLS = (
    "asset_id, name, version, script, sha256, meta, roster, owner, risk, approval_required, "
    "launch_approver_role, interrupt_approver_role, budget, created_by, created_at"
)


def _iso(value: object) -> object:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _asset_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "asset_id": row[0],
        "name": row[1],
        "version": int(row[2]),
        "script": row[3],
        "sha256": row[4],
        "meta": dict(row[5] or {}),
        "roster": list(row[6] or []),
        "owner": row[7],
        "risk": row[8],
        "approval_required": bool(row[9]),
        "launch_approver_role": row[10],
        "interrupt_approver_role": row[11],
        "budget": dict(row[12]) if row[12] else None,
        "created_by": row[13],
        "created_at": _iso(row[14]),
    }


def _run_meta_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "run_id": row[0],
        "parent_run_id": row[1],
        "root_run_id": row[2],
        "asset_name": row[3],
        "asset_version": int(row[4]),
        "asset_sha256": row[5],
        "input_tokens": int(row[6]),
        "output_tokens": int(row[7]),
        "total_tokens": int(row[8]),
        "cost_usd": float(row[9]),
        "subagents": list(row[10] or []),
    }


_RUN_META_COLS = (
    "run_id, parent_run_id, root_run_id, asset_name, asset_version, asset_sha256, input_tokens, output_tokens, total_tokens, cost_usd, subagents"
)


class DynamicPlatformStore:
    """Immutable dynamic asset versions and run cost lineage store."""

    def __init__(self, storage: PlatformStorage) -> None:
        """Initialize around a platform storage backend (Postgres or in-memory)."""
        self._pg = isinstance(storage, PostgresStorage)
        self._dsn = cast("PostgresStorage", storage)._dsn if self._pg else None
        self._lock = asyncio.Lock()
        self._assets: dict[str, list[dict[str, Any]]] = {}
        self._run_meta: dict[str, dict[str, Any]] = {}
        self._interrupt_meta: dict[str, dict[str, Any]] = {}
        self._root_costs: dict[str, dict[str, Any]] = {}
        self._task_cache: dict[str, dict[str, Any]] = {}

    async def init(self) -> None:
        """Create owned tables if running on Postgres."""
        if self._pg and self._dsn:
            dsn = self._dsn
            await asyncio.to_thread(self._init_pg_sync, dsn)

    @staticmethod
    def _init_pg_sync(dsn: str) -> None:
        with psycopg.connect(dsn) as conn:
            conn.execute(DYNAMIC_SCHEMA_SQL)

    async def save_asset(self, record: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Insert a new immutable version, or return existing `(name, sha256)` asset.

        Returns `(asset, created)` where `created` is `False` on idempotent replay.
        """
        if self._pg and self._dsn:
            return await asyncio.to_thread(self._save_asset_pg, dict(record))
        async with self._lock:
            items = self._assets.setdefault(str(record["name"]), [])
            for existing in items:
                if existing["sha256"] == record["sha256"]:
                    return copy.deepcopy(existing), False
            version = max((int(item["version"]) for item in items), default=0) + 1
            asset = {**copy.deepcopy(record), "version": version, "asset_id": f"{record['name']}@v{version}"}
            items.append(asset)
            items.sort(key=lambda item: int(item["version"]), reverse=True)
            return copy.deepcopy(asset), True

    def _save_asset_pg(self, record: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        dsn = cast("str", self._dsn)
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (record["name"],))
            cur.execute(
                "SELECT asset_id, name, version, script, sha256, meta, roster, owner, risk, approval_required, "
                "launch_approver_role, interrupt_approver_role, budget, created_by, created_at "
                "FROM dynamic_workflow_assets WHERE name=%s AND sha256=%s",
                (record["name"], record["sha256"]),
            )
            row = cur.fetchone()
            if row is not None:
                return _asset_from_row(row), False
            cur.execute("SELECT COALESCE(MAX(version), 0) + 1 FROM dynamic_workflow_assets WHERE name=%s", (record["name"],))
            version_row = cur.fetchone()
            version = int(version_row[0]) if version_row else 1
            asset_id = f"{record['name']}@v{version}"
            cur.execute(
                "INSERT INTO dynamic_workflow_assets (asset_id, name, version, script, sha256, meta, roster, owner, risk, "
                "approval_required, launch_approver_role, interrupt_approver_role, budget, created_by, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING " + _ASSET_COLS,
                (
                    asset_id,
                    record["name"],
                    version,
                    record["script"],
                    record["sha256"],
                    Jsonb(record["meta"]),
                    Jsonb(record["roster"]),
                    record["owner"],
                    record["risk"],
                    record["approval_required"],
                    record["launch_approver_role"],
                    record["interrupt_approver_role"],
                    Jsonb(record["budget"]) if record.get("budget") is not None else None,
                    record["created_by"],
                    record["created_at"],
                ),
            )
            inserted = cur.fetchone()
            if inserted is None:
                msg = "插入动态工作流资产失败"
                raise RuntimeError(msg)
            return _asset_from_row(inserted), True

    async def get_asset(self, name: str, version: int | None = None) -> dict[str, Any] | None:
        """Read one registered immutable asset (latest version when omitted)."""
        if self._pg and self._dsn:
            return await asyncio.to_thread(self._get_asset_pg, name, version)
        async with self._lock:
            items = self._assets.get(name, [])
            for item in items:
                if version is None or int(item["version"]) == version:
                    return copy.deepcopy(item)
            return None

    def _get_asset_pg(self, name: str, version: int | None) -> dict[str, Any] | None:
        dsn = cast("str", self._dsn)
        query = (
            "SELECT asset_id, name, version, script, sha256, meta, roster, owner, risk, approval_required, "
            "launch_approver_role, interrupt_approver_role, budget, created_by, created_at "
            "FROM dynamic_workflow_assets WHERE name=%s"
        )
        params: tuple[Any, ...] = (name,)
        if version is not None:
            query += " AND version=%s"
            params = (name, version)
        query += " ORDER BY version DESC LIMIT 1"
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(query, params)
            row = cur.fetchone()
            return _asset_from_row(row) if row is not None else None

    async def list_assets(self, name: str | None = None) -> list[dict[str, Any]]:
        """List registered asset versions ordered by name then descending version."""
        if self._pg and self._dsn:
            return await asyncio.to_thread(self._list_assets_pg, name)
        async with self._lock:
            items = [item for n, group in self._assets.items() if name is None or n == name for item in group]
            items.sort(key=lambda item: (str(item["name"]), -int(item["version"])))
            return copy.deepcopy(items)

    def _list_assets_pg(self, name: str | None) -> list[dict[str, Any]]:
        dsn = cast("str", self._dsn)
        query = (
            "SELECT asset_id, name, version, script, sha256, meta, roster, owner, risk, approval_required, "
            "launch_approver_role, interrupt_approver_role, budget, created_by, created_at FROM dynamic_workflow_assets"
        )
        params: tuple[Any, ...] = ()
        if name is not None:
            query += " WHERE name=%s"
            params = (name,)
        query += " ORDER BY name, version DESC"
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(query, params)
            return [_asset_from_row(row) for row in cur.fetchall()]

    async def save_run_meta(self, meta: dict[str, Any]) -> None:
        """Persist run lineage (`parent_run_id`/`root_run_id`) and asset pin."""
        if self._pg and self._dsn:
            await asyncio.to_thread(self._save_run_meta_pg, dict(meta))
            return
        async with self._lock:
            self._run_meta[str(meta["run_id"])] = copy.deepcopy(meta)

    def _save_run_meta_pg(self, meta: dict[str, Any]) -> None:
        dsn = cast("str", self._dsn)
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO dynamic_run_meta (run_id, parent_run_id, root_run_id, asset_name, asset_version, asset_sha256, "
                "input_tokens, output_tokens, total_tokens, cost_usd, subagents) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (run_id) DO UPDATE SET subagents=EXCLUDED.subagents",
                (
                    meta["run_id"],
                    meta.get("parent_run_id"),
                    meta["root_run_id"],
                    meta["asset_name"],
                    meta["asset_version"],
                    meta["asset_sha256"],
                    meta.get("input_tokens", 0),
                    meta.get("output_tokens", 0),
                    meta.get("total_tokens", 0),
                    meta.get("cost_usd", 0.0),
                    Jsonb(meta.get("subagents") or []),
                ),
            )

    async def get_run_meta(self, run_id: str) -> dict[str, Any] | None:
        """Fetch dynamic run metadata by run id."""
        if self._pg and self._dsn:
            return await asyncio.to_thread(self._get_run_meta_pg, run_id)
        async with self._lock:
            item = self._run_meta.get(run_id)
            return copy.deepcopy(item) if item is not None else None

    def _get_run_meta_pg(self, run_id: str) -> dict[str, Any] | None:
        dsn = cast("str", self._dsn)
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT run_id, parent_run_id, root_run_id, asset_name, asset_version, asset_sha256, "
                "input_tokens, output_tokens, total_tokens, cost_usd, subagents FROM dynamic_run_meta WHERE run_id=%s",
                (run_id,),
            )
            row = cur.fetchone()
            return _run_meta_from_row(row) if row is not None else None

    async def add_run_usage(
        self,
        run_id: str,
        *,
        input_tokens: int,
        output_tokens: int,
        total_tokens: int,
        cost_usd: float,
        subagents: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Accumulate one graph invocation's token usage into a run's totals."""
        if self._pg and self._dsn:
            return await asyncio.to_thread(
                self._add_run_usage_pg,
                run_id,
                input_tokens,
                output_tokens,
                total_tokens,
                cost_usd,
                subagents,
            )
        async with self._lock:
            meta = self._run_meta[run_id]
            meta["input_tokens"] += int(input_tokens)
            meta["output_tokens"] += int(output_tokens)
            meta["total_tokens"] += int(total_tokens)
            meta["cost_usd"] = round(float(meta["cost_usd"]) + float(cost_usd), 8)
            if subagents is not None:
                meta["subagents"] = copy.deepcopy(subagents)
            return copy.deepcopy(meta)

    def _add_run_usage_pg(
        self,
        run_id: str,
        input_tokens: int,
        output_tokens: int,
        total_tokens: int,
        cost_usd: float,
        subagents: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        dsn = cast("str", self._dsn)
        params: list[Any] = [input_tokens, output_tokens, total_tokens, cost_usd]
        if subagents is not None:
            query = (
                "UPDATE dynamic_run_meta SET input_tokens=input_tokens+%s, output_tokens=output_tokens+%s, "
                "total_tokens=total_tokens+%s, cost_usd=cost_usd+%s, subagents=%s WHERE run_id=%s "
                "RETURNING run_id, parent_run_id, root_run_id, asset_name, asset_version, asset_sha256, "
                "input_tokens, output_tokens, total_tokens, cost_usd, subagents"
            )
            params.append(Jsonb(subagents))
        else:
            query = (
                "UPDATE dynamic_run_meta SET input_tokens=input_tokens+%s, output_tokens=output_tokens+%s, "
                "total_tokens=total_tokens+%s, cost_usd=cost_usd+%s WHERE run_id=%s "
                "RETURNING run_id, parent_run_id, root_run_id, asset_name, asset_version, asset_sha256, "
                "input_tokens, output_tokens, total_tokens, cost_usd, subagents"
            )
        params.append(run_id)
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(query, tuple(params))
            row = cur.fetchone()
            if row is None:
                msg = f"动态运行元数据不存在: {run_id}"
                raise KeyError(msg)
            return _run_meta_from_row(row)

    async def update_run_subagents(self, run_id: str, subagents: list[dict[str, Any]]) -> dict[str, Any]:
        """Persist current subagent summary list without changing token totals."""
        if self._pg and self._dsn:
            return await asyncio.to_thread(self._update_subagents_pg, run_id, subagents)
        async with self._lock:
            meta = self._run_meta[run_id]
            meta["subagents"] = copy.deepcopy(subagents)
            return copy.deepcopy(meta)

    def _update_subagents_pg(self, run_id: str, subagents: list[dict[str, Any]]) -> dict[str, Any]:
        dsn = cast("str", self._dsn)
        query = (
            "UPDATE dynamic_run_meta SET subagents=%s WHERE run_id=%s "
            "RETURNING run_id, parent_run_id, root_run_id, asset_name, asset_version, asset_sha256, "
            "input_tokens, output_tokens, total_tokens, cost_usd, subagents"
        )
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(query, (Jsonb(subagents), run_id))
            row = cur.fetchone()
            if row is None:
                msg = f"动态运行元数据不存在: {run_id}"
                raise KeyError(msg)
            return _run_meta_from_row(row)

    async def sum_root_usage(self, root_run_id: str) -> tuple[float, int]:
        """Sum `(cost_usd, total_tokens)` across all runs sharing `root_run_id`."""
        if self._pg and self._dsn:
            return await asyncio.to_thread(self._sum_root_usage_pg, root_run_id)
        async with self._lock:
            items = [m for m in self._run_meta.values() if m["root_run_id"] == root_run_id]
            return round(sum(float(m["cost_usd"]) for m in items), 8), sum(int(m["total_tokens"]) for m in items)

    def _sum_root_usage_pg(self, root_run_id: str) -> tuple[float, int]:
        dsn = cast("str", self._dsn)
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT COALESCE(SUM(cost_usd), 0), COALESCE(SUM(total_tokens), 0) FROM dynamic_run_meta WHERE root_run_id=%s",
                (root_run_id,),
            )
            row = cur.fetchone()
            if row is None:
                return 0.0, 0
            return round(float(row[0]), 8), int(row[1])

    async def settle_root_cost(self, root_run_id: str, *, run_id: str, cost_usd: float, total_tokens: int) -> bool:
        """Atomically mark a root run's cost settled once; return True only for winner."""
        if self._pg and self._dsn:
            return await asyncio.to_thread(self._settle_root_pg, root_run_id, run_id, cost_usd, total_tokens)
        async with self._lock:
            current = self._root_costs.get(root_run_id)
            if current is not None and current["settled"]:
                return False
            self._root_costs[root_run_id] = {
                "root_run_id": root_run_id,
                "run_id": run_id,
                "cost_usd": cost_usd,
                "total_tokens": total_tokens,
                "settled": True,
                "settled_at": utc_now_iso(),
            }
            return True

    def _settle_root_pg(self, root_run_id: str, run_id: str, cost_usd: float, total_tokens: int) -> bool:
        dsn = cast("str", self._dsn)
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO dynamic_root_costs (root_run_id, run_id, cost_usd, total_tokens, settled) "
                "VALUES (%s, %s, 0, 0, FALSE) ON CONFLICT (root_run_id) DO NOTHING",
                (root_run_id, run_id),
            )
            cur.execute(
                "UPDATE dynamic_root_costs SET settled=TRUE, run_id=%s, cost_usd=%s, total_tokens=%s, settled_at=now() "
                "WHERE root_run_id=%s AND settled=FALSE RETURNING root_run_id",
                (run_id, cost_usd, total_tokens, root_run_id),
            )
            return cur.fetchone() is not None

    async def get_root_cost(self, root_run_id: str) -> dict[str, Any] | None:
        """Read settled root cost receipt, or None if not settled."""
        if self._pg and self._dsn:
            return await asyncio.to_thread(self._get_root_cost_pg, root_run_id)
        async with self._lock:
            item = self._root_costs.get(root_run_id)
            return copy.deepcopy(item) if item is not None else None

    def _get_root_cost_pg(self, root_run_id: str) -> dict[str, Any] | None:
        dsn = cast("str", self._dsn)
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT root_run_id, run_id, cost_usd, total_tokens, settled FROM dynamic_root_costs WHERE root_run_id=%s",
                (root_run_id,),
            )
            row = cur.fetchone()
            if row is None or not row[4]:
                return None
            return {
                "root_run_id": row[0],
                "run_id": row[1],
                "cost_usd": float(row[2]),
                "total_tokens": int(row[3]),
                "settled": True,
            }

    async def load_task_cache(self, thread_id: str) -> dict[str, Any]:
        """Load persisted completed `task()` results for a thread (`cache_key -> result`)."""
        if self._pg and self._dsn:
            return await asyncio.to_thread(self._load_task_cache_pg, thread_id)
        async with self._lock:
            return copy.deepcopy(self._task_cache.get(thread_id, {}))

    def _load_task_cache_pg(self, thread_id: str) -> dict[str, Any]:
        dsn = cast("str", self._dsn)
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute("SELECT cache_key, result_json FROM dynamic_task_cache WHERE thread_id=%s", (thread_id,))
            return {str(row[0]): row[1] for row in cur.fetchall()}

    async def save_task_cache_entry(self, thread_id: str, cache_key: str, phase_title: str | None, result: object) -> None:
        """Persist one completed `task()` result immediately for replay and restart resume."""
        safe_result = json.loads(json.dumps(result, ensure_ascii=False, default=str))
        if self._pg and self._dsn:
            dsn = self._dsn
            await asyncio.to_thread(self._save_task_cache_pg, dsn, thread_id, cache_key, phase_title, safe_result)
            return
        async with self._lock:
            self._task_cache.setdefault(thread_id, {})[cache_key] = copy.deepcopy(safe_result)

    @staticmethod
    def _save_task_cache_pg(dsn: str, thread_id: str, cache_key: str, phase_title: str | None, result: object) -> None:
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO dynamic_task_cache (thread_id, cache_key, phase_title, result_json) "
                "VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (thread_id, cache_key) DO UPDATE SET phase_title=EXCLUDED.phase_title, result_json=EXCLUDED.result_json",
                (thread_id, cache_key, phase_title, Jsonb(result)),
            )

    async def link_interrupt(self, interrupt_id: str, run_id: str, *, langgraph_interrupt_id: str | None, approval_kind: str) -> None:
        """Record optional interrupt correlation in `dynamic_interrupt_meta`."""
        if self._pg and self._dsn:
            dsn = self._dsn
            await asyncio.to_thread(self._link_interrupt_pg, dsn, interrupt_id, run_id, langgraph_interrupt_id, approval_kind)
            return
        async with self._lock:
            self._interrupt_meta[interrupt_id] = {
                "interrupt_id": interrupt_id,
                "run_id": run_id,
                "langgraph_interrupt_id": langgraph_interrupt_id,
                "approval_kind": approval_kind,
            }

    @staticmethod
    def _link_interrupt_pg(dsn: str, interrupt_id: str, run_id: str, lg_id: str | None, kind: str) -> None:
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO dynamic_interrupt_meta (interrupt_id, run_id, langgraph_interrupt_id, approval_kind) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (interrupt_id) DO NOTHING",
                (interrupt_id, run_id, lg_id, kind),
            )
