"""Live Postgres integration tests for pinned subgraph mount, restart resume, and pin immutability."""

from __future__ import annotations

import os
import time
import uuid
from collections import Counter
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from workflow_platform.registry import ToolDefinition, ToolRegistry
from workflow_platform.server import PlatformSettings, create_app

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


def _tools(calls: Counter[str]) -> ToolRegistry:
    def run_step(inputs: dict[str, Any]) -> dict[str, Any]:
        tag = str(inputs.get("tag") or "step")
        calls[tag] += 1
        return {"tag": tag, "calls": calls[tag], "amount": inputs.get("amount")}

    return ToolRegistry(
        [
            ToolDefinition(
                tool_id="count_step",
                title="计数工具",
                input_schema={"type": "object", "properties": {"tag": {"type": "string"}, "amount": {"type": "number"}}},
                output_schema={
                    "type": "object",
                    "properties": {"tag": {"type": "string"}, "calls": {"type": "integer"}, "amount": {"type": "number"}},
                },
                runner=run_step,
            )
        ]
    )


def _child_ir(wf_id: str, marker: str) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "workflow_id": wf_id,
        "title": f"PG 子流程 {wf_id}",
        "input_schema": {"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]},
        "output_schema": {
            "type": "object",
            "properties": {"from": {"type": "string"}, "decision": {"type": "string"}, "amount": {"type": "number"}},
        },
        "nodes": [
            {"id": "start", "type": "start", "config": {}},
            {
                "id": "inner_pre",
                "type": "tool",
                "config": {
                    "title": "子流程前置工具",
                    "tool_id": "count_step",
                    "inputs": {"tag": {"type": "constant", "content": "inner_pre"}, "amount": {"type": "ref", "content": ["start", "amount"]}},
                },
            },
            {
                "id": "tagger",
                "type": "assign",
                "config": {"values": {"marker": {"type": "constant", "content": marker}}},
                "output_schema": {"type": "object", "properties": {"marker": {"type": "string"}}},
            },
            {
                "id": "inner_approval",
                "type": "approval",
                "config": {"title": "子流程财务审批", "approver_role": "finance_lead", "payload_fields": ["amount", "marker"]},
            },
            {
                "id": "end",
                "type": "end",
                "config": {
                    "outputs": {
                        "from": {"type": "ref", "content": ["tagger", "marker"]},
                        "decision": {"type": "ref", "content": ["inner_approval", "decision"]},
                        "amount": {"type": "ref", "content": ["start", "amount"]},
                    }
                },
            },
            {
                "id": "end_rej",
                "type": "end",
                "config": {
                    "outputs": {
                        "from": {"type": "ref", "content": ["tagger", "marker"]},
                        "decision": {"type": "ref", "content": ["inner_approval", "decision"]},
                        "amount": {"type": "ref", "content": ["start", "amount"]},
                    }
                },
            },
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "inner_pre"},
            {"id": "e2", "source": "inner_pre", "target": "tagger"},
            {"id": "e3", "source": "tagger", "target": "inner_approval"},
            {"id": "e4", "source": "inner_approval", "target": "end", "source_handle": "approve"},
            {"id": "e5", "source": "inner_approval", "target": "end_rej", "source_handle": "reject"},
        ],
    }


def _outer_ir(wf_id: str, child_wf_id: str, pin: int) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "workflow_id": wf_id,
        "title": f"PG 外层流程 {wf_id}",
        "input_schema": {"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]},
        "output_schema": {
            "type": "object",
            "properties": {"from": {"type": "string"}, "decision": {"type": "string"}, "amount": {"type": "number"}},
        },
        "nodes": [
            {"id": "start", "type": "start", "config": {}},
            {
                "id": "outer_pre",
                "type": "tool",
                "config": {
                    "title": "外层前置工具",
                    "tool_id": "count_step",
                    "inputs": {"tag": {"type": "constant", "content": "outer_pre"}, "amount": {"type": "ref", "content": ["start", "amount"]}},
                },
            },
            {
                "id": "sub",
                "type": "subgraph",
                "config": {
                    "title": "固定子流程",
                    "target_workflow_id": child_wf_id,
                    "target_version": pin,
                    "input_mapping": {"amount": {"type": "ref", "content": ["outer_pre", "amount"]}},
                },
            },
            {
                "id": "end",
                "type": "end",
                "config": {
                    "outputs": {
                        "from": {"type": "ref", "content": ["sub", "from"]},
                        "decision": {"type": "ref", "content": ["sub", "decision"]},
                        "amount": {"type": "ref", "content": ["sub", "amount"]},
                    }
                },
            },
        ],
        "edges": [
            {"id": "e0", "source": "start", "target": "outer_pre"},
            {"id": "e1", "source": "outer_pre", "target": "sub"},
            {"id": "e2", "source": "sub", "target": "end"},
        ],
    }


def _publish(client: TestClient, ir: dict[str, Any]) -> dict[str, Any]:
    wf_id = ir["workflow_id"]
    saved = client.put(f"/api/v1/workflows/{wf_id}/draft", json={"draft_ir": ir, "title": ir["title"]})
    assert saved.status_code == 200, saved.text
    pub = client.post(f"/api/v1/workflows/{wf_id}/publish", json={})
    assert pub.status_code == 200, pub.text
    return pub.json()


def _wait_status(client: TestClient, run_id: str, wanted: tuple[str, ...]) -> dict[str, Any]:
    deadline = time.time() + 20
    detail: dict[str, Any] = {}
    while time.time() < deadline:
        detail = client.get(f"/api/v1/runs/{run_id}").json()
        if detail.get("status") in wanted:
            return detail
        time.sleep(0.05)
    return detail


def _cleanup_rows(workflow_ids: list[str], thread_ids: list[str]) -> None:
    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='public'")
        tables = {str(r[0]) for r in cur.fetchall()}
        for thread_id in thread_ids:
            for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                if table in tables:
                    cur.execute(f"DELETE FROM {table} WHERE thread_id=%s", (thread_id,))  # noqa: S608 - fixed table allowlist
        for wf_id in workflow_ids:
            if "interrupts" in tables:
                cur.execute("DELETE FROM interrupts WHERE run_id IN (SELECT run_id FROM runs WHERE workflow_id=%s)", (wf_id,))
            if "run_events" in tables:
                cur.execute("DELETE FROM run_events WHERE run_id IN (SELECT run_id FROM runs WHERE workflow_id=%s)", (wf_id,))
            for table in ("runs", "workflow_versions", "workflow_drafts"):
                if table in tables:
                    cur.execute(f"DELETE FROM {table} WHERE workflow_id=%s", (wf_id,))  # noqa: S608 - fixed table allowlist
        conn.commit()


def test_postgres_subgraph_interrupt_survives_app_restart_and_deprecated_pin() -> None:
    suffix = uuid.uuid4().hex[:10]
    child_id, outer_id = f"pg_sub_child_{suffix}", f"pg_sub_outer_{suffix}"
    calls: Counter[str] = Counter()
    tools = _tools(calls)
    settings = PlatformSettings(checkpointer_mode="postgres", database_url=DSN)
    run_id = thread_id = ""
    try:
        with TestClient(create_app(settings, tool_registry=tools)) as c1:
            _publish(c1, _child_ir(child_id, "v1"))
            _publish(c1, _outer_ir(outer_id, child_id, 1))
            started = c1.post(f"/api/v1/workflows/{outer_id}/runs", json={"input": {"amount": 640}, "mode": "published", "version": 1})
            assert started.status_code == 200, started.text
            run_id, thread_id = started.json()["run_id"], started.json()["thread_id"]
            detail = _wait_status(c1, run_id, ("interrupted", "failed"))
            assert detail["status"] == "interrupted", detail
            assert detail["node_states"]["sub"]["status"] == "waiting"
            todos = c1.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"]
            assert len(todos) == 1 and todos[0]["subgraph_version"] == 1 and todos[0]["subgraph_workflow_id"] == child_id
            assert todos[0]["inner_node_id"] == "inner_approval" and todos[0]["node_id"] == "sub"
            assert calls["outer_pre"] == 1 and calls["inner_pre"] == 1

            with psycopg.connect(DSN) as conn, conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM checkpoints WHERE thread_id=%s", (thread_id,))
                cp_row = cur.fetchone()
            assert cp_row is not None and int(cp_row[0]) > 0

            # Deprecate child v1 after pause: in-flight run resume must still use pin v1 snapshot.
            dep = c1.post(f"/api/v1/workflows/{child_id}/versions/1/deprecate", json={"deprecated": True})
            assert dep.status_code == 200

        # Fresh app instance with fresh AsyncPostgresSaver over the same DSN.
        with TestClient(create_app(settings, tool_registry=tools)) as c2:
            pending = c2.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"]
            assert len(pending) == 1
            iid = pending[0]["interrupt_id"]
            resumed = c2.post(
                f"/api/v1/runs/{run_id}/interrupts/{iid}/resume",
                json={"decision": "approve", "comment": "重启后批准", "request_id": f"req-{uuid.uuid4().hex}"},
            )
            assert resumed.status_code == 200, resumed.text
            body = resumed.json()
            assert body["status"] == "succeeded", body
            assert body["output"] == {"from": "v1", "decision": "approve", "amount": 640}
            assert body["node_states"]["sub"]["status"] == "succeeded"
            assert calls["outer_pre"] == 1 and calls["inner_pre"] == 1
    finally:
        _cleanup_rows([outer_id, child_id], [t for t in (thread_id,) if t])


def test_postgres_subgraph_pin_v1_ignores_newly_published_child_v2() -> None:
    suffix = uuid.uuid4().hex[:10]
    child_id, outer_id = f"pg_pin_child_{suffix}", f"pg_pin_outer_{suffix}"
    calls: Counter[str] = Counter()
    settings = PlatformSettings(checkpointer_mode="postgres", database_url=DSN)
    thread_ids: list[str] = []
    try:
        with TestClient(create_app(settings, tool_registry=_tools(calls))) as client:
            _publish(client, _child_ir(child_id, "v1"))
            _publish(client, _outer_ir(outer_id, child_id, 1))
            _publish(client, _child_ir(child_id, "v2"))
            versions = client.get(f"/api/v1/workflows/{child_id}/versions").json()
            assert versions["latest_version"] == 2

            started = client.post(f"/api/v1/workflows/{outer_id}/runs", json={"input": {"amount": 88}, "mode": "published", "version": 1})
            run_id, thread_id = started.json()["run_id"], started.json()["thread_id"]
            thread_ids.append(thread_id)
            assert _wait_status(client, run_id, ("interrupted",))["status"] == "interrupted"
            todo = client.get("/api/v1/interrupts", params={"status": "pending", "run_id": run_id}).json()["interrupts"][0]
            assert todo["subgraph_version"] == 1 and todo["payload"]["marker"] == "v1"
            resumed = client.post(f"/api/v1/runs/{run_id}/interrupts/{todo['interrupt_id']}/resume", json={"decision": "reject"})
            assert resumed.status_code == 200 and resumed.json()["status"] == "succeeded"
            assert resumed.json()["output"]["from"] == "v1" and resumed.json()["output"]["decision"] == "reject"
            assert calls["outer_pre"] == 1 and calls["inner_pre"] == 1
    finally:
        _cleanup_rows([outer_id, child_id], thread_ids)
