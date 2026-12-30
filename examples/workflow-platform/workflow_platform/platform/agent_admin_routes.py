"""Reserved agent registry administration routes (B2 fills handlers in place)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from workflow_platform.platform.route_common import not_implemented

router = APIRouter(prefix="/api/v1/agents", tags=["agent-admin"])


@router.post("")
async def create_agent(request: Request) -> dict[str, Any]:
    """Reserved: create agent draft."""
    _ = request
    not_implemented("创建智能体草稿")


@router.get("")
async def list_agents(request: Request) -> dict[str, Any]:
    """Reserved: list agents."""
    _ = request
    not_implemented("智能体列表")


@router.get("/{agent_id}")
async def get_agent(request: Request, agent_id: str) -> dict[str, Any]:
    """Reserved: fetch agent summary."""
    _ = (request, agent_id)
    not_implemented("查询智能体详情")


@router.get("/{agent_id}/draft")
async def get_agent_draft(request: Request, agent_id: str) -> dict[str, Any]:
    """Reserved: fetch agent draft."""
    _ = (request, agent_id)
    not_implemented("读取智能体草稿")


@router.put("/{agent_id}/draft")
async def save_agent_draft(request: Request, agent_id: str) -> dict[str, Any]:
    """Reserved: save agent draft with optimistic lock."""
    _ = (request, agent_id)
    not_implemented("保存智能体草稿")


@router.post("/{agent_id}/validate")
async def validate_agent(request: Request, agent_id: str) -> dict[str, Any]:
    """Reserved: run six publish gates."""
    _ = (request, agent_id)
    not_implemented("智能体发布校验")


@router.post("/{agent_id}/publish")
async def publish_agent(request: Request, agent_id: str) -> dict[str, Any]:
    """Reserved: publish agent version."""
    _ = (request, agent_id)
    not_implemented("发布智能体版本")


@router.get("/{agent_id}/versions")
async def list_agent_versions(request: Request, agent_id: str) -> dict[str, Any]:
    """Reserved: list immutable agent versions."""
    _ = (request, agent_id)
    not_implemented("智能体版本列表")


@router.get("/{agent_id}/versions/{version}")
async def get_agent_version(request: Request, agent_id: str, version: int) -> dict[str, Any]:
    """Reserved: fetch immutable agent version."""
    _ = (request, agent_id, version)
    not_implemented("查询智能体版本")


@router.post("/{agent_id}/versions/{version}/status")
async def update_agent_version_status(request: Request, agent_id: str, version: int) -> dict[str, Any]:
    """Reserved: switch version lifecycle status."""
    _ = (request, agent_id, version)
    not_implemented("智能体版本上下线")


@router.post("/{agent_id}/internal/eval-status")
async def update_eval_status(request: Request, agent_id: str) -> dict[str, Any]:
    """Reserved: internal evaluation status callback."""
    _ = (request, agent_id)
    not_implemented("内部评测状态回调")


@router.get("/{agent_id}/publish-approvals")
async def list_publish_approvals(request: Request, agent_id: str) -> dict[str, Any]:
    """Reserved: list publish approvals for an agent."""
    _ = (request, agent_id)
    not_implemented("智能体发布审批列表")
