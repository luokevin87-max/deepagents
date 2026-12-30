"""Reserved three-tier memory center routes (B2 fills handlers in place)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from workflow_platform.platform.route_common import not_implemented

router = APIRouter(prefix="/api/v1/agent-memory", tags=["agent-memory"])


@router.get("/overview")
async def memory_overview(request: Request) -> dict[str, Any]:
    """Reserved: memory center left-tree overview."""
    _ = request
    not_implemented("记忆中心总览")


@router.get("/sessions/{thread_id}")
async def memory_session(request: Request, thread_id: str) -> dict[str, Any]:
    """Reserved: session memory inspection."""
    _ = (request, thread_id)
    not_implemented("会话记忆透视")


@router.get("/users/{user_id}")
async def memory_user(request: Request, user_id: str) -> dict[str, Any]:
    """Reserved: user long-term memory files."""
    _ = (request, user_id)
    not_implemented("个人长期记忆查询")


@router.get("/scenes/{scene_id}")
async def memory_scene(request: Request, scene_id: str) -> dict[str, Any]:
    """Reserved: scene memory detail."""
    _ = (request, scene_id)
    not_implemented("场景记忆详情")


@router.post("/scenes/{scene_id}/entries/{memory_id}/revise")
async def revise_memory_entry(request: Request, scene_id: str, memory_id: str) -> dict[str, Any]:
    """Reserved: revise a scene memory entry."""
    _ = (request, scene_id, memory_id)
    not_implemented("修订场景记忆条目")


@router.post("/scenes/{scene_id}/entries/{memory_id}/suspect")
async def suspect_memory_entry(request: Request, scene_id: str, memory_id: str) -> dict[str, Any]:
    """Reserved: mark a scene memory entry suspect."""
    _ = (request, scene_id, memory_id)
    not_implemented("标记场景记忆存疑")


@router.post("/scenes/{scene_id}/consolidate")
async def consolidate_memory_scene(request: Request, scene_id: str) -> dict[str, Any]:
    """Reserved: consolidate scene memory."""
    _ = (request, scene_id)
    not_implemented("巩固场景记忆")
