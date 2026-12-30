"""Reserved agent HITL and publish-approval routes (B1/B2 fill handlers in place).

审计归属约定(防双写): POST /api/v1/agent-approvals/{lg_interrupt_id}/decision 是非流式门面,
票 05 实现时必须复用与 SSE resume_decisions 相同的 ChatService 与原子认领方法, 审计由服务层
认领成功后直写 approval.resume, 因此不加入 _RULES. POST /api/v1/agent-publish-approvals/
{publish_approval_id}/decision 的发布成功或驳回审计由票 07 服务层在幂等落版本和记录审批结果时
直写审计库, 也不加入 _RULES, 避免与 POST /agents/{id}/publish 重复计审计.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from workflow_platform.platform.route_common import not_implemented

router = APIRouter(prefix="/api/v1/agent-approvals", tags=["agent-approvals"])
publish_router = APIRouter(prefix="/api/v1/agent-publish-approvals", tags=["agent-publish-approvals"])


@router.get("")
async def list_agent_approvals(request: Request) -> dict[str, Any]:
    """Reserved: list agent HITL approvals."""
    _ = request
    not_implemented("智能体审批列表")


@router.get("/{lg_interrupt_id}")
async def get_agent_approval(request: Request, lg_interrupt_id: str) -> dict[str, Any]:
    """Reserved: fetch one agent HITL approval."""
    _ = (request, lg_interrupt_id)
    not_implemented("查询智能体审批")


@router.post("/{lg_interrupt_id}/decision")
async def decide_agent_approval(request: Request, lg_interrupt_id: str) -> dict[str, Any]:
    """Reserved: submit an agent HITL approval decision."""
    _ = (request, lg_interrupt_id)
    not_implemented("智能体审批决策")


@publish_router.get("")
async def list_publish_approvals(request: Request) -> dict[str, Any]:
    """Reserved: list publish approval tickets."""
    _ = request
    not_implemented("发布审批列表")


@publish_router.get("/{publish_approval_id}")
async def get_publish_approval(request: Request, publish_approval_id: str) -> dict[str, Any]:
    """Reserved: fetch one publish approval ticket."""
    _ = (request, publish_approval_id)
    not_implemented("查询发布审批")


@publish_router.post("/{publish_approval_id}/decision")
async def decide_publish_approval(request: Request, publish_approval_id: str) -> dict[str, Any]:
    """Reserved: decide a publish approval ticket."""
    _ = (request, publish_approval_id)
    not_implemented("发布审批决策")
