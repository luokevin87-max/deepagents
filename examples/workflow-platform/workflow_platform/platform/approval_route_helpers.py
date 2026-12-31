"""Shared HITL route helpers for `/api/v1/agent-approvals` handlers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Never

from fastapi import HTTPException, Request

from workflow_platform.platform.chat_service import ChatService
from workflow_platform.platform.chat_store import ResumeAdmissionError
from workflow_platform.platform.resume_builder import ResumeValidationError
from workflow_platform.platform.store_base import AgentStoreNotFoundError, ThreadBusyError
from workflow_platform.registry import ApproverRoleRegistry, default_approver_registry
from workflow_platform.server.permissions import RequestContext, can_handle_approver_role

if TYPE_CHECKING:
    from workflow_platform.platform.store_base import PlatformStore

_DEFAULT_APPROVER_ROLE = "dept_manager"


def route_relational(request: Request) -> PlatformStore:
    """Return platform relational store from app context."""
    store = request.app.state.agent_platform.relational
    if store is None:
        msg = "平台关系存储未初始化"
        raise RuntimeError(msg)
    return store


def route_chat_service(request: Request) -> ChatService:
    """Return or lazily create `ChatService` for app state."""
    platform_ctx = request.app.state.agent_platform
    service = getattr(platform_ctx, "chat_service", None)
    if isinstance(service, ChatService):
        return service
    created = ChatService(platform_ctx)
    platform_ctx.chat_service = created
    return created


def route_approver_registry(request: Request) -> ApproverRoleRegistry:
    """Return approver role registry from app state or default."""
    existing = getattr(request.app.state, "approver_registry", None)
    return existing if isinstance(existing, ApproverRoleRegistry) else default_approver_registry()


def can_handle_approval_row(ctx: RequestContext, row: Mapping[str, Any], registry: ApproverRoleRegistry) -> bool:
    """Return whether caller can handle the approval row role."""
    role = str(row.get("approver_role") or _DEFAULT_APPROVER_ROLE)
    return can_handle_approver_role(ctx, role, registry)


async def read_approval_json_body(request: Request) -> dict[str, Any]:
    """Parse request JSON object or raise HTTP 400."""
    try:
        body = await request.json()
    except ValueError as exc:
        msg = "请求体必须是合法 JSON 对象"
        raise HTTPException(status_code=400, detail=msg) from exc
    if not isinstance(body, dict):
        msg = "请求体必须是 JSON 对象"
        raise HTTPException(status_code=400, detail=msg)
    return body


def coerce_decision_list(raw: list[Any]) -> list[dict[str, Any]]:
    """Coerce raw list entries into decision dicts or raise ResumeValidationError."""
    items: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            msg = "每项审批决策必须是 JSON 对象"
            raise ResumeValidationError(msg)
        items.append(dict(entry))
    return items


def extract_approval_decisions(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract normalized decision list from approval decision body."""
    raw = body.get("decisions")
    comment = body.get("comment")
    comment_text = comment.strip() if isinstance(comment, str) else ""
    items: list[dict[str, Any]]
    if isinstance(raw, list):
        items = coerce_decision_list(raw)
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


def raise_decision_http_error(exc: Exception) -> Never:
    """Map resume decision exception to Chinese HTTPException."""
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
