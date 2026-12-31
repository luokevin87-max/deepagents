"""Delegation route validation gates, graph factory member assembly, and pin immutability."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from workflow_platform.cross_track.guards import BudgetGuardMiddleware
from workflow_platform.platform import graph_factory as gf_module
from workflow_platform.platform.model_resolver import OfflineDemoChatModel
from workflow_platform.platform.spec import AgentSpec, validate_agent_spec
from workflow_platform.server.app import create_app

if TYPE_CHECKING:
    from langgraph.graph.state import CompiledStateGraph as AnyGraph

    from workflow_platform.platform.bootstrap import AgentPlatformContext
    from workflow_platform.platform.graph_factory import AgentGraphFactory

TOOL_T1 = {"tool_id": "contract_risk_check", "tool_version": 1}
TOOL_T2 = {"tool_id": "expense_policy_check", "tool_version": 1}
MEMBER_KEYS = {
    "name",
    "description",
    "system_prompt",
    "tools",
    "model",
    "interrupt_on",
    "skills",
    "mode",
    "middleware",
}


def _base_spec(agent_id: str, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "agent_id": agent_id,
        "title": f"主管或成员 {agent_id}",
        "description": f"{agent_id} 的业务职责",
        "model": "offline-demo",
        "system_prompt": f"{agent_id} 初始系统提示",
        "risk_level": "low",
        "memory_enabled": False,
        "no_progress_threshold": 0,
    }
    payload.update(overrides)
    return payload


async def _insert_version(ctx: AgentPlatformContext, spec: dict[str, Any], version: int) -> None:
    validated = validate_agent_spec(spec)
    await ctx.relational.insert_agent_version(
        agent_id=validated.agent_id,
        version=version,
        spec=validated.model_dump(mode="json"),
    )


def test_routes_create_save_validate_publish_enforce_topology() -> None:
    suffix = uuid4().hex[:8]
    a_id = f"a_sup_{suffix}"
    b_id = f"b_mem_{suffix}"
    c_id = f"c_cyc_{suffix}"

    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform
        a_v1 = _base_spec(a_id, system_prompt="A v1 冻结提示")
        b_v1 = _base_spec(b_id, system_prompt="B v1 提示")
        c_v1 = _base_spec(c_id, system_prompt="C v1 引用A", subagents=[{"ref_agent_id": a_id, "ref_agent_version": 1}])
        # Seed A v1, clean B v1, and C v1 referencing A v1 (cycle A -> C -> A for A's new draft).
        client.portal.call(_insert_version, ctx, a_v1, 1)
        client.portal.call(_insert_version, ctx, b_v1, 1)
        client.portal.call(_insert_version, ctx, c_v1, 1)

        created = client.post("/api/v1/agents", json={"spec": a_v1})
        assert created.status_code == 200 and created.json()["revision"] == 1

        bad_subs = [{"ref_agent_id": c_id, "ref_agent_version": 1}]
        put_resp = client.put(f"/api/v1/agents/{a_id}/draft", json={"spec": {**a_v1, "subagents": bad_subs}, "expected_revision": 1})
        assert put_resp.status_code == 422, put_resp.text
        issues = put_resp.json()["detail"]["issues"]
        assert any(f"{a_id} → {c_id} → {a_id}" in i["message_zh"] for i in issues)

        # Rejected cycle draft must not be persisted: draft stays revision 1 with old spec.
        draft_after = client.get(f"/api/v1/agents/{a_id}/draft").json()
        assert draft_after["revision"] == 1 and draft_after["spec"]["subagents"] == []

        val_resp = client.post(f"/api/v1/agents/{a_id}/validate", json={"spec": {**a_v1, "subagents": bad_subs}})
        assert val_resp.status_code == 200 and val_resp.json()["valid"] is False
        assert any(f"{a_id} → {c_id} → {a_id}" in i["message_zh"] for i in val_resp.json()["issues"])

        # Draft creation route also 422 on missing ref version.
        create_bad = client.post(
            "/api/v1/agents",
            json={"spec": _base_spec(f"c_new_{suffix}", subagents=[{"ref_agent_id": b_id, "ref_agent_version": 999}])},
        )
        assert create_bad.status_code == 422 and any("999" in i["message_zh"] for i in create_bad.json()["detail"]["issues"])

        # Legal inline + ref draft saves cleanly.
        legal_subs = [
            {"name": "worker_inline", "description": "内联职责", "system_prompt": "内联提示", "tools": [TOOL_T1]},
            {"ref_agent_id": b_id, "ref_agent_version": 1, "alias_name": "b_alias"},
        ]
        ok_put = client.put(f"/api/v1/agents/{a_id}/draft", json={"spec": {**a_v1, "subagents": legal_subs}, "expected_revision": 1})
        assert ok_put.status_code == 200 and ok_put.json()["revision"] == 2, ok_put.text

        # Publish gate (gate 5 runtime_pins) catches topology issue when store bypasses route.
        cycle_direct = validate_agent_spec({**a_v1, "subagents": [{"ref_agent_id": c_id, "ref_agent_version": 1}]})
        ctx_rel = ctx.relational
        client.portal.call(
            lambda: ctx_rel.save_draft(agent_id=a_id, spec=cycle_direct.model_dump(mode="json"), expected_revision=2, updated_by="t08")
        )
        pub_resp = client.post(
            f"/api/v1/agents/{a_id}/publish", json={"target_status": "staging", "change_note": "t"}, headers={"X-User-Role": "publisher"}
        )
        assert pub_resp.status_code == 422 and pub_resp.json()["detail"]["message_zh"] == "上线闸门未全部通过"


def test_get_graph_topology_guard_rejects_cycle() -> None:
    a_id = f"g_sup_{uuid4().hex[:8]}"
    b_id = f"g_mem_{uuid4().hex[:8]}"
    spec_a = validate_agent_spec(_base_spec(a_id, subagents=[{"ref_agent_id": b_id, "ref_agent_version": 1}]))
    spec_b = validate_agent_spec(_base_spec(b_id, subagents=[{"ref_agent_id": a_id, "ref_agent_version": 1}]))

    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform
        client.portal.call(_insert_version, ctx, spec_b.model_dump(mode="json"), 1)
        with pytest.raises(ValueError, match="委派拓扑校验未通过"):
            asyncio.run(ctx.graph_factory.get_graph(spec_a, cache_key="cycle-guard-test"))


def _spy_factory(monkeypatch: pytest.MonkeyPatch, captured: list[dict[str, Any]]) -> None:
    original_cda = gf_module.create_deep_agent

    def _spy(**kwargs: Any) -> AnyGraph:
        captured.append(kwargs)
        return original_cda(**kwargs)

    monkeypatch.setattr(gf_module, "create_deep_agent", _spy)


def _assert_member_mw_and_shape(item: dict[str, Any], registry: object) -> None:
    assert set(item) == MEMBER_KEYS and item["mode"] == "isolated"
    assert isinstance(item["model"], OfflineDemoChatModel)
    assert isinstance(item["skills"], list) and isinstance(item["interrupt_on"], dict)
    assert all("MemoryMiddleware" not in type(m).__name__ for m in item["middleware"])
    budgets = [m for m in item["middleware"] if isinstance(m, BudgetGuardMiddleware)]
    assert budgets and all(m._registry is registry for m in budgets)


def _assert_gp_override(gp: dict[str, Any], registry: object) -> None:
    assert gp["model"] is not None and gp["mode"] == "isolated"
    assert {t.name for t in gp["tools"]} == {"contract_risk_check", "expense_policy_check"}
    assert gp["interrupt_on"] == {"expense_policy_check": True}
    gp_budgets = [m for m in gp["middleware"] if isinstance(m, BudgetGuardMiddleware)]
    assert gp_budgets and all(m._registry is registry for m in gp_budgets)
    assert {type(m).__name__ for m in gp["middleware"]} >= {
        "ModelCallLimitMiddleware",
        "ToolCallLimitMiddleware",
        "BudgetGuardMiddleware",
    }


def _supervisor_assembly_spec(b_id: str, suffix: str) -> AgentSpec:
    return validate_agent_spec(
        _base_spec(
            f"sup_asm_{suffix}",
            tools=[TOOL_T1, TOOL_T2],
            interrupt_on={"expense_policy_check": True},
            model_call_run_limit=12,
            tool_call_run_limit=34,
            subagents=[
                {
                    "name": "only_t1",
                    "description": "只用工具1的成员",
                    "system_prompt": "成员1指令",
                    "tools": [TOOL_T1],
                    "skills": [{"skill_id": "skill_member", "skill_version": 4}],
                    "model": "offline-demo",
                    "interrupt_on": {"contract_risk_check": True},
                    "model_call_run_limit": 7,
                    "tool_call_run_limit": 9,
                },
                {
                    "name": "explicit_empty_tools",
                    "description": "显式空工具白名单",
                    "system_prompt": "成员2指令",
                    "tools": [],
                },
                {
                    "name": "inherit_tools",
                    "description": "继承主管工具白名单",
                    "system_prompt": "成员3指令",
                },
                {"ref_agent_id": b_id, "ref_agent_version": 1, "alias_name": "b_team_alias"},
            ],
        )
    )


def _assert_assembled_members(subs: list[Any], registry: object) -> None:
    biz = [s for s in subs if s["name"] != "general-purpose"]
    assert len(biz) == 4
    for item in biz:
        _assert_member_mw_and_shape(item, registry)
    m1, m2, m3, m4 = biz
    assert {t.name for t in m1["tools"]} == {"contract_risk_check"}  # whitelist subset, not t2/full catalog
    assert m1["skills"] == ["/skills/skill_member/v4/"] and m1["interrupt_on"] == {"contract_risk_check": True}
    m1_limits = {type(m).__name__: m for m in m1["middleware"] if hasattr(m, "run_limit")}
    assert m1_limits["ModelCallLimitMiddleware"].run_limit == 7 and m1_limits["ToolCallLimitMiddleware"].run_limit == 9
    assert m2["tools"] == []  # explicit empty pin list respected (not main_tools)
    assert {t.name for t in m3["tools"]} == {"contract_risk_check", "expense_policy_check"}  # None -> supervisor subset
    assert m3["skills"] == [] and m3["interrupt_on"] == {}
    assert m4["name"] == "b_team_alias"
    assert m4["system_prompt"] == "B_V1_FROZEN_PROMPT" and m4["description"] == "冻结成员职责描述"
    assert {t.name for t in m4["tools"]} == {"contract_risk_check"}
    assert m4["skills"] == ["/skills/skill_b/v2/"]


def test_graph_factory_explicit_member_whitelists_skills_guards_and_gp_override(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []
    _spy_factory(monkeypatch, captured)
    suffix = uuid4().hex[:8]
    b_id = f"ref_b_{suffix}"

    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform
        ctx.extras["chat_model_factory"] = lambda _name: OfflineDemoChatModel(model_name="script-m", chunk_delay=0)
        b_v1 = _base_spec(
            b_id,
            description="冻结成员职责描述",
            system_prompt="B_V1_FROZEN_PROMPT",
            model="offline-demo",
            tools=[TOOL_T1],
            skills=[{"skill_id": "skill_b", "skill_version": 2}],
        )
        client.portal.call(_insert_version, ctx, b_v1, 1)
        supervisor = _supervisor_assembly_spec(b_id, suffix)

        async def _build() -> AnyGraph:
            factory: AgentGraphFactory = ctx.graph_factory
            return await factory.get_graph(supervisor, cache_key=f"asm-{uuid4().hex}")

        graph = asyncio.run(_build())
        subs = captured[-1]["subagents"]
        assert all(isinstance(s, dict) and "runnable" not in s for s in subs)
        gp_items = [s for s in subs if s["name"] == "general-purpose"]
        assert len(gp_items) == 1
        _assert_gp_override(gp_items[0], ctx.budget_registry)
        _assert_assembled_members(subs, ctx.budget_registry)

        task_tool = graph.nodes["tools"].bound.tools_by_name["task"]
        assert task_tool.description.count("- general-purpose:") == 1

        async def _build_empty() -> None:
            await ctx.graph_factory.get_graph(validate_agent_spec(_base_spec(f"no_sub_{suffix}")), cache_key=f"empty-{uuid4().hex}")

        asyncio.run(_build_empty())
        subs_empty = captured[-1]["subagents"]
        assert len(subs_empty) == 1 and subs_empty[0]["name"] == "general-purpose"
        assert any(isinstance(m, BudgetGuardMiddleware) for m in subs_empty[0]["middleware"])


def test_reference_member_pin_snapshot_never_drifts_to_v2(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []
    _spy_factory(monkeypatch, captured)
    suffix = uuid4().hex[:8]
    b_id = f"pin_b_{suffix}"

    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform
        ctx.extras["chat_model_factory"] = lambda _name: OfflineDemoChatModel(model_name="script-m", chunk_delay=0)
        b_v1 = _base_spec(b_id, system_prompt="B_PIN_V1_PROMPT", tools=[TOOL_T1], skills=[{"skill_id": "sk_pin", "skill_version": 1}])
        client.portal.call(_insert_version, ctx, b_v1, 1)

        sup_payload = _base_spec(f"pin_sup_{suffix}", subagents=[{"ref_agent_id": b_id, "ref_agent_version": 1}])
        sup_spec = validate_agent_spec(sup_payload)

        async def _compile_and_grab(cache_key: str) -> dict[str, Any]:
            await ctx.graph_factory.get_graph(sup_spec, cache_key=cache_key)
            subs = captured[-1]["subagents"]
            return next(s for s in subs if s["name"] == b_id)

        m_first = asyncio.run(_compile_and_grab("pin-v1-first"))
        assert m_first["system_prompt"] == "B_PIN_V1_PROMPT"

        # Mutate B draft and insert B v2 with different prompt/skills (store seed avoids fake skill HTTP pin check).
        client.portal.call(lambda: ctx.relational.create_draft(agent_id=b_id, spec=b_v1, updated_by="t08"))
        v2_draft = {**b_v1, "system_prompt": "B_V2_CHANGED_PROMPT", "skills": []}
        put = client.put(f"/api/v1/agents/{b_id}/draft", json={"spec": v2_draft, "expected_revision": 1})
        assert put.status_code == 200, put.text
        client.portal.call(_insert_version, ctx, v2_draft, 2)
        assert client.portal.call(lambda: ctx.relational.get_agent_version(b_id, 2)) is not None

        m_after = asyncio.run(_compile_and_grab("pin-v1-after-v2"))
        assert m_after["system_prompt"] == "B_PIN_V1_PROMPT"
        assert {t.name for t in m_after["tools"]} == {"contract_risk_check"}
        assert m_after["skills"] == ["/skills/sk_pin/v1/"]
