"""Reserved agent HITL and publish-approval routes (B1/B2 fill handlers in place).

审计归属约定(防双写): POST /api/v1/agent-approvals/{lg_interrupt_id}/decision 是非流式门面,
票 05 实现时必须复用与 SSE resume_decisions 相同的 ChatService 与原子认领方法, 审计由服务层
认领成功后直写 approval.resume, 因此不加入 _RULES. POST /api/v1/agent-publish-approvals/
{publish_approval_id}/decision 的发布成功或驳回审计由票 07 服务层在幂等落版本和记录审批结果时
直写审计库, 也不加入 _RULES, 避免与 POST /agents/{id}/publish 重复计审计.
"""

from __future__ import annotations

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Never, cast
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request

from workflow_platform.platform.agent_registry_store import publish_now
from workflow_platform.platform.chat_service import ChatRunConflictError, ChatService
from workflow_platform.platform.chat_store import ResumeAdmissionError
from workflow_platform.platform.publish_runtime import reap_publish_approval_lease
from workflow_platform.platform.registry_helpers import (
    get_publish_approval_lock,
    get_publish_approval_row,
    list_publish_approval_rows,
    read_json_object,
    update_publish_approval_row,
)
from workflow_platform.platform.resume_builder import ResumeValidationError, enrich_approval_row
from workflow_platform.platform.spec import validate_agent_spec
from workflow_platform.platform.store_base import AgentStoreNotFoundError, PlatformStore, ThreadBusyError
from workflow_platform.registry import ApproverRoleRegistry, default_approver_registry
from workflow_platform.server.permissions import (
    RequestContext,
    can_handle_approver_role,
    require_permission,
    resolve_request_context,
)

if TYPE_CHECKING:
    from workflow_platform.platform.bootstrap import AgentPlatformContext

router = APIRouter(prefix="/api/v1/agent-approvals", tags=["agent-approvals"])
publish_router = APIRouter(prefix="/api/v1/agent-publish-approvals", tags=["agent-publish-approvals"])

_DEFAULT_APPROVER_ROLE = "dept_manager"


@router.get("")
async def list_agent_approvals(
    request: Request,
    status: str | None = None,
    approver_role: str | None = None,
    agent_id: str | None = None,
    run_id: str | None = None,
    thread_id: str | None = None,
) -> dict[str, Any]:
    """List agent HITL approvals filtered by status/role/agent and caller approver role."""
    req_ctx = require_permission(request, "approve")
    relational = _relational(request)
    status_filter = "pending" if status is None else status.strip()
    store_status = None if status_filter in ("", "all") else status_filter
    rows = await relational.list_agent_approvals(
        status=store_status,
        agent_id=agent_id,
        run_id=run_id,
        thread_id=thread_id,
        limit=1000,
    )
    registry = _registry(request)
    visible: list[dict[str, Any]] = []
    for row in rows:
        role = str(row.get("approver_role") or _DEFAULT_APPROVER_ROLE)
        if approver_role and role != approver_role:
            continue
        if not can_handle_approver_role(req_ctx, role, registry):
            continue
        visible.append(enrich_approval_row(row))
    return {"approvals": visible}


@router.get("/{lg_interrupt_id}")
async def get_agent_approval(request: Request, lg_interrupt_id: str) -> dict[str, Any]:
    """Fetch one agent HITL approval detail with masked action summaries."""
    req_ctx = require_permission(request, "approve")
    row = await _relational(request).get_agent_approval(lg_interrupt_id)
    if row is None or not _can_handle_row(req_ctx, row, _registry(request)):
        msg = f"审批待办不存在或不可处理: {lg_interrupt_id}"
        raise HTTPException(status_code=404, detail=msg)
    return enrich_approval_row(row)


@router.post("/{lg_interrupt_id}/decision")
async def decide_agent_approval(request: Request, lg_interrupt_id: str) -> dict[str, Any]:
    """Submit approval decisions through the shared atomic resume service (non-streaming)."""
    req_ctx = require_permission(request, "approve")
    body = await _json_object_body(request)
    relational = _relational(request)
    row = await relational.get_agent_approval(lg_interrupt_id)
    registry = _registry(request)
    if row is None or not _can_handle_row(req_ctx, row, registry):
        msg = f"审批待办不存在或不可处理: {lg_interrupt_id}"
        raise HTTPException(status_code=404, detail=msg)
    try:
        decisions = _extract_decisions(body)
        merged: dict[str, list[dict[str, Any]]] = {lg_interrupt_id: decisions}
        other = body.get("other_decisions")
        if isinstance(other, Mapping):
            for key, value in other.items():
                if isinstance(value, list) and str(key) not in merged:
                    merged[str(key)] = _coerce_decision_list(value)
    except ResumeValidationError as exc:
        _raise_decision_http_error(exc)
    run_id = str(row["run_id"])
    pending_rows = await relational.list_agent_approvals(status="pending", run_id=run_id, limit=1000)
    pending_ids = {str(r["lg_interrupt_id"]) for r in pending_rows}
    if pending_ids - set(merged):
        msg = "该运行还有多个待审批中断, 请一次性提交全部中断的决策 (other_decisions)"
        raise HTTPException(status_code=409, detail=msg)
    raw_request_id = body.get("request_id")
    request_id = raw_request_id.strip() if isinstance(raw_request_id, str) and raw_request_id.strip() else f"req_{uuid4().hex}"
    try:
        result = await _chat_service(request).resume_run(
            thread_id=str(row["thread_id"]),
            resume_decisions=merged,
            request_id=request_id,
            user_id=req_ctx.user_id,
        )
    except (ResumeValidationError, ResumeAdmissionError, AgentStoreNotFoundError, ChatRunConflictError, ThreadBusyError) as exc:
        _raise_decision_http_error(exc)
    fresh_row = await relational.get_agent_approval(lg_interrupt_id) or row
    run_info = await relational.get_chat_run(str(result["run_id"]))
    status_text = str(run_info.get("status")) if run_info else str(result.get("status") or "running")
    return {
        "run_id": str(result["run_id"]),
        "lg_interrupt_id": lg_interrupt_id,
        "status": status_text,
        "request_id": request_id,
        "idempotent": bool(result.get("idempotent")),
        "approval": enrich_approval_row(fresh_row),
    }


def _relational(request: Request) -> PlatformStore:
    store = request.app.state.agent_platform.relational
    if store is None:
        msg = "平台关系存储未初始化"
        raise RuntimeError(msg)
    return store


def _chat_service(request: Request) -> ChatService:
    platform_ctx = request.app.state.agent_platform
    service = getattr(platform_ctx, "chat_service", None)
    if isinstance(service, ChatService):
        return service
    created = ChatService(platform_ctx)
    platform_ctx.chat_service = created
    return created


def _registry(request: Request) -> ApproverRoleRegistry:
    existing = getattr(request.app.state, "approver_registry", None)
    return existing if isinstance(existing, ApproverRoleRegistry) else default_approver_registry()


def _can_handle_row(ctx: RequestContext, row: Mapping[str, Any], registry: ApproverRoleRegistry) -> bool:
    role = str(row.get("approver_role") or _DEFAULT_APPROVER_ROLE)
    return can_handle_approver_role(ctx, role, registry)


async def _json_object_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError as exc:
        msg = "请求体必须是合法 JSON 对象"
        raise HTTPException(status_code=400, detail=msg) from exc
    if not isinstance(body, dict):
        msg = "请求体必须是 JSON 对象"
        raise HTTPException(status_code=400, detail=msg)
    return body


def _coerce_decision_list(raw: list[Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            msg = "每项审批决策必须是 JSON 对象"
            raise ResumeValidationError(msg)
        items.append(dict(entry))
    return items


def _extract_decisions(body: dict[str, Any]) -> list[dict[str, Any]]:
    raw = body.get("decisions")
    comment = body.get("comment")
    comment_text = comment.strip() if isinstance(comment, str) else ""
    items: list[dict[str, Any]]
    if isinstance(raw, list):
        items = _coerce_decision_list(raw)
    elif raw is None and isinstance(body.get("decision"), str):
        dtype = str(body["decision"]).strip()
        single: dict[str, Any] = {"type": dtype}
        if dtype in ("reject", "respond"):
            single["message"] = comment_text or str(body.get("message") or "")
        items = [single]
    else:
        msg = "decisions 必须是决策对象列表"
        raise ResumeValidationError(msg)
    for item in items:
        if item.get("type") in ("reject", "respond") and comment_text:
            existing = item.get("message")
            if not isinstance(existing, str) or not existing.strip():
                item["message"] = comment_text
    return items


def _raise_decision_http_error(exc: Exception) -> Never:
    if isinstance(exc, ResumeAdmissionError):
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if isinstance(exc, ResumeValidationError):
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if isinstance(exc, AgentStoreNotFoundError):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, ThreadBusyError):
        msg_detail = {"message_zh": str(exc) or "当前会话正忙或已被处理", "code": "thread_busy"}
        raise HTTPException(status_code=409, detail=msg_detail) from exc
    msg_detail = {"message_zh": str(exc), "code": "resume_conflict"}
    raise HTTPException(status_code=409, detail=msg_detail) from exc


_APPROVE_LEASE_SECONDS = 60


def _platform_ctx(request: Request) -> AgentPlatformContext:
    ctx = getattr(request.app.state, "agent_platform", None)
    if ctx is None or getattr(ctx, "relational", None) is None:
        msg = "智能体平台存储尚未初始化"
        raise HTTPException(status_code=503, detail=msg)
    return cast("AgentPlatformContext", ctx)


def _spec_mapping(value: object) -> dict[str, Any]:
    return {str(k): v for k, v in value.items()} if isinstance(value, Mapping) else {}


async def _write_publish_audit(
    ctx: AgentPlatformContext,
    *,
    actor_id: str,
    action: str,
    target_id: str,
    version: str | None,
    detail: dict[str, Any],
) -> None:
    """Write a service-level audit event for ticket-driven publish outcomes when audit store exists."""
    app = getattr(ctx, "app", None)
    audit_store = getattr(app.state, "audit_store", None) if app is not None else None
    if audit_store is None:
        return
    await audit_store.record(
        actor_id=actor_id or "unknown",
        action=action,
        target_type="agent",
        target_id=target_id,
        version=version,
        detail=detail,
    )


def _is_terminal_pa_status(status: str) -> bool:
    return status in ("approved", "rejected", "succeeded")


async def _decide_reject(
    ctx: AgentPlatformContext,
    row: Mapping[str, Any],
    *,
    publish_approval_id: str,
    request_id: str,
    comment: str,
    user_id: str,
) -> dict[str, Any]:
    target_status = str(row.get("target_status") or "staging")
    fields: dict[str, Any] = {
        "status": "rejected",
        "resolved_by": user_id,
        "resolved_at": datetime.now(UTC).isoformat(),
        "request_id": request_id,
    }
    if comment.strip():
        fields["approver_comment"] = comment
    ok = await update_publish_approval_row(ctx, publish_approval_id, fields, expected_status="pending")
    if not ok:
        msg = "该发布审批已被其他请求处理"
        raise HTTPException(status_code=409, detail=msg)
    await _write_publish_audit(
        ctx,
        actor_id=user_id,
        action="agent.publish_rejected",
        target_id=str(row.get("agent_id") or ""),
        version=None,
        detail={
            "comment": comment,
            "publish_approval_id": publish_approval_id,
            "request_id": request_id,
            "status": "rejected",
            "target_status": target_status,
        },
    )
    return {
        "ok": True,
        "status": "rejected",
        "published": False,
        "agent_id": row.get("agent_id"),
        "publish_approval_id": publish_approval_id,
        "idempotent": False,
    }


async def _rollback_claim(ctx: AgentPlatformContext, pa_id: str, expected_request_id: str) -> None:
    row = await get_publish_approval_row(ctx, pa_id)
    if row is not None and row.get("status") == "approving" and row.get("request_id") == expected_request_id:
        await update_publish_approval_row(
            ctx,
            pa_id,
            {"status": "pending", "request_id": None, "lease_until": None},
            expected_status="approving",
        )


async def _decide_approve(
    ctx: AgentPlatformContext,
    row: Mapping[str, Any],
    *,
    publish_approval_id: str,
    request_id: str,
    comment: str,
    user_id: str,
) -> dict[str, Any]:
    lease_until = (datetime.now(UTC) + timedelta(seconds=_APPROVE_LEASE_SECONDS)).isoformat()
    claimed = await update_publish_approval_row(
        ctx,
        publish_approval_id,
        {"status": "approving", "request_id": request_id, "lease_until": lease_until},
        expected_status="pending",
    )
    if not claimed:
        msg = "该发布审批已被其他请求认领"
        raise HTTPException(status_code=409, detail=msg)
    try:
        spec = validate_agent_spec(_spec_mapping(row.get("spec")))
        result = await publish_now(
            ctx,
            spec=spec,
            target_status=str(row.get("target_status") or "staging"),
            change_note=str(row.get("change_note") or ""),
            published_by=str(row.get("requested_by") or user_id),
        )
        final_fields: dict[str, Any] = {
            "status": "approved",
            "version": int(result["version"]),
            "resolved_by": user_id,
            "resolved_at": datetime.now(UTC).isoformat(),
            "request_id": request_id,
            "lease_until": None,
        }
        if comment.strip():
            final_fields["approver_comment"] = comment
        await update_publish_approval_row(ctx, publish_approval_id, final_fields, expected_status="approving")
    except BaseException as exc:
        await asyncio.shield(_rollback_claim(ctx, publish_approval_id, request_id))
        if isinstance(exc, asyncio.CancelledError):
            raise
        if isinstance(exc, HTTPException):
            raise
        msg = "发布审批落库失败, 审批单已恢复为待审批状态, 可重试"
        raise HTTPException(status_code=500, detail=msg) from exc

    actual_status = str(result.get("status") or "")
    await _write_publish_audit(
        ctx,
        actor_id=user_id,
        action="agent.publish",
        target_id=str(row.get("agent_id") or ""),
        version=str(result["version"]),
        detail={
            "status": actual_status,
            "target_status": actual_status,
            "version": int(result["version"]),
            "change_note": str(row.get("change_note") or ""),
            "comment": comment,
            "publish_approval_id": publish_approval_id,
            "request_id": request_id,
        },
    )
    return {
        "ok": True,
        "published": True,
        "status": actual_status,
        "target_status": actual_status,
        "approval_status": "approved",
        "agent_id": str(row.get("agent_id") or ""),
        "version": int(result["version"]),
        "yaml_commit_sha": str(result.get("yaml_commit_sha") or ""),
        "publish_approval_id": publish_approval_id,
        "idempotent": False,
    }


async def _actual_version_status(ctx: AgentPlatformContext, row: Mapping[str, Any]) -> str:
    store = ctx.relational
    ver = row.get("version")
    if store is not None and isinstance(ver, int):
        vrow = await store.get_agent_version(str(row.get("agent_id") or ""), ver)
        if vrow is not None and vrow.get("status"):
            return str(vrow["status"])
    return str(row.get("target_status") or "staging")


async def _decide_publish_ticket(
    ctx: AgentPlatformContext,
    *,
    publish_approval_id: str,
    decision: str,
    request_id: str,
    comment: str,
    user_id: str,
) -> dict[str, Any]:
    """Atomically decide a publish approval ticket with idempotent replay and service audit.

    Approval freezes the ticket's stored `spec` snapshot (not later draft edits) and calls
    `publish_now` before marking `approved`. Rejection records `rejected` without touching
    version or runtime assistant tables. Only the winning state transition writes audit.
    """
    if decision not in ("approve", "reject"):
        msg = "decision 必须是 approve 或 reject"
        raise HTTPException(status_code=400, detail=msg)
    async with get_publish_approval_lock(ctx):
        await reap_publish_approval_lease(ctx, publish_approval_id)
        row = await get_publish_approval_row(ctx, publish_approval_id)
        if row is None:
            msg = f"发布审批记录不存在 (publish_approval_id={publish_approval_id})"
            raise HTTPException(status_code=404, detail=msg)
        current = str(row.get("status") or "")
        if _is_terminal_pa_status(current):
            same_req = bool(row.get("request_id")) and row.get("request_id") == request_id
            same_outcome = (current in ("approved", "succeeded") and decision == "approve") or (current == "rejected" and decision == "reject")
            if same_req or same_outcome:
                if current in ("approved", "succeeded"):
                    actual = await _actual_version_status(ctx, row)
                    return {
                        "ok": True,
                        "status": actual,
                        "target_status": actual,
                        "approval_status": "approved",
                        "published": True,
                        "version": row.get("version"),
                        "agent_id": row.get("agent_id"),
                        "publish_approval_id": publish_approval_id,
                        "idempotent": True,
                    }
                return {
                    "ok": True,
                    "status": "rejected",
                    "approval_status": "rejected",
                    "published": False,
                    "version": row.get("version"),
                    "agent_id": row.get("agent_id"),
                    "publish_approval_id": publish_approval_id,
                    "idempotent": True,
                }
            msg = "该发布审批已处理, 不能重复决策 (与原决策冲突)"
            raise HTTPException(status_code=409, detail=msg)
        if current != "pending":
            msg = f"发布审批当前状态为 {current}, 请稍后重试"
            raise HTTPException(status_code=409, detail=msg)
        if decision == "reject":
            return await _decide_reject(
                ctx,
                row,
                publish_approval_id=publish_approval_id,
                request_id=request_id,
                comment=comment,
                user_id=user_id,
            )
        return await _decide_approve(
            ctx,
            row,
            publish_approval_id=publish_approval_id,
            request_id=request_id,
            comment=comment,
            user_id=user_id,
        )


@publish_router.get("")
async def list_publish_approvals(request: Request, status: str | None = "pending", agent_id: str | None = None) -> dict[str, Any]:
    """List publish approval tickets (`status=pending` by default, `status=all` for all statuses)."""
    resolve_request_context(request)
    ctx = _platform_ctx(request)
    await reap_publish_approval_lease(ctx, None)
    rows = await list_publish_approval_rows(ctx, agent_id=agent_id, status=status)
    return {"publish_approvals": rows, "approvals": rows}


@publish_router.get("/{publish_approval_id}")
async def get_publish_approval(request: Request, publish_approval_id: str) -> dict[str, Any]:
    """Fetch one publish approval ticket or raise HTTP 404."""
    resolve_request_context(request)
    ctx = _platform_ctx(request)
    await reap_publish_approval_lease(ctx, publish_approval_id)
    row = await get_publish_approval_row(ctx, publish_approval_id)
    if row is None:
        msg = f"发布审批记录不存在 (publish_approval_id={publish_approval_id})"
        raise HTTPException(status_code=404, detail=msg)
    return row


@publish_router.post("/{publish_approval_id}/decision")
async def decide_publish_approval(request: Request, publish_approval_id: str) -> dict[str, Any]:
    """Approve or reject a publish approval ticket (`{decision, request_id?, comment?}`)."""
    req_ctx = require_permission(request, "publish")
    body = await read_json_object(request)
    raw_decision = body.get("decision") if body.get("decision") is not None else body.get("type")
    decision = str(raw_decision or "").strip().lower()
    decision = {"批准": "approve", "驳回": "reject"}.get(decision, decision)
    raw_req_id = body.get("request_id")
    request_id = raw_req_id.strip() if isinstance(raw_req_id, str) and raw_req_id.strip() else f"pa_req_{uuid4().hex}"
    raw_comment = body.get("comment")
    if raw_comment is None:
        raw_comment = body.get("approver_comment")
    if raw_comment is None:
        raw_comment = body.get("message")
    comment = str(raw_comment or "")
    return await _decide_publish_ticket(
        _platform_ctx(request),
        publish_approval_id=publish_approval_id,
        decision=decision,
        request_id=request_id,
        comment=comment,
        user_id=req_ctx.user_id,
    )
