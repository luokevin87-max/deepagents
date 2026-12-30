"""Skeleton bootstrap and reserved route checks."""

from __future__ import annotations

import inspect

from deepagents import SceneMemoryStore
from deepagents.backends import StoreBackend
from fastapi.testclient import TestClient
from langgraph.store.memory import InMemoryStore

import workflow_platform.server.app  # noqa: F401 - initialize server package before audit import
from workflow_platform.audit import _RULES
from workflow_platform.platform import bootstrap
from workflow_platform.platform.bootstrap import (
    AGENT_GRAPH_FACTORY_ID,
    AgentPlatformContext,
    init_agent_platform,
)
from workflow_platform.platform.registry_bootstrap import init_registry_bootstrap
from workflow_platform.platform.runtime_bootstrap import init_runtime_bootstrap
from workflow_platform.server.app import create_app


def test_bootstrap_context_store_backends_and_shared_budget_registry() -> None:
    app = create_app()
    with TestClient(app) as client:
        ctx = app.state.agent_platform
        assert isinstance(ctx, AgentPlatformContext)
        assert isinstance(ctx.store, InMemoryStore)
        assert ctx.store is not None
        assert ctx.checkpointer is app.state.checkpointer
        assert isinstance(ctx.scene_store_backend, StoreBackend)
        assert isinstance(ctx.scene_memory_store, SceneMemoryStore)
        assert ctx.scene_memory_store.backend is ctx.scene_store_backend
        assert app.state.memory_bridge.store is ctx.scene_memory_store

        async def _check_bound_store() -> None:
            await ctx.scene_store_backend.awrite("/b0_probe.txt", "bound-store")

        client.portal.call(_check_bound_store)
        assert client.portal.call(ctx.store.aget, ("agent_platform", "scene_mem"), "/b0_probe.txt") is not None
        assert ctx.budget_registry is not None
        assert ctx.relational is not None
        assert AGENT_GRAPH_FACTORY_ID == "agent_factory"
        resp = client.get("/api/v1/agent-runtime/assistants")
        assert resp.status_code == 200 and resp.json() == {"assistants": []}


def test_reserved_routes_return_json_501_and_import_time_aggregation() -> None:
    assert isinstance(bootstrap.platform_router, type(bootstrap.platform_router))
    with TestClient(create_app()) as client:
        probes = [
            ("POST", "/api/v1/agent-runtime/threads", {}),
            ("GET", "/api/v1/agent-runtime/threads", None),
            ("POST", "/api/v1/agent-runtime/threads/t1/runs/stream", {}),
            ("GET", "/api/v1/agent-runtime/runs/r1/stream", None),
            ("GET", "/api/v1/agent-runtime/models", None),
            ("GET", "/api/v1/agent-runtime/model-gateway/status", None),
            ("POST", "/api/v1/agents", {}),
            ("GET", "/api/v1/agents/a1", None),
            ("PUT", "/api/v1/agents/a1/draft", {}),
            ("POST", "/api/v1/agent-tools", {}),
            ("POST", "/api/v1/agent-tools/t1/test", {}),
            ("GET", "/api/v1/agent-skills", None),
            ("GET", "/api/v1/agent-skills/sk1/versions", None),
            ("GET", "/api/v1/agent-memory/overview", None),
            ("POST", "/api/v1/agent-memory/scenes/s1/consolidate", {}),
            ("GET", "/api/v1/agent-approvals", None),
            ("POST", "/api/v1/agent-approvals/abc/decision", {}),
            ("GET", "/api/v1/agent-publish-approvals", None),
            ("POST", "/api/v1/agent-publish-approvals/pa1/decision", {}),
        ]
        for method, path, body in probes:
            resp = client.request(method, path, json=body)
            assert resp.status_code == 501, (method, path, resp.text)
            assert "application/json" in resp.headers["content-type"]
            assert "尚未实现" in resp.json()["detail"]

    assert not any(rule.match("POST", "/api/v1/agent-runtime/threads/t/runs/stream") for rule in _RULES)
    assert inspect.iscoroutinefunction(init_runtime_bootstrap)
    assert inspect.iscoroutinefunction(init_registry_bootstrap)
    assert inspect.iscoroutinefunction(init_agent_platform)


def test_bootstrap_signatures_and_init_bootstrap_export() -> None:
    params = list(inspect.signature(AgentPlatformContext).parameters.values())
    assert [p.name for p in params[:7]] == [
        "store",
        "checkpointer",
        "settings",
        "app",
        "scene_store_backend",
        "scene_memory_store",
        "budget_registry",
    ]
    assert all(p.default is inspect.Parameter.empty for p in params[:7])
    init_params = list(inspect.signature(init_agent_platform).parameters.values())
    assert [p.name for p in init_params] == ["stack", "app", "settings", "checkpointer"]
    for fn in (init_runtime_bootstrap, init_registry_bootstrap):
        assert [p.name for p in inspect.signature(fn).parameters.values()] == ["ctx", "stack"]


def test_explicit_scene_memory_store_override_and_temp_attr_cleanup() -> None:
    custom_backend = StoreBackend(store=InMemoryStore(), namespace=lambda _rt: ("custom_scene",))
    custom_sms = SceneMemoryStore(backend=custom_backend)
    app = create_app(scene_memory_store=custom_sms)
    with TestClient(app) as client:
        ctx = app.state.agent_platform
        assert ctx.scene_memory_store is custom_sms
        assert ctx.scene_store_backend is custom_backend
        assert app.state.memory_bridge.store is custom_sms
        assert not hasattr(app.state, "agent_platform_scene_override")
        assert client.get("/api/v1/agent-runtime/assistants").status_code == 200
