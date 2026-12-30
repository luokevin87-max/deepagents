"""Reserved HTTP tool management routes (B2 fills handlers in place)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from workflow_platform.platform.route_common import not_implemented

router = APIRouter(prefix="/api/v1/agent-tools", tags=["agent-tools"])


@router.get("")
async def list_tools(request: Request) -> dict[str, Any]:
    """Reserved: list tool definitions."""
    _ = request
    not_implemented("工具列表")


@router.post("")
async def create_tool(request: Request) -> dict[str, Any]:
    """Reserved: save tool definition version."""
    _ = request
    not_implemented("新增工具版本")


@router.get("/{tool_id}")
async def get_tool(request: Request, tool_id: str, version: int | None = None) -> dict[str, Any]:
    """Reserved: fetch tool definition."""
    _ = (request, tool_id, version)
    not_implemented("查询工具详情")


@router.get("/{tool_id}/versions")
async def list_tool_versions(request: Request, tool_id: str) -> dict[str, Any]:
    """Reserved: list tool versions."""
    _ = (request, tool_id)
    not_implemented("工具版本列表")


@router.post("/{tool_id}/test")
async def test_tool(request: Request, tool_id: str) -> dict[str, Any]:
    """Reserved: test an HTTP tool with SSRF guards."""
    _ = (request, tool_id)
    not_implemented("测试 HTTP 工具")
