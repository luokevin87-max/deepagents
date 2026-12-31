# ruff: noqa: RUF001 - Chinese publish and approval messages contain full-width punctuation.
"""Publish runtime helpers: version reservation/projection and publish-approval row storage."""

from __future__ import annotations

import asyncio
import copy
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import psycopg
import yaml
from fastapi import HTTPException
from psycopg.types.json import Jsonb

from workflow_platform.platform.registry_git import LocalGitRegistry
from workflow_platform.platform.registry_validate import DEFAULT_GRAPH_FACTORY_ID
from workflow_platform.platform.spec import AgentSpec, spec_sha256
from workflow_platform.platform.store_schema import row_to_dict

if TYPE_CHECKING:
    from collections.abc import Mapping

    from workflow_platform.platform.bootstrap import AgentPlatformContext
    from workflow_platform.platform.store_base import PlatformStore
    from workflow_platform.platform.store_memory import InMemoryPlatformStore


def _pg_reap_lease_sync(dsn: str, pa_id: str) -> None:
    with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE agent_publish_approvals SET status='pending', lease_until=NULL, request_id=NULL "
            "WHERE status='approving' AND lease_until IS NOT NULL AND lease_until < now() AND (%s='' OR publish_approval_id=%s)",
            (pa_id, pa_id),
        )


async def reap_publish_approval_lease(ctx: AgentPlatformContext, pa_id: str | None) -> None:
    """Atomically reset expired `approving` publish tickets (lease_until < now) back to `pending`."""
    if ctx.pg_dsn:
        await asyncio.to_thread(_pg_reap_lease_sync, ctx.pg_dsn, pa_id or "")
        return
    now_utc = datetime.now(UTC)
    with _REAP_GUARD:
        rows_map = ctx.extras.get("publish_approvals_rows")
        if not isinstance(rows_map, dict):
            return
        for row in list(rows_map.values()):
            if row.get("status") != "approving":
                continue
            raw_lease = row.get("lease_until")
            try:
                lease_dt = datetime.fromisoformat(str(raw_lease)) if raw_lease else None
            except ValueError:
                lease_dt = None
            if lease_dt is not None and lease_dt.tzinfo is None:
                lease_dt = lease_dt.replace(tzinfo=UTC)
            if lease_dt is None or lease_dt < now_utc:
                row.update({"status": "pending", "lease_until": None, "request_id": None})


# ---------------------------------------------------------------------------
# Version reservation, status transition, Git commit, backfill, and projection.
# ---------------------------------------------------------------------------

_VERSION_COLS = (
    "agent_id",
    "version",
    "spec",
    "spec_sha256",
    "status",
    "owner",
    "risk_level",
    "change_note",
    "published_by",
    "yaml_commit_sha",
    "deprecated",
    "created_at",
)
_MEM_PUBLISH_GUARD = threading.RLock()
_REAP_GUARD = threading.RLock()


@dataclass
class _Reservation:
    row: dict[str, Any]
    is_new: bool
    status_changed: bool
    needs_git: bool


def _version_transition_target(row: Mapping[str, Any], target_status: str) -> bool:
    """Return whether an existing sha-identical row needs a status transition (M1)."""
    cur_status = str(row.get("status") or "")
    inactive = bool(row.get("deprecated")) or cur_status in ("offline", "deprecated")
    if not inactive and cur_status == target_status:
        return False
    if target_status == "staging" and cur_status == "production" and not inactive:
        msg = "该配置版本已发布到生产环境，不能降级回灰度；如需调整请修改草稿生成新版本"
        raise HTTPException(status_code=409, detail=msg)
    return True


def _pg_reserve_sync(
    dsn: str,
    *,
    agent_id: str,
    spec_dict: dict[str, Any],
    sha: str,
    target_status: str,
    change_note: str,
    owner: str,
    risk_level: str,
    published_by: str,
) -> _Reservation:
    with psycopg.connect(dsn, connect_timeout=10) as conn, conn.transaction(), conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"agent_platform_publish:{agent_id}",))
        cur.execute(
            "SELECT agent_id, version, spec, spec_sha256, status, owner, risk_level, "
            "change_note, published_by, yaml_commit_sha, deprecated, created_at "
            "FROM agent_versions WHERE agent_id=%s",
            (agent_id,),
        )
        rows = [row_to_dict("agent_versions", tuple(r)) for r in cur.fetchall()]
        existing_rows = [r for r in rows if r is not None]
        existing = next((r for r in existing_rows if r.get("spec_sha256") == sha), None)
        if existing is not None:
            changed = _version_transition_target(existing, target_status)
            if changed:
                cur.execute(
                    "UPDATE agent_versions SET status=%s, deprecated=false WHERE agent_id=%s AND version=%s",
                    (target_status, agent_id, int(existing["version"])),
                )
                existing["status"] = target_status
                existing["deprecated"] = False
            return _Reservation(
                row=existing,
                is_new=False,
                status_changed=changed,
                needs_git=not str(existing.get("yaml_commit_sha") or ""),
            )
        next_ver = max([int(r["version"]) for r in existing_rows] + [0]) + 1
        cur.execute(
            "INSERT INTO agent_versions (agent_id, version, spec, spec_sha256, status, owner, risk_level, "
            "change_note, published_by, yaml_commit_sha, deprecated, created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'',false,now()) "
            "RETURNING agent_id, version, spec, spec_sha256, status, owner, risk_level, "
            "change_note, published_by, yaml_commit_sha, deprecated, created_at",
            (agent_id, next_ver, Jsonb(spec_dict), sha, target_status, owner, risk_level, change_note, published_by),
        )
        inserted = row_to_dict("agent_versions", tuple(cur.fetchone() or ()))
        if inserted is None:
            msg = "发布版本预留失败，未返回插入行"
            raise RuntimeError(msg)
        return _Reservation(row=inserted, is_new=True, status_changed=True, needs_git=True)


def _pg_backfill_commit_sync(dsn: str, agent_id: str, version: int, sha: str) -> None:
    with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE agent_versions SET yaml_commit_sha=%s WHERE agent_id=%s AND version=%s",
            (sha, agent_id, version),
        )


def _pg_compensate_delete_sync(dsn: str, agent_id: str, version: int) -> None:
    with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute(
            "DELETE FROM agent_versions WHERE agent_id=%s AND version=%s AND yaml_commit_sha=''",
            (agent_id, version),
        )


def _mem_reserve_sync(
    store: InMemoryPlatformStore, *, spec: AgentSpec, spec_dict: dict[str, Any], target_status: str, change_note: str, published_by: str
) -> _Reservation:
    agent_id = spec.agent_id
    sha = spec_sha256(spec)
    with _MEM_PUBLISH_GUARD:
        versions = store._versions
        agent_rows = [r for (aid, _v), r in versions.items() if aid == agent_id]
        existing = next((r for r in agent_rows if r.get("spec_sha256") == sha), None)
        now_iso = datetime.now(UTC).isoformat()
        if existing is not None:
            changed = _version_transition_target(existing, target_status)
            if changed:
                existing["status"] = target_status
                existing["deprecated"] = False
            return _Reservation(
                row=copy.deepcopy(existing),
                is_new=False,
                status_changed=changed,
                needs_git=not str(existing.get("yaml_commit_sha") or ""),
            )
        next_ver = max([int(k[1]) for k in versions if k[0] == agent_id] + [0]) + 1
        row = {
            "agent_id": agent_id,
            "version": next_ver,
            "spec": copy.deepcopy(spec_dict),
            "spec_sha256": sha,
            "status": target_status,
            "owner": str(spec.business_owner or spec.tech_owner or ""),
            "risk_level": spec.risk_level,
            "change_note": change_note,
            "published_by": published_by,
            "yaml_commit_sha": "",
            "deprecated": False,
            "created_at": now_iso,
        }
        versions[(agent_id, next_ver)] = row
        return _Reservation(row=copy.deepcopy(row), is_new=True, status_changed=True, needs_git=True)


def _mem_backfill_or_compensate_sync(store: InMemoryPlatformStore, agent_id: str, version: int, commit_sha: str | None) -> None:
    with _MEM_PUBLISH_GUARD:
        key = (agent_id, version)
        row = store._versions.get(key)
        if row is None:
            return
        if commit_sha is None:
            if not str(row.get("yaml_commit_sha") or ""):
                store._versions.pop(key, None)
        else:
            row["yaml_commit_sha"] = commit_sha


def _published_payload(*, row: Mapping[str, Any], idempotent: bool) -> dict[str, Any]:
    agent_id = str(row["agent_id"])
    version = int(row["version"])
    status = str(row.get("status") or "staging")
    commit_sha = str(row.get("yaml_commit_sha") or "")
    return {
        "published": True,
        "all_passed": True,
        "pending_approval": False,
        "agent_id": agent_id,
        "version": version,
        "version_number": version,
        "status": status,
        "target_status": status,
        "spec_sha256": str(row.get("spec_sha256") or ""),
        "yaml_commit_sha": commit_sha,
        "commit_sha": commit_sha,
        "assistant_id": f"asst_{agent_id}",
        "idempotent": idempotent,
    }


async def _reserve_version(
    ctx: AgentPlatformContext,
    store: PlatformStore,
    *,
    spec: AgentSpec,
    spec_dict: dict[str, Any],
    target_status: str,
    change_note: str,
    published_by: str,
) -> _Reservation:
    sha = spec_sha256(spec)
    owner = str(spec.business_owner or spec.tech_owner or "")
    if ctx.pg_dsn:
        return await asyncio.to_thread(
            _pg_reserve_sync,
            ctx.pg_dsn,
            agent_id=spec.agent_id,
            spec_dict=spec_dict,
            sha=sha,
            target_status=target_status,
            change_note=change_note,
            owner=owner,
            risk_level=spec.risk_level,
            published_by=published_by,
        )
    if isinstance(getattr(store, "_versions", None), dict):
        return _mem_reserve_sync(
            cast("InMemoryPlatformStore", store),
            spec=spec,
            spec_dict=spec_dict,
            target_status=target_status,
            change_note=change_note,
            published_by=published_by,
        )
    async with _fallback_publish_lock(ctx):
        existing = await store.list_agent_versions(spec.agent_id, include_deprecated=True)
        same = next((r for r in existing if r.get("spec_sha256") == spec_sha256(spec)), None)
        if same is not None:
            changed = _version_transition_target(same, target_status)
            if changed:
                same = await store.update_agent_version_status(spec.agent_id, int(same["version"]), target_status)
            return _Reservation(row=same, is_new=False, status_changed=changed, needs_git=not str(same.get("yaml_commit_sha") or ""))
        nxt = max([int(r["version"]) for r in existing] + [0]) + 1
        row = await store.insert_agent_version(
            agent_id=spec.agent_id,
            version=nxt,
            spec=spec_dict,
            status=target_status,
            owner=owner,
            risk_level=spec.risk_level,
            change_note=change_note,
            published_by=published_by,
            yaml_commit_sha="",
        )
        return _Reservation(row=row, is_new=True, status_changed=True, needs_git=True)


async def _commit_git_step(
    git_registry: LocalGitRegistry,
    spec: AgentSpec,
    spec_dict: dict[str, Any],
    row: Mapping[str, Any],
    sha: str,
    target_status: str,
) -> str:
    agent_yaml = yaml.safe_dump(
        {
            "agent_id": spec.agent_id,
            "version": int(row["version"]),
            "status": target_status,
            "title": spec.title,
            "business_owner": spec.business_owner,
            "tech_owner": spec.tech_owner,
            "risk_level": spec.risk_level,
            "model": spec.model,
            "spec_sha256": sha,
        },
        sort_keys=False,
        allow_unicode=True,
    )
    config_yaml = yaml.safe_dump(spec_dict, sort_keys=False, allow_unicode=True)
    return await git_registry.commit_agent_version(spec.agent_id, int(row["version"]), agent_yaml=agent_yaml, config_yaml=config_yaml)


async def publish_now(
    ctx: AgentPlatformContext,
    *,
    spec: AgentSpec,
    target_status: str,
    change_note: str,
    published_by: str,
) -> dict[str, Any]:
    """Reserve version in DB atomically, commit immutable Git YAML, backfill SHA, and project.

    M1: identical `spec_sha256` with same target status is a pure idempotent replay; staging to
    production transitions only status/deprecated fields (never mutating `spec`); production to
    staging is rejected with 409; offline/deprecated rows are reactivated in place.
    M3: PG reservation holds `pg_advisory_xact_lock` per agent_id so concurrent instances get
    distinct versions without Git path collisions; Git failure deletes uncommitted reservation.
    """
    if target_status not in ("staging", "production"):
        msg = f"发布目标环境仅支持 staging 或 production: {target_status}"
        raise HTTPException(status_code=400, detail=msg)
    store = ctx.relational
    if store is None:
        msg = "智能体平台关系存储尚未初始化"
        raise HTTPException(status_code=503, detail=msg)
    spec_dict = spec.model_dump(mode="json")
    sha = spec_sha256(spec)
    res = await _reserve_version(
        ctx,
        store,
        spec=spec,
        spec_dict=spec_dict,
        target_status=target_status,
        change_note=change_note,
        published_by=published_by,
    )

    commit_sha = str(res.row.get("yaml_commit_sha") or "")
    git_registry = ctx.extras.get("git_registry")
    git_enabled = bool(ctx.extras.get("git_carrier_enabled")) and isinstance(git_registry, LocalGitRegistry)

    if (res.is_new or res.needs_git) and git_enabled and isinstance(git_registry, LocalGitRegistry):
        try:
            commit_sha = await _commit_git_step(git_registry, spec, spec_dict, res.row, sha, target_status)
        except BaseException as exc:
            if res.is_new:
                await _compensate_uncommitted(ctx, store, spec.agent_id, int(res.row["version"]))
            if isinstance(exc, asyncio.CancelledError):
                raise
            if isinstance(exc, HTTPException):
                raise
            msg = f"Git 载体写入失败，本次发布未落库生效：{str(exc)[:200]}"
            raise HTTPException(status_code=502, detail=msg) from exc
        await _backfill_sha(ctx, store, spec.agent_id, int(res.row["version"]), commit_sha)
        res.row["yaml_commit_sha"] = commit_sha

    await store.upsert_runtime_assistant(
        assistant_id=f"asst_{spec.agent_id}",
        graph_id=DEFAULT_GRAPH_FACTORY_ID,
        config={"agent_id": spec.agent_id, "agent_version": int(res.row["version"])},
    )
    return _published_payload(row=res.row, idempotent=not res.is_new and not res.status_changed)


async def _compensate_uncommitted(ctx: AgentPlatformContext, store: PlatformStore, agent_id: str, version: int) -> None:
    if ctx.pg_dsn:
        await asyncio.shield(asyncio.to_thread(_pg_compensate_delete_sync, ctx.pg_dsn, agent_id, version))
    elif isinstance(getattr(store, "_versions", None), dict):
        _mem_backfill_or_compensate_sync(cast("InMemoryPlatformStore", store), agent_id, version, None)


async def _backfill_sha(ctx: AgentPlatformContext, store: PlatformStore, agent_id: str, version: int, commit_sha: str) -> None:
    if ctx.pg_dsn:
        await asyncio.to_thread(_pg_backfill_commit_sync, ctx.pg_dsn, agent_id, version, commit_sha)
    elif isinstance(getattr(store, "_versions", None), dict):
        _mem_backfill_or_compensate_sync(cast("InMemoryPlatformStore", store), agent_id, version, commit_sha)


def _fallback_publish_lock(ctx: AgentPlatformContext) -> asyncio.Lock:
    lock = ctx.extras.get("publish_fallback_lock")
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        ctx.extras["publish_fallback_lock"] = lock
    return lock
