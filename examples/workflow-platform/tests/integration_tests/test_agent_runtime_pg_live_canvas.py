"""Live Postgres integration tests for canvas agent version pin persistence and non-drift."""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING

import psycopg
import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from workflow_platform.server.app import PlatformSettings, create_app

if TYPE_CHECKING:
    from pathlib import Path

    from langchain_core.messages import BaseMessage

DSN = os.environ.get("WORKFLOW_PLATFORM_TEST_PG_DSN", "")
_NODE_ID = "ai_pin_pg"
_PUB = {"X-User-Role": "publisher", "X-User-Id": "pg_pin_pub"}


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


class _PgPinEchoModel(BaseChatModel):
    """Scripted model returning PROMPT_V1 / PROMPT_V2 marker extracted from system prompt."""

    @property
    def _llm_type(self) -> str:
        return "pg-pin-echo"

    def bind_tools(self, tools: object, **kwargs: object) -> _PgPinEchoModel:
        return self

    def _make(self, messages: list[BaseMessage]) -> AIMessage:
        sys_text = next((m.content for m in messages if m.type == "system"), "")
        text = sys_text if isinstance(sys_text, str) else str(sys_text)
        marker = "PROMPT_V2" if "PROMPT_V2" in text else ("PROMPT_V1" if "PROMPT_V1" in text else "PROMPT_UNKNOWN")
        human = next((m.content for m in reversed(messages) if m.type == "human"), "")
        return AIMessage(content=f"{marker}|收到:{human}")

    def _generate(self, messages: list[BaseMessage], stop: list[str] | None = None, run_manager: object = None, **kwargs: object) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self._make(messages))])

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: object = None,
        **kwargs: object,
    ) -> ChatResult:
        return self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def _settings() -> PlatformSettings:
    return PlatformSettings(checkpointer_mode="postgres", database_url=DSN, single_instance_lock=False)


def _inject_model(client: TestClient) -> None:
    client.app.state.agent_platform.extras["chat_model_factory"] = lambda _name: _PgPinEchoModel()


def _spec(aid: str, prompt: str) -> dict[str, object]:
    return {
        "agent_id": aid,
        "title": "PG 画布 Pin 助手",
        "business_owner": "o1",
        "tech_owner": "t1",
        "risk_level": "low",
        "approval_required": False,
        "model": "offline-demo",
        "system_prompt": prompt,
        "tools": [],
        "no_progress_threshold": 0,
        "memory_enabled": False,
    }


def _publish_agent_v(client: TestClient, aid: str, prompt: str) -> int:
    draft = client.get(f"/api/v1/agents/{aid}/draft")
    if draft.status_code == 404:
        created = client.post("/api/v1/agents", json={"spec": _spec(aid, prompt)})
        assert created.status_code == 200, created.text
    else:
        body = draft.json()
        saved = client.put(
            f"/api/v1/agents/{aid}/draft",
            json={"spec": _spec(aid, prompt), "expected_revision": int(body["revision"])},
        )
        assert saved.status_code == 200, saved.text
    pub = client.post(
        f"/api/v1/agents/{aid}/publish",
        json={"target_status": "production", "change_note": prompt, "approver_comment": "同意"},
        headers=_PUB,
    )
    assert pub.status_code == 200 and pub.json().get("published") is True, pub.text
    return int(pub.json()["version"])


def _wf_ir(wf_id: str, aid: str, version: int) -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "workflow_id": wf_id,
        "title": "PG Pin 工作流",
        "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": []},
        "output_schema": {"type": "object", "properties": {"answer": {"type": "string"}}},
        "nodes": [
            {"id": "start", "type": "start", "config": {"title": "开始"}},
            {
                "id": _NODE_ID,
                "type": "agent",
                "config": {
                    "title": "Pin 助手",
                    "agent_source": "agent_pin",
                    "agent_id": aid,
                    "agent_version": version,
                    "agent_title": "PG Pin 助手",
                    "inputs": {"text": {"type": "ref", "content": ["start", "text"]}},
                },
            },
            {
                "id": "end",
                "type": "end",
                "config": {"title": "结束", "outputs": {"answer": {"type": "ref", "content": [_NODE_ID, "text"]}}},
            },
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": _NODE_ID},
            {"id": "e2", "source": _NODE_ID, "target": "end"},
        ],
    }


def _save_wf_draft(client: TestClient, wf_id: str, ir: dict[str, object]) -> int:
    existing = client.get(f"/api/v1/workflows/{wf_id}/draft")
    if existing.status_code == 404:
        created = client.post("/api/v1/workflows", json={"workflow_id": wf_id, "title": "PG Pin 工作流", "draft_ir": ir})
        assert created.status_code == 200, created.text
        return int(created.json()["revision"])
    body = existing.json()
    saved = client.put(
        f"/api/v1/workflows/{wf_id}/draft",
        json={"draft_ir": ir, "expected_revision": int(body["revision"])},
    )
    assert saved.status_code == 200, saved.text
    return int(saved.json()["revision"])


def _run_and_wait(client: TestClient, path: str, payload: dict[str, object], run_ids: list[str], threads: list[str]) -> dict[str, object]:
    resp = client.post(path, json=payload)
    assert resp.status_code == 200, resp.text
    run_id = str(resp.json()["run_id"])
    run_ids.append(run_id)
    if resp.json().get("thread_id"):
        threads.append(str(resp.json()["thread_id"]))
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        detail = client.get(f"/api/v1/runs/{run_id}")
        assert detail.status_code == 200
        body = detail.json()
        if body.get("status") in ("succeeded", "failed", "cancelled"):
            if body.get("thread_id") and str(body["thread_id"]) not in threads:
                threads.append(str(body["thread_id"]))
            return body
        time.sleep(0.1)
    msg = f"PG run {run_id} did not finish in 30s"
    raise AssertionError(msg)


def _cleanup_pg(aid: str, wf_id: str, run_ids: list[str], threads: list[str]) -> None:
    if not DSN:
        return
    clean_threads = [t for t in threads if t]
    with psycopg.connect(DSN, autocommit=True, connect_timeout=5) as conn:
        for rid in run_ids:
            conn.execute("DELETE FROM checkpoint_writes WHERE thread_id LIKE %s", (f"canvas-pin:{rid}:%",))
            conn.execute("DELETE FROM checkpoint_blobs WHERE thread_id LIKE %s", (f"canvas-pin:{rid}:%",))
            conn.execute("DELETE FROM checkpoints WHERE thread_id LIKE %s", (f"canvas-pin:{rid}:%",))
        if clean_threads:
            conn.execute("DELETE FROM checkpoint_writes WHERE thread_id = ANY(%s)", (clean_threads,))
            conn.execute("DELETE FROM checkpoint_blobs WHERE thread_id = ANY(%s)", (clean_threads,))
            conn.execute("DELETE FROM checkpoints WHERE thread_id = ANY(%s)", (clean_threads,))
        if run_ids:
            conn.execute("DELETE FROM run_events WHERE run_id = ANY(%s)", (run_ids,))
            conn.execute("DELETE FROM interrupts WHERE run_id = ANY(%s)", (run_ids,))
            conn.execute("DELETE FROM runs WHERE run_id = ANY(%s)", (run_ids,))
        conn.execute("DELETE FROM workflow_versions WHERE workflow_id = %s", (wf_id,))
        conn.execute("DELETE FROM workflow_drafts WHERE workflow_id = %s", (wf_id,))
        conn.execute("DELETE FROM agent_publish_approvals WHERE agent_id = %s", (aid,))
        conn.execute("DELETE FROM agent_versions WHERE agent_id = %s", (aid,))
        conn.execute("DELETE FROM runtime_assistants WHERE assistant_id = %s", (f"asst_{aid}",))
        conn.execute("DELETE FROM agent_drafts WHERE agent_id = %s", (aid,))


def _assert_no_pin_checkpoint_rows(run_ids: list[str]) -> None:
    with psycopg.connect(DSN, connect_timeout=5) as conn:
        for rid in run_ids:
            row = conn.execute("SELECT count(*) FROM checkpoints WHERE thread_id LIKE %s", (f"canvas-pin:{rid}:%",)).fetchone()
            assert row is not None and int(row[0]) == 0, f"pin thread checkpoints not cleaned for {rid}: {row}"


def test_pg_version_status_guard_blocks_bypass_and_deprecated_revive(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "pg_status_reg"))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "o1,t1")
    aid = f"pin_pg_st_{os.urandom(4).hex()}"
    wf_id = f"pin_pg_wf_{os.urandom(4).hex()}"
    try:
        with TestClient(create_app(settings=_settings())) as client:
            assert _publish_agent_v(client, aid, "状态门禁提示") == 1
            url = f"/api/v1/agents/{aid}/versions/1/status"
            owner = {"X-User-Role": "publisher", "X-User-Id": "o1"}
            assert client.post(url, json={"status": "offline"}, headers=_PUB).status_code == 403
            prod_bypass = client.post(url, json={"status": "production"}, headers=owner)
            assert prod_bypass.status_code == 422 and "六闸门" in prod_bypass.json()["detail"]

            off = client.post(url, json={"status": "offline"}, headers=owner)
            assert off.status_code == 200 and off.json()["status"] == "offline" and off.json()["deprecated"] is True
            with psycopg.connect(DSN, connect_timeout=5) as conn:
                db_row = conn.execute("SELECT status, deprecated FROM agent_versions WHERE agent_id=%s AND version=1", (aid,)).fetchone()
            assert db_row == ("offline", True)

            rec = client.post(url, json={"status": "staging"}, headers=owner)
            assert rec.status_code == 200 and rec.json()["status"] == "staging" and rec.json()["deprecated"] is False
            store = client.app.state.agent_platform.relational
            client.portal.call(lambda: store.update_agent_version_status(aid, 1, "deprecated"))
            revive = client.post(url, json={"status": "staging"}, headers=owner)
            assert revive.status_code == 422 and "不可直接恢复" in revive.json()["detail"]
    finally:
        _cleanup_pg(aid, wf_id, [], [])


def test_pg_canvas_pin_v1_survives_agent_v2_and_cross_restart(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "pg_git_reg"))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "o1,t1")
    suffix = os.urandom(4).hex()
    aid = f"pin_pg_ag_{suffix}"
    wf_id = f"pin_pg_wf_{suffix}"
    run_ids: list[str] = []
    threads: list[str] = []
    try:
        with TestClient(create_app(settings=_settings())) as c1:
            _inject_model(c1)
            assert _publish_agent_v(c1, aid, "助手提示词 PROMPT_V1") == 1
            _save_wf_draft(c1, wf_id, _wf_ir(wf_id, aid, 1))
            pub_wf = c1.post(f"/api/v1/workflows/{wf_id}/publish", json={"change_note": "工作流 v1"})
            assert pub_wf.status_code == 200, pub_wf.text

            draft_run1 = _run_and_wait(c1, f"/api/v1/workflows/{wf_id}/runs", {"input": {"text": "首次草稿"}, "mode": "draft"}, run_ids, threads)
            assert draft_run1["status"] == "succeeded" and "PROMPT_V1" in str(draft_run1["output"])
            mod_run1 = _run_and_wait(c1, f"/api/v1/modules/{wf_id}/runs", {"input": {"text": "首次模块"}}, run_ids, threads)
            assert mod_run1["status"] == "succeeded" and "PROMPT_V1" in str(mod_run1["output"])

            assert _publish_agent_v(c1, aid, "助手提示词 PROMPT_V2") == 2
            draft_run2 = _run_and_wait(c1, f"/api/v1/workflows/{wf_id}/runs", {"input": {"text": "发v2后草稿"}, "mode": "draft"}, run_ids, threads)
            assert draft_run2["status"] == "succeeded"
            assert "PROMPT_V1" in str(draft_run2["output"]) and "PROMPT_V2" not in str(draft_run2["output"])
            pub_run2 = _run_and_wait(
                c1,
                f"/api/v1/workflows/{wf_id}/runs",
                {"input": {"text": "发v2后已发布"}, "mode": "published", "version": 1},
                run_ids,
                threads,
            )
            assert pub_run2["status"] == "succeeded" and "PROMPT_V1" in str(pub_run2["output"])

            _save_wf_draft(c1, wf_id, _wf_ir(wf_id, aid, 2))
            run_v2 = _run_and_wait(c1, f"/api/v1/workflows/{wf_id}/runs", {"input": {"text": "手切v2"}, "mode": "draft"}, run_ids, threads)
            assert run_v2["status"] == "succeeded" and "PROMPT_V2" in str(run_v2["output"])
            _save_wf_draft(c1, wf_id, _wf_ir(wf_id, aid, 1))

        with TestClient(create_app(settings=_settings())) as c2:
            _inject_model(c2)
            stored = c2.get(f"/api/v1/workflows/{wf_id}/draft").json()["draft_ir"]
            pin_cfg = next(n["config"] for n in stored["nodes"] if n["id"] == _NODE_ID)
            assert pin_cfg["agent_source"] == "agent_pin" and pin_cfg["agent_version"] == 1
            run_after_restart = _run_and_wait(
                c2,
                f"/api/v1/workflows/{wf_id}/runs",
                {"ir": stored, "input": {"text": "重启后"}, "mode": "draft"},
                run_ids,
                threads,
            )
            assert run_after_restart["status"] == "succeeded"
            assert "PROMPT_V1" in str(run_after_restart["output"]) and "PROMPT_V2" not in str(run_after_restart["output"])
            _assert_no_pin_checkpoint_rows(run_ids)
    finally:
        _cleanup_pg(aid, wf_id, run_ids, threads)
