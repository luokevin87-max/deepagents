"""Agent registry draft and summary persistence service."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from workflow_platform.platform.registry_helpers import collect_summaries, conflict_message
from workflow_platform.platform.store_base import AgentDraftConflictError, AgentStoreNotFoundError

if TYPE_CHECKING:
    from workflow_platform.platform.bootstrap import AgentPlatformContext
    from workflow_platform.platform.store_base import PlatformStore

REGISTRY_STORE_CACHE_KEY = "agent_registry_store"


class AgentRegistryStore:
    """Coordinates agent draft persistence and draft/published summary merging."""

    def __init__(self, ctx: AgentPlatformContext) -> None:
        """Bind the platform context."""
        self.ctx = ctx

    def _relational(self) -> PlatformStore:
        store = getattr(self.ctx, "relational", None) if self.ctx is not None else None
        if store is None:
            msg = "AgentRegistryStore 尚未绑定关系存储"
            raise NotImplementedError(msg)
        return store

    async def create_draft(self, *, agent_id: str, spec: Mapping[str, Any], updated_by: str = "") -> dict[str, Any]:
        """Create a revision-1 draft or raise `AgentDraftConflictError` with Chinese detail."""
        store = self._relational()
        try:
            row = await store.create_draft(agent_id=agent_id, spec=dict(spec), updated_by=updated_by)
        except AgentDraftConflictError as exc:
            msg = f"智能体草稿已存在 (agent_id={agent_id}), 请更换 ID 或直接编辑已有草稿"
            raise AgentDraftConflictError(msg) from exc
        return {**row, "status": "draft"}

    async def save_draft(self, *, agent_id: str, spec: Mapping[str, Any], expected_revision: int, updated_by: str = "") -> dict[str, Any]:
        """Atomically save a draft when `expected_revision` matches, else raise conflict."""
        store = self._relational()
        existing = await store.get_draft(agent_id)
        if existing is None:
            raise AgentStoreNotFoundError
        merged_spec = dict(spec)
        existing_spec = existing.get("spec")
        existing_eval = existing_spec.get("eval_status") if isinstance(existing_spec, Mapping) else None
        if existing_eval is not None:
            merged_spec["eval_status"] = existing_eval
        else:
            merged_spec.pop("eval_status", None)
        try:
            row = await store.save_draft(
                agent_id=agent_id,
                spec=merged_spec,
                expected_revision=expected_revision,
                updated_by=updated_by,
            )
        except AgentDraftConflictError as exc:
            current = await store.get_draft(agent_id)
            cur_rev = int(current["revision"]) if current is not None and current.get("revision") is not None else None
            msg = conflict_message(expected_revision, cur_rev)
            raise AgentDraftConflictError(msg) from exc
        return {**row, "status": "draft"}

    async def get_draft(self, agent_id: str) -> dict[str, Any] | None:
        """Fetch a draft row by `agent_id` (with `status: draft` tag) or `None`."""
        row = await self._relational().get_draft(agent_id)
        return {**row, "status": "draft"} if row is not None else None

    async def list_summaries(self, *, limit: int = 200) -> list[dict[str, Any]]:
        """List merged draft and published summaries sorted by `agent_id`."""
        return await collect_summaries(self._relational(), limit=limit, pg_dsn=self.ctx.pg_dsn)

    async def insert_published_version(self, *, agent_id: str, version: int, spec: Mapping[str, Any]) -> dict[str, Any]:
        """Insert an immutable staging version row (extended by publish flow tickets)."""
        store = self._relational()
        return await store.insert_agent_version(agent_id=agent_id, version=version, spec=dict(spec))


def get_agent_registry_store(ctx: AgentPlatformContext) -> AgentRegistryStore:
    """Return the context-cached `AgentRegistryStore` singleton."""
    cached = ctx.extras.get(REGISTRY_STORE_CACHE_KEY)
    if isinstance(cached, AgentRegistryStore):
        return cached
    service = AgentRegistryStore(ctx)
    ctx.extras[REGISTRY_STORE_CACHE_KEY] = service
    return service
