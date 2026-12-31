"""Three-tier memory center routes under `/api/v1/agent-memory`.

Response contracts (plain JSON dicts for automatic RBAC and audit):
- `GET /overview`: `sessions`, `user_ids`, `users`, `scene_ids`, `scenes`.
- `GET /sessions/{thread_id}`: `thread_id`, `title`, `agent_id`, `scene_id`, `user_id`,
  `messages`, `todos`, `interrupts`, `summary`.
- `GET /users/{user_id}`: `user_id`, `files` (path/key/content/lines/chars), `count`;
  non-admin querying another user receives 403.
- `GET /scenes/{scene_id}`: `scene_id`, `playbook_markdown`, `playbook`,
  `memory_index_markdown`, `entries`, `runs`, `inbox`, `inbox_stats`,
  `entry_stats`, `pending_review`, `injection`.
- `POST .../revise` and `.../suspect`: `ok`, `scene_id`, `memory_id`, `status`, `entry`
  (422 blank fields, 404 missing entry, 403 without `edit`).
- `POST .../consolidate`: `ok`, `scene_id`, `mode`, `status`, `result` (400 when heavy
  lacks distill_model, 422 invalid mode).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

from workflow_platform.platform.memory_service import (
    ConsolidationFailedError,
    DistillConfigError,
    DistillNotConfiguredError,
    MemoryService,
)
from workflow_platform.platform.model_gateway_settings import load_runtime_gateway_config
from workflow_platform.server.permissions import RequestContext, require_permission, resolve_request_context

router = APIRouter(prefix="/api/v1/agent-memory", tags=["agent-memory"])

_MODES = frozenset({"light", "heavy"})


def _caller(request: Request, *, write: bool = False) -> tuple[str, bool]:
    req_ctx: RequestContext = require_permission(request, "edit") if write else resolve_request_context(request)
    is_admin = req_ctx.is_local_default or "admin" in req_ctx.roles
    return req_ctx.user_id, is_admin


async def _json_object(request: Request, *, allow_empty: bool = False) -> dict[str, Any]:
    raw = await request.body()
    if allow_empty and not raw.strip():
        return {}
    try:
        body = await request.json()
    except ValueError as exc:
        msg = "请求体必须是合法 JSON 对象"
        raise HTTPException(status_code=400, detail=msg) from exc
    if not isinstance(body, dict):
        msg = "请求体必须是 JSON 对象"
        raise HTTPException(status_code=400, detail=msg)
    return body


def _non_blank(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


@router.get("/overview")
async def memory_overview(request: Request) -> dict[str, Any]:
    """Return left-tree memory overview for the resolved caller."""
    uid, is_admin = _caller(request)
    svc = MemoryService(request.app.state.agent_platform)
    return await svc.overview(ctx_user_id=uid, is_admin=is_admin)


@router.get("/sessions/{thread_id}")
async def memory_session(request: Request, thread_id: str) -> dict[str, Any]:
    """Return whitelisted session memory detail."""
    uid, is_admin = _caller(request)
    svc = MemoryService(request.app.state.agent_platform)
    return await svc.get_session(thread_id, ctx_user_id=uid, is_admin=is_admin)


@router.get("/users/{user_id}")
async def memory_user(request: Request, user_id: str) -> dict[str, Any]:
    """Return personal long-term memory files."""
    uid, is_admin = _caller(request)
    svc = MemoryService(request.app.state.agent_platform)
    return await svc.get_user_memory(user_id, ctx_user_id=uid, is_admin=is_admin)


@router.get("/scenes/{scene_id}")
async def memory_scene(request: Request, scene_id: str) -> dict[str, Any]:
    """Return aggregated scene memory detail."""
    uid, is_admin = _caller(request)
    svc = MemoryService(request.app.state.agent_platform)
    try:
        return await svc.get_scene(scene_id, ctx_user_id=uid, is_admin=is_admin)
    except ValueError as exc:
        msg = "场景标识不合法, 请检查场景标识格式"
        raise HTTPException(status_code=400, detail=msg) from exc


@router.post("/scenes/{scene_id}/entries/{memory_id}/revise")
async def revise_memory_entry(request: Request, scene_id: str, memory_id: str) -> dict[str, Any]:
    """Revise a scene memory entry after validating non-empty content and reason."""
    uid, is_admin = _caller(request, write=True)
    body = await _json_object(request)
    raw_patch = body.get("patch")
    patch: dict[str, Any] = raw_patch if isinstance(raw_patch, dict) else {}
    content = _non_blank(body.get("content")) or _non_blank(patch.get("content"))
    reason = _non_blank(body.get("reason")) or _non_blank(patch.get("reason"))
    if content is None or reason is None:
        msg = "修订内容与修订原因不能为空"
        raise HTTPException(status_code=422, detail=msg)
    svc = MemoryService(request.app.state.agent_platform)
    try:
        return await svc.revise_entry(
            scene_id=scene_id,
            memory_id=memory_id,
            patch={"content": content, "reason": reason},
            ctx_user_id=uid,
            is_admin=is_admin,
        )
    except KeyError as exc:
        msg = f"记忆条目不存在: {memory_id}"
        raise HTTPException(status_code=404, detail=msg) from exc
    except ValueError as exc:
        msg = "修订参数或场景标识不合法"
        raise HTTPException(status_code=422, detail=msg) from exc


@router.post("/scenes/{scene_id}/entries/{memory_id}/suspect")
async def suspect_memory_entry(request: Request, scene_id: str, memory_id: str) -> dict[str, Any]:
    """Mark a scene memory entry suspect after validating non-empty reason."""
    uid, is_admin = _caller(request, write=True)
    body = await _json_object(request)
    reason = _non_blank(body.get("reason"))
    if reason is None:
        msg = "标为存疑的原因不能为空"
        raise HTTPException(status_code=422, detail=msg)
    svc = MemoryService(request.app.state.agent_platform)
    try:
        return await svc.mark_suspect(scene_id=scene_id, memory_id=memory_id, reason=reason, ctx_user_id=uid, is_admin=is_admin)
    except KeyError as exc:
        msg = f"记忆条目不存在: {memory_id}"
        raise HTTPException(status_code=404, detail=msg) from exc
    except ValueError as exc:
        msg = "场景标识或标存疑参数不合法"
        raise HTTPException(status_code=422, detail=msg) from exc


@router.post("/scenes/{scene_id}/consolidate")
async def consolidate_memory_scene(request: Request, scene_id: str) -> dict[str, Any]:
    """Run light or heavy consolidation for a scene."""
    uid, is_admin = _caller(request, write=True)
    body = await _json_object(request, allow_empty=True)
    mode = body.get("mode", "light")
    if mode not in _MODES:
        msg = "巩固模式 mode 仅支持 light 或 heavy"
        raise HTTPException(status_code=422, detail=msg)
    svc = MemoryService(request.app.state.agent_platform)
    await load_runtime_gateway_config(request.app.state.agent_platform)
    try:
        return await svc.consolidate(scene_id, mode=str(mode), ctx_user_id=uid, is_admin=is_admin)
    except (DistillNotConfiguredError, DistillConfigError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ConsolidationFailedError as exc:
        msg = "重档巩固蒸馏失败, 请检查蒸馏模型配置或稍后重试"
        raise HTTPException(status_code=502, detail=msg) from exc
    except KeyError as exc:
        msg = "场景记忆资源不存在"
        raise HTTPException(status_code=404, detail=msg) from exc
    except ValueError as exc:
        msg = "巩固参数或场景标识不合法"
        raise HTTPException(status_code=422, detail=msg) from exc
