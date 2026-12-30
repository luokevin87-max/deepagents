"""Offline edge tests for eval_status preservation and version-only summary listing."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from workflow_platform.server.app import create_app

EVAL_SAMPLE = {"result": "passed", "at": "2026-12-30T08:00:00+00:00", "source": "internal-eval"}


def _spec(agent_id: str) -> dict[str, Any]:
    return {
        "agent_id": agent_id,
        "title": "评测智能体",
        "model": "offline-demo",
        "system_prompt": "执行测试任务。",
    }


def test_draft_save_preserves_internal_eval_status_and_rejects_forgery() -> None:
    with TestClient(create_app()) as client:
        created = client.post("/api/v1/agents", json={"spec": _spec("agent_eval_keep")})
        assert created.status_code == 200, created.text
        assert created.json()["revision"] == 1

        # Simulate internal evaluation callback persisting eval_status directly into the draft store.
        relational = client.app.state.agent_platform.relational

        async def _seed_eval() -> None:
            row = await relational.get_draft("agent_eval_keep")
            assert row is not None
            await relational.save_draft(
                agent_id="agent_eval_keep",
                spec={**row["spec"], "eval_status": EVAL_SAMPLE},
                expected_revision=1,
            )

        client.portal.call(_seed_eval)

        # Normal form-style payload (without eval_status) must keep the existing evaluation record.
        updated = client.put(
            "/api/v1/agents/agent_eval_keep/draft",
            json={"spec": {**_spec("agent_eval_keep"), "title": "改名后"}, "expected_revision": 2},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["revision"] == 3
        assert updated.json()["spec"]["eval_status"] == EVAL_SAMPLE

        # Explicit null must also not wipe stored eval_status.
        with_null = client.put(
            "/api/v1/agents/agent_eval_keep/draft",
            json={"spec": {**_spec("agent_eval_keep"), "eval_status": None}, "expected_revision": 3},
        )
        assert with_null.status_code == 200, with_null.text
        assert with_null.json()["spec"]["eval_status"] == EVAL_SAMPLE

        # Forged non-null eval_status from user input is rejected with 400 and leaves DB untouched.
        forged = client.put(
            "/api/v1/agents/agent_eval_keep/draft",
            json={
                "spec": {**_spec("agent_eval_keep"), "eval_status": {"result": "passed", "at": "2099-01-01"}},
                "expected_revision": 4,
            },
        )
        assert forged.status_code == 400
        assert "eval_status" in forged.json()["detail"]

        after = client.get("/api/v1/agents/agent_eval_keep/draft").json()
        assert after["revision"] == 4 and after["spec"]["eval_status"] == EVAL_SAMPLE


def test_summary_includes_version_without_projection_and_offline_state() -> None:
    with TestClient(create_app()) as client:
        relational = client.app.state.agent_platform.relational
        spec = {**_spec("agent_version_only"), "domain": "风控"}

        async def _seed_versions() -> None:
            await relational.insert_agent_version(agent_id="agent_version_only", version=1, spec=spec, status="staging")
            await relational.insert_agent_version(agent_id="agent_offline_only", version=1, spec={**_spec("agent_offline_only")}, status="offline")

        client.portal.call(_seed_versions)
        resp = client.get("/api/v1/agents")
        assert resp.status_code == 200
        by_id = {row["agent_id"]: row for row in resp.json()["agents"]}
        assert "agent_version_only" in by_id and "agent_offline_only" in by_id
        assert by_id["agent_version_only"]["status"] == "staging" and by_id["agent_version_only"]["latest_version"] == 1
        assert by_id["agent_version_only"]["domain"] == "风控"
        assert by_id["agent_offline_only"]["status"] == "offline"
