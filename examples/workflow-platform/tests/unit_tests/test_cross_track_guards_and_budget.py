"""05 guard coverage, budget ceilings/concurrency, cancel ordering, and cost consistency."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import time
from collections import Counter
from typing import TYPE_CHECKING, Self

import pytest
from fastapi.testclient import TestClient
from langchain.agents.middleware.model_call_limit import ModelCallLimitMiddleware
from langchain.agents.middleware.tool_call_limit import ToolCallLimitMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from langchain_core.tools import tool

from workflow_platform.cross_track.guards import apply_cross_track_subagent_guards, runner_recursion_limit
from workflow_platform.dynamic.run_manager import DynamicRunManager
from workflow_platform.dynamic.runner_graph import build_workflow_runner_graph
from workflow_platform.limits import CallLimitConfig
from workflow_platform.server import create_app

if TYPE_CHECKING:
    from langchain_core.callbacks import CallbackManagerForLLMRun


class _AsyncFnModel(BaseChatModel):
    """Fake model supporting async sleep hooks via `fn` returning AIMessage or coroutine."""

    fn: object = None

    def __init__(self, fn) -> None:
        super().__init__(fn=fn)

    @property
    def _llm_type(self) -> str:
        return "t21-async-fn"

    def bind_tools(self, tools: object, **kwargs: object) -> Self:
        del tools, kwargs
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs: object) -> ChatResult:
        del stop, run_manager, kwargs
        out = self.fn(list(messages))
        msg = asyncio.get_event_loop().run_until_complete(out) if asyncio.iscoroutine(out) else out
        return ChatResult(generations=[ChatGeneration(message=msg)])

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        del stop, run_manager, kwargs
        out = self.fn(list(messages))
        msg = await out if asyncio.iscoroutine(out) else out
        return ChatResult(generations=[ChatGeneration(message=msg)])


def _usage(content: str = "", tool_calls: list[dict] | None = None, tokens: int = 100) -> AIMessage:
    return AIMessage(
        content=content,
        tool_calls=tool_calls or [],
        usage_metadata={"input_tokens": tokens - 10, "output_tokens": 10, "total_tokens": tokens},
        response_metadata={"model_name": "guard-fake"},
    )


def _wait_status(client: TestClient, run_id: str, wanted: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        last = client.get(f"/api/v1/runs/{run_id}").json()
        if last.get("status") == wanted:
            return last
        if wanted != "failed" and last.get("status") == "failed":
            pytest.fail(f"run failed unexpectedly: {last}")
        time.sleep(0.03)
    pytest.fail(f"run {run_id} did not reach {wanted}: {last}")
    return last


def _register_and_start(
    client: TestClient,
    name: str,
    script: str,
    budget: dict | None = None,
    run_input: dict | None = None,
) -> str:
    created = client.post(
        "/api/v1/dynamic-workflows",
        json={"script": script, "owner": "t21", "risk": "medium", "approved": True, "approval_required": False},
    )
    assert created.status_code == 200, created.text
    started = client.post(
        f"/api/v1/dynamic-workflows/{name}/runs",
        json={"input": run_input or {}, "require_launch_approval": False, "budget": budget or {}},
    )
    assert started.status_code == 200, started.text
    return str(started.json()["run_id"])


def _sse_events(client: TestClient, run_id: str) -> list[dict]:
    text = client.get(f"/api/v1/runs/{run_id}/stream?last_event_id=0").text
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


def test_runnable_compiled_subagent_rejected_at_all_boundaries() -> None:
    runnable = RunnableLambda(lambda x: x)
    spec = {"name": "compiled_bad", "description": "prebuilt", "runnable": runnable}
    limits = CallLimitConfig(model_run_limit=5, tool_run_limit=5, model_exit_behavior="error")
    with pytest.raises(ValueError, match=r"runnable|CompiledSubAgent|声明式"):
        apply_cross_track_subagent_guards(spec, guard_limits=limits)
    with pytest.raises(ValueError, match=r"runnable|CompiledSubAgent|声明式"):
        build_workflow_runner_graph(subagents=[spec])
    with pytest.raises(ValueError, match=r"runnable|CompiledSubAgent|声明式"):
        create_app(subagents=[spec])
    with pytest.raises(ValueError, match=r"runnable|CompiledSubAgent|声明式"):
        create_app(dynamic_subagents=[spec])
    with pytest.raises(ValueError, match=r"runnable|CompiledSubAgent|声明式"):
        DynamicRunManager(
            storage=None,  # type: ignore[arg-type]
            dynamic_store=None,  # type: ignore[arg-type]
            checkpointer=None,  # type: ignore[arg-type]
            agent_registry=None,  # type: ignore[arg-type]
            tool_registry=None,  # type: ignore[arg-type]
            graph_registry=None,  # type: ignore[arg-type]
            subagents=[spec],
        )


def test_continue_limit_middleware_cannot_displace_platform_guards() -> None:
    limits = CallLimitConfig(model_run_limit=4, tool_run_limit=5, model_exit_behavior="error")
    base = {"name": "a", "description": "a", "model": object(), "tools": []}
    fake_model_continue = type("ModelCallLimitMiddleware", (), {"name": "ModelCallLimitMiddleware", "exit_behavior": "continue"})()
    bad_mws = [
        fake_model_continue,
        ToolCallLimitMiddleware(run_limit=50, exit_behavior="continue"),
    ]
    for mw in bad_mws:
        with pytest.raises(ValueError, match="continue"):
            apply_cross_track_subagent_guards({**base, "middleware": [mw]}, guard_limits=limits)
    with pytest.raises(ValueError, match="continue"):
        create_app(subagents=[{**base, "middleware": [bad_mws[0]]}])

    custom_mws = [ModelCallLimitMiddleware(run_limit=3, exit_behavior="error"), ToolCallLimitMiddleware(run_limit=4, exit_behavior="error")]
    out = apply_cross_track_subagent_guards({**base, "middleware": custom_mws}, guard_limits=limits)
    merged_names = [m.name for m in out["middleware"]]
    # Platform guard middlewares must be placed first (not appended behind user ones).
    assert merged_names[:2] == [limits.to_middleware()[0].name, limits.to_middleware()[1].name]
    # Duplicate platform middleware names are not duplicated.
    assert len(merged_names) == len(set(merged_names))


def test_declarative_subagent_recursion_limit_bounded() -> None:
    assert runner_recursion_limit(CallLimitConfig(model_run_limit=5, tool_run_limit=5)) <= 500
    assert runner_recursion_limit(CallLimitConfig(model_run_limit=100, tool_run_limit=100)) <= 2000


def test_platform_api_max_wall_clock_and_operator_ceiling() -> None:
    async def _slow(messages: list[BaseMessage]) -> AIMessage:
        del messages
        await asyncio.sleep(5.0)
        return _usage("slow done", tokens=60)

    subagents = [{"name": "slowpoke", "description": "slow", "model": _AsyncFnModel(_slow), "tools": []}]
    script = (
        'const meta = { name: "clock_api_wf", phases: ["执行"] };\n'
        'phase("执行");\n'
        'const r = await task({ description: "slow job", subagentType: "slowpoke" });\n'
        "return r;\n"
    )
    app = create_app(subagents=subagents, budget_ceiling={"max_wall_clock": 30.0})
    with TestClient(app) as client:
        t0 = time.monotonic()
        rid = _register_and_start(client, "clock_api_wf", script, budget={"max_wall_clock": 0.3})
        t_run_start = time.monotonic()
        detail = _wait_status(client, rid, "failed", timeout=8.0)
        elapsed = time.monotonic() - t_run_start
        total_elapsed = time.monotonic() - t0
        assert "max_wall_clock" in str(detail.get("error")), detail
        assert elapsed < 2.0, f"max_wall_clock did not interrupt slow task promptly: {elapsed} (total incl setup {total_elapsed})"


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record.getMessage())


async def test_max_wall_clock_timeout_leaves_no_unretrieved_worker_task_errors() -> None:
    slow_completed = {"count": 0}

    async def _slow(messages: list[BaseMessage]) -> AIMessage:
        del messages
        await asyncio.sleep(5.0)
        slow_completed["count"] += 1
        return _usage("slow done", tokens=60)

    subagents = [{"name": "slowpoke", "description": "slow", "model": _AsyncFnModel(_slow), "tools": []}]
    script = (
        'const meta = { name: "clock_hard_wf", phases: ["执行"] };\n'
        'phase("执行");\n'
        'const r = await task({ description: "slow job", subagentType: "slowpoke" });\n'
        "return r;\n"
    )
    graph, _ = build_workflow_runner_graph(subagents=subagents, checkpointer=None)
    handler = _ListHandler()
    logger = logging.getLogger("asyncio")
    logger.addHandler(handler)
    times: list[float] = []
    try:
        for attempt in range(3):
            t0 = time.monotonic()
            state = await graph.ainvoke(
                {
                    "script": script,
                    "workflow_name": "clock_hard_wf",
                    "approved": True,
                    "budget": {"max_wall_clock": 0.25},
                },
                config={"configurable": {"thread_id": f"t21-hard-wall-clock-{attempt}"}},
            )
            times.append(time.monotonic() - t0)
            envelope = state.get("workflow_result") or {}
            assert envelope.get("outcome") == "error", envelope
            assert "max_wall_clock" in str(envelope.get("error")), envelope
        await asyncio.sleep(0.5)
        gc.collect()
        await asyncio.sleep(0.1)
    finally:
        logger.removeHandler(handler)

    unretrieved = [msg for msg in handler.records if "Task exception was never retrieved" in msg]
    assert unretrieved == [], f"unretrieved worker task exceptions ({len(unretrieved)}): {unretrieved[0][:300] if unretrieved else ''}"
    assert all(t < 2.0 for t in times), f"wall clock timeouts too slow: {times}"
    assert slow_completed["count"] == 0, f"slow subagent completed past wall clock budget: {slow_completed}"


def test_pure_js_loop_respects_max_wall_clock() -> None:
    script = 'const meta = { name: "clock_js_loop_wf", phases: ["执行"] };\nphase("执行");\nwhile (input && input.spin) { Math.sqrt(2); }\n'
    app = create_app(subagents=[], budget_ceiling={"max_wall_clock": 30.0})
    with TestClient(app) as client:
        rid = _register_and_start(client, "clock_js_loop_wf", script, budget={"max_wall_clock": 0.2}, run_input={"spin": True})
        t0 = time.monotonic()
        detail = _wait_status(client, rid, "failed", timeout=6.0)
        elapsed = time.monotonic() - t0
        assert "max_wall_clock" in str(detail.get("error")), detail
        assert elapsed < 4.0, f"pure JS wall clock timeout too slow: {elapsed}"


def test_operator_token_ceiling_tightens_request_budget() -> None:
    calls: Counter[str] = Counter()

    async def _fast(messages: list[BaseMessage]) -> AIMessage:
        del messages
        calls["model"] += 1
        await asyncio.sleep(0.01)
        return _usage("part", tokens=90)

    script = (
        'const meta = { name: "ceil_tok_wf", phases: ["执行"] };\n'
        'phase("执行");\n'
        "for (let i = 0; i < 8; i++) { await task({ description: 'x', subagentType: 'worker' }); }\n"
        "return 1;\n"
    )
    subagents = [{"name": "worker", "description": "w", "model": _AsyncFnModel(_fast), "tools": []}]
    # Operator ceiling max_total_tokens=140 cannot be widened by run budget 999999.
    app = create_app(subagents=subagents, budget_ceiling={"max_total_tokens": 140})
    with TestClient(app) as client:
        rid = _register_and_start(client, "ceil_tok_wf", script, budget={"max_total_tokens": 999999})
        detail = _wait_status(client, rid, "failed")
        assert "max_total_tokens" in str(detail.get("error")) or "预算" in str(detail.get("error"))
        assert calls["model"] <= 2


async def test_budget_guard_concurrent_precheck_cannot_overspend() -> None:
    calls: Counter[str] = Counter()

    async def _parallel(messages: list[BaseMessage]) -> AIMessage:
        del messages
        calls["model"] += 1
        await asyncio.sleep(0.08)
        return _usage("chunk result", tokens=200)

    subagents = [{"name": "parallel_worker", "description": "p", "model": _AsyncFnModel(_parallel), "tools": []}]
    script = (
        'const meta = { name: "conc_budget_wf", phases: ["执行"] };\n'
        'phase("执行");\n'
        "const results = await Promise.all([\n"
        "  task({ description: 'a', subagentType: 'parallel_worker' }),\n"
        "  task({ description: 'b', subagentType: 'parallel_worker' }),\n"
        "  task({ description: 'c', subagentType: 'parallel_worker' }),\n"
        "  task({ description: 'd', subagentType: 'parallel_worker' }),\n"
        "]);\n"
        "return results.length;\n"
    )
    app = create_app(subagents=subagents)
    with TestClient(app) as client:
        rid = _register_and_start(client, "conc_budget_wf", script, budget={"max_total_tokens": 450})
        detail = _wait_status(client, rid, "failed")
        assert calls["model"] <= 2, f"concurrent pre-check allowed {calls['model']} model calls to collectively overspend 450 budget"
        assert "max_total_tokens" in str(detail.get("error")) or "预算" in str(detail.get("error"))


def test_cancel_mid_subagent_model_run_settles_cost_once_after_usage() -> None:
    calls: Counter[str] = Counter()

    @tool
    def work(q: str) -> str:
        """Simple read tool."""
        calls["work"] += 1
        return f"ok:{q}"

    async def _hang_second(messages: list[BaseMessage]) -> AIMessage:
        names = [str(m.name) for m in messages if m.type == "tool"]
        if "work" not in names:
            return _usage(tool_calls=[{"name": "work", "args": {"q": "1"}, "id": "w1"}], tokens=120)
        await asyncio.sleep(60)
        return _usage("never reached", tokens=50)

    subagents = [
        {
            "name": "runner_a",
            "description": "a",
            "model": _AsyncFnModel(_hang_second),
            "tools": [work],
        }
    ]
    script = (
        'const meta = { name: "cancel_running_wf", phases: ["执行"] };\n'
        'phase("执行");\n'
        'const r = await task({ description: "long run", subagentType: "runner_a" });\n'
        "return r;\n"
    )
    app = create_app(subagents=subagents)
    with TestClient(app) as client:
        rid = _register_and_start(client, "cancel_running_wf", script)
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and calls["work"] < 1:
            time.sleep(0.02)
        assert calls["work"] == 1, "subagent did not reach second model call"
        time.sleep(0.05)

        t0 = time.monotonic()
        resp = client.post(f"/api/v1/runs/{rid}/cancel")
        elapsed = time.monotonic() - t0
        assert resp.status_code == 200, resp.text
        assert elapsed < 5.0, f"cancel took {elapsed:.2f}s (must converge well within 10s)"
        detail = _wait_status(client, rid, "cancelled")
        assert elapsed < 10.0

        events = _sse_events(client, rid)
        settled = [e for e in events if e.get("type") == "cost.settled"]
        assert len(settled) == 1, f"expected exactly one cost.settled event, got {len(settled)}"
        cancelled_ev = [e for e in events if e.get("type") == "run.cancelled"]
        assert len(cancelled_ev) == 1
        sdata = settled[0]["data"]
        assert sdata["total_tokens"] == detail["total_tokens"] and detail["total_tokens"] > 0
        assert sdata["cost_usd"] == pytest.approx(detail["cost_usd"])

        root_cost = client.get(f"/api/v1/runs/{rid}/root-cost")
        assert root_cost.status_code == 200, root_cost.text
        body = root_cost.json()
        assert body["settled"] is True
        assert body["total_tokens"] == detail["total_tokens"] and body["cost_usd"] == pytest.approx(detail["cost_usd"])


def test_cancel_pending_hitl_has_no_leftover_interrupt_or_reactivation() -> None:
    @tool
    def sensitive_write(path: str) -> str:
        """Write tool needing approval."""
        return f"wrote:{path}"

    def _first(_messages: list[BaseMessage]) -> AIMessage:
        return _usage(tool_calls=[{"name": "sensitive_write", "args": {"path": "a.txt"}, "id": "s1"}])

    subagents = [
        {
            "name": "writer",
            "description": "w",
            "model": _AsyncFnModel(_first),
            "tools": [sensitive_write],
            "interrupt_on": {"sensitive_write": True},
        }
    ]
    script = (
        'const meta = { name: "cancel_hitl_wf", phases: ["执行"] };\n'
        'phase("执行");\n'
        'await task({ description: "write", subagentType: "writer" });\n'
        "return 1;\n"
    )
    app = create_app(subagents=subagents)
    with TestClient(app) as client:
        rid = _register_and_start(client, "cancel_hitl_wf", script)
        detail = _wait_status(client, rid, "interrupted")
        iid = detail["interrupt_id"]
        t0 = time.monotonic()
        resp = client.post(f"/api/v1/runs/{rid}/cancel")
        elapsed = time.monotonic() - t0
        assert resp.status_code == 200 and elapsed < 5.0
        _wait_status(client, rid, "cancelled")
        assert client.get(f"/api/v1/interrupts?status=pending&run_id={rid}").json()["interrupts"] == []
        again = client.post(f"/api/v1/runs/{rid}/interrupts/{iid}/resume", json={"decision": "approve"})
        assert again.status_code in (400, 404, 409)
        time.sleep(0.1)
        assert client.get(f"/api/v1/runs/{rid}").json()["status"] == "cancelled"
        settled = [e for e in _sse_events(client, rid) if e.get("type") == "cost.settled"]
        assert len(settled) == 1
