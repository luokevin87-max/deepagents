"""Agent registry administration routes (drafts, listing, validation, publish hooks)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from fastapi import APIRouter, HTTPException, Request

from workflow_platform.platform.agent_registry_store import get_agent_registry_store
from workflow_platform.platform.registry_helpers import (
    build_agent_detail,
    check_asset_references,
    extract_spec_payload,
    read_json_object,
    reject_eval_status,
    require_expected_revision,
    translate_store_error,
    validate_for_agent_id,
    validate_spec_or_422,
)
from workflow_platform.platform.route_common import not_implemented
from workflow_platform.platform.spec import check_agent_spec
from workflow_platform.platform.store_base import AgentDraftConflictError, AgentStoreNotFoundError
from workflow_platform.server.permissions import require_permission, resolve_request_context

if TYPE_CHECKING:
    from workflow_platform.platform.bootstrap import AgentPlatformContext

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
    """Reserved: publish agent version."""
    _ = (request, agent_id)
    not_implemented("发布智能体版本")


@router.get("/{agent_id}/versions")
async def list_agent_versions(request: Request, agent_id: str) -> dict[str, Any]:
    """Reserved: list immutable agent versions."""
    _ = (request, agent_id)
    not_implemented("智能体版本列表")


@router.get("/{agent_id}/versions/{version}")
async def get_agent_version(request: Request, agent_id: str, version: int) -> dict[str, Any]:
    """Reserved: fetch immutable agent version."""
    _ = (request, agent_id, version)
    not_implemented("查询智能体版本")


@router.post("/{agent_id}/versions/{version}/status")
async def update_agent_version_status(request: Request, agent_id: str, version: int) -> dict[str, Any]:
    """Reserved: switch version lifecycle status."""
    _ = (request, agent_id, version)
    not_implemented("智能体版本上下线")


@router.post("/{agent_id}/internal/eval-status")
async def update_eval_status(request: Request, agent_id: str) -> dict[str, Any]:
    """Reserved: internal evaluation status callback."""
    _ = (request, agent_id)
    not_implemented("内部评测状态回调")


@router.get("/{agent_id}/publish-approvals")
async def list_publish_approvals(request: Request, agent_id: str) -> dict[str, Any]:
    """Reserved: list publish approvals for an agent."""
    _ = (request, agent_id)
    not_implemented("智能体发布审批列表")
