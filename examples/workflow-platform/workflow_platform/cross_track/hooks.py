"""Pure lifecycle hook contracts for compiler node-level cross-track hooks."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True)
class NodeHookContext:
    """Context handed to before/after node hooks for one node invocation."""

    run_id: str | None
    workflow_id: str
    node_id: str
    node_type: str
    title: str
    scene_id: str
    inputs: Mapping[str, Any]


@dataclass(frozen=True)
class NodeOutcome:
    """Completion or failure summary passed to `after_node` hooks."""

    outcome: Literal["success", "failure"]
    output: Mapping[str, Any] | None = None
    error: str | None = None
    duration_ms: int = 0
    playbook_context: str = ""
    playbook_injected: bool = False


NodeBeforeHook = Callable[[NodeHookContext], Awaitable[str | None]]
NodeAfterHook = Callable[[NodeHookContext, NodeOutcome], Awaitable[Mapping[str, Any] | None]]


@dataclass(frozen=True)
class NodeLifecycleHooks:
    """Async lifecycle hooks attached by `compile_workflow(node_hooks=...)`.

    `before_node` returns an optional playbook context string injected into
    agent nodes; `after_node` returns extra JSON-safe metadata merged into the
    `node.completed` event payload (such as `playbook_injected`).
    """

    before_node: NodeBeforeHook
    after_node: NodeAfterHook
    cleanup: Callable[[NodeHookContext], None] | None = None


__all__ = ["NodeHookContext", "NodeLifecycleHooks", "NodeOutcome"]
