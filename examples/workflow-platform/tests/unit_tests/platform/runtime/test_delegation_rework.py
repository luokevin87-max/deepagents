"""Regression tests for ticket 08 review rework (stream timing, alias names, nesting, pin stability)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from deepagents.middleware.subagents import SubAgentMiddleware
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessageChunk, BaseMessage, HumanMessage, ToolMessage
from langgraph.types import Command
from pydantic import Field

from workflow_platform.cross_track.guards import BudgetGuardMiddleware, RunTracker
from workflow_platform.platform import graph_factory as gf_module
from workflow_platform.platform.budget_tracker import clear_run_budget, prepare_run_budget
from workflow_platform.platform.chat_store import execute_resume_graph
from workflow_platform.platform.delegation import check_subagent_topology, validate_delegation_topology
from workflow_platform.platform.model_resolver import OfflineDemoChatModel
from workflow_platform.platform.spec import AgentSpec, SubAgentSpec, check_agent_spec, validate_agent_spec
from workflow_platform.platform.stream_decoder import RunStreamDecoder
from workflow_platform.server.app import create_app

if TYPE_CHECKING:
    from collections.abc import Callable

    import pytest

TOOL_T1 = {"tool_id": "contract_risk_check", "tool_version": 1}
TOOL_T2 = {"tool_id": "expense_policy_check", "tool_version": 1}

ScriptResult = tuple[str, list[dict[str, object]]]


def _call(name: str, args: dict[str, object], call_id: str) -> dict[str, object]:
    return {"name": name, "args": args, "id": call_id}


def _script_sup(_human: str, tms: list[ToolMessage]) -> ScriptResult:
    if not any(m.name == "task" for m in tms):
        return "主管派单", [_call("task", {"subagent_type": "bar", "description": "子任务A"}, f"tc-task-{uuid4().hex[:8]}")]
    if not any(m.name == "expense_policy_check" for m in tms):
        return "主管调用自有工具", [_call("expense_policy_check", {"expense_no": "BX-1", "amount": 20}, "tc-main-exp")]
    return "主管最终汇总回复", []


def _script_sup_repeat(_human: str, tms: list[ToolMessage]) -> ScriptResult:
    task_count = sum(1 for m in tms if m.name == "task")
    if task_count < 2:
        number = task_count + 1
        return f"第{number}次派单", [_call("task", {"subagent_type": "researcher", "description": f"子任务{number}"}, f"tc-repeat-{number}")]
    return "两次调用均已汇总", []


def _script_sup_b(_human: str, tms: list[ToolMessage]) -> ScriptResult:
    task_tms = [m for m in tms if m.name == "task"]
    if not task_tms:
        return "主管派B", [_call("task", {"subagent_type": "b_alias", "description": "B任务"}, f"tc-taskB-{uuid4().hex[:8]}")]
    return f"主管汇总: {task_tms[-1].content}", []


def _script_a(human: str, tms: list[ToolMessage]) -> ScriptResult:
    if not tms:
        return "成员A先调工具", [_call("contract_risk_check", {"contract_no": "HT-1", "amount": 5}, f"tc-a-{uuid4().hex[:8]}")]
    return f"成员A完成({human})", []


def _script_b(_human: str, tms: list[ToolMessage]) -> ScriptResult:
    if not tms:
        return "B决定委派C", [_call("task", {"subagent_type": "leaf_c", "description": "C子任务"}, f"tc-taskC-{uuid4().hex[:8]}")]
    return f"B汇总C结果: {tms[-1].content}", []


def _script_c(_human: str, tms: list[ToolMessage]) -> ScriptResult:
    if not tms:
        return "C调用叶子工具", [_call("contract_risk_check", {"contract_no": "HT-C", "amount": 9}, f"tc-c-{uuid4().hex[:8]}")]
    return "C的最终结论", []


_SCRIPTS: dict[str, Callable[[str, list[ToolMessage]], ScriptResult]] = {
    "rw-sup": _script_sup,
    "rw-sup-repeat": _script_sup_repeat,
    "rw-sup-b": _script_sup_b,
    "rw-a": _script_a,
    "rw-b": _script_b,
    "rw-c": _script_c,
}


class ReworkScriptModel(OfflineDemoChatModel):
    """Deterministic offline model covering supervisor, member A, nested B, and leaf C."""

    observations: list[dict[str, Any]] = Field(default_factory=list)

    def _decide(self, messages: list[BaseMessage]) -> ScriptResult:
        names = sorted(str((t.get("function") or t).get("name")) for t in self.bound_tools)
        human_msgs = [m for m in messages if isinstance(m, HumanMessage)]
        human_text = str(human_msgs[-1].content) if human_msgs else (str(messages[0].content) if messages else "")
        self.observations.append({"model": self.model_name, "tools": names, "human": human_text})
        tms = [m for m in messages if isinstance(m, ToolMessage)]
        handler = _SCRIPTS.get(self.model_name)
        return handler(human_text, tms) if handler is not None else ("兜底回复", [])


def _register_models(client: TestClient, obs: list[dict[str, Any]]) -> None:
    def _factory(name: str) -> OfflineDemoChatModel:
        m = ReworkScriptModel(model_name=name, chunk_delay=0)
        object.__setattr__(m, "observations", obs)
        return m

    client.app.state.agent_platform.extras["chat_model_factory"] = _factory


def _base_spec(agent_id: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "agent_id": agent_id,
        "title": f"标题 {agent_id}",
        "model": "offline-demo",
        "system_prompt": "主管系统提示",
        "memory_enabled": False,
        "no_progress_threshold": 0,
    }
    payload.update(extra)
    return payload


def _seed_version(client: TestClient, spec: dict[str, Any], version: int = 1) -> None:
    ctx = client.app.state.agent_platform

    async def _ins() -> None:
        validated = validate_agent_spec(spec)
        await ctx.relational.insert_agent_version(
            agent_id=validated.agent_id,
            version=version,
            spec=validated.model_dump(mode="json"),
            status="staging",
        )

    client.portal.call(_ins)


def _run_graph_events(client: TestClient, spec: AgentSpec, thread_tag: str) -> list[tuple[str, dict[str, Any]]]:
    ctx = client.app.state.agent_platform

    async def _go() -> list[tuple[str, dict[str, Any]]]:
        graph = await ctx.graph_factory.get_graph(spec, cache_key=f"rw-{uuid4().hex}-{thread_tag}")
        dec = RunStreamDecoder()
        out: list[tuple[str, dict[str, Any]]] = []
        async for ns, mode, payload in graph.astream(
            {"messages": [{"role": "user", "content": "开始处理"}]},
            config={"configurable": {"thread_id": f"th_{thread_tag}_{uuid4().hex[:8]}"}},
            stream_mode=["messages", "updates", "custom"],
            subgraphs=True,
        ):
            out.extend(dec.feed(ns, mode, payload))
        out.extend(dec.flush_uncompleted())
        out.extend(dec.finish_subagents())
        return out

    return client.portal.call(_go)


def _types(events: list[tuple[str, dict[str, Any]]], kind: str) -> list[dict[str, Any]]:
    return [d for t, d in events if t == kind]


def test_stream_closes_subagent_on_task_return_and_owns_tools_correctly() -> None:
    with TestClient(create_app()) as client:
        obs: list[dict[str, Any]] = []
        _register_models(client, obs)
        member = {"name": "foo", "alias_name": "bar", "description": "研究员职责", "system_prompt": "成员指令", "model": "rw-a", "tools": [TOOL_T1]}
        spec = validate_agent_spec(_base_spec(f"rw_sup_{uuid4().hex[:8]}", model="rw-sup", tools=[TOOL_T1, TOOL_T2], subagents=[member]))
        events = _run_graph_events(client, spec, "m1")

        seq_types = [t for t, _ in events]
        starts = _types(events, "subagent.started")
        finishes = _types(events, "subagent.finished")
        assert len(starts) == 1 and starts[0]["name"] == "bar"
        assert len(finishes) == 1 and finishes[0]["name"] == "bar" and finishes[0]["status"] == "succeeded"
        assert isinstance(finishes[0]["duration_ms"], (int, float)) and finishes[0]["duration_ms"] >= 0
        sub_id = starts[0]["subagent_id"]

        # A's subagent.finished arrives before supervisor's own tool and final text events.
        fin_idx = seq_types.index("subagent.finished")
        exp_start_idx = next(i for i, (t, d) in enumerate(events) if t == "tool.started" and d["name"] == "expense_policy_check")
        final_msg_idx = next(i for i, (t, d) in enumerate(events) if t == "message.completed" and d["role"] == "main" and "主管最终汇总" in d["text"])
        assert fin_idx < exp_start_idx < final_msg_idx

        tool_starts = _types(events, "tool.started")
        a_tool = next(d for d in tool_starts if d["name"] == "contract_risk_check")
        main_tool = next(d for d in tool_starts if d["name"] == "expense_policy_check")
        assert a_tool["agent_name"] == "bar" and a_tool["subagent_id"] == sub_id
        assert main_tool["agent_name"] == "main" and "subagent_id" not in main_tool
        final_main = events[final_msg_idx][1]
        assert "subagent_id" not in final_main and "成员A完成" not in final_main["text"]


def test_same_member_called_twice_gets_distinct_subagent_ids_and_messages() -> None:
    with TestClient(create_app()) as client:
        obs: list[dict[str, Any]] = []
        _register_models(client, obs)
        member = {"name": "researcher", "description": "研究员", "system_prompt": "成员指令", "model": "rw-a", "tools": [TOOL_T1]}
        spec = validate_agent_spec(_base_spec(f"rw_rep_{uuid4().hex[:8]}", model="rw-sup-repeat", subagents=[member]))
        events = _run_graph_events(client, spec, "twice")

        starts = _types(events, "subagent.started")
        finishes = _types(events, "subagent.finished")
        assert len(starts) == 2 and len(finishes) == 2
        ids = [s["subagent_id"] for s in starts]
        assert ids[0] != ids[1]
        assert {f["subagent_id"] for f in finishes} == set(ids)

        # Each call's messages are tagged with its own span subagent_id and stay separated.
        first_msgs = [d["text"] for d in _types(events, "message.completed") if d.get("subagent_id") == ids[0]]
        second_msgs = [d["text"] for d in _types(events, "message.completed") if d.get("subagent_id") == ids[1]]
        assert any("子任务1" in t for t in first_msgs) and not any("子任务2" in t for t in first_msgs)
        assert any("子任务2" in t for t in second_msgs) and not any("子任务1" in t for t in second_msgs)

        # Sequential: first span finished before second span started.
        first_fin_idx = next(i for i, (t, d) in enumerate(events) if t == "subagent.finished" and d["subagent_id"] == ids[0])
        second_start_idx = next(i for i, (t, d) in enumerate(events) if t == "subagent.started" and d["subagent_id"] == ids[1])
        assert first_fin_idx < second_start_idx


def test_alias_name_runtime_unification_and_duplicate_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    conflict_payload = _base_spec(
        "alias_conflict_sup",
        subagents=[
            {"name": "foo", "alias_name": "bar", "description": "d1", "system_prompt": "p1"},
            {"name": "bar", "description": "d2", "system_prompt": "p2"},
        ],
    )
    validated, issues = check_agent_spec(conflict_payload)
    assert validated is None
    assert any(i["field"] == "subagents.1" and "bar" in i["message_zh"] and "重复" in i["message_zh"] for i in issues)
    raw_members = [SubAgentSpec.model_validate(m) for m in conflict_payload["subagents"]]
    raw_spec = AgentSpec.model_construct(agent_id="alias_conflict_sup", subagents=raw_members)
    topo_issues = validate_delegation_topology(raw_spec, {})
    assert any(i["field"] == "subagents.1" and i["code"] == "subagent_duplicate_name" for i in topo_issues)

    # Invalid identifier in inline alias_name also rejected by spec and defensive checker.
    bad_alias, bad_issues = check_agent_spec(
        _base_spec("alias_bad_sup", subagents=[{"name": "ok_name", "alias_name": "9Bad", "description": "d", "system_prompt": "p"}])
    )
    assert bad_alias is None and any(i["field"] == "subagents.0.alias_name" for i in bad_issues)

    ok_payload = _base_spec(
        "alias_ok_sup",
        subagents=[
            {"name": "foo", "alias_name": "bar", "description": "d1", "system_prompt": "p1"},
            {"name": "foo", "description": "d2", "system_prompt": "p2"},
        ],
    )
    ok_spec = validate_agent_spec(ok_payload)
    assert ok_spec.subagents[0].name == "foo" and ok_spec.subagents[1].name == "foo"

    captured: list[dict[str, Any]] = []
    original_cda = gf_module.create_deep_agent

    def _spy(**kwargs: object) -> object:
        captured.append({str(k): v for k, v in kwargs.items()})
        return original_cda(**kwargs)

    monkeypatch.setattr(gf_module, "create_deep_agent", _spy)
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform

        async def _compile() -> None:
            graph = await ctx.graph_factory.get_graph(ok_spec, cache_key=f"alias-{uuid4().hex}")
            task_tool = graph.nodes["tools"].bound.tools_by_name["task"]
            assert "- bar:" in task_tool.description and "- foo:" in task_tool.description

        client.portal.call(_compile)
    names = [s["name"] for s in captured[-1]["subagents"]]
    assert names[:2] == ["bar", "foo"] and names.count("general-purpose") == 1


def _setup_nested_agents(client: TestClient, tag: str) -> AgentSpec:
    c_id = f"nc_{tag}"
    b_id = f"nb_{tag}"
    c_spec = _base_spec(c_id, title="叶子C", model="rw-c", system_prompt="C专属系统提示", tools=[TOOL_T1])
    b_spec = _base_spec(
        b_id,
        title="成员B",
        model="rw-b",
        system_prompt="B专属系统提示",
        tools=[],
        subagents=[{"ref_agent_id": c_id, "ref_agent_version": 1, "alias_name": "leaf_c"}],
    )
    _seed_version(client, c_spec, 1)
    _seed_version(client, b_spec, 1)
    return validate_agent_spec(
        _base_spec(
            f"nsup_{tag}",
            model="rw-sup-b",
            tools=[TOOL_T2],
            subagents=[{"ref_agent_id": b_id, "ref_agent_version": 1, "alias_name": "b_alias"}],
        )
    )


def test_nested_reference_subagent_runtime_and_event_isolation() -> None:
    with TestClient(create_app()) as client:
        obs: list[dict[str, Any]] = []
        _register_models(client, obs)
        sup_spec = _setup_nested_agents(client, uuid4().hex[:8])
        events = _run_graph_events(client, sup_spec, "nested")

        starts = _types(events, "subagent.started")
        finishes = _types(events, "subagent.finished")
        assert len(starts) == 2 and {s["name"] for s in starts} == {"b_alias", "leaf_c"}
        assert len(finishes) == 2 and all(f["status"] == "succeeded" for f in finishes)
        b_start = next(s for s in starts if s["name"] == "b_alias")
        c_start = next(s for s in starts if s["name"] == "leaf_c")
        assert b_start["subagent_id"] != c_start["subagent_id"]

        b_completed = [d for d in _types(events, "message.completed") if d.get("subagent_id") == b_start["subagent_id"]]
        c_completed = [d for d in _types(events, "message.completed") if d.get("subagent_id") == c_start["subagent_id"]]
        assert b_completed and all(d["agent_name"] == "b_alias" for d in b_completed)
        assert not any(d["text"] == "C的最终结论" for d in b_completed)
        assert any("B汇总C结果: C的最终结论" in d["text"] for d in b_completed)
        assert c_completed and all(d["agent_name"] == "leaf_c" for d in c_completed)
        assert any(d["text"] == "C的最终结论" for d in c_completed)

        # C finishes before B's summary text; B's process text never leaks into C's span.
        c_fin_idx = next(i for i, (t, d) in enumerate(events) if t == "subagent.finished" and d["subagent_id"] == c_start["subagent_id"])
        b_summary_idx = next(
            i
            for i, (t, d) in enumerate(events)
            if t == "message.completed" and d.get("subagent_id") == b_start["subagent_id"] and "B汇总C结果" in d["text"]
        )
        assert c_fin_idx < b_summary_idx

        c_tool = next(d for d in _types(events, "tool.started") if d["name"] == "contract_risk_check")
        assert c_tool["agent_name"] == "leaf_c" and c_tool["subagent_id"] == c_start["subagent_id"]

        main_final = [d for d in _types(events, "message.completed") if d["role"] == "main"][-1]
        assert "主管汇总: B汇总C结果: C的最终结论" in main_final["text"]
        b_obs = [o for o in obs if o["model"] == "rw-b"]
        c_obs = [o for o in obs if o["model"] == "rw-c"]
        assert len(b_obs) == 2 and "task" in b_obs[0]["tools"]
        assert c_obs and c_obs[0]["human"] == "C子任务"


def test_nested_middleware_strict_whitelist_and_shared_budget_guard() -> None:
    with TestClient(create_app()) as client:
        obs: list[dict[str, Any]] = []
        _register_models(client, obs)
        sup_spec = _setup_nested_agents(client, uuid4().hex[:8])
        ctx = client.app.state.agent_platform

        async def _inspect() -> None:
            subs = await ctx.graph_factory._subagents(sup_spec, ctx.graph_factory._model_for(sup_spec.model), [])
            b_item = next(s for s in subs if s["name"] == "b_alias")
            nested_mw = [m for m in b_item["middleware"] if isinstance(m, SubAgentMiddleware)]
            assert len(nested_mw) == 1
            assert nested_mw[0].subagent_names == frozenset({"leaf_c"})  # strict whitelist, no unguarded GP
            assert len(nested_mw[0].tools) == 1 and nested_mw[0].tools[0].name == "task"
            # Nested C raw spec carries explicit fields and shared-registry BudgetGuardMiddleware.
            b_mw = nested_mw[0]
            assert len(b_mw._subagents) == 1
            c_raw = b_mw._subagents[0]
            assert c_raw["name"] == "leaf_c" and c_raw["mode"] == "isolated" and "model" in c_raw
            c_mw_budget = [m for m in c_raw.get("middleware", []) if isinstance(m, BudgetGuardMiddleware)]
            assert c_mw_budget and all(m._registry is ctx.budget_registry for m in c_mw_budget)
            gp_items = [s for s in subs if s["name"] == "general-purpose"]
            assert len(gp_items) == 1  # top-level GP still exactly one

        client.portal.call(_inspect)


def test_nested_budget_ceiling_blocks_c_first_model_call(monkeypatch: pytest.MonkeyPatch) -> None:
    with TestClient(create_app()) as client:
        obs: list[dict[str, Any]] = []
        _register_models(client, obs)
        sup_spec = _setup_nested_agents(client, uuid4().hex[:8])
        ctx = client.app.state.agent_platform

        reserves: list[int] = []
        orig_reserve = BudgetGuardMiddleware._reserve_async

        async def _recording_reserve(self: BudgetGuardMiddleware, tracker: RunTracker) -> tuple[float, float]:
            reserves.append(int(tracker.used_tokens))
            return await orig_reserve(self, tracker)

        monkeypatch.setattr(BudgetGuardMiddleware, "_reserve_async", _recording_reserve)

        async def _run_with_budget(ceiling_tokens: int) -> tuple[str, list[tuple[str, dict[str, Any]]]]:
            tid = f"th_nc_{uuid4().hex[:8]}"
            prepare_run_budget(
                ctx.budget_registry,
                thread_id=tid,
                run_id=f"r_{uuid4().hex[:8]}",
                workflow_name=sup_spec.agent_id,
                budget_ceiling={"max_total_tokens": ceiling_tokens},
            )
            graph = await ctx.graph_factory.get_graph(sup_spec, cache_key=f"nceil-{uuid4().hex}")
            dec = RunStreamDecoder()
            out: list[tuple[str, dict[str, Any]]] = []
            err = ""
            try:
                async for ns, mode, payload in graph.astream(
                    {"messages": [{"role": "user", "content": "预算测试"}]},
                    config={"configurable": {"thread_id": tid}},
                    stream_mode=["messages", "updates", "custom"],
                    subgraphs=True,
                ):
                    out.extend(dec.feed(ns, mode, payload))
            except Exception as exc:  # noqa: BLE001 - budget guard aborts graph stream
                err = str(exc)
            finally:
                clear_run_budget(ctx.budget_registry, tid)
            out.extend(dec.finish_subagents(status="failed"))
            return err, out

        err0, _ = client.portal.call(_run_with_budget, 10_000_000)
        assert err0 == ""
        # Reservation order: sup#1, B#1, C#1, C#2, B#2, sup#2.
        assert len(reserves) >= 4
        ceiling = reserves[2] + 5

        obs.clear()
        err, out = client.portal.call(_run_with_budget, ceiling)
        assert "预算超限" in err
        assert not any(o["model"] == "rw-c" for o in obs)  # nested C model call blocked by shared budget guard
        assert any(f["status"] == "failed" for f in _types(out, "subagent.finished"))


def test_pinned_version_offline_runtime_still_runs_but_static_rejects() -> None:
    with TestClient(create_app()) as client:
        obs: list[dict[str, Any]] = []
        _register_models(client, obs)
        ctx = client.app.state.agent_platform
        b_id = f"pin_off_b_{uuid4().hex[:8]}"
        b_spec = _base_spec(b_id, title="成员B", model="rw-b", system_prompt="B_PIN_V1_SYS", tools=[], subagents=[])
        # Use inline-style leaf B without nested subagents for pure pin check: give B model rw-a via member model? Use rw-a prompt:
        b_spec = _base_spec(b_id, title="成员B", model="rw-a", system_prompt="B_PIN_V1_SYS", tools=[TOOL_T1])
        _seed_version(client, b_spec, 1)
        sup_spec = validate_agent_spec(
            _base_spec(f"pin_off_sup_{uuid4().hex[:8]}", model="offline-demo", subagents=[{"ref_agent_id": b_id, "ref_agent_version": 1}])
        )

        async def _check_static() -> list[dict[str, str]]:
            return await check_subagent_topology(ctx, sup_spec)

        assert client.portal.call(_check_static) == []
        client.portal.call(lambda: ctx.relational.update_agent_version_status(b_id, 1, "offline"))

        static_issues = client.portal.call(_check_static)
        assert any(i["code"] == "subagent_ref_missing" for i in static_issues)  # draft save/publish still rejects offline

        async def _runtime() -> list[dict[str, str]]:
            assert await check_subagent_topology(ctx, sup_spec, include_inactive=True) == []
            graph = await ctx.graph_factory.get_graph(sup_spec, cache_key=f"pin-off-{uuid4().hex}")
            assert graph is not None

        client.portal.call(_runtime)  # runtime compilation by pin never drifts/fails due to offline status


def test_resume_reinterrupt_closes_running_spans_via_decoder() -> None:
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform

        async def _go() -> list[dict[str, Any]]:
            service = ctx.chat_service
            tid = f"th_resub_{uuid4().hex[:8]}"
            await ctx.relational.create_agent_thread(thread_id=tid, agent_id="resub_agent", agent_version=0, user_id="u1")
            run = await ctx.relational.create_chat_run(
                run_id=f"arun_{uuid4().hex[:10]}", thread_id=tid, agent_id="resub_agent", agent_version=0, request_id=f"req_{uuid4().hex[:8]}"
            )
            run_id = str(run["run_id"])
            await ctx.relational.update_chat_run_status(run_id, "running", expected_status="pending")
            intr_id = f"int_{uuid4().hex[:8]}"

            class _Graph:
                async def astream(self, *_args: object, **_kw: object):  # type: ignore[no-untyped-def]
                    yield (("tools:abc",), "messages", (AIMessageChunk(content="成员中间段落", id="m-res-1"), {"lc_agent_name": "researcher"}))
                    yield ((), "updates", {"__interrupt__": [{"id": intr_id, "value": {"action_requests": [{"name": "t"}], "review_configs": []}}]})

                async def aget_state(self, *_args: object, **_kw: object) -> object:
                    return SimpleNamespace(
                        tasks=[SimpleNamespace(interrupts=[SimpleNamespace(id=intr_id, value={"action_requests": [], "review_configs": []})])]
                    )

            thread = await ctx.relational.get_agent_thread(tid)
            await execute_resume_graph(
                service,
                run_id=run_id,
                thread=thread or {"thread_id": tid},
                user_id="u1",
                cmd=Command(resume={"int_old": [{"type": "approve"}]}),
                request_id=f"resume_{uuid4().hex[:8]}",
                resume_decisions={"int_old": [{"type": "approve"}]},
                graph=_Graph(),  # type: ignore[arg-type]
                env_refs=(),
            )
            return await ctx.relational.list_chat_events(run_id, 0)

        events = client.portal.call(_go)
        kinds = [e["type"] for e in events]
        assert "subagent.finished" in kinds and "run.interrupted" in kinds
        fin = next(e for e in events if e["type"] == "subagent.finished")
        assert fin["data"]["status"] == "interrupted" and fin["data"]["name"] == "researcher"
        assert kinds.index("subagent.finished") < kinds.index("run.interrupted")
