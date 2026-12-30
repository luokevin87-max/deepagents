"""Reserved runtime and conversation routes (B1 fills handlers in place)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from workflow_platform.platform.store_base import PlatformStore

from fastapi import APIRouter, Request

from workflow_platform.platform.route_common import not_implemented
from workflow_platform.server.permissions import resolve_request_context

router = APIRouter(prefix="/api/v1/agent-runtime", tags=["agent-runtime"])


def _ctx(request: Request) -> PlatformStore:
    store = request.app.state.agent_platform.relational
    if store is None:
        msg = "平台关系存储未初始化"
        raise RuntimeError(msg)
    return store


@router.get("/assistants")
async def list_assistants(request: Request) -> dict[str, Any]:
    """Return runtime assistant projections from the relational store."""
    resolve_request_context(request)
    items = await _ctx(request).list_runtime_assistants()
    return {"assistants": items}


@router.post("/threads")
async def create_thread(request: Request) -> dict[str, Any]:
    """Reserved: create conversation thread."""
    _ = request
    not_implemented("创建对话会话")


@router.get("/threads")
async def list_threads(request: Request) -> dict[str, Any]:
    """Reserved: list conversation threads."""
    _ = request
    not_implemented("查询对话会话列表")


@router.get("/threads/{thread_id}")
async def get_thread(request: Request, thread_id: str) -> dict[str, Any]:
    """Reserved: fetch conversation thread."""
    _ = (request, thread_id)
    not_implemented("查询对话会话")


@router.get("/threads/{thread_id}/state")
async def get_thread_state(request: Request, thread_id: str) -> dict[str, Any]:
    """Reserved: fetch conversation thread state."""
    _ = (request, thread_id)
    not_implemented("查询会话运行状态")


@router.get("/threads/{thread_id}/active-run")
async def get_active_run(request: Request, thread_id: str) -> dict[str, Any]:
    """Reserved: fetch active run of a thread."""
    _ = (request, thread_id)
    not_implemented("查询会话进行中运行")


@router.post("/threads/{thread_id}/runs/stream")
async def stream_thread_run(request: Request, thread_id: str) -> dict[str, Any]:
    """Reserved: start or resume a run with SSE stream."""
    _ = (request, thread_id)
    not_implemented("对话流式运行与恢复")


@router.get("/runs")
async def list_runs(request: Request) -> dict[str, Any]:
    """Reserved: list agent chat runs for governance."""
    _ = request
    not_implemented("对话运行列表")


@router.get("/runs/{run_id}/stream")
async def subscribe_run_stream(request: Request, run_id: str) -> dict[str, Any]:
    """Reserved: subscribe to an existing run stream."""
    _ = (request, run_id)
    not_implemented("订阅对话运行流")


@router.get("/runs/{run_id}/events")
async def list_run_events(request: Request, run_id: str, after_seq: int = 0) -> dict[str, Any]:
    """Reserved: replay persisted run events after sequence."""
    _ = (request, run_id, after_seq)
    not_implemented("对话运行事件回放")


@router.post("/runs/{run_id}/cancel")
async def cancel_run(request: Request, run_id: str) -> dict[str, Any]:
    """Reserved: cancel an agent chat run."""
    _ = (request, run_id)
    not_implemented("取消对话运行")


@router.get("/models")
async def list_models(request: Request) -> dict[str, Any]:
    """Reserved: list available chat models."""
    _ = request
    not_implemented("可用模型列表")


@router.get("/model-gateway/status")
async def model_gateway_status(request: Request) -> dict[str, Any]:
    """Reserved: model gateway status badge."""
    _ = request
    not_implemented("模型网关状态")
