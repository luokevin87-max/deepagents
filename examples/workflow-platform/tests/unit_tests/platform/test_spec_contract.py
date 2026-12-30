"""Contract tests for AgentSpec validation, defaults, and canonical hashing."""

from __future__ import annotations

import copy

import pytest

from workflow_platform.platform.spec import (
    AGENT_ID_PATTERN,
    AgentSpec,
    AgentSpecValidationError,
    check_agent_spec,
    spec_sha256,
    validate_agent_spec,
)
from workflow_platform.platform.spec_sub import is_valid_skill_name


def _base() -> dict:
    return {"agent_id": "demo_agent", "title": "演示智能体", "model": "offline-demo", "system_prompt": "你是助手"}


def test_defaults_and_full_spec_validate() -> None:
    spec = validate_agent_spec(_base())
    assert spec.runtime_kind == "deepagents"
    assert spec.risk_level == "low"
    assert spec.memory_enabled is True
    assert spec.memory_files == ["/memories/AGENTS.md"]
    assert spec.memory_injection_max_lines == 200
    assert spec.memory_injection_max_bytes == 25000
    assert spec.model_call_run_limit == 10
    assert spec.tool_call_run_limit == 20
    assert spec.no_progress_threshold == 3
    assert spec.scene_memory.suspect_failure_threshold == 2
    assert spec.scene_memory.stale_after_runs == 20
    assert spec.scene_memory.playbook_format == "index"
    assert spec.interrupt_on == {}

    full = {
        **_base(),
        "risk_level": "medium",
        "approval_required": True,
        "eval_status": {"result": "passed", "at": "2026-12-30T00:00:00+00:00"},
        "tools": [{"tool_id": "search", "tool_version": 2}],
        "skills": [{"skill_id": "skill_one", "skill_version": 1}],
        "subagents": [
            {
                "name": "worker_1",
                "description": "处理子任务",
                "system_prompt": "专注执行",
                "tools": [{"tool_id": "search", "tool_version": 2}],
                "interrupt_on": {"search": {"allowed_decisions": ["approve", "reject"]}},
            },
            {"ref_agent_id": "published-agent_2", "ref_agent_version": 3, "alias_name": "member_a"},
        ],
        "budget_ceiling": {"max_total_tokens": 1000},
    }
    parsed = validate_agent_spec(full)
    assert parsed.subagents[0].mode == "isolated"
    assert parsed.budget_ceiling is not None
    assert parsed.budget_ceiling.non_empty_budget() == {"max_total_tokens": 1000}
    assert spec.budget_ceiling is None


@pytest.mark.parametrize(
    ("patch", "expected_code_or_field"),
    [
        ({"agent_id": "Bad Agent"}, "agent_id"),
        ({"agent_id": "a"}, "agent_id"),
        ({"model": "   "}, "model"),
        ({"system_prompt": "  "}, "system_prompt"),
        ({"system_prompt": "x" * 20001}, "system_prompt"),
        ({"tools": [{"tool_id": "t1", "tool_version": 0}]}, "tools"),
        ({"skills": [{"skill_id": "s1", "skill_version": 0}]}, "skills"),
        ({"memory_files": ["/memory/AGENTS.md"]}, "memory_files"),
        ({"risk_level": "critical"}, "risk_level"),
        ({"model_call_run_limit": 0}, "model_call_run_limit"),
        ({"no_progress_threshold": -1}, "no_progress_threshold"),
        ({"budget_ceiling": {"max_total_tokens": 0}}, "budget_ceiling"),
        ({"title": ""}, "title"),
    ],
)
def test_invalid_agent_spec_fields_rejected_in_chinese(patch: dict, expected_code_or_field: str) -> None:
    payload = {**_base(), **patch}
    spec, issues = check_agent_spec(payload)
    assert spec is None and issues
    assert any(issue["field"].startswith(expected_code_or_field) for issue in issues)
    for issue in issues:
        assert issue["message_zh"]
        assert any("\u4e00" <= ch <= "\u9fff" for ch in issue["message_zh"])
        assert "Traceback" not in issue["message_zh"] and "  File " not in issue["message_zh"]
    with pytest.raises(AgentSpecValidationError) as caught:
        validate_agent_spec(payload)
    assert caught.value.issues == issues


def test_subagent_inline_vs_reference_and_extra_runnable_rejected() -> None:
    inline = {"name": "ok-member", "description": "d", "system_prompt": "p"}
    ok = validate_agent_spec({**_base(), "subagents": [inline]})
    assert ok.subagents[0].name == "ok-member"

    mixed = {
        "ref_agent_id": "other-agent",
        "ref_agent_version": 1,
        "name": "bad",
        "description": "d",
        "system_prompt": "p",
    }
    ref_no_version = {"ref_agent_id": "other-agent"}
    bad_name_inline = {"name": "-bad", "description": "d", "system_prompt": "p"}
    missing_prompt = {"name": "valid_name", "description": "d"}
    dup_members = [inline, inline]
    dup_tools = [{"tool_id": "t", "tool_version": 1}, {"tool_id": "t", "tool_version": 2}]
    runnable = {"runnable": {"graph": "x"}}
    for bad_sub in (mixed, ref_no_version, bad_name_inline, missing_prompt, runnable):
        spec, issues = check_agent_spec({**_base(), "subagents": [bad_sub]})
        assert spec is None and issues, bad_sub
        assert any("subagents" in issue["field"] for issue in issues)

    assert check_agent_spec({**_base(), "subagents": dup_members})[0] is None
    assert check_agent_spec({**_base(), "tools": dup_tools})[0] is None
    assert check_agent_spec({**_base(), "extra_unknown": 1})[0] is None


def test_skill_name_rule_and_pattern_constant() -> None:
    assert AGENT_ID_PATTERN == r"^[a-z][a-z0-9_-]{1,63}$"
    for good in ("a", "a-b", "skill_1".replace("_", "-"), "skill-1"):
        assert is_valid_skill_name(good)
    for bad in ("", "-a", "a-", "a--b", "A-b", "a b"):
        assert not is_valid_skill_name(bad)


def test_budget_non_empty_and_sha256_stability() -> None:
    spec1 = validate_agent_spec({**_base(), "budget_ceiling": {"max_cost_usd": 1.5}})
    assert spec1.budget_ceiling is not None
    assert spec1.budget_ceiling.non_empty_budget() == {"max_cost_usd": 1.5}
    spec_empty = validate_agent_spec({**_base(), "budget_ceiling": {}})
    assert spec_empty.budget_ceiling is not None
    assert spec_empty.budget_ceiling.non_empty_budget() == {}

    reordered = copy.deepcopy(_base())
    reordered = {
        "model": reordered["model"],
        "title": reordered["title"],
        "system_prompt": reordered["system_prompt"],
        "agent_id": reordered["agent_id"],
    }
    assert spec_sha256(spec1) == spec_sha256(spec1.model_dump())
    assert spec_sha256(_base()) == spec_sha256(reordered)
    changed = {**_base(), "title": "另一个标题"}
    assert spec_sha256(changed) != spec_sha256(_base())
    assert AgentSpec.model_validate(_base()).model_dump(mode="json") == spec1.model_copy(update={"budget_ceiling": None}).model_dump(mode="json")


def test_strict_booleans_numeric_limits_and_subagent_whitespace() -> None:
    for patch in (
        {"memory_enabled": "false"},
        {"approval_required": "true"},
        {"scene_memory": {"enabled": "false"}},
        {"scene_memory": {"enable_distill": 1}},
        {"memory_injection_max_lines": 0},
        {"memory_injection_max_bytes": -1},
    ):
        spec, issues = check_agent_spec({**_base(), **patch})
        assert spec is None and issues, patch
    for bad_sub in (
        {"name": "ok_name", "description": "  ", "system_prompt": "p"},
        {"name": "ok_name", "description": "d", "system_prompt": "   "},
        {"name": "ok_name", "description": "d", "system_prompt": "p", "model": "  "},
        {"ref_agent_id": "valid-ref", "ref_agent_version": 1, "alias_name": "  "},
        {"ref_agent_id": "valid-ref", "ref_agent_version": 1, "alias_name": "9bad name"},
    ):
        spec, issues = check_agent_spec({**_base(), "subagents": [bad_sub]})
        assert spec is None and issues, bad_sub
