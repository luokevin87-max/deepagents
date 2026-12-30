"""Reserved skill package management routes (B2 fills handlers in place)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from workflow_platform.platform.route_common import not_implemented

router = APIRouter(prefix="/api/v1/agent-skills", tags=["agent-skills"])


@router.get("")
async def list_skills(request: Request) -> dict[str, Any]:
    """Reserved: list skill packages."""
    _ = request
    not_implemented("技能包列表")


@router.post("")
async def save_skill(request: Request) -> dict[str, Any]:
    """Reserved: save skill package version."""
    _ = request
    not_implemented("保存技能包版本")


@router.get("/{skill_id}")
async def get_skill(request: Request, skill_id: str, version: int | None = None) -> dict[str, Any]:
    """Reserved: fetch skill package."""
    _ = (request, skill_id, version)
    not_implemented("查询技能包详情")


@router.get("/{skill_id}/versions")
async def list_skill_versions(request: Request, skill_id: str) -> dict[str, Any]:
    """Reserved: list skill package versions."""
    _ = (request, skill_id)
    not_implemented("技能包版本列表")
