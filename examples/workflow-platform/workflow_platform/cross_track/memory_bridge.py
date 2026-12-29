"""Bridge between workflow run managers/compiler hooks and `SceneMemoryStore`.

The bridge is shared by fixed runs, dynamic runs, and the read-only inspection
routes so all three observe the exact same store instance. Receipt writes are
idempotent per `(scene_id, run_id)` because `SceneMemoryStore` overwrites the
same run case on retry/resume instead of appending duplicate runs.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Literal

from deepagents import SceneMemoryStore
from deepagents.backends import StoreBackend
from langgraph.errors import GraphBubbleUp
from langgraph.store.memory import InMemoryStore

from workflow_platform.cross_track.guards import PlaybookFormat, RunTrackerRegistry
from workflow_platform.cross_track.hooks import NodeHookContext, NodeLifecycleHooks, NodeOutcome
from workflow_platform.cross_track.retrieval import fetch_playbook_context, fetch_playbook_context_sync
from workflow_platform.cross_track.scene_ids import workflow_scene_id

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from deepagents.backends import BackendProtocol

logger = logging.getLogger(__name__)
RunOutcome = Literal["success", "failure"]


def _memory_namespace(_rt: object) -> tuple[str, ...]:
    """Static `StoreBackend` namespace for app-scoped scene memory."""
    return ("workflow-platform-scene-memory",)


def default_scene_backend() -> BackendProtocol:
    """Create an isolated in-memory `StoreBackend` for scene memory."""
    return StoreBackend(store=InMemoryStore(), namespace=_memory_namespace)


class CrossTrackMemoryBridge:
    """Shared scene memory facade for fixed hooks, flow receipts, and lookups."""

    def __init__(
        self,
        store: SceneMemoryStore,
        *,
        playbook_format: PlaybookFormat = "index",
        injection_max_bytes: int = 4000,
    ) -> None:
        """Wrap `store` with retrieval settings and node lifecycle hooks."""
        self.store = store
        self.playbook_format: PlaybookFormat = playbook_format
        self.injection_max_bytes = int(injection_max_bytes)
        self.trackers = RunTrackerRegistry()
        self._node_cited: dict[tuple[str, str], list[str]] = {}
        self._hooks = NodeLifecycleHooks(
            before_node=self.before_node,
            after_node=self.after_node,
            cleanup=self.cleanup_node,
        )

    @classmethod
    def create_default(
        cls,
        *,
        playbook_format: PlaybookFormat = "index",
        injection_max_bytes: int = 4000,
    ) -> CrossTrackMemoryBridge:
        """Build a bridge over a fresh in-memory `StoreBackend`."""
        return cls(
            SceneMemoryStore(backend=default_scene_backend()),
            playbook_format=playbook_format,
            injection_max_bytes=injection_max_bytes,
        )

    @property
    def node_hooks(self) -> NodeLifecycleHooks:
        """Return compiler lifecycle hooks bound to this bridge."""
        return self._hooks

    def cleanup_node(self, ctx: NodeHookContext) -> None:
        """Drop any pending cited IDs for `(run_id, node_id)` on interrupt/exit."""
        if ctx.run_id:
            self._node_cited.pop((ctx.run_id, ctx.node_id), None)

    async def before_node(self, ctx: NodeHookContext) -> str | None:
        """Fetch node playbook context and track cited memory IDs for `agent` nodes."""
        if ctx.node_type != "agent":
            return ""
        context, cited = await fetch_playbook_context(
            self.store,
            ctx.scene_id,
            playbook_format=self.playbook_format,
            injection_max_bytes=self.injection_max_bytes,
        )
        if ctx.run_id:
            self._node_cited[(ctx.run_id, ctx.node_id)] = cited
        return context

    async def after_node(self, ctx: NodeHookContext, outcome: NodeOutcome) -> Mapping[str, Any] | None:
        """Record node receipt (`todos` + `evidence` + `tool_calls`) and return event extras."""
        cited = self._node_cited.pop((ctx.run_id or "", ctx.node_id), []) if ctx.run_id else []
        if ctx.run_id and ctx.node_type in ("agent", "subgraph"):
            try:
                await self._write_node_receipt(ctx, outcome, cited)
            except GraphBubbleUp:
                raise
            except Exception as exc:  # noqa: BLE001 - memory failure must not change run outcome
                logger.warning("scene node receipt skipped for %s: %s", ctx.scene_id, exc)
        extras: dict[str, Any] = {}
        if ctx.node_type == "agent":
            extras["playbook_scene_id"] = ctx.scene_id
            extras["playbook_available"] = bool(outcome.playbook_context.strip())
            extras["playbook_injected"] = bool(outcome.playbook_injected)
        return extras

    async def _write_node_receipt(self, ctx: NodeHookContext, outcome: NodeOutcome, cited: list[str]) -> None:
        """Persist one node `scene_id` run case via `arecord_run_receipt`."""
        status = "completed" if outcome.outcome == "success" else "failed"
        todos = [{"content": f"{ctx.node_id} ({ctx.node_type}, {ctx.title}): 执行并返回结果 [status={status}]", "status": status}]
        evidence = [
            f"scene_id={ctx.scene_id}",
            f"run_id={ctx.run_id}",
            f"workflow_id={ctx.workflow_id}",
            f"node_type={ctx.node_type}",
            f"duration_ms={outcome.duration_ms}",
            f"playbook_available={str(bool(outcome.playbook_context.strip())).lower()}",
            f"playbook_injected={str(outcome.playbook_injected).lower()}",
        ]
        if outcome.error:
            evidence.append(f"error={outcome.error[:1000]}")
        else:
            evidence.append(f"output_keys={sorted(str(k) for k in (outcome.output or {}))}")
        tool_calls = [{"name": f"{ctx.node_type}:{ctx.node_id}", "status": "ok" if status == "completed" else "error"}]
        await self.store.arecord_run_receipt(
            ctx.scene_id,
            str(ctx.run_id),
            outcome.outcome,
            cited_memory_ids=cited or None,
            evidence=evidence,
            todos=todos,
            tool_calls=tool_calls,
            agent_id=f"{ctx.workflow_id}:{ctx.node_id}",
        )

    async def record_flow_receipt(
        self,
        *,
        run_id: str,
        workflow_id: str,
        outcome: RunOutcome,
        todos: Sequence[Mapping[str, Any]],
        evidence: Sequence[str],
        tool_calls: Sequence[Mapping[str, Any]] | None = None,
    ) -> str:
        """Record flow-level receipt under `workflow_scene_id(workflow_id)`; return scene_id."""
        scene_id = workflow_scene_id(workflow_id)
        try:
            await self.store.arecord_run_receipt(
                scene_id,
                run_id,
                outcome,
                evidence=list(evidence),
                todos=list(todos),
                tool_calls=list(tool_calls or ()),
                agent_id=workflow_id,
            )
        except GraphBubbleUp:
            raise
        except Exception as exc:  # noqa: BLE001 - flow receipt failure must not fail/cancel differently
            logger.warning("flow receipt skipped for %s run %s: %s", scene_id, run_id, exc)
        return scene_id

    def sync_node_context(self, scene_id: str) -> str:
        """Synchronous playbook lookup used by tests and utilities."""
        text, _cited = fetch_playbook_context_sync(
            self.store,
            scene_id,
            playbook_format=self.playbook_format,
            injection_max_bytes=self.injection_max_bytes,
        )
        return text


__all__ = ["CrossTrackMemoryBridge", "default_scene_backend"]
