# ruff: noqa: RUF001
"""HTTP and builtin tool management routes under `/api/v1/agent-tools`."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import ValidationError

from workflow_platform.platform.registry_helpers import read_json_object
from workflow_platform.platform.secrets_redact import redact_secret_text, redact_secret_values
from workflow_platform.platform.tool_store import get_tool_store, list_tool_version_rows
from workflow_platform.server.permissions import require_permission, resolve_request_context

if TYPE_CHECKING:
    from langchain_core.tools import BaseTool

    from workflow_platform.platform.bootstrap import AgentPlatformContext

router = APIRouter(prefix="/api/v1/agent-tools", tags=["agent-tools"])
_SPEC_FIELDS = (
    "name",
    "description",
    "method",
    "url",
    "timeout_seconds",
    "input_schema",
    "credential_ref",
    "credential_header",
    "credential_prefix",
    "headers_static",
    "query_mapping",
    "body_mapping",
    "response_path",
)


def _platform_ctx(request: Request) -> AgentPlatformContext:
    ctx = getattr(request.app.state, "agent_platform", None)
    if ctx is None:
        msg = "智能体平台上下文尚未初始化"
        raise HTTPException(status_code=503, detail=msg)
    return ctx


def _spec_error_422(exc: ValueError) -> HTTPException:
    field = str(getattr(exc, "field", "") or "spec")
    return HTTPException(
        status_code=422,
        detail={"message_zh": "工具配置校验失败", "issues": [{"field": field, "message_zh": str(exc), "code": "tool_spec"}]},
    )


def _test_args_and_version(body: dict[str, Any]) -> tuple[dict[str, Any], int | None]:
    raw_version = body.get("version")
    version = raw_version if isinstance(raw_version, int) and not isinstance(raw_version, bool) else None
    args = body["args"] if "args" in body else {k: v for k, v in body.items() if k != "version"}
    if not isinstance(args, dict):
        msg = "测试调用入参 args 必须为 JSON 对象"
        raise HTTPException(status_code=400, detail=msg)
    return args, version


@router.get("")
async def list_tools(request: Request, kind: str | None = None) -> dict[str, Any]:
    """List latest HTTP custom tool versions and non-invoice builtin tools."""
    resolve_request_context(request)
    store = get_tool_store(_platform_ctx(request))
    effective_kind = kind if kind in ("http", "builtin") else None
    return {"tools": await store.list_tools(kind=effective_kind)}


@router.post("")
async def create_tool(request: Request) -> dict[str, Any]:
    """Register a new immutable version of a custom HTTP tool definition."""
    req_ctx = require_permission(request, "edit")
    body = await read_json_object(request)
    body_spec = body.get("spec")
    raw_spec: dict[str, Any] = dict(body_spec) if isinstance(body_spec, dict) else {}
    kind = str(body.get("kind") or raw_spec.get("kind") or "http")
    if kind == "builtin":
        msg = "内置工具为平台预置只读资产，不可新建或覆盖"
        raise HTTPException(status_code=400, detail=msg)
    if kind != "http":
        msg = f"不支持的工具类型 kind={kind}，当前仅支持 http"
        raise HTTPException(status_code=400, detail=msg)
    tool_spec: dict[str, Any] = {**raw_spec, "kind": "http"}
    for key in _SPEC_FIELDS:
        if key not in tool_spec and key in body:
            tool_spec[key] = body[key]
    tool_id = str(body.get("tool_id") or raw_spec.get("tool_id") or f"tool_http_{uuid4().hex[:8]}")
    store = get_tool_store(_platform_ctx(request))
    try:
        return await store.register_version(tool_id=tool_id, tool_spec=tool_spec, created_by=req_ctx.user_id)
    except ValueError as exc:
        raise _spec_error_422(exc) from exc


@router.get("/{tool_id}")
async def get_tool(request: Request, tool_id: str, version: int | None = None) -> dict[str, Any]:
    """Fetch an immutable tool version row (`version` omitted selects latest)."""
    resolve_request_context(request)
    store = get_tool_store(_platform_ctx(request))
    row = await store.get_tool_version(tool_id, version)
    if row is None:
        msg = f"工具或指定版本不存在 (tool_id={tool_id}, version={version})"
        raise HTTPException(status_code=404, detail=msg)
    return row


@router.get("/{tool_id}/versions")
async def list_tool_versions(request: Request, tool_id: str) -> dict[str, Any]:
    """List all immutable versions of `tool_id` in `version` DESC order or 404."""
    resolve_request_context(request)
    rows = await list_tool_version_rows(_platform_ctx(request), tool_id)
    if not rows:
        msg = f"工具不存在 (tool_id={tool_id})"
        raise HTTPException(status_code=404, detail=msg)
    return {"versions": rows}


@router.post("/{tool_id}/test")
async def test_tool(request: Request, tool_id: str) -> dict[str, Any]:
    """Execute a tool version with business args and return credential-redacted result."""
    require_permission(request, "run")
    body = await read_json_object(request)
    args, body_version = _test_args_and_version(body)
    version = body_version if body_version is not None else None
    ctx = _platform_ctx(request)
    store = get_tool_store(ctx)
    row = await store.get_tool_version(tool_id, version)
    if row is None:
        msg = f"工具或指定版本不存在 (tool_id={tool_id}, version={version})"
        raise HTTPException(status_code=404, detail=msg)
    cred_ref = str(row.get("credential_ref") or "")
    refs = [cred_ref] if cred_ref else []
    try:
        tool = await store.build_tool(tool_id=tool_id, version=row["version"])
        result = await cast("BaseTool", tool).ainvoke(args)
    except ValidationError as exc:
        summary = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()[:5])
        detail = redact_secret_text(f"测试入参校验失败：{summary}", refs)
        raise HTTPException(status_code=400, detail=detail) from exc
    except ValueError as exc:
        detail = redact_secret_text(str(exc), refs) or "HTTP 工具执行参数校验失败"
        raise HTTPException(status_code=400, detail=detail) from exc
    except httpx.HTTPError as exc:
        msg = "HTTP 工具请求失败：网络错误"
        raise HTTPException(status_code=400, detail=msg) from exc
    return {
        "tool_id": tool_id,
        "version": row["version"],
        "ok": True,
        "result": redact_secret_values(result, refs),
    }
