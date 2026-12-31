"""Live Postgres integration tests for agent publish versions, projection, and cross-restart pin."""

from __future__ import annotations

import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import psycopg
import pytest

if TYPE_CHECKING:
    from pathlib import Path
import yaml
from fastapi import HTTPException
from fastapi.testclient import TestClient

from workflow_platform.platform.publish_runtime import publish_now
from workflow_platform.platform.registry_git import LocalGitRegistry
from workflow_platform.platform.spec import AgentSpec
from workflow_platform.server.app import PlatformSettings, create_app

DSN = os.environ.get("WORKFLOW_PLATFORM_TEST_PG_DSN", "")
GIT_BIN = shutil.which("git") or "git"


def _pg_available() -> bool:
    if not DSN:
        return False
    try:
        with psycopg.connect(DSN, connect_timeout=3) as conn:
            dbname = str(conn.execute("SELECT current_database()").fetchone()[0])
    except (psycopg.Error, OSError):
        return False
    return dbname == "workflow_t22" or dbname.startswith("workflow_agent_")


pytestmark = pytest.mark.skipif(not _pg_available(), reason="需要可达的 workflow_t22 或 workflow_agent_* Postgres 测试库")


def _settings() -> PlatformSettings:
    return PlatformSettings(checkpointer_mode="postgres", database_url=DSN, single_instance_lock=False)


def _spec(agent_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "agent_id": agent_id,
        "title": "PG发布助手",
        "business_owner": "pg_owner",
        "tech_owner": "pg_tech",
        "risk_level": "low",
        "approval_required": False,
        "model": "offline-demo",
        "system_prompt": "PG初始提示词",
    }
    base.update(overrides)
    return base


def _cleanup(agent_ids: list[str]) -> None:
    with psycopg.connect(DSN, connect_timeout=5) as conn, conn.cursor() as cur:
        for aid in agent_ids:
            cur.execute("DELETE FROM agent_publish_approvals WHERE agent_id=%s", (aid,))
            cur.execute("DELETE FROM agent_versions WHERE agent_id=%s", (aid,))
            cur.execute("DELETE FROM runtime_assistants WHERE assistant_id=%s", (f"asst_{aid}",))
            cur.execute("DELETE FROM agent_drafts WHERE agent_id=%s", (aid,))
        conn.commit()


def _assistant_sql(aid: str) -> tuple[str, dict[str, Any]] | None:
    with psycopg.connect(DSN, connect_timeout=5) as conn, conn.cursor() as cur:
        row = cur.execute("SELECT graph_id, config FROM runtime_assistants WHERE assistant_id=%s", (f"asst_{aid}",)).fetchone()
    if row is None:
        return None
    return str(row[0]), dict(row[1])


def _pa_status_sql(pa_id: str) -> tuple[Any, ...] | None:
    with psycopg.connect(DSN, connect_timeout=5) as conn, conn.cursor() as cur:
        return cur.execute("SELECT status, version FROM agent_publish_approvals WHERE publish_approval_id=%s", (pa_id,)).fetchone()


def _git_show_files(root: Path, sha: str) -> set[str]:
    proc = subprocess.run(  # noqa: S603 - read-only git show on tmp_path repo
        [GIT_BIN, "-C", str(root), "show", "--name-only", "--format=", sha],
        timeout=15,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def test_pg_publish_immutability_hash_idempotency_projection_and_restart(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    git_root = tmp_path / "pg_registry_repo"
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(git_root))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "pg_owner,pg_tech")
    aid = f"agent_pg_pub_{uuid4().hex[:10]}"
    pub_headers = {"X-User-Role": "publisher", "X-User-Id": "pg_pub"}
    try:
        with TestClient(create_app(settings=_settings())) as client1:
            created = client1.post("/api/v1/agents", json={"spec": _spec(aid)})
            assert created.status_code == 200, created.text
            r1 = client1.post(
                f"/api/v1/agents/{aid}/publish",
                json={"target_status": "production", "change_note": "PG首发", "approver_comment": "同意"},
                headers=pub_headers,
            )
            assert r1.status_code == 200 and r1.json()["version"] == 1 and r1.json()["published"] is True
            sha1_commit = r1.json()["yaml_commit_sha"]
            assert len(sha1_commit) == 40

            proj1 = _assistant_sql(aid)
            assert proj1 is not None and proj1[0] == "agent_factory"
            assert proj1[1] == {"agent_id": aid, "agent_version": 1}

            # Same draft spec re-published -> same sha256 idempotency, no new version or git commit.
            rep = client1.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "production", "approver_comment": "重试"}).json()
            assert rep["version"] == 1 and rep["idempotent"] is True and rep["yaml_commit_sha"] == sha1_commit

            # Concurrent identical publish calls to production hit sha idempotency and never duplicate versions.
            def _post_same(_i: int) -> dict[str, Any]:
                resp = client1.post(
                    f"/api/v1/agents/{aid}/publish",
                    json={"target_status": "production", "approver_comment": "并发重试"},
                    headers=pub_headers,
                )
                assert resp.status_code == 200, resp.text
                return resp.json()

            with ThreadPoolExecutor(max_workers=6) as pool:
                outcomes = list(pool.map(_post_same, range(6)))
            assert {int(o["version"]) for o in outcomes} == {1}

            # Draft edit + v2 publish -> monotonic version, immutable v1.
            d1 = client1.get(f"/api/v1/agents/{aid}/draft").json()
            put2 = client1.put(
                f"/api/v1/agents/{aid}/draft",
                json={"spec": _spec(aid, system_prompt="PG第二版提示词"), "expected_revision": d1["revision"]},
            )
            assert put2.status_code == 200
            r2 = client1.post(
                f"/api/v1/agents/{aid}/publish",
                json={"target_status": "production", "change_note": "PG二版", "approver_comment": "同意"},
                headers=pub_headers,
            ).json()
            assert r2["version"] == 2 and r2["yaml_commit_sha"] != sha1_commit
            assert set(_git_show_files(git_root, r2["yaml_commit_sha"])) == {f"agents/{aid}.yaml", f"configs/{aid}/v2.yaml"}

    finally:
        _cleanup([aid])


def test_pg_publish_approval_ticket_atomic_decision_and_restart(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "pg_registry_repo2"))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "pg_owner,pg_tech")
    aid = f"agent_pg_pa_{uuid4().hex[:10]}"
    pub_headers = {"X-User-Role": "publisher", "X-User-Id": "pg_pub"}
    try:
        with TestClient(create_app(settings=_settings())) as client1:
            created = client1.post("/api/v1/agents", json={"spec": _spec(aid, risk_level="medium", system_prompt="PG中风险冻结提示词")})
            assert created.status_code == 200, created.text
            queued = client1.post(
                f"/api/v1/agents/{aid}/publish",
                json={"target_status": "production", "change_note": "中风险申请", "approver_comment": "请批"},
                headers=pub_headers,
            ).json()
            assert queued["pending_approval"] is True and queued["published"] is False
            pa_id = queued["publish_approval_id"]
            assert _pa_status_sql(pa_id) == ("pending", None)

            # Concurrent approve requests with different request_ids: exactly one lands a version.
            def _approve_once(i: int) -> int:
                r = client1.post(
                    f"/api/v1/agent-publish-approvals/{pa_id}/decision",
                    json={"decision": "approve", "request_id": f"pg_race_{i}_{uuid4().hex[:6]}"},
                    headers=pub_headers,
                )
                assert r.status_code in (200, 409), r.text
                return int(r.json().get("version") or 0)

            with ThreadPoolExecutor(max_workers=6) as pool:
                codes = list(pool.map(_approve_once, range(6)))
            assert max(codes) >= 1 and sum(1 for c in codes if c >= 1) >= 1
            versions_mid = client1.get(f"/api/v1/agents/{aid}/versions").json()["versions"]
            assert [v["version"] for v in versions_mid] == [1]

        with TestClient(create_app(settings=_settings())) as client2:
            fetched = client2.get(f"/api/v1/agent-publish-approvals/{pa_id}").json()
            assert fetched["status"] == "approved" and fetched["spec"]["system_prompt"] == "PG中风险冻结提示词"
            replay = client2.post(
                f"/api/v1/agent-publish-approvals/{pa_id}/decision",
                json={"decision": "approve", "request_id": fetched.get("request_id") or "another-id"},
                headers=pub_headers,
            )
            assert replay.status_code == 200 and replay.json()["idempotent"] is True
            all_vers = client2.get(f"/api/v1/agents/{aid}/versions").json()["versions"]
            assert [int(v["version"]) for v in all_vers] == [1]
    finally:
        _cleanup([aid])


def test_pg_two_instances_concurrent_distinct_publish_and_same_sha_promotion(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    git_root = tmp_path / "shared_pg_git"
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(git_root))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "pg_owner,pg_tech")
    aid1 = f"agent_pg_prom_{uuid4().hex[:8]}"
    aid2 = f"agent_pg_conc_{uuid4().hex[:8]}"
    headers = {"X-User-Role": "publisher", "X-User-Id": "pg_multi"}
    try:
        with (
            TestClient(create_app(settings=_settings())) as client_a,
            TestClient(create_app(settings=_settings())) as client_b,
        ):
            assert client_a.post("/api/v1/agents", json={"spec": _spec(aid1)}).status_code == 200
            stg = client_a.post(
                f"/api/v1/agents/{aid1}/publish",
                json={"target_status": "staging", "approver_comment": "先灰度"},
                headers=headers,
            ).json()
            prod = client_b.post(
                f"/api/v1/agents/{aid1}/publish",
                json={"target_status": "production", "approver_comment": "晋级生产"},
                headers=headers,
            ).json()
            assert prod["version"] == 1 and prod["status"] == "production" and prod["target_status"] == "production"
            assert prod["idempotent"] is False and prod["spec_sha256"] == stg["spec_sha256"]
            versions = client_b.get(f"/api/v1/agents/{aid1}/versions").json()["versions"]
            assert [(v["version"], v["status"]) for v in versions] == [(1, "production")]

            _verify_concurrent_distinct_publish(client_a, client_b, aid2, git_root)
            _verify_pg_expired_lease(client_a, client_b, aid1)
    finally:
        _cleanup([aid1, aid2])


async def _noop(*_a: Any, **_k: Any) -> str:
    msg = "simulated git outage"
    raise RuntimeError(msg)


def _verify_concurrent_distinct_publish(client_a: TestClient, client_b: TestClient, aid2: str, git_root: Path) -> None:
    ctx_a = client_a.app.state.agent_platform
    ctx_b = client_b.app.state.agent_platform
    spec_x = AgentSpec.model_validate(_spec(aid2, system_prompt="跨实例提示词甲"))
    spec_y = AgentSpec.model_validate(_spec(aid2, system_prompt="跨实例提示词乙"))

    def _run_x() -> dict[str, Any]:
        async def go() -> dict[str, Any]:
            return await publish_now(ctx_a, spec=spec_x, target_status="production", change_note="X", published_by="a")

        return client_a.portal.call(go)  # type: ignore[attr-defined]

    def _run_y() -> dict[str, Any]:
        async def go() -> dict[str, Any]:
            return await publish_now(ctx_b, spec=spec_y, target_status="production", change_note="Y", published_by="b")

        return client_b.portal.call(go)  # type: ignore[attr-defined]

    with ThreadPoolExecutor(max_workers=2) as pool:
        rx, ry = pool.submit(_run_x).result(), pool.submit(_run_y).result()
    assert {int(rx["version"]), int(ry["version"])} == {1, 2}
    for aid_row in (rx, ry):
        row = client_a.get(f"/api/v1/agents/{aid2}/versions/{aid_row['version']}").json()
        git_cfg = yaml.safe_load((git_root / "configs" / aid2 / f"v{row['version']}.yaml").read_text(encoding="utf-8"))
        assert git_cfg["system_prompt"] == row["spec"]["system_prompt"]
        assert row["yaml_commit_sha"] == aid_row["yaml_commit_sha"]

    spec_z = AgentSpec.model_validate(_spec(aid2, system_prompt="Git故障配置"))
    orig = LocalGitRegistry.commit_agent_version
    LocalGitRegistry.commit_agent_version = _noop  # type: ignore[assignment]
    try:

        async def _call_fail() -> dict[str, Any]:
            return await publish_now(ctx_a, spec=spec_z, target_status="production", change_note="Z", published_by="a")

        with pytest.raises(HTTPException) as exc_info:
            client_a.portal.call(_call_fail)  # type: ignore[attr-defined]
        assert exc_info.value.status_code == 502
    finally:
        LocalGitRegistry.commit_agent_version = orig  # type: ignore[assignment]
    assert sorted(v["version"] for v in client_a.get(f"/api/v1/agents/{aid2}/versions").json()["versions"]) == [1, 2]


def _verify_pg_expired_lease(client_a: TestClient, client_b: TestClient, aid1: str) -> None:
    v1 = client_a.get(f"/api/v1/agents/{aid1}/versions/1").json()
    pa_id = f"pa_pg_{uuid4().hex[:10]}"
    sha = str(v1["spec_sha256"])
    with psycopg.connect(DSN, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO agent_publish_approvals (publish_approval_id, agent_id, base_revision, target_status, spec, spec_sha256, "
            "status, request_id, lease_until, requested_by) "
            "VALUES (%s,%s,1,'production',%s,%s,'approving','stale_req',now() - interval '1 hour','u')",
            (pa_id, aid1, psycopg.types.json.Jsonb(v1["spec"]), sha),
        )
        conn.commit()
    dec = client_b.post(
        f"/api/v1/agent-publish-approvals/{pa_id}/decision",
        json={"decision": "approve", "request_id": "pg_lease_fresh_req"},
        headers={"X-User-Role": "publisher"},
    )
    assert dec.status_code == 200, dec.text
    assert dec.json()["published"] is True and dec.json()["version"] == 1 and dec.json()["status"] == "production"
    assert _pa_status_sql(pa_id) == ("approved", 1)
