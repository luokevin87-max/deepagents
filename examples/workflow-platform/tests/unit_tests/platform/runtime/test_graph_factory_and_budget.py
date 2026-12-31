"""Graph factory middleware, memory isolation, and budget four-state tests."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables.config import var_child_runnable_config

from workflow_platform.cross_track.guards import BudgetGuardMiddleware, RunTrackerRegistry, WorkflowBudgetExceededError
from workflow_platform.platform import graph_factory as gf_module
from workflow_platform.platform.budget_tracker import clear_run_budget, prepare_run_budget
from workflow_platform.platform.graph_factory import build_composite_backend
from workflow_platform.platform.model_resolver import OfflineDemoChatModel
from workflow_platform.platform.spec import AgentSpec, validate_agent_spec

if TYPE_CHECKING:
    from langgraph.graph.state import CompiledStateGraph as AnyGraph
from workflow_platform.server.app import create_app


def _spec(**overrides: Any) -> AgentSpec:
    payload: dict[str, Any] = {
        "agent_id": "budget_demo_agent",
        "title": "预算演示",
        "model": "offline-demo",
        "system_prompt": "你是测试助手",
        "memory_enabled": True,
        "memory_files": ["/memories/AGENTS.md"],
        "memory_injection_max_lines": 33,
        "memory_injection_max_bytes": 4096,
        "no_progress_threshold": 0,
    }
    payload.update(overrides)
    return validate_agent_spec(payload)


def test_composite_backend_routes_only_skills_and_memories() -> None:
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform
        composite = build_composite_backend(
            store=ctx.store,
            skill_store_backend=ctx.scene_store_backend,
            user_mem_backend=ctx.scene_store_backend,
        )
        routes = composite.routes
        assert "/skills/" in routes and "/memories/" in routes and "/memory/" not in routes


async def test_graph_cache_middleware_and_memory_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []
    original_cda = gf_module.create_deep_agent

    def _spy(**kwargs: Any) -> AnyGraph:
        captured.append(kwargs)
        return original_cda(**kwargs)

    monkeypatch.setattr(gf_module, "create_deep_agent", _spy)
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform
        assert isinstance(ctx.graph_factory, gf_module.AgentGraphFactory)
        spec = _spec(tools=[{"tool_id": "contract_risk_check", "tool_version": 1}])
        g1 = await ctx.graph_factory.get_graph(spec, cache_key="pin-k1")
        g2 = await ctx.graph_factory.get_graph(spec, cache_key="pin-k1")
        assert g1 is g2 and len(captured) == 1
        call = captured[0]
        assert call["model"] is not None and "memory" not in call
        types = [type(m).__name__ for m in call["middleware"]]
        assert {"TodoListMiddleware", "MemoryMiddleware", "ModelCallLimitMiddleware", "ToolCallLimitMiddleware", "BudgetGuardMiddleware"} <= set(
            types
        )
        assert "NoProgressMiddleware" not in types
        mem_mw = next(m for m in call["middleware"] if type(m).__name__ == "MemoryMiddleware")
        assert (getattr(mem_mw, "max_lines", None) or mem_mw._max_lines) == 33
        assert (getattr(mem_mw, "max_bytes", None) or mem_mw._max_bytes) == 4096
        budgets = [m for m in call["middleware"] if isinstance(m, BudgetGuardMiddleware)]
        assert budgets and all(b._registry is ctx.budget_registry for b in budgets)

        await ctx.graph_factory.get_graph(_spec(no_progress_threshold=3), cache_key="np-3")
        assert "NoProgressMiddleware" in [type(m).__name__ for m in captured[-1]["middleware"]]

        for uid, text in (("u1", "记住:偏好蓝色"), ("u2", "你好")):
            thread_id = f"th_mem_{uid}"
            async for _ in g1.astream(
                {"messages": [{"role": "user", "content": text}]},
                config={"configurable": {"thread_id": thread_id, "user_id": uid}},
                context={"user_id": uid, "thread_id": thread_id},
                stream_mode=["messages", "updates", "custom"],
                subgraphs=True,
            ):
                pass
        item = await ctx.store.aget(("agent_platform", "user_mem", "u1"), "/AGENTS.md")
        assert item is not None and "偏好蓝色" in str(item.value)
        assert await ctx.store.aget(("agent_platform", "user_mem", "u2"), "/AGENTS.md") is None


async def test_budget_four_states_and_real_middleware_guard() -> None:
    registry = RunTrackerRegistry()
    tid = "th_budget_states"
    mw = BudgetGuardMiddleware(registry=registry, reservation_tokens=20.0)
    request = ModelRequest(model=OfflineDemoChatModel(), messages=[HumanMessage(content="hi")])

    async def _handler(_req: ModelRequest) -> ModelResponse:
        return ModelResponse(result=[AIMessage(content="ok", usage_metadata={"input_tokens": 60, "output_tokens": 40, "total_tokens": 100})])

    token = var_child_runnable_config.set({"configurable": {"thread_id": tid}})
    try:
        # 1) Unregistered does not intercept even with huge token usage.
        resp = await mw.awrap_model_call(request, _handler)
        assert isinstance(resp, ModelResponse)
        assert registry.get(tid) is None

        # 2) New run clears residual tracker and non-empty budget keys registered.
        stale = registry.register(tid, budget={"max_total_tokens": 99999})
        stale.used_tokens = 888
        prepare_run_budget(
            registry,
            thread_id=tid,
            run_id="r1",
            workflow_name="wf",
            budget_ceiling={"max_total_tokens": 80, "max_cost_usd": None},
        )
        fresh = registry.get(tid)
        assert fresh is not None and fresh is not stale and fresh.used_tokens == 0 and fresh.token_limit == 80
        assert fresh.cost_limit is None

        # Registered over-limit intercepts on subsequent model call after usage settles past limit.
        with pytest.raises(WorkflowBudgetExceededError, match="预算超限"):
            await mw.awrap_model_call(request, _handler)
        with pytest.raises(WorkflowBudgetExceededError, match="预算超限"):
            await mw.awrap_model_call(request, _handler)

        # 3) Simulated interrupted state keeps exact tracker and accumulated tokens without reset.
        kept_tokens = fresh.used_tokens
        assert registry.get(tid) is fresh and registry.get(tid).used_tokens == kept_tokens

        # 4) Terminal cleanup removes tracker; next new run resets counters from zero.
        clear_run_budget(registry, tid)
        assert registry.get(tid) is None
        prepare_run_budget(registry, thread_id=tid, run_id="r2", workflow_name="wf", budget_ceiling={"max_total_tokens": None})
        next_tracker = registry.get(tid)
        assert next_tracker is not None and next_tracker.used_tokens == 0 and next_tracker.token_limit is None
    finally:
        var_child_runnable_config.reset(token)


class _LoopToolModel(OfflineDemoChatModel):
    """Always requests one tool call to exercise budget guard on real graph."""

    def _decide(self, messages: list[Any]) -> tuple[str, list[dict[str, Any]]]:
        if len(messages) > 8:
            return "循环已结束", []
        return "继续调用", [{"name": "contract_risk_check", "args": {"contract_no": "X", "amount": 1}, "id": f"c-{len(messages)}"}]


def test_budget_via_real_http_runs_and_interrupted_retention() -> None:
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform
        ctx.extras["chat_model_factory"] = lambda _name: _LoopToolModel()
        spec = {
            "agent_id": "budget_http_agent",
            "title": "预算 HTTP",
            "model": "offline-demo",
            "system_prompt": "助手",
            "tools": [{"tool_id": "contract_risk_check", "tool_version": 1}],
            "budget_ceiling": {"max_total_tokens": 10},
            "no_progress_threshold": 0,
        }
        resp = client.post("/api/v1/agents", json={"spec": spec})
        assert resp.status_code == 200, resp.text
        tid = client.post("/api/v1/agent-runtime/threads", json={"agent_id": "budget_http_agent"}).json()["thread_id"]
        body = client.post(f"/api/v1/agent-runtime/threads/{tid}/runs/stream", json={"input": "调用工具", "request_id": "b1"}).text
        assert "run.failed" in body and "预算超限" in body
        assert ctx.budget_registry.get(tid) is None

        ctx.extras.pop("chat_model_factory", None)
        hitl_spec = {
            **spec,
            "agent_id": "budget_hitl_agent",
            "budget_ceiling": None,
            "interrupt_on": {"contract_risk_check": True},
        }
        assert client.post("/api/v1/agents", json={"spec": hitl_spec}).status_code == 200
        tid2 = client.post("/api/v1/agent-runtime/threads", json={"agent_id": "budget_hitl_agent"}).json()["thread_id"]
        with client.stream(
            "POST", f"/api/v1/agent-runtime/threads/{tid2}/runs/stream", json={"input": "调用工具 contract_risk_check", "request_id": "b2"}
        ) as r:
            for line in r.iter_lines():
                if line == "event: run.interrupted":
                    break
        row = client.get("/api/v1/agent-runtime/runs", params={"thread_id": tid2}).json()["runs"][0]
        tracker = ctx.budget_registry.get(tid2)
        assert row["status"] == "interrupted" and tracker is not None and tracker.used_tokens > 0
        assert client.post(f"/api/v1/agent-runtime/runs/{row['run_id']}/cancel").status_code == 200
        assert ctx.budget_registry.get(tid2) is None
