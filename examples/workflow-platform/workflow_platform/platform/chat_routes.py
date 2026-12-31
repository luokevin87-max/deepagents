"""Agent runtime conversation and SSE routes under `/api/v1/agent-runtime`."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from workflow_platform.platform.chat_service import ChatRunConflictError, ChatService
from workflow_platform.platform.chat_store import ResumeAdmissionError
from workflow_platform.platform.model_gateway_routes import router as model_gateway_router
from workflow_platform.platform.model_gateway_settings import load_runtime_gateway_config
from workflow_platform.platform.model_resolver import model_gateway_status as _gateway_status_payload, model_options_payload
from workflow_platform.platform.resume_builder import ResumeValidationError
from workflow_platform.platform.runtime_helpers import RUN_STATUSES_ACTIVE
from workflow_platform.platform.spec import validate_agent_spec
from workflow_platform.platform.store_base import (
    AgentDraftConflictError,
    AgentRunConflictError,
    AgentStoreNotFoundError,
    PlatformStore,
    ThreadBusyError,
)
from workflow_platform.server.permissions import RequestContext, require_permission, resolve_request_context
from workflow_platform.server.sse import format_sse_frame, parse_last_event_id

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

router = APIRouter(prefix="/api/v1/agent-runtime", tags=["agent-runtime"])

_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"}


def _ctx(request: Request) -> PlatformStore:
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


async def _json_object(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError as exc:
        msg = "请求体必须是合法 JSON 对象"
        raise HTTPException(status_code=400, detail=msg) from exc
    if not isinstance(body, dict):
        msg = "请求体必须是 JSON 对象"
        raise HTTPException(status_code=400, detail=msg)
    return body


async def _get_accessible_thread(
    request: Request,
    thread_id: str,
    req_ctx: RequestContext | None = None,
) -> dict[str, Any]:
    caller = req_ctx or resolve_request_context(request)
    row = await _ctx(request).get_agent_thread(thread_id)
    if row is None:
        msg = f"会话不存在: {thread_id}"
        raise HTTPException(status_code=404, detail=msg)
    privileged = caller.is_local_default or "admin" in caller.roles
    owner = str(row.get("user_id") or "")
    if not privileged and owner and owner != caller.user_id:
        msg = f"会话不存在: {thread_id}"
        raise HTTPException(status_code=404, detail=msg)
    return row


async def _get_accessible_run(
    request: Request,
    run_id: str,
    req_ctx: RequestContext | None = None,
) -> dict[str, Any]:
    caller = req_ctx or resolve_request_context(request)
    row = await _ctx(request).get_chat_run(run_id)
    if row is None:
        msg = f"对话运行不存在: {run_id}"
        raise HTTPException(status_code=404, detail=msg)
    thread_id = str(row.get("thread_id") or "")
    thread = await _ctx(request).get_agent_thread(thread_id) if thread_id else None
    privileged = caller.is_local_default or "admin" in caller.roles
    owner = str(thread.get("user_id") or "") if thread else ""
    if not privileged and (not owner or owner != caller.user_id):
        msg = f"对话运行不存在: {run_id}"
        raise HTTPException(status_code=404, detail=msg)
    return row


async def _resolve_thread_binding(body: dict[str, Any], relational: PlatformStore) -> tuple[str, int, dict[str, Any], dict[str, Any]]:
    raw_agent_id = body.get("agent_id")
    if not isinstance(raw_agent_id, str) or not raw_agent_id.strip():
        msg = "agent_id 必须是非空字符串"
        raise HTTPException(status_code=400, detail=msg)
    agent_id = raw_agent_id.strip()
    use_draft = body.get("use_draft")
    raw_version = body.get("agent_version")
    use_draft_branch = use_draft is True or (raw_version is None and use_draft is not False)
    if use_draft_branch:
        draft = await relational.get_draft(agent_id)
        if draft is None or not isinstance(draft.get("spec"), dict):
            msg = f"智能体草稿不存在: {agent_id}"
            raise HTTPException(status_code=404, detail=msg)
        return agent_id, 0, dict(draft["spec"]), {"draft_revision": draft["revision"], "pinned_kind": "draft"}
    ver = await _published_version_number(relational, agent_id, raw_version)
    vrow = await relational.get_agent_version(agent_id, ver)
    if vrow is None or not isinstance(vrow.get("spec"), dict):
        msg = f"智能体已发布版本不存在: {agent_id} v{ver}"
        raise HTTPException(status_code=404, detail=msg)
    return agent_id, ver, dict(vrow["spec"]), {"pinned_kind": "published"}


async def _published_version_number(relational: PlatformStore, agent_id: str, raw_version: object) -> int:
    if raw_version is not None:
        if isinstance(raw_version, bool) or not isinstance(raw_version, int) or raw_version < 1:
            msg = "agent_version 必须是正整数版本号"
            raise HTTPException(status_code=400, detail=msg)
        return raw_version
    latest = await relational.get_latest_agent_version(agent_id)
    if latest is None:
        msg = "该智能体尚无已发布版本, 请使用草稿试聊"
        raise HTTPException(status_code=400, detail=msg)
    return int(latest["version"])


def _sse_response(service: ChatService, run_id: str, last_seq: int) -> StreamingResponse:
    async def event_stream() -> AsyncIterator[str]:
        async for item in service.subscribe_run_stream(run_id, last_seq=last_seq):
            yield format_sse_frame(item)

    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=dict(_SSE_HEADERS))


@router.get("/assistants")
async def list_assistants(request: Request) -> dict[str, Any]:
    """Return runtime assistant projections from the relational store."""
    resolve_request_context(request)
    items = await _ctx(request).list_runtime_assistants()
    return {"assistants": items}


@router.post("/threads")
async def create_thread(request: Request) -> dict[str, Any]:
    """Create a conversation thread pinned to a draft revision snapshot or published version."""
    req_ctx = require_permission(request, "run")
    body = await _json_object(request)
    relational = _ctx(request)
    agent_id, version, snapshot, meta = await _resolve_thread_binding(body, relational)
    try:
        validate_agent_spec(snapshot)
    except ValueError as exc:
        msg = f"会话绑定的智能体配置无效: {exc}"
        raise HTTPException(status_code=400, detail=msg) from exc
    thread_id = f"th_{uuid4().hex}"
    title = body.get("title") if isinstance(body.get("title"), str) else ""
    scene_id = body.get("scene_id") if isinstance(body.get("scene_id"), str) else ""
    return await relational.create_agent_thread(
        thread_id=thread_id,
        agent_id=agent_id,
        agent_version=version,
        user_id=req_ctx.user_id,
        scene_id=str(scene_id or ""),
        title=str(title or f"{agent_id} 会话"),
        meta=meta,
        spec_snapshot=snapshot,
    )


@router.get("/threads")
async def list_threads(request: Request, agent_id: str | None = None) -> dict[str, Any]:
    """List current caller's conversation threads with optional agent filter."""
    req_ctx = resolve_request_context(request)
    user_filter = None if (req_ctx.is_local_default or "admin" in req_ctx.roles) else req_ctx.user_id
    rows = await _ctx(request).list_agent_threads(user_id=user_filter, agent_id=agent_id)
    return {"threads": rows}


@router.get("/threads/{thread_id}")
async def get_thread(request: Request, thread_id: str) -> dict[str, Any]:
    """Fetch an accessible conversation thread row."""
    return await _get_accessible_thread(request, thread_id)


@router.get("/threads/{thread_id}/state")
async def get_thread_state(request: Request, thread_id: str) -> dict[str, Any]:
    """Fetch whitelisted conversation thread state from checkpoint."""
    await _get_accessible_thread(request, thread_id)
    return await _chat_service(request).get_thread_state(thread_id)


@router.get("/threads/{thread_id}/active-run")
async def get_active_run(request: Request, thread_id: str) -> dict[str, Any]:
    """Return the latest pending or running run on the thread, if any."""
    await _get_accessible_thread(request, thread_id)
    rows = await _ctx(request).list_chat_runs(thread_id=thread_id, limit=50)
    active = next((row for row in rows if row.get("status") in RUN_STATUSES_ACTIVE), None)
    return {"active_run": active}


@router.post("/threads/{thread_id}/runs/stream")
async def stream_thread_run(request: Request, thread_id: str) -> Response:
    """Start (or idempotently attach to) a new chat run and stream its SSE events."""
    req_ctx = require_permission(request, "run")
    body = await _json_object(request)
    input_val = body.get("input")
    resume_val = body.get("resume_decisions")
    request_id = body.get("request_id")
    if not isinstance(request_id, str) or not request_id.strip():
        msg = "request_id 必须是非空字符串幂等键"
        raise HTTPException(status_code=400, detail=msg)
    input_ok = isinstance(input_val, str) and bool(input_val.strip())
    resume_ok = isinstance(resume_val, dict) and bool(resume_val)
    if input_ok == resume_ok:
        msg = "input 与 resume_decisions 必须且只能提供一个"
        raise HTTPException(status_code=400, detail=msg)
    await _get_accessible_thread(request, thread_id, req_ctx)
    service = _chat_service(request)
    if resume_ok:
        return await _stream_resume_run(request, thread_id, req_ctx, resume_val, request_id)
    input_text = input_val if isinstance(input_val, str) else ""
    try:
        result = await service.start_run(thread_id=thread_id, input_text=input_text, request_id=request_id.strip(), user_id=req_ctx.user_id)
    except ThreadBusyError as exc:
        msg_detail = {"message_zh": "当前会话已有进行中的对话运行, 请等待完成或先取消", "code": "thread_busy"}
        raise HTTPException(status_code=409, detail=msg_detail) from exc
    except AgentRunConflictError as exc:
        msg_detail = {"message_zh": "对话运行冲突, 请重试", "code": "run_conflict"}
        raise HTTPException(status_code=409, detail=msg_detail) from exc
    except AgentStoreNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AgentDraftConflictError as exc:
        raise HTTPException(status_code=409, detail="会话状态冲突, 请重试") from exc
    last_seq = parse_last_event_id(request.headers.get("last-event-id"), request.query_params.get("last_event_id"))
    run_id = str(result["run"]["run_id"])
    return _sse_response(service, run_id, last_seq)


async def _stream_resume_run(
    request: Request,
    thread_id: str,
    req_ctx: RequestContext,
    resume_val: object,
    request_id: str,
) -> Response:
    resume_map = resume_val if isinstance(resume_val, dict) else {}
    try:
        resume_result = await _chat_service(request).resume_run(
            thread_id=thread_id,
            resume_decisions=resume_map,
            request_id=request_id.strip(),
            user_id=req_ctx.user_id,
        )
    except ResumeValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ResumeAdmissionError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except AgentStoreNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ChatRunConflictError as exc:
        code = "thread_busy" if "正忙" in str(exc) else "resume_conflict"
        raise HTTPException(status_code=409, detail={"message_zh": str(exc), "code": code}) from exc
    except ThreadBusyError as exc:
        msg_detail = {"message_zh": str(exc) or "当前会话正忙", "code": "thread_busy"}
        raise HTTPException(status_code=409, detail=msg_detail) from exc
    last_seq = parse_last_event_id(request.headers.get("last-event-id"), request.query_params.get("last_event_id"))
    return _sse_response(_chat_service(request), str(resume_result["run_id"]), last_seq)


@router.get("/runs")
async def list_runs(request: Request, thread_id: str | None = None, status: str | None = None, limit: int = 100) -> dict[str, Any]:
    """List chat runs with optional thread/status filters."""
    req_ctx = resolve_request_context(request)
    bounded_limit = max(1, min(int(limit), 500))
    relational = _ctx(request)
    if thread_id is not None:
        await _get_accessible_thread(request, thread_id, req_ctx)
    rows = await relational.list_chat_runs(thread_id=thread_id, status=status, limit=bounded_limit)
    if not (req_ctx.is_local_default or "admin" in req_ctx.roles):
        mine = await relational.list_agent_threads(user_id=req_ctx.user_id, limit=2000)
        allowed = {str(t["thread_id"]) for t in mine}
        rows = [row for row in rows if str(row.get("thread_id") or "") in allowed]
    return {"runs": rows}


@router.get("/runs/{run_id}/stream")
async def subscribe_run_stream(request: Request, run_id: str) -> Response:
    """Replay missed events after Last-Event-ID then stream live events to terminal status."""
    await _get_accessible_run(request, run_id)
    last_seq = parse_last_event_id(request.headers.get("last-event-id"), request.query_params.get("last_event_id"))
    return _sse_response(_chat_service(request), run_id, last_seq)


@router.get("/runs/{run_id}/events")
async def list_run_events(request: Request, run_id: str, after_seq: int = 0, limit: int = 200) -> dict[str, Any]:
    """Return persisted run events with `seq > after_seq` plus current run row."""
    row = await _get_accessible_run(request, run_id)
    relational = _ctx(request)
    bounded_limit = max(1, min(int(limit), 1000))
    events = await relational.list_chat_events(run_id, after_seq=max(0, after_seq), limit=bounded_limit)
    return {"run_id": run_id, "run": row, "events": events}


@router.post("/runs/{run_id}/cancel")
async def cancel_run(request: Request, run_id: str) -> dict[str, Any]:
    """Idempotently cancel a running or interrupted chat run."""
    req_ctx = require_permission(request, "run")
    await _get_accessible_run(request, run_id, req_ctx)
    service = _chat_service(request)
    try:
        result = await service.cancel_run(run_id, user_id=req_ctx.user_id)
    except AgentStoreNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ChatRunConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"run_id": result["run_id"], "status": "cancelled", "idempotent": bool(result["idempotent"])}


@router.get("/models")
async def list_models(request: Request) -> dict[str, Any]:
    """List available offline-demo and gateway chat models."""
    resolve_request_context(request)
    await load_runtime_gateway_config(request.app.state.agent_platform)
    return model_options_payload()


@router.get("/model-gateway/status")
async def model_gateway_status(request: Request) -> dict[str, Any]:
    """Return model gateway status badge payload."""
    resolve_request_context(request)
    await load_runtime_gateway_config(request.app.state.agent_platform)
    return _gateway_status_payload()


@router.get("/runs/{run_id}")
async def get_chat_run_detail(request: Request, run_id: str) -> dict[str, Any]:
    """Return one chat run row for polling and inspector display."""
    return await _get_accessible_run(request, run_id)


router.include_router(model_gateway_router)
