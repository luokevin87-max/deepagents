"""Pure delegation shape and topology validator tests (no IO, no sockets)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from workflow_platform.platform.delegation import (
    check_member_shape_issues,
    validate_delegation_topology,
)
from workflow_platform.platform.spec import AgentSpec, SubAgentSpec, check_agent_spec


def _spec(agent_id: str, subagents: list[SubAgentSpec] | None = None, **extra: object) -> AgentSpec:
    payload: dict[str, object] = {
        "agent_id": agent_id,
        "title": f"标题 {agent_id}",
        "model": "offline-demo",
        "system_prompt": "你是主管",
        "subagents": subagents or [],
    }
    payload.update(extra)
    return AgentSpec.model_validate(payload)


def _raw_spec(agent_id: str, subagents: list[SubAgentSpec]) -> AgentSpec:
    return AgentSpec.model_construct(agent_id=agent_id, title=agent_id, model="offline-demo", system_prompt="p", subagents=subagents)


def _inline(name: str, **kw: object) -> SubAgentSpec:
    payload: dict[str, object] = {"name": name, "description": f"{name} 职责", "system_prompt": f"{name} 指令"}
    payload.update(kw)
    return SubAgentSpec.model_validate(payload)


def _ref(ref_id: str, ver: int = 1, **kw: object) -> SubAgentSpec:
    payload: dict[str, object] = {"ref_agent_id": ref_id, "ref_agent_version": ver}
    payload.update(kw)
    return SubAgentSpec.model_validate(payload)


def _codes(issues: list[dict[str, str]]) -> set[str]:
    return {str(i["code"]) for i in issues}


def test_subagent_spec_inline_reference_mutex_and_runnable_rejected() -> None:
    with pytest.raises(ValidationError):
        _ref("agent_b", 1, name="mix")
    with pytest.raises(ValidationError):
        _ref("agent_b", 1, tools=[])
    with pytest.raises(ValidationError):
        SubAgentSpec.model_validate({"ref_agent_id": "agent_b"})
    with pytest.raises(ValidationError):
        SubAgentSpec.model_validate({"ref_agent_id": "agent_b", "ref_agent_version": 0})
    with pytest.raises(ValidationError):
        _inline("bad name")
    with pytest.raises(ValidationError):
        SubAgentSpec.model_validate({"name": "ok_name", "description": "d"})
    with pytest.raises(ValidationError):
        SubAgentSpec.model_validate({"ref_agent_id": "agent_b", "ref_agent_version": 1, "alias_name": "  "})

    ref_ok = _ref("agent_b", 2, alias_name="helper_b")
    assert ref_ok.alias_name == "helper_b" and ref_ok.mode == "isolated"
    inline_ok = _inline("worker_1", tools=[], model="offline-demo", interrupt_on={"contract_risk_check": True})
    assert inline_ok.tools == [] and inline_ok.interrupt_on is not None

    spec, issues = check_agent_spec(
        {
            "agent_id": "shape_agent",
            "title": "s",
            "model": "offline-demo",
            "system_prompt": "p",
            "subagents": [{"name": "bad_one", "description": "d", "system_prompt": "p", "runnable": "x"}],
        }
    )
    assert spec is None
    assert any(i["code"] == "extra_forbidden" and "不支持该字段" in i["message_zh"] for i in issues)


def test_member_shape_defensive_recheck_on_model_construct() -> None:
    mixed = SubAgentSpec.model_construct(
        ref_agent_id="agent_b",
        ref_agent_version=1,
        name="inline_leftover",
        mode="isolated",
    )
    issues = check_member_shape_issues([mixed])
    assert "subagent_shape_conflict" in _codes(issues)

    bad_ver = SubAgentSpec.model_construct(ref_agent_id="agent_b", ref_agent_version=0, mode="isolated")
    assert _codes(check_member_shape_issues([bad_ver]))

    bad_alias = SubAgentSpec.model_construct(name="ok_name", description="d", system_prompt="p", alias_name="  ", mode="isolated")
    assert "subagent_alias_invalid" in _codes(check_member_shape_issues([bad_alias]))

    bad_inline_name = SubAgentSpec.model_construct(name="9Bad", description="d", system_prompt="p", mode="isolated")
    assert "subagent_name_invalid" in _codes(check_member_shape_issues([bad_inline_name]))

    reserved_inline = SubAgentSpec.model_construct(name="general-purpose", description="d", system_prompt="p", mode="isolated")
    assert "subagent_reserved_name" in _codes(check_member_shape_issues([reserved_inline]))
    reserved_alias = _ref("agent_b", 1, alias_name="general-purpose")
    assert "subagent_reserved_name" in _codes(check_member_shape_issues([reserved_alias]))

    runnable_forbid = SubAgentSpec.model_construct(name="ok", mode="fork")
    assert "subagent_mode_invalid" in _codes(check_member_shape_issues([runnable_forbid]))


def test_topology_depth_boundaries_1_2_pass_3_rejected() -> None:
    root = _spec("a_root", [_ref("b_id", 1)])
    b_no_sub = _spec("b_id")
    assert validate_delegation_topology(root, {("b_id", 1): b_no_sub}) == []

    b_with_inline = _spec("b_id", [_inline("b_child")])
    issues_depth2 = validate_delegation_topology(root, {("b_id", 1): b_with_inline})
    assert issues_depth2 == []

    c_spec = _spec("c_id", [_ref("d_id", 1)])
    b_with_ref_c = _spec("b_id", [_ref("c_id", 1)])
    ref_specs = {("b_id", 1): b_with_ref_c, ("c_id", 1): c_spec}
    issues_depth3 = validate_delegation_topology(root, ref_specs)
    assert len(issues_depth3) == 1
    msg = issues_depth3[0]["message_zh"]
    assert "委派嵌套深度超过上限 2" in msg and "→" in msg and "d_id" in msg
    assert issues_depth3[0]["code"] == "subagent_depth_exceeded"


def test_topology_member_total_16_pass_17_reject_and_expanded_count() -> None:
    sixteen = _spec("a_root", [_inline(f"m{i}") for i in range(16)])
    assert validate_delegation_topology(sixteen, {}) == []

    seventeen = _spec("a_root", [_inline(f"m{i}") for i in range(17)])
    issues = validate_delegation_topology(seventeen, {})
    total_issues = [i for i in issues if i["code"] == "subagent_count_exceeded"]
    assert len(total_issues) == 1
    assert "成员总数超过上限 16" in total_issues[0]["message_zh"] and "17" in total_issues[0]["message_zh"]

    b15 = _spec("b_id", [_inline(f"sub{i}") for i in range(15)])
    one_ref_plus_15 = _spec("a_root", [_ref("b_id", 1)])
    assert validate_delegation_topology(one_ref_plus_15, {("b_id", 1): b15}) == []

    b16 = _spec("b_id", [_inline(f"sub{i}") for i in range(16)])
    issues_17 = validate_delegation_topology(one_ref_plus_15, {("b_id", 1): b16})
    assert any(i["code"] == "subagent_count_exceeded" and "成员总数超过上限 16" in i["message_zh"] for i in issues_17)


def test_topology_cycles_self_cycle_diamond_reuse_and_path() -> None:
    # Multi-hop A -> B -> C -> A
    a = _spec("a_root", [_ref("b_id", 1)])
    b = _spec("b_id", [_ref("c_id", 1)])
    c = _spec("c_id", [_ref("a_root", 1)])
    ref_specs = {("b_id", 1): b, ("c_id", 1): c, ("a_root", 1): a}
    issues = validate_delegation_topology(a, ref_specs)
    cycles = [i for i in issues if i["code"] == "subagent_cycle"]
    assert len(cycles) == 1
    assert cycles[0]["field"] == "subagents" and "→" in cycles[0]["message_zh"]
    assert "a_root → b_id → c_id → a_root" in cycles[0]["message_zh"]

    # Self cycle A -> A
    self_a = _spec("self_a", [_ref("self_a", 1)])
    self_issues = validate_delegation_topology(self_a, {("self_a", 1): self_a})
    self_cycles = [i for i in self_issues if i["code"] == "subagent_cycle"]
    assert len(self_cycles) == 1 and "self_a → self_a" in self_cycles[0]["message_zh"]

    # Diamond DAG reuse: A -> B, C and B -> D, C -> D must NOT be flagged as cycle.
    dia_a = _spec("dia_a", [_ref("b_dia", 1), _ref("c_dia", 1)])
    dia_b = _spec("b_dia", [_ref("d_dia", 1, alias_name="d_from_b")])
    dia_c = _spec("c_dia", [_ref("d_dia", 1, alias_name="d_from_c")])
    dia_d = _spec("d_dia", [_inline("leaf_worker")])
    dia_refs = {("b_dia", 1): dia_b, ("c_dia", 1): dia_c, ("d_dia", 1): dia_d}
    # D's inline leaf is at depth 3 under diamond -> only depth error expected, no cycle.
    dia_issues = validate_delegation_topology(dia_a, dia_refs)
    assert "subagent_cycle" not in _codes(dia_issues)
    assert "subagent_depth_exceeded" in _codes(dia_issues)

    dia_d_plain = _spec("d_dia")
    dia_refs_ok = {**dia_refs, ("d_dia", 1): dia_d_plain}
    assert validate_delegation_topology(dia_a, dia_refs_ok) == []


def test_topology_duplicate_names_alias_and_missing_reference() -> None:
    dup_members = [
        _inline("dup_name"),
        _inline("dup_name"),
        _inline("unique_one", alias_name="shared_alias"),
        _inline("other_one", alias_name="shared_alias"),
    ]
    root = _raw_spec("a_root", dup_members)
    issues = validate_delegation_topology(root, {})
    dup_issues = [i for i in issues if i["code"] == "subagent_duplicate_name"]
    assert len(dup_issues) == 2
    joined = " ".join(i["message_zh"] for i in dup_issues)
    assert "成员名称重复" in joined and "dup_name" in joined and "shared_alias" in joined
    assert {i["field"] for i in dup_issues} == {"subagents.1", "subagents.3"}

    # Nested duplicate inside referenced target scope is also detected.
    b_dup = _raw_spec("b_id", [_inline("inner_dup"), _inline("inner_dup")])
    a_with_ref = _spec("a_root", [_ref("b_id", 1)])
    nested_issues = validate_delegation_topology(a_with_ref, {("b_id", 1): b_dup})
    assert "subagent_duplicate_name" in _codes(nested_issues)

    missing = _spec("a_root", [_ref("missing_agent_xx", 3)])
    miss_issues = validate_delegation_topology(missing, {})
    miss = [i for i in miss_issues if i["code"] == "subagent_ref_missing"]
    assert len(miss) == 1
    assert "missing_agent_xx" in miss[0]["message_zh"] and "3" in miss[0]["message_zh"]
    assert "不存在或不可用" in miss[0]["message_zh"]
    assert "subagent_ref_missing" in _codes(validate_delegation_topology(missing, {("missing_agent_xx", 3): None}))


def test_topology_reserved_general_purpose_rejected_in_validate() -> None:
    spec = _spec("a_root", [_ref("b_id", 1, alias_name="general-purpose")])
    issues = validate_delegation_topology(spec, {("b_id", 1): _spec("b_id")})
    assert "subagent_reserved_name" in _codes(issues)
