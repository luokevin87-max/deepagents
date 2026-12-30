"""Agent conversation execution service skeleton owned by batch B1."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping, Sequence

    from workflow_platform.platform.bootstrap import AgentPlatformContext


async def _stream_not_implemented(message: str) -> AsyncIterator[dict[str, Any] | None]:
    if not message:
        yield None
    raise NotImplementedError(message)


class ChatService:
    """Coordinates run persistence, graph execution, HITL resume, and SSE fanout."""

    def __init__(self, ctx: AgentPlatformContext) -> None:
        """Bind the platform context."""
        self.ctx = ctx

    async def start_run(self, *, thread_id: str, input_text: str, request_id: str, user_id: str) -> dict[str, Any]:
        """Start a new run on an existing thread; implemented by B1."""
        _ = (thread_id, input_text, request_id, user_id)
        msg = "ChatService.start_run 尚未实现(由 B1 填充)"
        raise NotImplementedError(msg)

    def subscribe_run_stream(self, run_id: str, *, last_seq: int = 0) -> AsyncIterator[dict[str, Any] | None]:
        """Return an async iterator of run events; placeholder fails when iterated."""
        _ = (run_id, last_seq)
        msg = "ChatService.subscribe_run_stream 尚未实现(由 B1 填充)"
        return _stream_not_implemented(msg)

    async def resume_run(
        self,
        *,
        thread_id: str,
        resume_decisions: Mapping[str, Sequence[Mapping[str, Any]]],
        request_id: str,
        user_id: str,
    ) -> dict[str, Any]:
        """Resume an interrupted thread with human decisions; implemented by B1."""
        _ = (thread_id, resume_decisions, request_id, user_id)
        msg = "ChatService.resume_run 尚未实现(由 B1 填充)"
        raise NotImplementedError(msg)

    async def cancel_run(self, run_id: str, *, user_id: str = "") -> dict[str, Any]:
        """Cancel a pending/running/interrupted run; implemented by B1."""
        _ = (run_id, user_id)
        msg = "ChatService.cancel_run 尚未实现(由 B1 填充)"
        raise NotImplementedError(msg)

    async def get_thread_state(self, thread_id: str) -> dict[str, Any]:
        """Return whitelisted thread state; implemented by B1."""
        _ = thread_id
        msg = "ChatService.get_thread_state 尚未实现(由 B1 填充)"
        raise NotImplementedError(msg)
