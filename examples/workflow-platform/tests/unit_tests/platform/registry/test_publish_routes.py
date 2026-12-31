"""Offline route tests for agent publish, versions, approval tickets, projection, and pin."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import yaml
from fastapi.testclient import TestClient

from workflow_platform.platform.agent_registry_store import publish_now
from workflow_platform.platform.runtime_helpers import resolve_thread_spec
from workflow_platform.platform.spec import AgentSpec
from workflow_platform.platform.store_paths import skill_virtual_source
from workflow_platform.server.app import create_app

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


GIT_BIN = shutil.which("git") or "git"
PUBLISHER = {"X-User-Role": "publisher", "X-User-Id": "pub_user"}
EDITOR = {"X-User-Role": "editor", "X-User-Id": "edit_user"}


def _git_count(root: Path) -> int:
    if not (root / ".git").is_dir():
        return 0
    proc = subprocess.run(  # noqa: S603 - read-only rev-list on tmp_path registry repo
        [GIT_BIN, "-C", str(root), "rev-list", "--count", "HEAD"],
        timeout=15,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return int(proc.stdout.strip())


def _spec(agent_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "agent_id": agent_id,
        "title": f"助手 {agent_id}",
        "business_owner": "owner_a",
        "tech_owner": "owner_b",
        "risk_level": "low",
        "approval_required": False,
        "model": "offline-demo",
        "system_prompt": "初始提示词",
    }
    base.update(overrides)
    return base


def _create_draft(client: TestClient, agent_id: str, **overrides: Any) -> dict[str, Any]:
    resp = client.post("/api/v1/agents", json={"spec": _spec(agent_id, **overrides)})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _save_draft(client: TestClient, agent_id: str, revision: int, **overrides: Any) -> dict[str, Any]:
    resp = client.put(f"/api/v1/agents/{agent_id}/draft", json={"spec": _spec(agent_id, **overrides), "expected_revision": revision})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_low_risk_direct_publish_versions_projection_git_and_audit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    git_root = tmp_path / "reg_git"
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(git_root))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "owner_a,owner_b")
    aid = "agent_pub_low"
    with TestClient(create_app()) as client:
        _create_draft(client, aid)
        forbidden = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "production", "approver_comment": "ok"}, headers=EDITOR)
        assert forbidden.status_code == 403

        r1 = client.post(
            f"/api/v1/agents/{aid}/publish",
            json={"target_status": "production", "change_note": "首发", "approver_comment": "同意上线"},
            headers=PUBLISHER,
        )
        assert r1.status_code == 200, r1.text
        body1 = r1.json()
        assert body1["published"] is True and body1["all_passed"] is True and body1["version"] == 1 and body1["idempotent"] is False
        assert body1["status"] == "production" and body1["target_status"] == "production"
        commit1 = body1["yaml_commit_sha"]
        assert len(commit1) == 40 and body1["commit_sha"] == commit1

        yaml_cfg = yaml.safe_load((git_root / "configs" / aid / "v1.yaml").read_text(encoding="utf-8"))
        yaml_agent = yaml.safe_load((git_root / "agents" / f"{aid}.yaml").read_text(encoding="utf-8"))
        assert yaml_cfg["system_prompt"] == "初始提示词" and yaml_cfg["agent_id"] == aid
        assert yaml_agent["version"] == 1 and yaml_agent["status"] == "production"

        versions = client.get(f"/api/v1/agents/{aid}/versions").json()["versions"]
        assert [v["version"] for v in versions] == [1]
        v1_row = client.get(f"/api/v1/agents/{aid}/versions/1").json()
        assert v1_row["spec"]["system_prompt"] == "初始提示词" and v1_row["yaml_commit_sha"] == commit1
        assert client.get(f"/api/v1/agents/{aid}/versions/99").status_code == 404
        assert client.get("/api/v1/agents/agent_missing_xyz/versions").json() == {"versions": []}

        detail = client.get(f"/api/v1/agents/{aid}").json()
        assert detail["latest_version"] == 1 and detail["latest_version_info"]["version"] == 1 and detail["draft_revision"] == 1
        listed = next(a for a in client.get("/api/v1/agents").json()["agents"] if a["agent_id"] == aid)
        assert listed["latest_version"] == 1 and listed["draft_revision"] == 1

        assistants = client.get("/api/v1/agent-runtime/assistants").json()["assistants"]
        match = [a for a in assistants if a["assistant_id"] == f"asst_{aid}"]
        assert len(match) == 1 and match[0]["graph_id"] == "agent_factory"
        assert set(match[0]["config"]) == {"agent_id", "agent_version"} and match[0]["config"]["agent_version"] == 1

        count_after_v1 = _git_count(git_root)
        r1_again = client.post(
            f"/api/v1/agents/{aid}/publish",
            json={"target_status": "production", "change_note": "重复提交", "approver_comment": "同意上线"},
        )
        assert r1_again.status_code == 200 and r1_again.json()["idempotent"] is True and r1_again.json()["version"] == 1
        assert len(client.get(f"/api/v1/agents/{aid}/versions").json()["versions"]) == 1
        assert _git_count(git_root) == count_after_v1

        _save_draft(client, aid, 1, system_prompt="第二版提示词")
        r2 = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "staging", "change_note": "二版", "approver_comment": "同意"})
        assert r2.status_code == 200 and r2.json()["version"] == 2 and r2.json()["status"] == "staging"
        assert client.get(f"/api/v1/agents/{aid}/versions/1").json()["spec"]["system_prompt"] == "初始提示词"
        assert len(client.get(f"/api/v1/agents/{aid}/versions").json()["versions"]) == 2
        proj = client.get("/api/v1/agent-runtime/assistants").json()["assistants"]
        assert next(a for a in proj if a["assistant_id"] == f"asst_{aid}")["config"]["agent_version"] == 2

        audit = client.get("/api/v1/audit-events", params={"action": "agent.publish", "target_id": aid}).json()["events"]
        published_audits = [e for e in audit if str(e.get("version")) == "1"]
        assert len(published_audits) == 1, audit  # idempotent retry skipped duplicate audit


def test_high_risk_production_gate_staging_and_approval_decision_flow(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    git_root = tmp_path / "reg_git"
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(git_root))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "owner_a,owner_b")
    monkeypatch.setenv("PLATFORM_INTERNAL_EVAL_TOKEN", "tok-test")
    aid = "agent_pub_high"
    with TestClient(create_app()) as client:
        _create_draft(client, aid, risk_level="high", system_prompt="高风险首发冻结提示词")
        blocked_resp = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "production", "approver_comment": "申请"})
        assert blocked_resp.status_code == 422
        blocked = blocked_resp.json()["detail"]
        assert blocked["all_passed"] is False and len(blocked["gates"]) == 6
        ev_gate = next(g for g in blocked["gates"] if g["gate"] == "eval")
        assert ev_gate["passed"] is False and "灰度" in ev_gate.get("fixable_action", "")
        assert client.get(f"/api/v1/agents/{aid}/versions").json()["versions"] == []
        assert _git_count(git_root) == 0  # lazy init: gate-blocked publish creates neither Git repo nor commits

        old_at = (datetime.now(UTC) - timedelta(days=40)).isoformat()
        cb_old = client.post(
            f"/api/v1/agents/{aid}/internal/eval-status",
            json={"result": "passed", "at": old_at},
            headers={"X-Internal-Token": "tok-test"},
        )
        assert cb_old.status_code == 200
        still_blocked = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "production", "approver_comment": "申请"})
        assert still_blocked.status_code == 422 and still_blocked.json()["detail"]["all_passed"] is False

        cb_now = client.post(f"/api/v1/agents/{aid}/internal/eval-status", json={"result": "passed"}, headers={"X-Internal-Token": "tok-test"})
        assert cb_now.status_code == 200

        queued = client.post(
            f"/api/v1/agents/{aid}/publish",
            json={"target_status": "production", "change_note": "高风险上线", "approver_comment": "请审批"},
        ).json()
        assert queued["all_passed"] is True and queued["pending_approval"] is True and queued["published"] is False
        pa1 = queued["publish_approval_id"]

        listed = client.get("/api/v1/agent-publish-approvals", params={"status": "pending"}).json()["publish_approvals"]
        assert any(item["publish_approval_id"] == pa1 for item in listed)
        assert client.get(f"/api/v1/agent-publish-approvals/{pa1}").json()["target_status"] == "production"
        assert client.get(f"/api/v1/agents/{aid}/publish-approvals").json()["publish_approvals"]
        assert client.get("/api/v1/agent-publish-approvals/pa_missing_1").status_code == 404

        editor_decide = client.post(f"/api/v1/agent-publish-approvals/{pa1}/decision", json={"decision": "reject"}, headers=EDITOR)
        assert editor_decide.status_code == 403

        rejected = client.post(
            f"/api/v1/agent-publish-approvals/{pa1}/decision",
            json={"decision": "reject", "request_id": "req-rej-1", "comment": "资料不全"},
        )
        assert rejected.status_code == 200 and rejected.json()["status"] == "rejected" and rejected.json()["published"] is False
        assert client.get(f"/api/v1/agents/{aid}/versions").json()["versions"] == []
        assert client.get(f"/api/v1/agent-publish-approvals/{pa1}").json()["status"] == "rejected"

        queued2 = client.post(
            f"/api/v1/agents/{aid}/publish",
            json={"target_status": "production", "change_note": "二次申请", "approver_comment": "已补充"},
        ).json()
        pa2 = queued2["publish_approval_id"]
        assert pa2 != pa1
        # Mutate draft AFTER ticket creation: approved version must use frozen ticket snapshot.
        _save_draft(client, aid, 3, system_prompt="待办创建后新改的草稿提示词", risk_level="high")

        approved = client.post(
            f"/api/v1/agent-publish-approvals/{pa2}/decision",
            json={"decision": "approve", "request_id": "req-app-1", "comment": "同意发布"},
        )
        assert approved.status_code == 200 and approved.json()["published"] is True and approved.json()["version"] == 1
        assert approved.json()["status"] == "production" and approved.json()["approval_status"] == "approved"
        assert client.get(f"/api/v1/agents/{aid}/versions/1").json()["spec"]["system_prompt"] == "高风险首发冻结提示词"
        assert client.get(f"/api/v1/agents/{aid}/versions/1").json()["status"] == "production"

        _assert_approve_replay(client, git_root, aid, pa1, pa2)


def _assert_approve_replay(client: TestClient, git_root: Path, aid: str, pa1: str, pa2: str) -> None:
    count_commits = _git_count(git_root)
    replay = client.post(
        f"/api/v1/agent-publish-approvals/{pa2}/decision",
        json={"decision": "approve", "request_id": "req-app-1", "comment": "同意发布"},
    )
    assert replay.status_code == 200 and replay.json()["idempotent"] is True and replay.json()["version"] == 1
    assert len(client.get(f"/api/v1/agents/{aid}/versions").json()["versions"]) == 1
    assert _git_count(git_root) == count_commits
    conflict = client.post(
        f"/api/v1/agent-publish-approvals/{pa1}/decision",
        json={"decision": "approve", "request_id": "req-conflict"},
    )
    assert conflict.status_code == 409
    assert client.post(f"/api/v1/agent-publish-approvals/{pa2}/decision", json={"decision": "bogus"}).status_code == 400
    pub_audits = client.get("/api/v1/audit-events", params={"action": "agent.publish", "target_id": aid}).json()["events"]
    assert sum(1 for e in pub_audits if str(e.get("version")) == "1") == 1
    rej_audits = client.get("/api/v1/audit-events", params={"action": "agent.publish_rejected", "target_id": aid}).json()["events"]
    assert len(rej_audits) == 1


def test_empty_owner_directory_and_revision_conflict_guards(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "reg"))
    monkeypatch.delenv("PLATFORM_OWNER_DIRECTORY", raising=False)
    monkeypatch.delenv("AGENT_OWNER_DIRECTORY", raising=False)
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform
        ctx.extras["owner_directory"] = ()
        aid = "agent_no_dir"
        _create_draft(client, aid)
        res = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "staging", "approver_comment": "ok"})
        assert res.status_code == 422 and res.json()["detail"]["all_passed"] is False
        assert any(g["gate"] == "owners" and not g["passed"] and "目录为空" in g["message_zh"] for g in res.json()["detail"]["gates"])
        assert client.get(f"/api/v1/agents/{aid}/versions").json()["versions"] == []

        assert client.post(f"/api/v1/agents/{aid}/publish", json={"expected_revision": 99}).status_code == 409
        assert client.post("/api/v1/agents/agent_no_draft/publish", json={}).status_code == 404
        assert client.post(f"/api/v1/agents/{aid}/publish", json={"eval_status": {"result": "passed"}}).status_code == 400
        assert client.post(f"/api/v1/agents/{aid}/publish", json={"spec": {"eval_status": {"result": "passed"}}}).status_code == 400


def test_concurrent_version_numbers_unique_and_immediate_low_staging(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "reg"))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "owner_a,owner_b")
    with TestClient(create_app()) as client:
        aid = "agent_conc_ver"
        _create_draft(client, aid)
        ctx = client.app.state.agent_platform

        async def run_batch() -> list[int]:
            specs = [AgentSpec.model_validate(_spec(aid, system_prompt=f"并发提示词 {i}")) for i in range(5)]
            results = await asyncio.gather(
                *(publish_now(ctx, spec=s, target_status="staging", change_note=f"c{i}", published_by="u") for i, s in enumerate(specs))
            )
            return [int(r["version"]) for r in results]

        versions = client.portal.call(run_batch)
        assert sorted(versions) == [1, 2, 3, 4, 5]


def test_high_staging_direct_when_low_and_approval_not_required(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "reg"))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "owner_a,owner_b")
    aid = "agent_high_stg"
    with TestClient(create_app()) as client:
        _create_draft(client, aid, risk_level="high")
        res = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "staging", "approver_comment": "先上灰度"}).json()
        assert res["published"] is True and res["version"] == 1 and res["status"] == "staging"


def test_published_thread_spec_snapshot_pins_v1_after_v2_publish(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "reg"))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "owner_a,owner_b")
    aid = "agent_pin_v1"
    sid = "pin-skill-demo"
    with TestClient(create_app()) as client:
        f1 = {"SKILL.md": f"---\nname: {sid}\ndescription: 第一版技能\n---\n\n# 技能 v1 正文\n"}
        f2 = {"SKILL.md": f"---\nname: {sid}\ndescription: 第二版技能\n---\n\n# 技能 v2 正文\n"}
        s1 = client.post("/api/v1/agent-skills", json={"skill_id": sid, "files": f1}).json()
        s2 = client.post("/api/v1/agent-skills", json={"skill_id": sid, "files": f2}).json()
        assert s1["version"] == 1 and s2["version"] == 2

        _create_draft(client, aid, system_prompt="v1冻结提示词", skills=[{"skill_id": sid, "skill_version": 1}])
        p1 = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "production", "change_note": "v1", "approver_comment": "ok"})
        assert p1.status_code == 200 and p1.json()["published"] is True and p1.json()["version"] == 1

        t_resp = client.post("/api/v1/agent-runtime/threads", json={"agent_id": aid, "use_draft": False})
        assert t_resp.status_code == 200, t_resp.text
        thread = t_resp.json()
        assert thread["agent_version"] == 1 and thread["meta"]["pinned_kind"] == "published"
        assert thread["spec_snapshot"]["system_prompt"] == "v1冻结提示词"
        tid = thread["thread_id"]

        draft_now = client.get(f"/api/v1/agents/{aid}/draft").json()
        _save_draft(
            client,
            aid,
            draft_now["revision"],
            system_prompt="v2新提示词",
            skills=[{"skill_id": sid, "skill_version": 2}],
        )
        p2 = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "production", "change_note": "v2", "approver_comment": "ok"}).json()
        assert p2["version"] == 2

        # Run a second turn on the v1 thread: get_graph must receive the v1 snapshot, not v2.
        ctx = client.app.state.agent_platform
        seen_specs: list[AgentSpec] = []
        original_get_graph = ctx.graph_factory.get_graph

        async def spy_get_graph(spec: AgentSpec, *, cache_key: str | None = None) -> object:
            seen_specs.append(spec)
            return await original_get_graph(spec, cache_key=cache_key)

        ctx.graph_factory.get_graph = spy_get_graph
        try:
            stream = client.post(f"/api/v1/agent-runtime/threads/{tid}/runs/stream", json={"input": "你好", "request_id": "pin-req-1"})
            assert stream.status_code == 200, stream.text
        finally:
            ctx.graph_factory.get_graph = original_get_graph
        assert seen_specs and all(s.system_prompt == "v1冻结提示词" for s in seen_specs)
        assert all(s.skills and s.skills[0].skill_version == 1 for s in seen_specs)

        # Simulate an interrupted thread row (resume path uses the same resolve_thread_spec).
        thread_row = {**thread, "status": "interrupted"}
        resolved = client.portal.call(lambda: resolve_thread_spec(ctx, thread_row))
        assert resolved.system_prompt == "v1冻结提示词"
        assert resolved.skills[0].skill_version == 1
        assert skill_virtual_source(sid, resolved.skills[0].skill_version) == "/skills/pin-skill-demo/v1/"
