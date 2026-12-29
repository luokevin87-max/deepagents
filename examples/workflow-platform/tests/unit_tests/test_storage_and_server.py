"""Unit tests for storage backends and FastAPI runs/SSE endpoints."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from typing import Any, Self
from unittest.mock import MagicMock

import psycopg
import pytest
from fastapi.testclient import TestClient

from workflow_platform.ir.template_data import INVOICE_TEMPLATE_IR
from workflow_platform.server import PlatformSettings, create_app
from workflow_platform.storage import (
    POSTGRES_SCHEMA_SQL,
    DraftConflictError,
    InMemoryStorage,
    PostgresStorage,
)


async def test_in_memory_storage_drafts_runs_and_event_sequences() -> None:
    storage = InMemoryStorage()
    await storage.init()
    d1 = await storage.save_draft(workflow_id="wf_a", title="A", draft_ir=INVOICE_TEMPLATE_IR, expected_revision=None)
    assert d1["revision"] == 1
    d2 = await storage.save_draft(workflow_id="wf_a", title="A2", draft_ir=INVOICE_TEMPLATE_IR, expected_revision=1)
    assert d2["revision"] == 2
    with pytest.raises(DraftConflictError):
        await storage.save_draft(workflow_id="wf_a", title="stale", draft_ir=INVOICE_TEMPLATE_IR, expected_revision=1)
    assert len(await storage.list_drafts()) == 1

    record = {
        "run_id": "r1",
        "thread_id": "t1",
        "workflow_id": "wf_a",
        "status": "pending",
        "input_json": {"x": 1},
        "output_json": None,
        "error": None,
        "node_states": {},
        "started_at": "2026-12-28T00:00:00+00:00",
        "finished_at": None,
    }
    await storage.create_run(record)
    for idx in range(3):
        env = await storage.append_event("r1", event_type="node.started", ts="now", data={"i": idx})
        assert env["seq"] == idx + 1
    tail = await storage.list_events("r1", after_seq=1)
    assert [e["seq"] for e in tail] == [2, 3]
    await storage.update_run("r1", status="succeeded", output_json={"ok": True})
    got = await storage.get_run("r1")
    assert got is not None
    assert got["status"] == "succeeded" and got["output_json"] == {"ok": True}


class _FakeCursor:
    """Scriptable cursor for offline `psycopg` unit tests."""

    def __init__(self, queue: list[Any]) -> None:
        self.queue = list(queue)
        self.executed: list[tuple[str, object]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> bool:
        return False

    def execute(self, sql: str, params: object = None) -> None:
        self.executed.append((sql, params))

    def fetchone(self) -> object:
        return self.queue.pop(0) if self.queue else None

    def fetchall(self) -> list[Any]:
        return []


class _FakeConn:
    """Context-manager connection returning a shared cursor."""

    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> bool:
        return False

    def cursor(self) -> _FakeCursor:
        return self._cursor

    def transaction(self) -> Self:
        return self

    def commit(self) -> None:
        pass


async def test_postgres_schema_and_transaction_logic_with_fake_psycopg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for table in ("workflow_drafts", "runs", "run_events"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in POSTGRES_SCHEMA_SQL
    assert "PRIMARY KEY (run_id, seq)" in POSTGRES_SCHEMA_SQL

    cursor = _FakeCursor([(1, "old title")])
    monkeypatch.setattr(psycopg, "connect", MagicMock(return_value=_FakeConn(cursor)))
    storage = PostgresStorage("postgresql://example/db")

    with pytest.raises(DraftConflictError):
        await storage.save_draft(workflow_id="wf_p", title=None, draft_ir=INVOICE_TEMPLATE_IR, expected_revision=99)

    cursor.queue = [
        (4, "title"),
        ("wf_p", "title", INVOICE_TEMPLATE_IR, 5, datetime(2026, 1, 1, tzinfo=UTC), "local-user"),
    ]
    saved = await storage.save_draft(workflow_id="wf_p", title=None, draft_ir=INVOICE_TEMPLATE_IR, expected_revision=4)
    assert saved["revision"] == 5
    insert_sql, insert_params = cursor.executed[-1]
    assert "INSERT INTO workflow_drafts" in insert_sql
    assert isinstance(insert_params, tuple) and insert_params[0] == "wf_p"

    cursor.queue = [("r-1",), (6,)]
    event = await storage.append_event("r-1", event_type="run.started", ts="2026-01-01T00:00:00Z", data={"a": 1})
    assert event["seq"] == 6 and event["run_id"] == "r-1" and event["data"] == {"a": 1}


def _read_sse_envelopes(client: TestClient, run_id: str, last_event_id: int = 0) -> tuple[list[dict[str, Any]], list[str]]:
    headers = {"Last-Event-ID": str(last_event_id)} if last_event_id else {}
    envelopes: list[dict[str, Any]] = []
    raw_lines: list[str] = []
    with client.stream("GET", f"/api/v1/runs/{run_id}/stream", headers=headers) as resp:
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]
        for line in resp.iter_lines():
            raw_lines.append(line)
            if line.startswith("data: "):
                envelopes.append(json.loads(line[len("data: ") :]))
    return envelopes, raw_lines


def _assert_validation_and_422(client: TestClient) -> None:
    ok_report = client.post("/api/v1/workflows/invoice_minimal/validate", json={}).json()
    assert ok_report["valid"] is True and len(ok_report["ir_sha256"]) == 64
    bad_ir = copy.deepcopy(INVOICE_TEMPLATE_IR)
    bad_ir["nodes"][3]["config"]["values"]["x"] = {"type": "expression", "content": "1"}
    bad_report = client.post("/api/v1/workflows/invoice_minimal/validate", json={"ir": bad_ir}).json()
    assert bad_report["valid"] is False
    assert any(i["code"] == "expression_forbidden" for i in bad_report["issues"])
    bad_input = client.post(
        "/api/v1/workflows/invoice_minimal/runs",
        json={"input": {"invoice_no": "INV-1", "amount": "abc"}},
    )
    assert bad_input.status_code == 422
    bad_run = client.post(
        "/api/v1/workflows/invoice_minimal/runs",
        json={"ir": bad_ir, "input": {"invoice_no": "INV-1", "amount": 100}},
    )
    assert bad_run.status_code == 422
    assert bad_run.json()["validation_report"]["valid"] is False


def test_fastapi_drafts_and_validation_reports() -> None:
    with TestClient(create_app()) as client:
        template_resp = client.get("/api/v1/templates/invoice")
        assert template_resp.status_code == 200
        assert template_resp.json()["ir"]["workflow_id"] == "invoice_minimal"
        reg = client.get("/api/v1/registries").json()
        assert reg["agents"][0]["agent_ref"] == "invoice_extractor"
        assert reg["tools"][0]["tool_id"] == "invoice_verify"

        created = client.put(
            "/api/v1/workflows/wf_web/draft",
            json={"draft_ir": INVOICE_TEMPLATE_IR, "title": "网页草稿"},
        ).json()
        assert created["revision"] == 1
        updated = client.put(
            "/api/v1/workflows/wf_web/draft",
            json={"draft_ir": INVOICE_TEMPLATE_IR, "expected_revision": 1},
        )
        assert updated.status_code == 200 and updated.json()["revision"] == 2
        conflict = client.put(
            "/api/v1/workflows/wf_web/draft",
            json={"draft_ir": INVOICE_TEMPLATE_IR, "expected_revision": 1},
        )
        assert conflict.status_code == 409
        assert "revision" in conflict.json()["detail"]
        assert client.get("/api/v1/workflows/wf_web/draft").json()["revision"] == 2
        _assert_validation_and_422(client)


def test_fastapi_run_sse_replay_and_node_states() -> None:
    with TestClient(create_app()) as client:
        edited_ir = copy.deepcopy(INVOICE_TEMPLATE_IR)
        edited_ir["nodes"][1]["config"]["inputs"]["amount"] = {
            "type": "constant",
            "content": 777,
        }
        started = client.post(
            "/api/v1/workflows/invoice_minimal/runs",
            json={
                "ir": edited_ir,
                "input": {"invoice_no": "INV-2026-1", "amount": 100, "seller": "测试甲"},
            },
        )
        assert started.status_code == 200, started.text
        run_id = started.json()["run_id"]

        events, raw_lines = _read_sse_envelopes(client, run_id)
        types = [e["type"] for e in events]
        assert types[0] == "run.started" and types[-1] == "run.completed"
        seqs = [e["seq"] for e in events]
        assert seqs == list(range(1, len(events) + 1))
        assert "event: node.started" in raw_lines and "event: node.completed" in raw_lines
        for node_id in ("start", "extract_invoice", "verify_invoice", "summary", "end"):
            node_started = [e for e in events if e["type"] == "node.started" and e["data"]["node_id"] == node_id]
            node_done = [e for e in events if e["type"] == "node.completed" and e["data"]["node_id"] == node_id]
            assert len(node_started) == 1 and len(node_done) == 1

        detail = client.get(f"/api/v1/runs/{run_id}").json()
        assert detail["status"] == "succeeded"
        assert all(v["status"] == "succeeded" for v in detail["node_states"].values())
        assert detail["output"] == events[-1]["data"]["output"]
        assert detail["output"]["amount"] == 777

        cut_seq = events[4]["seq"]
        replay, _ = _read_sse_envelopes(client, run_id, last_event_id=cut_seq)
        assert replay == [e for e in events if e["seq"] > cut_seq]
        assert client.get("/api/v1/runs/does-not-exist").status_code == 404


def test_postgres_checkpointer_requires_database_url() -> None:
    app = create_app(settings=PlatformSettings(checkpointer_mode="postgres"))
    with pytest.raises(ValueError, match="database_url"), TestClient(app):
        pass
