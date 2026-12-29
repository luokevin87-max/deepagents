"""Live Postgres integration tests for version persistence and cross-app pinned resume."""

from __future__ import annotations

import asyncio
import copy
import os
import time
import uuid
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from workflow_platform.ir.template_data import INVOICE_APPROVAL_TEMPLATE_IR
from workflow_platform.ir.validate import compute_ir_sha256
from workflow_platform.server import PlatformSettings, create_app
from workflow_platform.storage import PostgresStorage

DSN = os.environ.get("WORKFLOW_PLATFORM_TEST_PG_DSN") or "postgresql://postgres:postgres@127.0.0.1:55432/workflow_test"


def _pg_reachable() -> bool:
    try:
        with psycopg.connect(DSN, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
    except psycopg.Error:
        return False
    else:
        return True


pytestmark = pytest.mark.skipif(not _pg_reachable(), reason=f"Postgres not reachable at configured DSN ({DSN})")


def _build_ir(wf_id: str) -> dict[str, Any]:
    ir = copy.deepcopy(INVOICE_APPROVAL_TEMPLATE_IR)
    ir["workflow_id"] = wf_id
    ir["title"] = f"PG 版本钉住集成测试 {wf_id}"
    end = next(n for n in ir["nodes"] if n["id"] == "end")
    end["config"]["outputs"]["version_marker"] = {"type": "constant", "content": "pg_v1"}
    return ir


def _wait_interrupted(client: TestClient, run_id: str) -> dict[str, Any]:
    deadline = time.time() + 20
    detail: dict[str, Any] = {}
    while time.time() < deadline:
        detail = client.get(f"/api/v1/runs/{run_id}").json()
        if detail.get("status") == "interrupted":
            return detail
        if detail.get("status") == "failed":
            pytest.fail(f"Run failed before interrupt: {detail}")
        time.sleep(0.05)
    pytest.fail(f"Run did not reach interrupted: {detail}")


def _publish_v2_and_check_lock(client2: TestClient, wf_id: str, v1_ir: dict[str, Any], v1_sha: str) -> dict[str, Any]:
    v2_ir = copy.deepcopy(v1_ir)
    end2 = next(n for n in v2_ir["nodes"] if n["id"] == "end")
    end2["config"]["outputs"]["version_marker"]["content"] = "pg_v2"
    approved2 = next(n for n in v2_ir["nodes"] if n["id"] == "approved_summary")
    approved2["config"]["values"]["result"]["content"] = "pg_approved_v2"

    stale_put = client2.put(f"/api/v1/workflows/{wf_id}/draft", json={"draft_ir": v2_ir, "expected_revision": 99})
    assert stale_put.status_code == 409
    put2 = client2.put(f"/api/v1/workflows/{wf_id}/draft", json={"draft_ir": v2_ir, "expected_revision": 1})
    assert put2.status_code == 200 and put2.json()["revision"] == 2
    pub2 = client2.post(f"/api/v1/workflows/{wf_id}/publish", json={"expected_revision": 2})
    assert pub2.status_code == 200 and pub2.json()["version"] == 2

    listed = client2.get(f"/api/v1/workflows/{wf_id}/versions").json()
    assert [v["version"] for v in listed["versions"]] == [2, 1]
    assert compute_ir_sha256(client2.get(f"/api/v1/workflows/{wf_id}/versions/1").json()["ir_snapshot"]) == v1_sha
    return v2_ir


def test_postgres_versions_persist_and_pin_resume_across_app_instances() -> None:
    wf_id = f"t16_pg_pin_{uuid.uuid4().hex[:10]}"
    v1_ir = _build_ir(wf_id)
    run_input = {"invoice_no": f"INV-PG-{uuid.uuid4().hex[:8]}", "amount": 108000, "seller": "PG集成供应商"}
    settings = PlatformSettings(checkpointer_mode="postgres", database_url=DSN)

    # Idempotent init: create tables twice and via fresh storage instance.
    storage_a = PostgresStorage(DSN)
    asyncio.run(storage_a.init())
    asyncio.run(storage_a.init())
    asyncio.run(PostgresStorage(DSN).init())

    with TestClient(create_app(settings)) as client1:
        draft1 = client1.put(
            f"/api/v1/workflows/{wf_id}/draft",
            json={"draft_ir": v1_ir, "title": v1_ir["title"]},
            headers={"X-User-Id": "pg_author"},
        )
        assert draft1.status_code == 200 and draft1.json()["revision"] == 1
        pub1 = client1.post(
            f"/api/v1/workflows/{wf_id}/publish",
            json={"expected_revision": 1, "change_note": "PG v1 上线"},
            headers={"X-User-Id": "pg_publisher"},
        )
        assert pub1.status_code == 200 and pub1.json()["version"] == 1
        v1_sha = pub1.json()["ir_sha256"]

        started = client1.post(f"/api/v1/workflows/{wf_id}/runs", json={"mode": "published", "input": run_input})
        assert started.status_code == 200 and started.json()["version"] == 1
        run_id = started.json()["run_id"]
        detail1 = _wait_interrupted(client1, run_id)
        interrupt_id = detail1["interrupt_id"]
        assert interrupt_id

    # New app + checkpointer instance on the same Postgres database.
    with TestClient(create_app(settings)) as client2:
        v1_remote = client2.get(f"/api/v1/workflows/{wf_id}/versions/1")
        assert v1_remote.status_code == 200
        assert v1_remote.json()["ir_sha256"] == v1_sha
        assert v1_remote.json()["ir_snapshot"]["title"] == v1_ir["title"]
        assert v1_remote.json()["published_by"] == "pg_publisher"

        v2_ir = _publish_v2_and_check_lock(client2, wf_id, v1_ir, v1_sha)

        # Run record itself persisted in Postgres with pinned snapshot/mode/version.
        mid = client2.get(f"/api/v1/runs/{run_id}").json()
        assert mid["status"] == "interrupted" and mid["mode"] == "published" and mid["version"] == 1
        assert mid["ir_sha256"] == v1_sha

        # Resume v1 run on app2: still executes v1 graph from Postgres checkpointer + snapshot.
        resumed = client2.post(
            f"/api/v1/runs/{run_id}/interrupts/{interrupt_id}/resume",
            json={"decision": "approve", "comment": "跨实例放行", "request_id": f"pg-req-{uuid.uuid4().hex}"},
        )
        assert resumed.status_code == 200, resumed.text
        body = resumed.json()
        assert body["status"] == "succeeded" and body["version"] == 1 and body["mode"] == "published"
        assert body["ir_sha256"] == v1_sha
        assert body["output"]["version_marker"] == "pg_v1"
        assert body["node_outputs"]["approved_summary"]["result"] == "approved"

        # Deprecated v2 excluded from modules listing and default latest, snapshot intact.
        dep = client2.post(f"/api/v1/workflows/{wf_id}/versions/2/deprecate", json={"deprecated": True})
        assert dep.status_code == 200 and dep.json()["deprecated"] is True
        modules = client2.get("/api/v1/modules").json()["modules"]
        entry = next(m for m in modules if m["module_id"] == wf_id)
        assert entry["version"] == 1
        versions_all = client2.get(f"/api/v1/workflows/{wf_id}/versions").json()["versions"]
        assert [v["version"] for v in versions_all] == [2, 1] and versions_all[0]["deprecated"] is True

    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        cur.execute("SELECT version, ir_sha256 FROM workflow_versions WHERE workflow_id=%s ORDER BY version", (wf_id,))
        rows = cur.fetchall()
        assert [(int(r[0]), r[1]) for r in rows] == [(1, v1_sha), (2, compute_ir_sha256(v2_ir))]
