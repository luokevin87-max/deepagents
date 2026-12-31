"""Offline in-memory unit tests for agent draft administration endpoints."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi.testclient import TestClient

from workflow_platform.server.app import create_app

VIEWER_HEADERS = {"X-User-Role": "viewer"}
EDITOR_HEADERS = {"X-User-Role": "editor"}


def _payload(agent_id: str = "agent_alpha", **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "agent_id": agent_id,
        "title": "合同审核助手",
        "domain": "法务",
        "business_owner": "张法务",
        "tech_owner": "李工程",
        "risk_level": "medium",
        "model": "offline-demo",
        "system_prompt": "你是严谨的合同条款审核助手。",
    }
    base.update(overrides)
    return base


def _client() -> TestClient:
    return TestClient(create_app())


def _find_audit_event(client: TestClient, action: str, agent_id: str) -> dict[str, Any] | None:
    deadline = time.monotonic() + 1.0
    while True:
        resp = client.get("/api/v1/audit-events", params={"action": action, "target_id": agent_id})
        assert resp.status_code == 200, resp.text
        events = resp.json()["events"]
        if events:
            return dict(events[0])
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.02)


def test_create_get_and_list_draft_fields() -> None:
    with _client() as client:
        created = client.post("/api/v1/agents", json={"spec": _payload("agent_alpha")})
        assert created.status_code == 200, created.text
        draft = created.json()
        assert draft["agent_id"] == "agent_alpha"
        assert draft["revision"] == 1
        assert draft["status"] == "draft"
        assert draft["spec"]["title"] == "合同审核助手"
        assert len(draft["spec_sha256"]) == 64

        duplicate = client.post("/api/v1/agents", json=_payload("agent_alpha"))
        assert duplicate.status_code == 409
        assert "已存在" in duplicate.json()["detail"]

        flat_create = client.post("/api/v1/agents", json=_payload("agent_beta"))
        assert flat_create.status_code == 200

        fetched = client.get("/api/v1/agents/agent_alpha/draft")
        assert fetched.status_code == 200 and fetched.json()["spec"]["domain"] == "法务"
        listed = client.get("/api/v1/agents")
        assert listed.status_code == 200
        summaries = {row["agent_id"]: row for row in listed.json()["agents"]}
        alpha = summaries["agent_alpha"]
        assert alpha["status"] == "draft" and alpha["draft_revision"] == 1 and alpha["latest_version"] is None
        assert alpha["has_draft"] is True and alpha["owner"] == "张法务" and alpha["title"] == "合同审核助手"
        assert summaries["agent_beta"]["domain"] == "法务"

        missing_draft = client.get("/api/v1/agents/agent_missing/draft")
        assert missing_draft.status_code == 404 and "不存在" in missing_draft.json()["detail"]
        missing_detail = client.get("/api/v1/agents/agent_missing")
        assert missing_detail.status_code == 404 and "不存在" in missing_detail.json()["detail"]


def test_list_merges_published_versions_with_drafts() -> None:
    with _client() as client:
        ctx = client.app.state.agent_platform
        relational = ctx.relational
        assert relational is not None

        async def _seed_versions() -> None:
            await relational.create_draft(agent_id="agent_both", spec=_payload("agent_both"))
            await relational.upsert_runtime_assistant(
                assistant_id="asst_both",
                graph_id="agent_factory",
                config={"agent_id": "agent_both", "agent_version": 2},
            )
            await relational.insert_agent_version(
                agent_id="agent_both",
                version=1,
                spec=_payload("agent_both", title="旧标题"),
                status="staging",
            )
            await relational.insert_agent_version(
                agent_id="agent_both",
                version=2,
                spec=_payload("agent_both", title="线上标题"),
                status="production",
            )
            await relational.insert_agent_version(
                agent_id="agent_pub_only",
                version=1,
                spec=_payload("agent_pub_only", title="纯发布"),
                status="staging",
            )
            await relational.upsert_runtime_assistant(
                assistant_id="asst_pub_only",
                graph_id="agent_factory",
                config={"agent_id": "agent_pub_only", "agent_version": 1},
            )

        client.portal.call(_seed_versions)
        resp = client.get("/api/v1/agents")
        assert resp.status_code == 200
        summaries = {row["agent_id"]: row for row in resp.json()["agents"]}
        both = summaries["agent_both"]
        assert both["status"] == "production" and both["latest_version"] == 2
        assert both["draft_revision"] == 1 and both["has_draft"] is True
        pub_only = summaries["agent_pub_only"]
        assert pub_only["status"] == "staging" and pub_only["draft_revision"] is None and pub_only["has_draft"] is False

        detail = client.get("/api/v1/agents/agent_pub_only")
        assert detail.status_code == 200
        assert detail.json()["spec"]["title"] == "纯发布" and detail.json()["draft"] is None
        assert detail.json()["latest_version_info"]["version"] == 1


def test_save_draft_revision_sha_and_conflicts() -> None:
    with _client() as client:
        created = client.post("/api/v1/agents", json={"spec": _payload("agent_lock")}).json()
        original_sha = created["spec_sha256"]
        updated = client.put(
            "/api/v1/agents/agent_lock/draft",
            json={"spec": _payload("agent_lock", system_prompt="新提示词"), "expected_revision": 1},
        )
        assert updated.status_code == 200, updated.text
        body = updated.json()
        assert body["revision"] == 2 and body["status"] == "draft"
        assert body["spec_sha256"] != original_sha and body["spec"]["system_prompt"] == "新提示词"

        stale = client.put(
            "/api/v1/agents/agent_lock/draft",
            json={"spec": _payload("agent_lock"), "expected_revision": 1},
        )
        assert stale.status_code == 409
        assert "草稿已被他人修改" in stale.json()["detail"]
        assert "revision=2" in stale.json()["detail"]

        for bad_rev in (None, "1", True):
            missing_rev = client.put(
                "/api/v1/agents/agent_lock/draft",
                json={"spec": _payload("agent_lock"), "expected_revision": bad_rev},
            )
            assert missing_rev.status_code == 400 and "expected_revision" in missing_rev.json()["detail"]
        no_rev = client.put("/api/v1/agents/agent_lock/draft", json={"spec": _payload("agent_lock")})
        assert no_rev.status_code == 400

        wrong_id = client.put(
            "/api/v1/agents/agent_lock/draft",
            json={"spec": _payload("agent_other"), "expected_revision": 2},
        )
        assert wrong_id.status_code == 400 and "不一致" in wrong_id.json()["detail"]

        missing_target = client.put(
            "/api/v1/agents/agent_never_created/draft",
            json={"spec": _payload("agent_never_created"), "expected_revision": 1},
        )
        assert missing_target.status_code == 404 and "不存在" in missing_target.json()["detail"]


def test_validation_422_eval_status_400_and_validate_endpoint() -> None:
    with _client() as client:
        for overrides, expected_field in (
            ({"model": ""}, "model"),
            ({"model": None}, "model"),
            ({"system_prompt": ""}, "system_prompt"),
            ({"title": ""}, "title"),
            ({"agent_id": "9Bad"}, "agent_id"),
        ):
            resp = client.post("/api/v1/agents", json={"spec": _payload(**overrides)})
            assert resp.status_code == 422, resp.text
            detail = resp.json()["detail"]
            assert detail["message_zh"] == "智能体配置校验失败"
            assert any(issue["field"] == expected_field and issue["message_zh"] for issue in detail["issues"])

        client.post("/api/v1/agents", json={"spec": _payload("agent_eval")})
        bad_spec = _payload("agent_eval", eval_status={"result": "passed", "at": "2026-12-30T00:00:00Z"})
        assert client.post("/api/v1/agents", json={"spec": bad_spec}).status_code == 400
        eval_create = client.post("/api/v1/agents", json={"spec": {**bad_spec, "agent_id": "agent_eval_new"}})
        assert eval_create.status_code == 400
        assert "eval_status" in eval_create.json()["detail"]

        eval_put = client.put("/api/v1/agents/agent_eval/draft", json={"spec": bad_spec, "expected_revision": 1})
        assert eval_put.status_code == 400 and "eval_status" in eval_put.json()["detail"]

        pure_bad = client.post("/api/v1/agents/agent_eval/validate", json={"spec": {**bad_spec, "model": ""}})
        assert pure_bad.status_code == 200
        pure_body = pure_bad.json()
        assert pure_body["valid"] is False
        fields = [issue["field"] for issue in pure_body["issues"]]
        assert "model" in fields and "eval_status" in fields

        pure_ok = client.post("/api/v1/agents/agent_fresh/validate", json={"spec": {**_payload("agent_fresh"), "agent_id": None}})
        assert pure_ok.status_code == 200 and pure_ok.json() == {"valid": True, "issues": []}
        non_dict = client.post("/api/v1/agents/agent_fresh/validate", json=[1, 2])
        assert non_dict.status_code == 400


def test_viewer_forbidden_on_writes_editor_allowed() -> None:
    with _client() as client:
        assert client.post("/api/v1/agents", json={"spec": _payload("agent_acl")}, headers=VIEWER_HEADERS).status_code == 403
        assert client.get("/api/v1/agents", headers=VIEWER_HEADERS).status_code == 200

        created = client.post("/api/v1/agents", json={"spec": _payload("agent_acl")}, headers=EDITOR_HEADERS)
        assert created.status_code == 200
        aid = created.json()["agent_id"]
        assert client.get(f"/api/v1/agents/{aid}", headers=VIEWER_HEADERS).status_code == 200
        assert client.get(f"/api/v1/agents/{aid}/draft", headers=VIEWER_HEADERS).status_code == 200
        denied_put = client.put(
            f"/api/v1/agents/{aid}/draft",
            json={"spec": _payload(aid, title="越权修改"), "expected_revision": 1},
            headers=VIEWER_HEADERS,
        )
        assert denied_put.status_code == 403
        ok_put = client.put(
            f"/api/v1/agents/{aid}/draft",
            json={"spec": _payload(aid, title="编辑者修改"), "expected_revision": 1},
            headers=EDITOR_HEADERS,
        )
        assert ok_put.status_code == 200
        assert client.post(f"/api/v1/agents/{aid}/validate", json={"spec": _payload(aid)}, headers=VIEWER_HEADERS).status_code == 200


def test_concurrent_put_same_expected_revision_exactly_one_wins() -> None:
    with _client() as client:
        created = client.post("/api/v1/agents", json={"spec": _payload("agent_race")})
        assert created.status_code == 200

        def _put(marker: str) -> tuple[int, str]:
            resp = client.put(
                "/api/v1/agents/agent_race/draft",
                json={"spec": _payload("agent_race", system_prompt=f"并发提示词-{marker}"), "expected_revision": 1},
            )
            return resp.status_code, resp.text

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(_put, ["a", "b"]))

        statuses = sorted(code for code, _ in results)
        assert statuses == [200, 409], results
        conflict_body = next(text for code, text in results if code == 409)
        assert "草稿已被他人修改" in conflict_body
        final_draft = client.get("/api/v1/agents/agent_race/draft").json()
        assert final_draft["revision"] == 2


def test_audit_events_recorded_and_reserved_routes_still_501() -> None:
    with _client() as client:
        aid = "agent_audit_check"
        assert client.post("/api/v1/agents", json={"spec": _payload(aid)}).status_code == 200
        assert (
            client.put(
                f"/api/v1/agents/{aid}/draft",
                json={"spec": _payload(aid, title="审计后标题"), "expected_revision": 1},
            ).status_code
            == 200
        )

        create_event = _find_audit_event(client, "agent.create", aid)
        save_event = _find_audit_event(client, "agent.draft.save", aid)
        assert create_event is not None and save_event is not None
        assert create_event["target_id"] == aid and str(create_event["version"]) == "1"
        assert save_event["target_id"] == aid and str(save_event["version"]) == "2"

        publish = client.post(f"/api/v1/agents/{aid}/publish", json={})
        assert publish.status_code == 422 and len(publish.json()["detail"]["gates"]) == 6
