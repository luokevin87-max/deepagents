"""Agent graph assembly skeleton owned by batch B1."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from deepagents.backends import CompositeBackend, StoreBackend
    from langgraph.store.base import BaseStore

    from workflow_platform.platform.bootstrap import AgentPlatformContext
    from workflow_platform.platform.spec import AgentSpec


class AgentGraphFactory:
    """Builds and caches DeepAgents graphs for validated `AgentSpec` objects."""

    def __init__(self, ctx: AgentPlatformContext) -> None:
        """Bind the shared platform context (store, checkpointer, memory, budget registry)."""
        self.ctx = ctx

    async def get_graph(self, spec: AgentSpec, *, cache_key: str | None = None) -> object:
        """Return a compiled graph for `spec`; implemented in ticket 04 (B1)."""
        _ = (spec, cache_key)
        msg = "AgentGraphFactory.get_graph 尚未实现(由票 04 填充)"
        raise NotImplementedError(msg)


def build_composite_backend(*, store: BaseStore, skill_store_backend: StoreBackend, user_mem_backend: StoreBackend) -> CompositeBackend:
    """Build the `/skills/` and `/memories/` CompositeBackend; implemented in ticket 04."""
    _ = (store, skill_store_backend, user_mem_backend)
    msg = "build_composite_backend 尚未实现(由票 04 填充)"
    raise NotImplementedError(msg)
