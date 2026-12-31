"""Draft validation, payload parsing, and summary helpers for the agent registry."""

from __future__ import annotations

import asyncio
import copy
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, LiteralString, NoReturn, cast

import psycopg
from fastapi import HTTPException
from psycopg.types.json import Jsonb

from workflow_platform.platform.delegation import check_subagent_topology
from workflow_platform.platform.spec import SpecIssue, check_agent_spec
from workflow_platform.platform.store_base import AgentDraftConflictError, AgentStoreNotFoundError
from workflow_platform.platform.store_memory import InMemoryPlatformStore

if TYPE_CHECKING:
    from collections.abc import Awaitable, Sequence

    from fastapi import Request

    from workflow_platform.platform.bootstrap import AgentPlatformContext
    from workflow_platform.platform.skill_store import SkillStore
    from workflow_platform.platform.spec import AgentSpec, SkillBinding, SubAgentSpec, ToolBinding
    from workflow_platform.platform.store_base import PlatformStore
    from workflow_platform.platform.tool_store import ToolStore

DEFAULT_TARGET_STATUS = "staging"
VALID_TARGET_STATUSES = ("staging", "production")

EVAL_STATUS_FORBIDDEN_DETAIL = "eval_status 只能由内部评测接口写入，普通草稿保存不接受该字段"  # noqa: RUF001 - exact API contract text
EXPECTED_REVISION_DETAIL = "保存草稿必须提供整数 expected_revision"
INACTIVE_STATUSES = frozenset({"offline", "deprecated"})


async def read_json_object(request: Request) -> dict[str, Any]:
    """Read a JSON object body or raise HTTP 400 with a Chinese detail."""
    try:
        payload: object = await request.json()
    except ValueError:
        payload = None
    if payload is None and int(request.headers.get("content-length") or "0") == 0:
        return {}
    if not isinstance(payload, dict):
        msg = "请求体必须为 JSON 对象"
        raise HTTPException(status_code=400, detail=msg)
    return {str(key): value for key, value in payload.items()}


def extract_spec_payload(body: Mapping[str, Any]) -> dict[str, Any]:
    """Extract spec fields from wrapped `{spec: {...}}` or flat request bodies."""
    if "spec" in body and body["spec"] is not None and not isinstance(body["spec"], dict):
        raise_spec_not_mapping()
    if isinstance(body.get("spec"), dict):
        return dict(body["spec"])
    return {key: value for key, value in body.items() if key not in ("expected_revision", "updated_by")}


def raise_spec_not_mapping() -> None:
    """Raise HTTP 400 for a non-object `spec` field."""
    msg = "spec 必须为 JSON 对象"
    raise HTTPException(status_code=400, detail=msg)


def reject_eval_status(spec_payload: Mapping[str, Any]) -> None:
    """Reject non-null `eval_status` on public draft write endpoints."""
    if spec_payload.get("eval_status") is not None:
        msg = EVAL_STATUS_FORBIDDEN_DETAIL
        raise HTTPException(status_code=400, detail=msg)


def validate_spec_or_422(spec_payload: Mapping[str, Any]) -> AgentSpec:
    """Validate an `AgentSpec` payload or raise HTTP 422 with structured issues."""
    spec, issues = check_agent_spec(spec_payload)
    if spec is None:
        detail = {"message_zh": "智能体配置校验失败", "issues": issues}
        raise HTTPException(status_code=422, detail=detail)
    return spec


def require_expected_revision(body: Mapping[str, Any]) -> int:
    """Extract integer `expected_revision` or raise HTTP 400."""
    value = body.get("expected_revision")
    if isinstance(value, bool) or not isinstance(value, int):
        msg = EXPECTED_REVISION_DETAIL
        raise HTTPException(status_code=400, detail=msg)
    return value


def validate_for_agent_id(body: Mapping[str, Any], agent_id: str) -> dict[str, Any]:
    """Validate a pure-check spec payload and return `{valid, issues}` without 4xx."""
    raw_spec = extract_spec_payload(body)
    issues: list[SpecIssue] = []
    if raw_spec.get("eval_status") is not None:
        issues.append(SpecIssue(field="eval_status", message_zh=EVAL_STATUS_FORBIDDEN_DETAIL, code="eval_status_forbidden"))
    clean_payload = {key: value for key, value in raw_spec.items() if key != "eval_status"}
    if not clean_payload.get("agent_id"):
        clean_payload["agent_id"] = agent_id
    spec, spec_issues = check_agent_spec(clean_payload)
    _ = spec
    merged = [*issues, *spec_issues]
    return {"valid": not merged, "issues": merged}


async def check_asset_references(ctx: AgentPlatformContext, spec: AgentSpec) -> list[SpecIssue]:
    """Check that every pinned tool and skill version in `spec` exists in immutable stores."""
    from workflow_platform.platform.skill_store import get_skill_store  # noqa: PLC0415
    from workflow_platform.platform.tool_store import get_tool_store  # noqa: PLC0415

    tool_store = get_tool_store(ctx)
    skill_store = get_skill_store(ctx)
    issues: list[SpecIssue] = []
    for binding in spec.tools:
        found = await tool_store.get_tool_version(binding.tool_id, binding.tool_version)
        if found is None:
            issues.append(
                SpecIssue(
                    field=f"tools.{binding.tool_id}",
                    message_zh=f"工具 {binding.tool_id} 的版本 v{binding.tool_version} 不存在, 无法绑定",
                    code="tool_not_found",
                )
            )
    for sb in spec.skills:
        found_skill = await skill_store.get_version(sb.skill_id, sb.skill_version)
        if found_skill is None:
            issues.append(
                SpecIssue(
                    field=f"skills.{sb.skill_id}",
                    message_zh=f"技能包 {sb.skill_id} 的版本 v{sb.skill_version} 不存在, 无法绑定",
                    code="skill_not_found",
                )
            )
    sub_checks = _subagent_pin_coroutines(tool_store, skill_store, spec.subagents)
    if sub_checks:
        sub_results = await asyncio.gather(*(item[1] for item in sub_checks))
        issues.extend(item[0] for item, found in zip(sub_checks, sub_results, strict=True) if found is None)
    issues.extend(await check_subagent_topology(ctx, spec))
    return issues


def _subagent_pin_coroutines(
    tool_store: ToolStore,
    skill_store: SkillStore,
    subagents: Sequence[SubAgentSpec],
) -> list[tuple[SpecIssue, Awaitable[object]]]:
    items: list[tuple[SpecIssue, Awaitable[object]]] = []
    for sub in subagents:
        label = sub.name or sub.alias_name or sub.ref_agent_id or "sub"
        items.extend(_sub_tool_item(label, b, tool_store) for b in (sub.tools or []))
        items.extend(_sub_skill_item(label, sb, skill_store) for sb in (sub.skills or []))
    return items


def _sub_tool_item(label: str, b: ToolBinding, tool_store: ToolStore) -> tuple[SpecIssue, Awaitable[object]]:
    issue = SpecIssue(
        field=f"subagents.{label}.tools.{b.tool_id}",
        message_zh=f"成员 {label} 引用的工具 {b.tool_id} 版本 v{b.tool_version} 不存在, 无法绑定",
        code="tool_not_found",
    )
    return issue, tool_store.get_tool_version(b.tool_id, b.tool_version)


def _sub_skill_item(label: str, sb: SkillBinding, skill_store: SkillStore) -> tuple[SpecIssue, Awaitable[object]]:
    issue = SpecIssue(
        field=f"subagents.{label}.skills.{sb.skill_id}",
        message_zh=f"成员 {label} 引用的技能包 {sb.skill_id} 版本 v{sb.skill_version} 不存在, 无法绑定",
        code="skill_not_found",
    )
    return issue, skill_store.get_version(sb.skill_id, sb.skill_version)


def conflict_message(expected_revision: int, current_revision: int | None) -> str:
    """Build the Chinese optimistic-lock conflict message."""
    if current_revision is None:
        return "草稿已被他人修改，请刷新后合并修改"  # noqa: RUF001 - Chinese UI message
    return f"草稿已被他人修改（当前 revision={current_revision}，期望 revision={expected_revision}），请刷新后合并修改"  # noqa: RUF001


def translate_store_error(exc: Exception, *, agent_id: str) -> NoReturn:
    """Convert platform store exceptions into Chinese HTTP 404/409 responses."""
    if isinstance(exc, AgentStoreNotFoundError):
        msg = f"智能体草稿不存在 (agent_id={agent_id})"
        raise HTTPException(status_code=404, detail=msg) from exc
    if isinstance(exc, AgentDraftConflictError):
        detail = str(exc) or f"智能体草稿冲突 (agent_id={agent_id}), 请刷新后重试"
        raise HTTPException(status_code=409, detail=detail) from exc
    raise exc


def latest_published_row(versions: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Pick the newest non-deprecated, non-offline version row from descending rows."""
    for row in versions:
        if not row.get("deprecated") and row.get("status") not in INACTIVE_STATUSES:
            return dict(row)
    return dict(versions[0]) if versions else None


def _spec_of(row: Mapping[str, Any] | None) -> dict[str, Any]:
    if row is None or not isinstance(row.get("spec"), Mapping):
        return {}
    return {str(key): value for key, value in row["spec"].items()}


def build_summary(agent_id: str, draft: Mapping[str, Any] | None, version_row: Mapping[str, Any] | None) -> dict[str, Any]:
    """Build a merged `AgentSummary`-compatible dictionary for one agent."""
    spec = _spec_of(draft) if draft is not None else _spec_of(version_row)
    business_owner = str(spec.get("business_owner") or "")
    tech_owner = str(spec.get("tech_owner") or "")
    status = str(version_row.get("status") or "staging") if version_row is not None else "draft"
    if version_row is not None and (version_row.get("deprecated") or status in INACTIVE_STATUSES):
        status = "offline"
    return {
        "agent_id": agent_id,
        "title": str(spec.get("title") or agent_id),
        "domain": str(spec.get("domain") or ""),
        "status": status,
        "risk_level": str(spec.get("risk_level") or "low"),
        "model": str(spec.get("model") or ""),
        "business_owner": business_owner,
        "tech_owner": tech_owner,
        "owner": business_owner or tech_owner or "",
        "draft_revision": int(draft["revision"]) if draft is not None and draft.get("revision") is not None else None,
        "latest_version": int(version_row["version"]) if version_row is not None and version_row.get("version") is not None else None,
        "has_draft": draft is not None,
        "tool_count": len(spec.get("tools") or []),
        "skill_count": len(spec.get("skills") or []),
        "subagent_count": len(spec.get("subagents") or []),
    }


async def published_agent_ids(store: PlatformStore) -> set[str]:
    """Collect distinct `agent_id` values from runtime assistant projections."""
    rows = await store.list_runtime_assistants()
    found: set[str] = set()
    for row in rows:
        config = row.get("config")
        candidate = config.get("agent_id") if isinstance(config, Mapping) else None
        if isinstance(candidate, str) and candidate:
            found.add(candidate)
    return found


def _query_pg_version_agent_ids(dsn: str) -> set[str]:
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        rows = conn.execute("SELECT DISTINCT agent_id FROM agent_versions").fetchall()
    return {str(r[0]) for r in rows}


async def all_version_agent_ids(store: PlatformStore, pg_dsn: str | None = None) -> set[str]:
    """Collect distinct `agent_id`s present in `agent_versions` even without projections."""
    if isinstance(store, InMemoryPlatformStore):
        return {str(aid) for (aid, _ver) in store._versions}  # same-package internal index read
    if pg_dsn:
        return await asyncio.to_thread(_query_pg_version_agent_ids, pg_dsn)
    return set()


async def collect_summaries(store: PlatformStore, *, limit: int = 200, pg_dsn: str | None = None) -> list[dict[str, Any]]:
    """Merge drafts and published versions into a stable `agent_id`-sorted summary list."""
    drafts = await store.list_drafts()
    draft_map = {str(row["agent_id"]): row for row in drafts}
    pub_ids = await published_agent_ids(store)
    version_ids = await all_version_agent_ids(store, pg_dsn)
    all_ids = sorted(set(draft_map) | pub_ids | version_ids)[: max(limit, 0)]
    version_lists = await asyncio.gather(*(store.list_agent_versions(aid, include_deprecated=True) for aid in all_ids))
    return [build_summary(aid, draft_map.get(aid), latest_published_row(versions)) for aid, versions in zip(all_ids, version_lists, strict=True)]


async def build_agent_detail(store: PlatformStore, agent_id: str) -> dict[str, Any] | None:
    """Build merged agent detail or return `None` when neither draft nor version exists."""
    draft = await store.get_draft(agent_id)
    versions = await store.list_agent_versions(agent_id, include_deprecated=True)
    latest = latest_published_row(versions)
    if draft is None and latest is None:
        return None
    summary = build_summary(agent_id, draft, latest)
    spec = _spec_of(draft) if draft is not None else _spec_of(latest)
    draft_out = {**draft, "status": "draft"} if draft is not None else None
    return {**summary, "spec": spec, "draft": draft_out, "latest_version_info": latest}


PA_ROW_COLUMNS: tuple[str, ...] = (
    "publish_approval_id",
    "agent_id",
    "base_revision",
    "target_status",
    "spec",
    "spec_sha256",
    "change_note",
    "approver_comment",
    "status",
    "request_id",
    "lease_until",
    "version",
    "requested_by",
    "resolved_by",
    "created_at",
    "resolved_at",
)
_PA_COL_LIST = ", ".join(PA_ROW_COLUMNS)
_PA_UPDATE_SQL: dict[str, str] = {
    "status": "status=%s",
    "request_id": "request_id=%s",
    "lease_until": "lease_until=%s",
    "version": "version=%s",
    "resolved_by": "resolved_by=%s",
    "resolved_at": "resolved_at=%s",
    "approver_comment": "approver_comment=%s",
}
_PA_DATETIME_FIELDS = frozenset({"lease_until", "resolved_at"})
_PA_GUARD = threading.RLock()


def _pa_serialize(row: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in row.items():
        out[key] = value.isoformat() if isinstance(value, datetime) else copy.deepcopy(value)
    return out


def _pa_tuple_to_row(values: tuple[Any, ...] | None) -> dict[str, Any] | None:
    if values is None:
        return None
    return _pa_serialize(dict(zip(PA_ROW_COLUMNS, values, strict=True)))


def _pg_dt(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def _memory_pa_store(ctx: AgentPlatformContext) -> dict[str, dict[str, Any]]:
    store = ctx.extras.get("publish_approvals_rows")
    if not isinstance(store, dict):
        store = {}
        ctx.extras["publish_approvals_rows"] = store
    return cast("dict[str, dict[str, Any]]", store)


def get_publish_approval_lock(ctx: AgentPlatformContext) -> asyncio.Lock:
    """Return the context-level async lock serializing publish approval decisions."""
    lock = ctx.extras.get("publish_approval_lock")
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        ctx.extras["publish_approval_lock"] = lock
    return lock


def _pg_insert_pa_sync(dsn: str, row: dict[str, Any]) -> None:
    sql = (
        "INSERT INTO agent_publish_approvals (publish_approval_id, agent_id, base_revision, target_status, spec, spec_sha256, "
        "change_note, approver_comment, status, request_id, lease_until, version, requested_by, resolved_by, created_at, resolved_at) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
    )
    params = tuple(
        Jsonb(row[col]) if col == "spec" else (_pg_dt(row[col]) if col in _PA_DATETIME_FIELDS or col == "created_at" else row.get(col))
        for col in PA_ROW_COLUMNS
    )
    with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute(cast("LiteralString", sql), params)


def _pg_get_pa_sync(dsn: str, pa_id: str) -> dict[str, Any] | None:
    sql = (
        "SELECT publish_approval_id, agent_id, base_revision, target_status, spec, spec_sha256, change_note, approver_comment, "
        "status, request_id, lease_until, version, requested_by, resolved_by, created_at, resolved_at "
        "FROM agent_publish_approvals WHERE publish_approval_id=%s"
    )
    with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute(cast("LiteralString", sql), (pa_id,))
        return _pa_tuple_to_row(cur.fetchone())


def _pg_list_pa_sync(dsn: str, agent_id: str | None, status: str | None) -> list[dict[str, Any]]:
    sql = (
        "SELECT publish_approval_id, agent_id, base_revision, target_status, spec, spec_sha256, change_note, approver_comment, "
        "status, request_id, lease_until, version, requested_by, resolved_by, created_at, resolved_at "
        "FROM agent_publish_approvals WHERE (%s='' OR agent_id=%s) AND (%s='' OR status=%s) ORDER BY created_at DESC, publish_approval_id ASC"
    )
    aid = agent_id or ""
    st = status or ""
    with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute(cast("LiteralString", sql), (aid, aid, st, st))
        rows = list(cur.fetchall())
    out = [_pa_tuple_to_row(tuple(r)) for r in rows]
    return [item for item in out if item is not None]


def _pg_update_pa_sync(dsn: str, pa_id: str, fields: dict[str, Any], expected_status: str | None) -> bool:
    keys = [k for k in fields if k in _PA_UPDATE_SQL]
    if not keys:
        return False
    set_sql = ", ".join(_PA_UPDATE_SQL[k] for k in keys)
    params: list[Any] = []
    for k in keys:
        val = fields[k]
        if k in _PA_DATETIME_FIELDS:
            params.append(_pg_dt(val))
        else:
            params.append(val)
    params.append(pa_id)
    sql = f"UPDATE agent_publish_approvals SET {set_sql} WHERE publish_approval_id=%s"  # noqa: S608 - whitelisted static columns, parameterized values
    if expected_status is not None:
        sql += " AND status=%s"
        params.append(expected_status)
    with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute(cast("LiteralString", sql), tuple(params))
        return cur.rowcount == 1


async def list_publish_approval_rows(
    ctx: AgentPlatformContext,
    *,
    agent_id: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """List publish approval rows filtered by optional `agent_id` and `status` (`all` = no status filter)."""
    st = None if status in (None, "", "all") else status
    if ctx.pg_dsn:
        return await asyncio.to_thread(_pg_list_pa_sync, ctx.pg_dsn, agent_id, st)
    with _PA_GUARD:
        rows = list(_memory_pa_store(ctx).values())
        filtered = [r for r in rows if (agent_id is None or r.get("agent_id") == agent_id) and (st is None or r.get("status") == st)]
        filtered.sort(key=lambda r: (str(r.get("created_at") or ""), str(r.get("publish_approval_id") or "")), reverse=True)
        return [_pa_serialize(r) for r in filtered]


async def get_publish_approval_row(ctx: AgentPlatformContext, pa_id: str) -> dict[str, Any] | None:
    """Fetch one publish approval ticket by id or return `None`."""
    if ctx.pg_dsn:
        return await asyncio.to_thread(_pg_get_pa_sync, ctx.pg_dsn, pa_id)
    with _PA_GUARD:
        row = _memory_pa_store(ctx).get(pa_id)
        return _pa_serialize(row) if row is not None else None


async def insert_publish_approval_row(ctx: AgentPlatformContext, row: Mapping[str, Any]) -> dict[str, Any]:
    """Insert a new publish approval row (spec deep-copied and frozen)."""
    normalized = {col: row.get(col) for col in PA_ROW_COLUMNS}
    normalized["spec"] = copy.deepcopy(dict(row["spec"])) if isinstance(row.get("spec"), Mapping) else {}
    normalized["created_at"] = row.get("created_at") or datetime.now(UTC).isoformat()
    if ctx.pg_dsn:
        await asyncio.to_thread(_pg_insert_pa_sync, ctx.pg_dsn, normalized)
    else:
        _memory_pa_store(ctx)[str(normalized["publish_approval_id"])] = copy.deepcopy(normalized)
    return _pa_serialize(normalized)


async def update_publish_approval_row(
    ctx: AgentPlatformContext,
    pa_id: str,
    fields: Mapping[str, Any],
    *,
    expected_status: str | None = None,
) -> bool:
    """Conditionally update whitelisted mutable fields on a publish approval row."""
    clean = {str(k): v for k, v in fields.items() if str(k) in _PA_UPDATE_SQL}
    if not clean:
        return False
    if ctx.pg_dsn:
        try:
            return await asyncio.to_thread(_pg_update_pa_sync, ctx.pg_dsn, pa_id, clean, expected_status)
        except psycopg.errors.UniqueViolation as exc:
            msg = "request_id 已被其他发布审批记录使用, 请更换 request_id"
            raise HTTPException(status_code=409, detail=msg) from exc
    store = _memory_pa_store(ctx)
    row = store.get(pa_id)
    if row is None or (expected_status is not None and row.get("status") != expected_status):
        return False
    for key, value in clean.items():
        if key == "request_id" and value is not None:
            for other_id, other in store.items():
                if other_id != pa_id and other.get("request_id") == value:
                    msg = "request_id 已被其他发布审批记录使用, 请更换 request_id"
                    raise HTTPException(status_code=409, detail=msg)
    row.update(copy.deepcopy(clean))
    return True
