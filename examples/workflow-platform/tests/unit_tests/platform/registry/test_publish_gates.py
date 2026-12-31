"""Offline unit tests for six publish gates and eval_status write protection."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from fastapi.testclient import TestClient

from workflow_platform.platform.registry_validate import (
    needs_publish_approval,
    run_publish_gates,
    should_publish_immediately,
)
from workflow_platform.platform.spec import AgentSpec
from workflow_platform.server.app import create_app

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

OWNERS = ("owner_a", "owner_b")


def _spec(**overrides: Any) -> AgentSpec:
    base: dict[str, Any] = {
        "agent_id": "agent_gate_test",
        "title": "闸门测试助手",
        "business_owner": "owner_a",
        "tech_owner": "owner_b",
        "risk_level": "low",
        "model": "offline-demo",
        "system_prompt": "你是测试助手。",
    }
    base.update(overrides)
    return AgentSpec.model_validate(base)


def _by_gate(gates: list[dict[str, Any]], slug: str) -> dict[str, Any]:
    found = [g for g in gates if g["gate"] == slug]
    assert len(found) == 1
    return found[0]


def test_gates_return_six_complete_results_in_fixed_order() -> None:
    spec = _spec(approval_required=False)
    gates = run_publish_gates(spec, "production", approver_comment="同意上线", owner_directory=OWNERS)
    assert [g["gate"] for g in gates] == ["schema", "owners", "eval", "approval_flag", "runtime_pins", "approval_policy"]
    for g in gates:
        assert set(g) <= {"gate", "name_zh", "passed", "message_zh", "fixable_action"}
        assert isinstance(g["name_zh"], str) and g["name_zh"] and isinstance(g["message_zh"], str) and g["message_zh"]
        assert isinstance(g["passed"], bool)
    assert all(g["passed"] for g in gates)


def test_schema_gate_revalidates_agent_spec_and_accepts_mapping() -> None:
    bad = _spec().model_copy(update={"system_prompt": "x" * 20001})
    gates = run_publish_gates(bad, "staging", approver_comment="ok", owner_directory=OWNERS)
    assert len(gates) == 6 and _by_gate(gates, "schema")["passed"] is False
    assert "配置" in _by_gate(gates, "schema")["message_zh"]

    mapping_spec = _spec().model_dump(mode="json")
    ok_gates = run_publish_gates(mapping_spec, "staging", approver_comment="ok", owner_directory=OWNERS)  # type: ignore[arg-type]
    assert _by_gate(ok_gates, "schema")["passed"] is True


def test_owners_gate_empty_directory_and_membership_branches() -> None:
    empty_dir = _by_gate(run_publish_gates(_spec(), "staging", approver_comment="ok", owner_directory=()), "owners")
    assert empty_dir["passed"] is False and "负责人目录为空" in empty_dir["message_zh"]
    assert "PLATFORM_OWNER_DIRECTORY" in empty_dir["message_zh"]

    outside = _by_gate(run_publish_gates(_spec(business_owner="stranger"), "staging", owner_directory=OWNERS), "owners")
    assert outside["passed"] is False and "stranger" in outside["message_zh"] and outside.get("fixable_action")

    missing_biz = _by_gate(run_publish_gates(_spec(business_owner="  "), "staging", owner_directory=OWNERS), "owners")
    assert missing_biz["passed"] is False and "业务负责人" in missing_biz["message_zh"]

    ok = _by_gate(run_publish_gates(_spec(), "staging", owner_directory=OWNERS), "owners")
    assert ok["passed"] is True


def test_eval_gate_high_production_freshness_and_staging_bypass() -> None:
    high = _spec(risk_level="high")
    no_eval = _by_gate(run_publish_gates(high, "production", owner_directory=OWNERS), "eval")
    assert no_eval["passed"] is False and "灰度" in str(no_eval.get("fixable_action"))

    now = datetime.now(UTC)
    old_eval = {"result": "passed", "at": (now - timedelta(days=40)).isoformat(), "source": "qa"}
    stale = _by_gate(run_publish_gates(_spec(risk_level="high", eval_status=old_eval), "production", owner_directory=OWNERS), "eval")
    assert stale["passed"] is False and "30" in stale["message_zh"] and "灰度" in str(stale.get("fixable_action"))

    fresh_eval = {"result": "passed", "at": (now - timedelta(days=1)).isoformat(), "source": "qa"}
    fresh = _by_gate(run_publish_gates(_spec(risk_level="high", eval_status=fresh_eval), "production", owner_directory=OWNERS), "eval")
    assert fresh["passed"] is True

    failed_result = _by_gate(
        run_publish_gates(_spec(risk_level="high", eval_status={"result": "failed", "at": now.isoformat()}), "production", owner_directory=OWNERS),
        "eval",
    )
    assert failed_result["passed"] is False

    bad_time = _by_gate(
        run_publish_gates(_spec(risk_level="high", eval_status={"result": "passed", "at": "not-a-date"}), "production", owner_directory=OWNERS),
        "eval",
    )
    assert bad_time["passed"] is False

    high_staging = _by_gate(run_publish_gates(high, "staging", owner_directory=OWNERS), "eval")
    assert high_staging["passed"] is True and "灰度" in high_staging["message_zh"]
    medium_prod = _by_gate(run_publish_gates(_spec(risk_level="medium"), "production", owner_directory=OWNERS), "eval")
    assert medium_prod["passed"] is True


def test_approval_flag_requires_explicit_bool_on_production() -> None:
    unset = _by_gate(run_publish_gates(_spec(approval_required=None), "production", owner_directory=OWNERS), "approval_flag")
    assert unset["passed"] is False and "approval_required" in unset["message_zh"]
    for val in (False, True):
        ok = _by_gate(run_publish_gates(_spec(approval_required=val), "production", owner_directory=OWNERS), "approval_flag")
        assert ok["passed"] is True
    staging = _by_gate(run_publish_gates(_spec(approval_required=None), "staging", owner_directory=OWNERS), "approval_flag")
    assert staging["passed"] is True


def test_runtime_pins_gate_graphs_refs_and_target_status() -> None:
    good = _spec(tools=[{"tool_id": "contract_risk_check", "tool_version": 1}])
    assert _by_gate(run_publish_gates(good, "staging", approver_comment="ok", owner_directory=OWNERS), "runtime_pins")["passed"] is True
    weird = run_publish_gates(good, "weird", approver_comment="ok", owner_directory=OWNERS)
    assert _by_gate(weird, "runtime_pins")["passed"] is False and _by_gate(weird, "approval_policy")["passed"] is False

    bad_graph = run_publish_gates(good, "staging", approver_comment="ok", owner_directory=OWNERS, known_graph_ids=("unknown_graph",))
    assert _by_gate(bad_graph, "runtime_pins")["passed"] is False

    ref_spec = _spec(subagents=[{"ref_agent_id": "member_ref_1", "ref_agent_version": 2}])
    known = run_publish_gates(ref_spec, "staging", approver_comment="ok", owner_directory=OWNERS, known_ref_agent_versions=[("member_ref_1", 2)])
    assert _by_gate(known, "runtime_pins")["passed"] is True
    unknown = run_publish_gates(ref_spec, "staging", approver_comment="ok", owner_directory=OWNERS, known_ref_agent_versions=[])
    assert _by_gate(unknown, "runtime_pins")["passed"] is False
    assert "member_ref_1" in _by_gate(unknown, "runtime_pins")["message_zh"]


def test_approval_policy_and_immediate_decision_share_rule() -> None:
    low = _spec(risk_level="low", approval_required=False)
    assert should_publish_immediately(low, "production") is True and needs_publish_approval(low, "production") is False
    ok_policy = _by_gate(run_publish_gates(low, "production", approver_comment="同意", owner_directory=OWNERS), "approval_policy")
    assert ok_policy["passed"] is True
    empty_comment = _by_gate(run_publish_gates(low, "production", approver_comment="   ", owner_directory=OWNERS), "approval_policy")
    assert empty_comment["passed"] is False and "审批意见" in empty_comment["message_zh"]

    for risk in ("medium", "high"):
        prod = _spec(risk_level=risk, approval_required=False)
        assert should_publish_immediately(prod, "production") is False
        p_gate = _by_gate(run_publish_gates(prod, "production", approver_comment="", owner_directory=OWNERS), "approval_policy")
        assert p_gate["passed"] is True and "待办" in p_gate["message_zh"]

    forced = _spec(risk_level="low", approval_required=True)
    assert should_publish_immediately(forced, "staging") is False
    assert needs_publish_approval(forced, "staging") is True


def test_eval_status_forgery_rejected_and_internal_callback_persists(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "reg"))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "owner_a,owner_b")
    monkeypatch.setenv("PLATFORM_INTERNAL_EVAL_TOKEN", "tok-xyz")
    aid = "agent_eval_guard"
    with TestClient(create_app()) as client:
        created = client.post(
            "/api/v1/agents",
            json={"spec": {"agent_id": aid, "title": "评测保护", "model": "offline-demo", "system_prompt": "初始"}},
        )
        assert created.status_code == 200
        spec_body = {
            "agent_id": aid,
            "title": "评测保护",
            "model": "offline-demo",
            "system_prompt": "更新",
            "eval_status": {"result": "passed", "at": "2026-12-30T00:00:00Z"},
        }
        assert client.put(f"/api/v1/agents/{aid}/draft", json={"spec": spec_body, "expected_revision": 1}).status_code == 400

        forged_create = client.post(
            "/api/v1/agents",
            json={"spec": {**spec_body, "agent_id": "agent_eval_forge2"}},
        )
        assert forged_create.status_code == 400

        wrong_tok = client.post(
            f"/api/v1/agents/{aid}/internal/eval-status",
            json={"result": "passed"},
            headers={"X-Internal-Token": "bad-token"},
        )
        assert wrong_tok.status_code == 403
        after_wrong = client.get(f"/api/v1/agents/{aid}/draft").json()
        assert after_wrong["revision"] == 1 and after_wrong["spec"].get("eval_status") is None

        ok_cb = client.post(
            f"/api/v1/agents/{aid}/internal/eval-status",
            json={"result": "passed", "source": "unit-test"},
            headers={"X-Internal-Token": "tok-xyz"},
        )
        assert ok_cb.status_code == 200 and ok_cb.json()["eval_status"]["result"] == "passed"
        assert ok_cb.json()["revision"] == 2

        bad_time = client.post(
            f"/api/v1/agents/{aid}/internal/eval-status",
            json={"result": "passed", "at": "bad-time"},
            headers={"Authorization": "Bearer tok-xyz"},
        )
        assert bad_time.status_code == 422

        form_save = client.put(
            f"/api/v1/agents/{aid}/draft",
            json={
                "spec": {"agent_id": aid, "title": "表单改名", "model": "offline-demo", "system_prompt": "表单提示词"},
                "expected_revision": 2,
            },
        )
        assert form_save.status_code == 200 and form_save.json()["revision"] == 3
        assert form_save.json()["spec"]["eval_status"]["result"] == "passed"
        null_save = client.put(
            f"/api/v1/agents/{aid}/draft",
            json={
                "spec": {
                    "agent_id": aid,
                    "title": "表单改名",
                    "model": "offline-demo",
                    "system_prompt": "表单提示词",
                    "eval_status": None,
                },
                "expected_revision": 3,
            },
        )
        assert null_save.status_code == 200 and null_save.json()["spec"]["eval_status"]["result"] == "passed"
