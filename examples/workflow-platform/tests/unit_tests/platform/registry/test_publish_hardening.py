"""Deterministic reproduction tests for ticket 07 review findings M1-M4 and S1-S6."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, NoReturn

import pytest
from fastapi.testclient import TestClient

import workflow_platform.server.app  # noqa: F401 - initialize server package before route module import
from workflow_platform.platform import agent_approval_routes as arr
from workflow_platform.platform.registry_bootstrap import _load_registry_config
from workflow_platform.platform.registry_git import LocalGitRegistry
from workflow_platform.platform.registry_helpers import get_publish_approval_row, update_publish_approval_row
from workflow_platform.platform.registry_validate import run_publish_gates
from workflow_platform.platform.spec import AgentSpec
from workflow_platform.server.app import create_app

if TYPE_CHECKING:
    from pathlib import Path

GIT_BIN = shutil.which("git") or "git"
PUBLISHER = {"X-User-Role": "publisher", "X-User-Id": "pub_user"}


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(  # noqa: S603 - read-only test git commands on tmp_path repo
        [GIT_BIN, "-C", str(repo), *args],
        timeout=15,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _spec(aid: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "agent_id": aid,
        "title": f"加固助手 {aid}",
        "business_owner": "owner_a",
        "tech_owner": "owner_b",
        "risk_level": "low",
        "approval_required": False,
        "model": "offline-demo",
        "system_prompt": "初版提示词",
    }
    base.update(overrides)
    return base


def _seed_draft(client: TestClient, aid: str, **overrides: Any) -> dict[str, Any]:
    r = client.post("/api/v1/agents", json={"spec": _spec(aid, **overrides)})
    assert r.status_code == 200, r.text
    return r.json()


def test_s4_empty_known_graph_registry_not_silently_defaulted() -> None:
    spec = AgentSpec.model_validate(_spec("agent_s4_graph"))
    empty = run_publish_gates(spec, "staging", approver_comment="ok", owner_directory=("owner_a", "owner_b"), known_graph_ids=[])
    pins = next(g for g in empty if g["gate"] == "runtime_pins")
    assert pins["passed"] is False and "agent_factory" in pins["message_zh"]
    default_none = run_publish_gates(spec, "staging", approver_comment="ok", owner_directory=("owner_a", "owner_b"), known_graph_ids=None)
    assert next(g for g in default_none if g["gate"] == "runtime_pins")["passed"] is True
    explicit = run_publish_gates(spec, "staging", approver_comment="ok", owner_directory=("owner_a", "owner_b"), known_graph_ids=("agent_factory",))
    assert next(g for g in explicit if g["gate"] == "runtime_pins")["passed"] is True


def test_m4_random_token_rejects_public_default_and_result_whitelist(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "reg"))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "owner_a,owner_b")
    monkeypatch.delenv("PLATFORM_INTERNAL_EVAL_TOKEN", raising=False)
    aid = "agent_m4_token"
    with TestClient(create_app()) as client:
        _seed_draft(client, aid)
        assert "dev-internal" not in str(client.app.state.agent_platform.extras.get("internal_eval_token"))
        for bad in ("dev-internal-eval-token", "guessed-random-token"):
            r = client.post(f"/api/v1/agents/{aid}/internal/eval-status", json={"result": "passed"}, headers={"X-Internal-Token": bad})
            assert r.status_code == 403
        real_token = str(client.app.state.agent_platform.extras["internal_eval_token"])
        for bad_result in ("bogus", "pass", "success"):
            r_bad = client.post(
                f"/api/v1/agents/{aid}/internal/eval-status",
                json={"result": bad_result},
                headers={"X-Internal-Token": real_token},
            )
            assert r_bad.status_code == 422
        bad_time = client.post(
            f"/api/v1/agents/{aid}/internal/eval-status",
            json={"result": "passed", "at": "nope"},
            headers={"X-Internal-Token": real_token},
        )
        assert bad_time.status_code == 422
        ok = client.post(f"/api/v1/agents/{aid}/internal/eval-status", json={"result": "passed"}, headers={"X-Internal-Token": real_token})
        assert ok.status_code == 200 and ok.json()["eval_status"]["result"] == "passed"

    # Gate 3 must reject non-exact 'pass' result strings.
    spec_pass = AgentSpec.model_validate(_spec(aid, risk_level="high", eval_status={"result": "pass", "at": datetime.now(UTC).isoformat()}))
    gates = run_publish_gates(spec_pass, "production", approver_comment="ok", owner_directory=("owner_a", "owner_b"))
    assert next(g for g in gates if g["gate"] == "eval")["passed"] is False


def test_s6_lazy_git_init_and_stable_default_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:

    cfg_default = _load_registry_config({})
    assert cfg_default["registry_dir"].endswith("deepagents_registry_local")
    reg_dir = tmp_path / "lazy_reg"
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(reg_dir))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "owner_a,owner_b")
    with TestClient(create_app()) as client:
        assert not (reg_dir / ".git").exists(), "Git init must be lazy (0 git subprocesses during startup)"
        assert not (reg_dir / "agents").exists()
        aid = "agent_lazy_git"
        _seed_draft(client, aid)
        r = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "staging", "approver_comment": "ok"})
        assert r.status_code == 200 and r.json()["published"] is True
        assert (reg_dir / ".git").is_dir() and (reg_dir / "configs" / aid / "v1.yaml").exists()

    pg_only = tmp_path / "pg_only_lazy"
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(pg_only))
    monkeypatch.setenv("PLATFORM_REGISTRY_MODE", "pg_only")
    with TestClient(create_app()) as client2:
        assert client2.app.state.agent_platform.extras["git_carrier_enabled"] is False
        _seed_draft(client2, "agent_pg_only_pub")
        rp = client2.post("/api/v1/agents/agent_pg_only_pub/publish", json={"target_status": "production", "approver_comment": "ok"})
        assert rp.status_code == 200 and rp.json()["published"] is True and rp.json()["yaml_commit_sha"] == ""
        assert not (pg_only / ".git").exists()


async def test_m2_and_s2_git_multi_instance_concurrency_and_immutable_sha(tmp_path: Path) -> None:
    root = tmp_path / "shared_git"
    r_a = LocalGitRegistry(root)
    r_b = LocalGitRegistry(root)

    async def commit_pair(base: int, reg: LocalGitRegistry) -> list[str]:
        return [
            await reg.commit_agent_version(f"agent_{base + i:03d}", 1, agent_yaml=f"a: {base + i}\n", config_yaml=f"v: {base + i}\n")
            for i in range(8)
        ]

    shas = await asyncio.gather(commit_pair(0, r_a), commit_pair(100, r_b))
    flat = [s for sub in shas for s in sub]
    assert len(set(flat)) == 16
    for i in list(range(8)) + list(range(100, 108)):
        assert (root / f"configs/agent_{i:03d}/v1.yaml").is_file()

    # Multi-thread concurrent calls via asyncio.run in separate threads.
    def thread_work(idx: int) -> str:
        reg = LocalGitRegistry(root)
        return asyncio.run(reg.commit_agent_version(f"agent_mt{idx:02d}", 1, agent_yaml="m: 1\n", config_yaml=f"mt: {idx}\n"))

    with ThreadPoolExecutor(max_workers=8) as pool:
        mt_shas = list(pool.map(thread_work, range(8)))
    assert len(set(mt_shas)) == 8

    # S2: A v1 then B v1 then retry A v1 returns c1 (not c2) and leaves clean worktree.
    s2root = tmp_path / "s2_git"
    reg = LocalGitRegistry(s2root)
    c1 = await reg.commit_agent_version("agent_a", 1, agent_yaml="name: A\n", config_yaml="prompt: A\n")
    c2 = await reg.commit_agent_version("agent_b", 1, agent_yaml="name: B\n", config_yaml="prompt: B\n")
    assert c1 != c2
    retry = await reg.commit_agent_version("agent_a", 1, agent_yaml="name: A\n", config_yaml="prompt: A\n")
    assert retry == c1, f"expected original commit {c1}, got {retry}"
    assert _git(s2root, "rev-parse", "HEAD") == c2
    assert _git(s2root, "status", "--porcelain") == ""

    with pytest.raises(ValueError, match=r"不可变|已存在"):
        await reg.commit_agent_version("agent_a", 1, agent_yaml="name: A2\n", config_yaml="prompt: MUTATED\n")
    assert _git(s2root, "show", "HEAD:configs/agent_a/v1.yaml") == "prompt: A"
    assert _git(s2root, "status", "--porcelain") == ""


def test_m1_same_sha_staging_to_production_promotion_and_downgrade_409(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "reg"))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "owner_a,owner_b")
    aid = "agent_m1_promote"
    with TestClient(create_app()) as client:
        _seed_draft(client, aid)
        r_stg = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "staging", "approver_comment": "先灰度"})
        assert r_stg.status_code == 200 and r_stg.json()["status"] == "staging" and r_stg.json()["version"] == 1
        # Pure idempotent staging repeat -> idempotent True
        rep_stg = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "staging", "approver_comment": "重试"}).json()
        assert rep_stg["idempotent"] is True and rep_stg["status"] == "staging"

        # Same spec_sha256 promoted to production -> status transitions without new version row or sha change.
        r_prod = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "production", "approver_comment": "晋级生产"})
        assert r_prod.status_code == 200, r_prod.text
        b = r_prod.json()
        assert b["version"] == 1 and b["status"] == "production" and b["target_status"] == "production" and b["idempotent"] is False
        assert b["spec_sha256"] == rep_stg["spec_sha256"]
        versions = client.get(f"/api/v1/agents/{aid}/versions").json()["versions"]
        assert [(v["version"], v["status"]) for v in versions] == [(1, "production")]
        proj = client.get("/api/v1/agent-runtime/assistants").json()["assistants"]
        assert next(a for a in proj if a["assistant_id"] == f"asst_{aid}")["config"]["agent_version"] == 1

        # Reverse production -> staging rejected with 409.
        down = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "staging", "approver_comment": "试图降级"})
        assert down.status_code == 409 and "降级" in down.json()["detail"]

        # Offline version republish recovers target status without duplicate sha insert.
        ctx = client.app.state.agent_platform
        client.portal.call(lambda: ctx.relational.update_agent_version_status(aid, 1, "offline"))
        rec = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "staging", "approver_comment": "恢复"})
        assert rec.status_code == 200 and rec.json()["status"] == "staging" and rec.json()["version"] == 1
        assert len(client.get(f"/api/v1/agents/{aid}/versions").json()["versions"]) == 1


def test_s1_expired_approving_lease_reclaimed_and_idempotent_after_crash(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "reg"))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "owner_a,owner_b")
    aid = "agent_s1_lease"
    with TestClient(create_app()) as client:
        _seed_draft(client, aid, risk_level="medium")
        queued = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "production", "change_note": "中风险申请"}).json()
        pa_id = queued["publish_approval_id"]
        ctx = client.app.state.agent_platform

        # Simulate crash AFTER version landed in DB but ticket stuck in approving with expired lease 1h ago.
        frozen_spec = queued_spec_for_ticket(client, pa_id)

        async def _seed_version_row() -> None:
            await ctx.relational.insert_agent_version(agent_id=aid, version=1, spec=frozen_spec, status="production")

        client.portal.call(_seed_version_row)

        async def _seed_expired() -> None:

            row = await get_publish_approval_row(ctx, pa_id)
            assert row is not None
            expired = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
            await update_publish_approval_row(
                ctx,
                pa_id,
                {"status": "approving", "lease_until": expired, "request_id": "crashed-claim"},
                expected_status="pending",
            )

        client.portal.call(_seed_expired)
        before_v = client.get(f"/api/v1/agents/{aid}/versions").json()["versions"]
        res = client.post(
            f"/api/v1/agent-publish-approvals/{pa_id}/decision",
            json={"decision": "approve", "request_id": "fresh-req"},
            headers=PUBLISHER,
        )
        assert res.status_code == 200, res.text
        assert res.json()["published"] is True and res.json()["version"] == 1
        assert res.json()["status"] == "production" and res.json()["target_status"] == "production"
        after_v = client.get(f"/api/v1/agents/{aid}/versions").json()["versions"]
        assert len(after_v) == len(before_v) == 1
        ticket = client.get(f"/api/v1/agent-publish-approvals/{pa_id}").json()
        assert ticket["status"] == "approved" and ticket["version"] == 1


def queued_spec_for_ticket(client: TestClient, pa_id: str) -> dict[str, Any]:
    row = client.get(f"/api/v1/agent-publish-approvals/{pa_id}").json()
    return dict(row["spec"])


def test_s1_cancellation_rolls_back_claim_and_s3_422_gates_without_publish_audit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "reg"))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "owner_a,owner_b")
    aid = "agent_s3_audit"
    with TestClient(create_app()) as client:
        _seed_draft(client, aid, business_owner="outside_owner")
        audit_before = len(client.get("/api/v1/audit-events", params={"action": "agent.publish", "target_id": aid}).json()["events"])
        blocked = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "production", "approver_comment": "ok"})
        assert blocked.status_code == 422, blocked.text
        detail = blocked.json()["detail"]
        assert detail["all_passed"] is False and len(detail["gates"]) == 6
        audit_after = len(client.get("/api/v1/audit-events", params={"action": "agent.publish", "target_id": aid}).json()["events"])
        assert audit_after == audit_before

        # Approval cancellation releases claim back to pending with lease cleared.
        _seed_draft(client, "agent_cancel_ticket", risk_level="medium", business_owner="owner_a")
        queued = client.post("/api/v1/agents/agent_cancel_ticket/publish", json={"target_status": "production"}).json()
        pa_id = queued["publish_approval_id"]

        orig_pub = arr.publish_now

        async def _boom_cancel(*_args: object, **_kwargs: object) -> NoReturn:
            raise asyncio.CancelledError

        arr.publish_now = _boom_cancel
        try:

            async def _run_cancel() -> str:
                try:
                    await arr._decide_publish_ticket(
                        client.app.state.agent_platform,
                        publish_approval_id=pa_id,
                        decision="approve",
                        request_id="cancel-req",
                        comment="",
                        user_id="u",
                    )
                except BaseException as exc:  # noqa: BLE001 - assert cancellation propagated
                    return type(exc).__name__
                return "no_error"

            assert client.portal.call(_run_cancel) == "CancelledError"
        finally:
            arr.publish_now = orig_pub

        mid = client.get(f"/api/v1/agent-publish-approvals/{pa_id}").json()
        assert mid["status"] == "pending" and mid.get("lease_until") is None
        ok = client.post(
            f"/api/v1/agent-publish-approvals/{pa_id}/decision",
            json={"decision": "approve", "request_id": "after-cancel"},
            headers=PUBLISHER,
        )
        assert ok.status_code == 200 and ok.json()["published"] is True
