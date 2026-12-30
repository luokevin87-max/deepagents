"""Storage protocol, errors, and shared row helpers for platform persistence."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime


class PlatformStoreError(Exception):
    """Base exception for agent platform relational storage errors."""


class AgentDraftConflictError(PlatformStoreError):
    """草稿或版本冲突: 记录已存在, 内容不同, 或修订版本不一致."""

    def __init__(self, detail: str = "草稿或版本冲突, 请检查记录是否已存在或重新加载最新修订") -> None:
        """Initialize with a Chinese conflict message."""
        super().__init__(detail)


class ThreadBusyError(PlatformStoreError):
    """同一对话会话已有进行中的运行, 不能并发启动新运行."""

    def __init__(self, detail: str = "当前会话已有进行中的运行, 请等待完成或先取消后再发起") -> None:
        """Initialize with a Chinese busy message."""
        super().__init__(detail)


class AgentRunConflictError(PlatformStoreError):
    """运行 run_id 主键已存在, 不允许覆盖已有运行."""

    def __init__(self, detail: str = "运行 run_id 已存在, 不能重复创建或覆盖运行记录") -> None:
        """Initialize with a Chinese conflict message."""
        super().__init__(detail)


class AgentStoreNotFoundError(PlatformStoreError):
    """请求的平台存储记录不存在."""

    def __init__(self, detail: str = "请求的平台存储记录不存在") -> None:
        """Initialize with a Chinese not-found message."""
        super().__init__(detail)


class PlatformStore(Protocol):
    """Async contract shared by Postgres and in-memory platform stores."""

    async def init(self) -> None:
        """Initialize schema and connection pool."""

    async def close(self) -> None:
        """Close storage resources."""

    async def create_draft(self, *, agent_id: str, spec: dict[str, Any], updated_by: str = "") -> dict[str, Any]:
        """Create a new revision-1 draft."""

    async def get_draft(self, agent_id: str) -> dict[str, Any] | None:
        """Fetch a draft by agent id."""

    async def save_draft(self, *, agent_id: str, spec: dict[str, Any], expected_revision: int, updated_by: str = "") -> dict[str, Any]:
        """Atomically update a draft when expected_revision matches."""

    async def list_drafts(self) -> list[dict[str, Any]]:
        """List drafts ordered by agent id."""

    async def delete_draft(self, agent_id: str) -> None:
        """Delete a draft by agent id."""

    async def insert_agent_version(
        self,
        *,
        agent_id: str,
        version: int,
        spec: dict[str, Any],
        status: str = "staging",
        owner: str = "",
        risk_level: str = "low",
        change_note: str = "",
        published_by: str = "",
        yaml_commit_sha: str = "",
    ) -> dict[str, Any]:
        """Insert an immutable version or return the existing sha-identical row."""

    async def get_agent_version(self, agent_id: str, version: int) -> dict[str, Any] | None:
        """Fetch one immutable agent version."""

    async def get_latest_agent_version(self, agent_id: str, *, include_deprecated: bool = False) -> dict[str, Any] | None:
        """Fetch highest-numbered version, excluding deprecated rows by default."""

    async def list_agent_versions(self, agent_id: str, *, include_deprecated: bool = True) -> list[dict[str, Any]]:
        """List immutable versions ordered descending by version."""

    async def update_agent_version_status(self, agent_id: str, version: int, status: str) -> dict[str, Any]:
        """Update lifecycle status and deprecated flag without mutating spec."""

    async def upsert_runtime_assistant(self, *, assistant_id: str, graph_id: str = "agent_factory", config: dict[str, Any]) -> dict[str, Any]:
        """Upsert a runtime assistant projection."""

    async def get_runtime_assistant(self, assistant_id: str) -> dict[str, Any] | None:
        """Fetch a runtime assistant by id."""

    async def list_runtime_assistants(self) -> list[dict[str, Any]]:
        """List runtime assistant projections."""

    async def delete_runtime_assistant(self, assistant_id: str) -> None:
        """Delete a runtime assistant projection."""

    async def create_agent_thread(
        self,
        *,
        thread_id: str,
        agent_id: str,
        agent_version: int,
        user_id: str = "",
        scene_id: str = "",
        title: str = "",
        meta: dict[str, Any] | None = None,
        spec_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a conversation thread."""

    async def get_agent_thread(self, thread_id: str) -> dict[str, Any] | None:
        """Fetch a thread by id."""

    async def list_agent_threads(self, *, user_id: str | None = None, agent_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        """List threads with optional filters."""

    async def touch_agent_thread(self, thread_id: str) -> None:
        """Refresh thread updated_at timestamp."""

    async def create_chat_run(
        self,
        *,
        run_id: str,
        thread_id: str,
        agent_id: str,
        agent_version: int,
        request_id: str,
        input_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a pending chat run enforcing active-thread uniqueness."""

    async def get_chat_run(self, run_id: str) -> dict[str, Any] | None:
        """Fetch a chat run by id."""

    async def get_chat_run_by_request(self, thread_id: str, request_id: str) -> dict[str, Any] | None:
        """Fetch an idempotent chat run by thread and request id."""

    async def list_chat_runs(self, *, thread_id: str | None = None, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """List chat runs with optional filters."""

    async def update_chat_run_status(
        self,
        run_id: str,
        status: str,
        *,
        error: str | None = None,
        expected_status: str | None = None,
        total_tokens: int | None = None,
        cost_usd: float | None = None,
    ) -> bool:
        """Conditionally update chat run status, returning True on one affected row."""

    async def append_chat_event(self, *, run_id: str, seq: int, thread_id: str, event_type: str, data: dict[str, Any]) -> dict[str, Any]:
        """Persist a per-run sequenced event."""

    async def list_chat_events(self, run_id: str, after_seq: int = 0, limit: int | None = None) -> list[dict[str, Any]]:
        """List run events with seq greater than after_seq."""

    async def insert_agent_run_request(self, *, request_id: str, run_id: str, thread_id: str, kind: str) -> dict[str, Any]:
        """Insert an idempotent request-to-run mapping and return the stored row."""

    async def get_agent_run_request(self, request_id: str) -> dict[str, Any] | None:
        """Fetch a run request mapping."""

    async def insert_agent_approval(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Insert an approval row or return the existing row."""

    async def get_agent_approval(self, lg_interrupt_id: str) -> dict[str, Any] | None:
        """Fetch an approval by LangGraph interrupt id."""

    async def list_agent_approvals(
        self,
        *,
        status: str | None = None,
        run_id: str | None = None,
        thread_id: str | None = None,
        agent_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """List approvals with optional equality filters."""

    async def update_agent_approval(
        self,
        lg_interrupt_id: str,
        *,
        status: str,
        expected_status: str | None = None,
        decisions: list[dict[str, Any]] | None = None,
        request_id: str | None = None,
        lease_until: datetime | None = None,
        resolved_by: str | None = None,
    ) -> bool:
        """Conditionally update an approval row."""

    async def claim_chat_resume(
        self,
        *,
        run_id: str,
        thread_id: str,
        request_id: str,
        lg_interrupt_ids: Sequence[str],
        lease_seconds: float = 60.0,
    ) -> dict[str, Any]:
        """Atomically claim interrupted approvals for resume with lease."""

    async def release_chat_resume_claim(self, run_id: str, request_id: str, *, restore_interrupted: bool = True) -> int:
        """Release matching resuming approvals back to pending and remove request mapping."""

    async def reap_expired_agent_approval_leases(self, *, now: datetime | None = None) -> int:
        """Reset expired resuming approval leases back to pending."""

    async def cancel_pending_agent_approvals(self, run_id: str, *, resolved_by: str = "") -> int:
        """Cancel all pending approvals of a run and record resolution metadata."""
