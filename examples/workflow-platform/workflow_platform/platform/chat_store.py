"""Compound chat storage delegation with the frozen five-method service contract."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from workflow_platform.platform.bootstrap import AgentPlatformContext
    from workflow_platform.platform.store_base import PlatformStore


class ChatStore:
    """Executes compound chat operations through relational store methods."""

    def __init__(self, ctx: AgentPlatformContext) -> None:
        """Bind the platform context."""
        self.ctx = ctx

    def _relational(self) -> PlatformStore:
        if self.ctx is None:
            msg = "ChatStore 尚未实现: ctx 未绑定"
            raise NotImplementedError(msg)
        relational = self.ctx.relational
        if relational is None:
            msg = "平台关系存储未初始化"
            raise RuntimeError(msg)
        return relational

    async def create_thread(self, *, thread_id: str, agent_id: str, agent_version: int, user_id: str) -> dict[str, Any]:
        """Create a conversation thread row."""
        return await self._relational().create_agent_thread(thread_id=thread_id, agent_id=agent_id, agent_version=agent_version, user_id=user_id)

    async def get_thread(self, thread_id: str) -> dict[str, Any] | None:
        """Fetch a thread row by ID."""
        return await self._relational().get_agent_thread(thread_id)

    async def append_event(self, *, run_id: str, thread_id: str, event_type: str, data: Mapping[str, Any]) -> dict[str, Any]:
        """Append the next sequenced event for a run."""
        relational = self._relational()
        rows = await relational.list_chat_events(run_id, 0)
        next_seq = max((int(item["seq"]) for item in rows), default=0) + 1
        return await relational.append_chat_event(run_id=run_id, seq=next_seq, thread_id=thread_id, event_type=event_type, data=dict(data))

    async def claim_resume(self, *, run_id: str, thread_id: str, request_id: str, lg_interrupt_ids: Sequence[str]) -> dict[str, Any]:
        """Atomically claim interrupted approvals for resume."""
        return await self._relational().claim_chat_resume(
            run_id=run_id, thread_id=thread_id, request_id=request_id, lg_interrupt_ids=lg_interrupt_ids
        )

    async def release_resume(self, run_id: str, request_id: str) -> int:
        """Release a claimed resume lease back to pending."""
        return await self._relational().release_chat_resume_claim(run_id, request_id)
