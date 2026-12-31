"""Model gateway configuration routes under `/api/v1/agent-runtime/model-gateway`."""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any, cast

from fastapi import APIRouter, HTTPException, Request
from langchain_core.messages import HumanMessage

from workflow_platform.platform.model_gateway_settings import (
    GatewayConfigError,
    clear_runtime_gateway_config,
    gateway_config_view,
    load_runtime_gateway_config,
    normalize_base_url,
    normalize_model_ids,
    save_runtime_gateway_config,
)
from workflow_platform.platform.model_resolver import (
    OFFLINE_DEMO_MODEL_ID,
    ModelResolutionError,
    env_gateway_config,
    get_runtime_gateway_config,
    model_gateway_status,
    resolve_chat_model,
)
from workflow_platform.platform.secrets_redact import redact_secret_text
from workflow_platform.server.permissions import ALL_PERMISSIONS, RequestContext, resolve_request_context

if TYPE_CHECKING:
    from workflow_platform.platform.bootstrap import AgentPlatformContext

router = APIRouter(prefix="/model-gateway", tags=["model-gateway"])
_TEST_TIMEOUT_SECONDS = 15.0


def _platform_ctx(request: Request) -> AgentPlatformContext:
    platform_ctx = getattr(request.app.state, "agent_platform", None)
    if platform_ctx is None:
        msg = "智能体平台上下文未初始化"
        raise HTTPException(status_code=503, detail=msg)
    return cast("AgentPlatformContext", platform_ctx)


def _is_admin(ctx: RequestContext) -> bool:
    return ctx.is_local_default or "admin" in ctx.roles or ctx.permissions == ALL_PERMISSIONS


def _require_admin(request: Request) -> RequestContext:
    ctx = resolve_request_context(request)
    if not _is_admin(ctx):
        msg = "仅管理员 (admin 角色或本地默认全权限身份) 可修改模型网关配置"
        raise HTTPException(status_code=403, detail=msg)
    return ctx


async def _json_object(request: Request, *, allow_empty: bool = False) -> dict[str, Any]:
    raw = await request.body()
    if not raw.strip() and allow_empty:
        return {}
    try:
        body = json.loads(raw)
    except ValueError as exc:
        msg = "请求体必须是合法 JSON 对象"
        raise HTTPException(status_code=400, detail=msg) from exc
    if not isinstance(body, dict):
        msg = "请求体必须是 JSON 对象"
        raise HTTPException(status_code=400, detail=msg)
    return body


def _text_field(body: dict[str, Any], key: str) -> str:
    raw = body.get(key)
    if raw is None:
        return ""
    if not isinstance(raw, str):
        msg = f"字段 {key} 必须是字符串"
        raise HTTPException(status_code=422, detail=msg)
    return raw.strip()


def _models_field(body: dict[str, Any]) -> list[str]:
    raw = body.get("models")
    if raw is None:
        return []
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, list):
        result: list[str] = []
        for item in raw:
            if not isinstance(item, str):
                msg = "字段 models 必须是字符串列表"
                raise HTTPException(status_code=422, detail=msg)
            if item.strip():
                result.append(item.strip())
        return result
    msg = "字段 models 必须是字符串列表或逗号分隔字符串"
    raise HTTPException(status_code=422, detail=msg)


def _clear_graph_cache(platform_ctx: AgentPlatformContext) -> None:
    clear = getattr(platform_ctx.graph_factory, "clear_cache", None)
    if callable(clear):
        clear()


def _sanitize_error(exc: Exception, secret: str) -> str:
    text = str(exc)
    if secret:
        text = text.replace(secret, "***")
    return redact_secret_text(text)[:300]


@router.get("/config")
async def get_model_gateway_config(request: Request) -> dict[str, Any]:
    """Return non-sensitive gateway settings, effective status, and whether caller can edit."""
    req_ctx = resolve_request_context(request)
    platform_ctx = _platform_ctx(request)
    stored = await load_runtime_gateway_config(platform_ctx)
    return gateway_config_view(stored, can_manage=_is_admin(req_ctx))


@router.put("/config")
async def update_model_gateway_config(request: Request) -> dict[str, Any]:
    """Save frontend gateway settings (blank API key keeps the previously saved key)."""
    req_ctx = _require_admin(request)
    platform_ctx = _platform_ctx(request)
    body = await _json_object(request)
    existing = await load_runtime_gateway_config(platform_ctx)
    try:
        base_url = normalize_base_url(_text_field(body, "base_url"))
        default_model, models = normalize_model_ids(_text_field(body, "default_model"), _models_field(body))
    except GatewayConfigError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    api_key = _text_field(body, "api_key")
    if not api_key and existing is not None:
        api_key = existing.api_key
    if not api_key:
        msg = "请填写网关 API Key (首次保存必须提供)"
        raise HTTPException(status_code=422, detail=msg)
    stored = await save_runtime_gateway_config(
        platform_ctx,
        base_url=base_url,
        api_key=api_key,
        default_model=default_model,
        models=models,
        updated_by=req_ctx.user_id,
    )
    _clear_graph_cache(platform_ctx)
    return gateway_config_view(stored, can_manage=True)


@router.delete("/config")
async def delete_model_gateway_config(request: Request) -> dict[str, Any]:
    """Clear frontend gateway settings and fall back to env vars or offline demo."""
    req_ctx = _require_admin(request)
    platform_ctx = _platform_ctx(request)
    await clear_runtime_gateway_config(platform_ctx)
    _clear_graph_cache(platform_ctx)
    return gateway_config_view(None, can_manage=_is_admin(req_ctx))


@router.post("/test")
async def test_model_gateway_connection(request: Request) -> dict[str, Any]:
    """Send a minimal chat completion through the effective gateway to verify connectivity."""
    _require_admin(request)
    platform_ctx = _platform_ctx(request)
    await load_runtime_gateway_config(platform_ctx)
    body = await _json_object(request, allow_empty=True)
    status = model_gateway_status()
    if not status.get("configured"):
        msg = "尚未配置模型网关, 请先填写网关地址与 API Key 并保存"
        raise HTTPException(status_code=400, detail=msg)
    model_id = _text_field(body, "model") or str(status.get("default_model") or "")
    if not model_id or model_id == OFFLINE_DEMO_MODEL_ID:
        msg = "请提供有效的网关模型 ID 进行连接测试"
        raise HTTPException(status_code=422, detail=msg)
    try:
        model = resolve_chat_model(model_id)
    except ModelResolutionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    runtime = get_runtime_gateway_config()
    secret = runtime.api_key if runtime is not None else env_gateway_config()[1]
    started = time.perf_counter()
    try:
        reply = await asyncio.wait_for(model.ainvoke([HumanMessage(content="ping")]), timeout=_TEST_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - return sanitized connectivity error to the settings UI
        elapsed = round((time.perf_counter() - started) * 1000.0, 1)
        return {
            "ok": False,
            "model": model_id,
            "latency_ms": elapsed,
            "message": f"连接失败: {_sanitize_error(exc, secret)}",
        }
    elapsed = round((time.perf_counter() - started) * 1000.0, 1)
    return {
        "ok": True,
        "model": model_id,
        "latency_ms": elapsed,
        "message": "连接成功",
        "reply": str(reply.content)[:120],
    }
