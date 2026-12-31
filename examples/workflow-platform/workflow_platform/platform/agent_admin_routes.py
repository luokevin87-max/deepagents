"""Agent registry administration routes (drafts, listing, validation, publish hooks)."""

from __future__ import annotations

import hmac
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from fastapi import APIRouter, HTTPException, Request

from workflow_platform.platform.agent_registry_store import evaluate_and_publish, get_agent_registry_store
from workflow_platform.platform.agent_version_status import ALLOWED_STATUS_TARGETS, apply_version_status_change
from workflow_platform.platform.registry_bootstrap import resolve_internal_eval_token
from workflow_platform.platform.registry_helpers import (
    build_agent_detail,
    check_asset_references,
    extract_spec_payload,
    list_publish_approval_rows,
    read_json_object,
    reject_eval_status,
    require_expected_revision,
    translate_store_error,
    validate_for_agent_id,
    validate_spec_or_422,
)
from workflow_platform.platform.spec import check_agent_spec
from workflow_platform.platform.store_base import AgentDraftConflictError, AgentStoreNotFoundError
from workflow_platform.server.permissions import require_permission, resolve_request_context

if TYPE_CHECKING:
    from workflow_platform.platform.bootstrap import AgentPlatformContext

_BEARER_PARTS = 2
_ALLOWED_VERSION_STATUSES = ALLOWED_STATUS_TARGETS

router = APIRouter(prefix="/api/v1/agents", tags=["agent-admin"])


def _platform_ctx(request: Request) -> AgentPlatformContext:
    ctx = getattr(request.app.state, "agent_platform", None)
    if ctx is None or getattr(ctx, "relational", None) is None:
        msg = "智能体平台存储尚未初始化"
        raise HTTPException(status_code=503, detail=msg)
    return cast("AgentPlatformContext", ctx)


def _draft_spec_for_update(body: dict[str, Any], agent_id: str) -> dict[str, Any]:
    raw_spec = body.get("spec")
    if not isinstance(raw_spec, dict):
        msg = "保存草稿必须提供对象形式的 spec"
        raise HTTPException(status_code=400, detail=msg)
    candidate = dict(raw_spec)
    if candidate.get("agent_id") is not None and candidate["agent_id"] != agent_id:
        msg = f"路径 agent_id ({agent_id}) 与 spec.agent_id ({candidate['agent_id']}) 不一致"
        raise HTTPException(status_code=400, detail=msg)
    candidate["agent_id"] = agent_id
    return candidate


@router.post("")
async def create_agent(request: Request) -> dict[str, Any]:
    """Create a revision-1 draft (`{spec}` or flat body) -> `{agent_id, revision, spec, spec_sha256, status}`."""
    req_ctx = require_permission(request, "edit")
    body = await read_json_object(request)
    raw_spec = extract_spec_payload(body)
    reject_eval_status(raw_spec)
    spec = validate_spec_or_422(raw_spec)
    ctx = _platform_ctx(request)
    ref_issues = await check_asset_references(ctx, spec)
    if ref_issues:
        detail = {"message_zh": "工具或技能引用校验未通过", "issues": ref_issues}
        raise HTTPException(status_code=422, detail=detail)
    registry = get_agent_registry_store(ctx)
    try:
        return await registry.create_draft(agent_id=spec.agent_id, spec=spec.model_dump(mode="json"), updated_by=req_ctx.user_id)
    except (AgentDraftConflictError, AgentStoreNotFoundError) as exc:
        translate_store_error(exc, agent_id=spec.agent_id)


@router.get("")
async def list_agents(request: Request) -> dict[str, Any]:
    """List merged draft and published summaries (`{agents: [AgentSummary, ...]}`)."""
    resolve_request_context(request)
    registry = get_agent_registry_store(_platform_ctx(request))
    return {"agents": await registry.list_summaries()}


@router.get("/{agent_id}")
async def get_agent(request: Request, agent_id: str) -> dict[str, Any]:
    """Return merged agent detail `{**summary, spec, draft, latest_version_info}` or 404."""
    resolve_request_context(request)
    store = _platform_ctx(request).relational
    detail = await build_agent_detail(store, agent_id) if store is not None else None
    if detail is None:
        msg = f"智能体不存在 (agent_id={agent_id})"
        raise HTTPException(status_code=404, detail=msg)
    return detail


@router.get("/{agent_id}/draft")
async def get_agent_draft(request: Request, agent_id: str) -> dict[str, Any]:
    """Return the current draft dict or 404 when no draft exists."""
    resolve_request_context(request)
    draft = await get_agent_registry_store(_platform_ctx(request)).get_draft(agent_id)
    if draft is None:
        msg = f"智能体草稿不存在 (agent_id={agent_id})"
        raise HTTPException(status_code=404, detail=msg)
    return draft


@router.put("/{agent_id}/draft")
async def save_agent_draft(request: Request, agent_id: str) -> dict[str, Any]:
    """Save draft with `{spec, expected_revision}`; returns updated draft with `revision` or 409."""
    req_ctx = require_permission(request, "edit")
    body = await read_json_object(request)
    expected_revision = require_expected_revision(body)
    raw_spec = _draft_spec_for_update(body, agent_id)
    reject_eval_status(raw_spec)
    spec = validate_spec_or_422(raw_spec)
    ctx = _platform_ctx(request)
    ref_issues = await check_asset_references(ctx, spec)
    if ref_issues:
        detail = {"message_zh": "工具或技能引用校验未通过", "issues": ref_issues}
        raise HTTPException(status_code=422, detail=detail)
    registry = get_agent_registry_store(ctx)
    try:
        return await registry.save_draft(
            agent_id=agent_id,
            spec=spec.model_dump(mode="json"),
            expected_revision=expected_revision,
            updated_by=req_ctx.user_id,
        )
    except (AgentDraftConflictError, AgentStoreNotFoundError) as exc:
        translate_store_error(exc, agent_id=agent_id)


@router.post("/{agent_id}/validate")
async def validate_agent(request: Request, agent_id: str) -> dict[str, Any]:
    """Spec and asset pin validation returning `{valid: bool, issues: [...]}` with HTTP 200."""
    resolve_request_context(request)
    body = await read_json_object(request)
    result = validate_for_agent_id(body, agent_id)
    raw_spec = extract_spec_payload(body)
    clean_payload = {key: value for key, value in raw_spec.items() if key != "eval_status"}
    if not clean_payload.get("agent_id"):
        clean_payload["agent_id"] = agent_id
    candidate, _spec_issues = check_agent_spec(clean_payload)
    if candidate is not None:
        ref_issues = await check_asset_references(_platform_ctx(request), candidate)
        result["issues"] = [*result["issues"], *ref_issues]
        result["valid"] = not result["issues"]
    return result


@router.post("/{agent_id}/publish")
async def publish_agent(request: Request, agent_id: str) -> dict[str, Any]:
    """Publish an agent draft (direct for eligible low-risk targets, else publish approval ticket)."""
    req_ctx = require_permission(request, "publish")
    body = await read_json_object(request)
    try:
        return await evaluate_and_publish(_platform_ctx(request), agent_id=agent_id, body=body, user_id=req_ctx.user_id)
    except (AgentDraftConflictError, AgentStoreNotFoundError) as exc:
        translate_store_error(exc, agent_id=agent_id)


@router.get("/{agent_id}/versions")
async def list_agent_versions(request: Request, agent_id: str) -> dict[str, Any]:
    """List immutable published versions ordered by version DESC (`{versions: [...]}`)."""
    resolve_request_context(request)
    store = _platform_ctx(request).relational
    versions = await store.list_agent_versions(agent_id, include_deprecated=True) if store is not None else []
    ordered = sorted(versions, key=lambda item: int(item["version"]), reverse=True)
    return {"versions": ordered}


@router.get("/{agent_id}/versions/{version}")
async def get_agent_version(request: Request, agent_id: str, version: int) -> dict[str, Any]:
    """Fetch one immutable published version row or 404."""
    resolve_request_context(request)
    store = _platform_ctx(request).relational
    row = await store.get_agent_version(agent_id, version) if store is not None else None
    if row is None:
        msg = f"智能体版本不存在 (agent_id={agent_id}, version={version})"
        raise HTTPException(status_code=404, detail=msg)
    return row


@router.post("/{agent_id}/versions/{version}/status")
async def update_agent_version_status(request: Request, agent_id: str, version: int) -> dict[str, Any]:
    """Switch an immutable version lifecycle status without mutating frozen spec (requires `publish`)."""
    req_ctx = require_permission(request, "publish")
    body = await read_json_object(request)
    raw_status = body.get("status")
    if not isinstance(raw_status, str) or raw_status.strip() not in _ALLOWED_VERSION_STATUSES:
        if isinstance(raw_status, str) and raw_status.strip() == "production":
            msg = "进入生产环境必须通过发布六闸门与发布审批, 禁止通过状态接口直接设为 production"
        elif isinstance(raw_status, str) and raw_status.strip() == "deprecated":
            msg = "废弃 (deprecated) 不可通过本接口设置或恢复, 请重新发布新版本"
        else:
            msg = "版本状态 status 仅支持 offline (下线) 或 staging (从下线恢复为非生产环境)"
        raise HTTPException(status_code=422, detail=msg)
    store = _platform_ctx(request).relational
    if store is None:
        msg = "智能体平台存储尚未初始化"
        raise HTTPException(status_code=503, detail=msg)
    return await apply_version_status_change(
        store,
        agent_id=agent_id,
        version=version,
        target_status=raw_status.strip(),
        req_ctx=req_ctx,
    )


def _extract_internal_token(request: Request) -> str:
    direct = request.headers.get("x-internal-token")
    if direct and direct.strip():
        return direct.strip()
    auth = request.headers.get("authorization") or ""
    parts = auth.strip().split(None, 1)
    if len(parts) >= _BEARER_PARTS and parts[0].lower() == "bearer":
        return parts[1].strip()
    return ""


@router.post("/{agent_id}/internal/eval-status")
async def update_eval_status(request: Request, agent_id: str) -> dict[str, Any]:
    """Internal-token protected evaluation callback writing `eval_status` into the draft spec."""
    ctx = _platform_ctx(request)
    token = _extract_internal_token(request)
    expected = resolve_internal_eval_token(ctx)
    if not token or not expected or not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
        msg = "内部令牌校验失败 (缺少或不匹配 X-Internal-Token)"
        raise HTTPException(status_code=403, detail=msg)
    body = await read_json_object(request)
    raw_result = body.get("result")
    if not isinstance(raw_result, str) or raw_result.strip() not in ("passed", "failed"):
        msg = "result 仅支持 passed 或 failed"
        raise HTTPException(status_code=422, detail=msg)
    raw_at = body.get("at")
    if raw_at is None:
        at = datetime.now(UTC).isoformat()
    elif isinstance(raw_at, str) and raw_at.strip():
        try:
            datetime.fromisoformat(raw_at.strip())
        except ValueError as exc:
            msg = "评测时间 at 必须是合法的 ISO 8601 字符串"
            raise HTTPException(status_code=422, detail=msg) from exc
        at = raw_at.strip()
    else:
        msg = "评测时间 at 必须是合法的 ISO 8601 字符串"
        raise HTTPException(status_code=422, detail=msg)
    store = _platform_ctx(request).relational
    if store is None:
        msg = "智能体平台存储尚未初始化"
        raise HTTPException(status_code=503, detail=msg)
    draft = await store.get_draft(agent_id)
    if draft is None or not isinstance(draft.get("spec"), dict):
        msg = f"智能体草稿不存在 (agent_id={agent_id}), 请先创建草稿"
        raise HTTPException(status_code=404, detail=msg)
    eval_payload = {"result": raw_result.strip(), "at": at, "source": str(body.get("source") or "internal-eval")}
    spec_d = dict(draft["spec"])
    spec_d["eval_status"] = eval_payload
    try:
        saved = await store.save_draft(
            agent_id=agent_id,
            spec=spec_d,
            expected_revision=int(draft["revision"]),
            updated_by="internal-eval",
        )
    except (AgentDraftConflictError, AgentStoreNotFoundError) as exc:
        translate_store_error(exc, agent_id=agent_id)
    return {"ok": True, "agent_id": agent_id, "eval_status": eval_payload, "revision": saved["revision"]}


@router.get("/{agent_id}/publish-approvals")
async def list_publish_approvals(request: Request, agent_id: str, status: str | None = None) -> dict[str, Any]:
    """List publish approval tickets for one agent (`status` optional or `all`)."""
    resolve_request_context(request)
    rows = await list_publish_approval_rows(_platform_ctx(request), agent_id=agent_id, status=status)
    return {"publish_approvals": rows, "approvals": rows}
