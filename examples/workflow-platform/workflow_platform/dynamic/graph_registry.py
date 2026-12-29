"""Platform graph registry mapping `graph_id` to cached graph factories."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

    from langgraph.graph.state import CompiledStateGraph

GraphFactory = Callable[..., "CompiledStateGraph[Any, Any, Any, Any]"]


class GraphRegistry:
    """Registry of graph factories with lazy compile-once caching (Loader contract)."""

    def __init__(self) -> None:
        """Initialize empty factory and cache maps."""
        self._factories: dict[str, GraphFactory] = {}
        self._kinds: dict[str, str] = {}
        self._metadata: dict[str, dict[str, Any]] = {}
        self._cache: dict[str, CompiledStateGraph[Any, Any, Any, Any]] = {}

    def register(
        self,
        graph_id: str,
        factory: GraphFactory,
        *,
        kind: str = "dynamic",
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        """Register or replace a graph factory and invalidate its cached instance."""
        self._factories[graph_id] = factory
        self._kinds[graph_id] = kind
        self._metadata[graph_id] = dict(metadata or {})
        self._cache.pop(graph_id, None)

    def register_fixed_workflow(
        self,
        graph_id: str,
        ir: Mapping[str, Any],
        *,
        compile_fn: Callable[..., CompiledStateGraph[Any, Any, Any, Any]],
        compile_kwargs: Mapping[str, Any] | None = None,
    ) -> None:
        """Register a fixed IR workflow compilation entry as a `kind="fixed"` graph."""
        kwargs = dict(compile_kwargs or {})

        def _factory(**_: Any) -> CompiledStateGraph[Any, Any, Any, Any]:
            return compile_fn(dict(ir), **kwargs)

        self.register(graph_id, _factory, kind="fixed", metadata={"workflow_id": ir.get("workflow_id"), "title": ir.get("title")})

    def has(self, graph_id: str) -> bool:
        """Return whether `graph_id` is registered."""
        return graph_id in self._factories

    def catalog(self) -> list[dict[str, Any]]:
        """Return sorted catalog entries for registered graphs."""
        return [
            {
                "graph_id": graph_id,
                "kind": self._kinds[graph_id],
                "loaded": graph_id in self._cache,
                "metadata": dict(self._metadata[graph_id]),
            }
            for graph_id in sorted(self._factories)
        ]

    def get_or_load(self, graph_id: str, **kwargs: Any) -> CompiledStateGraph[Any, Any, Any, Any]:
        """Return cached compiled graph, invoking its factory at most once.

        Raises:
            KeyError: If `graph_id` is not registered.
        """
        if graph_id not in self._factories:
            msg = f"未注册的 graph_id: {graph_id}"
            raise KeyError(msg)
        if graph_id not in self._cache:
            self._cache[graph_id] = self._factories[graph_id](**kwargs)
        return self._cache[graph_id]
