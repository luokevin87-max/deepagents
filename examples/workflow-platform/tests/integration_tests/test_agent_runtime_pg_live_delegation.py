"""Live Postgres delegation interrupt/cancel and cross-restart pinned member snapshot tests."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from contextlib import suppress
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import BaseMessage, ToolMessage
from langgraph.store.postgres.aio import AsyncPostgresStore

from workflow_platform.platform import graph_factory as gf_module
from workflow_platform.platform.model_resolver import OfflineDemoChatModel
from workflow_platform.platform.runtime_helpers import resolve_thread_spec
from workflow_platform.platform.spec import spec_sha256
from workflow_platform.server.app import PlatformSettings, create_app

if TYPE_CHECKING:
    from pathlib import Path

    from langgraph.graph.state import CompiledStateGraph

DSN = os.environ.get("WORKFLOW_PLATFORM_TEST_PG_DSN", "")
TOOL_PIN = {"tool_id": "contract_risk_check", "tool_version": 1}
B_V1_PROMPT = "B_V1_PINNED_SYSTEM_PROMPT_0808"
B_V2_PROMPT = "B_V2_CHANGED_SYSTEM_PROMPT_0808"
INLINE_V1_PROMPT = "INLINE_MEMBER_V1_PROMPT_0808"
_PUB_HEADERS = {"X-User-Role": "publisher", "X-User-Id": "t08_pg_pub"}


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


class PgDelegationScriptModel(OfflineDemoChatModel):
    """Offline script model routing supervisor delegation and inline member HITL tool call."""

    def _decide(self, messages: list[BaseMessage]) -> tuple[str, list[dict[str, Any]]]:
        last = messages[-1] if messages else None
        cid = f"pgcall_{uuid.uuid4().hex[:10]}"
        if self.model_name == "pg-script-inline":
            if isinstance(last, ToolMessage):
                return "内联成员已核验完成", []
            return "内联成员请求审批工具", [{"name": "contract_risk_check", "args": {"contract_no": "HT-PG1", "amount": 88}, "id": cid}]
        if isinstance(last, ToolMessage) and last.name == "task":
            return f"主管汇总: {last.content}", []
        return "主管委派内联成员", [{"name": "task", "args": {"subagent_type": "inline_worker", "description": "处理子任务"}, "id": cid}]


def _stream_to_interrupt(client: TestClient, thread_id: str, input_text: str, headers: dict[str, str] | None = None) -> str:
    seen: list[str] = []
    with client.stream(
        "POST",
        f"/api/v1/agent-runtime/threads/{thread_id}/runs/stream",
        json={"input": input_text, "request_id": f"pg-req-{uuid.uuid4().hex}"},
        headers=headers,
    ) as resp:
        assert resp.status_code == 200
        for line in resp.iter_lines():
            if line.startswith("event: "):
                seen.append(line[7:])
            if line in ("event: run.interrupted", "event: run.failed", "event: run.completed"):
                break
    assert "run.interrupted" in seen, f"expected run.interrupted, got {seen}"
    return thread_id


def _agent_base(agent_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "agent_id": agent_id,
        "title": f"PG委派 {agent_id}",
        "description": "PG 委派成员职责",
        "business_owner": "t08_pg_owner",
        "tech_owner": "t08_pg_tech",
        "risk_level": "low",
        "approval_required": False,
        "model": "offline-demo",
        "system_prompt": "PG 基础提示词",
        "memory_enabled": False,
        "no_progress_threshold": 0,
    }
    base.update(overrides)
    return base


def _cleanup_pg(agent_ids: list[str], thread_ids: list[str]) -> None:
    if not DSN:
        return
    statements: list[tuple[str, tuple[object, ...]]] = [
        ("DELETE FROM agent_run_requests WHERE run_id IN (SELECT run_id FROM agent_chat_runs WHERE agent_id = ANY(%s))", (agent_ids,)),
        ("DELETE FROM agent_approvals WHERE agent_id = ANY(%s)", (agent_ids,)),
        ("DELETE FROM agent_chat_events WHERE run_id IN (SELECT run_id FROM agent_chat_runs WHERE agent_id = ANY(%s))", (agent_ids,)),
        ("DELETE FROM agent_chat_runs WHERE agent_id = ANY(%s)", (agent_ids,)),
        ("DELETE FROM agent_threads WHERE agent_id = ANY(%s)", (agent_ids,)),
        ("DELETE FROM agent_publish_approvals WHERE agent_id = ANY(%s)", (agent_ids,)),
        ("DELETE FROM agent_versions WHERE agent_id = ANY(%s)", (agent_ids,)),
        ("DELETE FROM agent_drafts WHERE agent_id = ANY(%s)", (agent_ids,)),
    ]
    if thread_ids:
        statements.insert(2, ("DELETE FROM agent_chat_events WHERE thread_id = ANY(%s)", (thread_ids,)))
    with psycopg.connect(DSN, connect_timeout=5, autocommit=True) as conn:
        for sql, params in statements:
            with suppress(psycopg.Error):
                conn.execute(sql, params)
        for aid in agent_ids:
            with suppress(psycopg.Error):
                conn.execute("DELETE FROM runtime_assistants WHERE assistant_id=%s", (f"asst_{aid}",))
        for tid in thread_ids:
            for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
                with suppress(psycopg.Error):
                    conn.execute(f"DELETE FROM {table} WHERE thread_id=%s", (tid,))  # noqa: S608 - fixed table name allowlist


async def _cleanup_store_keys(uid: str) -> None:
    if not DSN:
        return
    with suppress(psycopg.Error, OSError):
        async with AsyncPostgresStore.from_conn_string(DSN) as store:
            ns = ("agent_platform", "user_mem", uid)
            for item in await store.asearch(ns, limit=100):
                await store.adelete(ns, item.key)


def _run_first_instance(
    client1: TestClient,
    *,
    b_id: str,
    a_id: str,
    b_spec: dict[str, Any],
    user_headers: dict[str, str],
    thread_ids: list[str],
) -> None:
    ctx1 = client1.app.state.agent_platform
    ctx1.extras["chat_model_factory"] = lambda name: PgDelegationScriptModel(model_name=name, chunk_delay=0)
    a_spec = _agent_base(
        a_id,
        title="PG主管A",
        model="pg-script-sup",
        tools=[TOOL_PIN],
        subagents=[
            {
                "name": "inline_worker",
                "description": "内联审批成员",
                "system_prompt": INLINE_V1_PROMPT,
                "model": "pg-script-inline",
                "tools": [TOOL_PIN],
                "interrupt_on": {"contract_risk_check": True},
            },
            {"ref_agent_id": b_id, "ref_agent_version": 1, "alias_name": "b_pinned_member"},
        ],
    )
    _publish_b_v1_and_create_a(client1, b_id, b_spec, a_spec, a_id)

    tid1 = _new_thread(client1, a_id, user_headers)
    thread_ids.append(tid1)
    _stream_to_interrupt(client1, tid1, "第一轮触发内联成员审批", user_headers)
    runs1 = client1.get("/api/v1/agent-runtime/runs", params={"thread_id": tid1}, headers=user_headers).json()["runs"]
    rid1 = next(r["run_id"] for r in runs1 if r["status"] == "interrupted")
    ev1 = client1.get(f"/api/v1/agent-runtime/runs/{rid1}/events", headers=user_headers).json()["events"]
    assert any(e["type"] == "subagent.finished" and e["data"]["status"] == "interrupted" for e in ev1)
    cancel = client1.post(f"/api/v1/agent-runtime/runs/{rid1}/cancel", headers=user_headers)
    assert cancel.status_code == 200 and cancel.json()["status"] == "cancelled"

    _stream_to_interrupt(client1, tid1, "第二轮触发内联成员审批", user_headers)
    runs2 = client1.get("/api/v1/agent-runtime/runs", params={"thread_id": tid1}, headers=user_headers).json()["runs"]
    open_int = [r for r in runs2 if r["status"] == "interrupted"]
    assert open_int and any(r["run_id"] != rid1 for r in open_int)

    b_draft = client1.get(f"/api/v1/agents/{b_id}/draft").json()
    b_v2_spec = {**b_spec, "system_prompt": B_V2_PROMPT}
    put_b = client1.put(f"/api/v1/agents/{b_id}/draft", json={"spec": b_v2_spec, "expected_revision": int(b_draft["revision"])})
    assert put_b.status_code == 200, put_b.text
    r2 = client1.post(
        f"/api/v1/agents/{b_id}/publish",
        json={"target_status": "staging", "change_note": "T08成员v2", "approver_comment": "同意"},
        headers=_PUB_HEADERS,
    )
    assert r2.status_code == 200 and r2.json()["version"] == 2, r2.text


def _verify_second_instance(
    client2: TestClient,
    *,
    b_id: str,
    thread_id: str,
    user_headers: dict[str, str],
    captured: list[dict[str, Any]],
) -> None:
    ctx2 = client2.app.state.agent_platform
    ctx2.extras["chat_model_factory"] = lambda name: PgDelegationScriptModel(model_name=name, chunk_delay=0)
    t_row = client2.get(f"/api/v1/agent-runtime/threads/{thread_id}", headers=user_headers)
    assert t_row.status_code == 200
    t_json = t_row.json()
    snap_subs = t_json["spec_snapshot"]["subagents"]
    ref_snap = next(s for s in snap_subs if s.get("ref_agent_id"))
    inline_snap = next(s for s in snap_subs if s.get("name"))
    assert ref_snap["ref_agent_version"] == 1 and ref_snap["ref_agent_id"] == b_id
    assert inline_snap["name"] == "inline_worker" and inline_snap["system_prompt"] == INLINE_V1_PROMPT

    async def _check_resolved_and_compile() -> None:
        row = await ctx2.relational.get_agent_thread(thread_id)
        assert row is not None
        resolved = await resolve_thread_spec(ctx2, row)
        assert spec_sha256(resolved) == spec_sha256(t_json["spec_snapshot"])
        ref_member = next(s for s in resolved.subagents if s.ref_agent_id)
        assert ref_member.ref_agent_version == 1
        await ctx2.graph_factory.get_graph(resolved, cache_key=f"pg-restart-pin-{uuid.uuid4().hex}")

    client2.portal.call(_check_resolved_and_compile)
    assert captured, "expected fresh get_graph compilation on restarted instance"
    compiled_subs = captured[-1]["subagents"]
    compiled_ref = next(s for s in compiled_subs if s["name"] == "b_pinned_member")
    compiled_inline = next(s for s in compiled_subs if s["name"] == "inline_worker")
    assert compiled_ref["system_prompt"] == B_V1_PROMPT  # pinned v1, NOT B_V2_PROMPT
    assert compiled_ref["mode"] == "isolated" and compiled_inline["mode"] == "isolated"
    assert compiled_inline["system_prompt"] == INLINE_V1_PROMPT
    assert captured[-1]["model"] is not None

    # Cross-instance approval + resume of the still-interrupted run keeps pinned v1 snapshot.
    runs = client2.get("/api/v1/agent-runtime/runs", params={"thread_id": thread_id}, headers=user_headers).json()["runs"]
    interrupted = next(r for r in runs if r["status"] == "interrupted")
    run_id = str(interrupted["run_id"])
    approver_headers = {**user_headers, "X-User-Role": "dept_manager"}
    approvals = client2.get("/api/v1/agent-approvals", params={"run_id": run_id}, headers=approver_headers).json()["approvals"]
    pending = next(a for a in approvals if a["status"] == "pending")
    lid = str(pending["lg_interrupt_id"])
    captured.clear()
    decision = client2.post(
        f"/api/v1/agent-approvals/{lid}/decision",
        json={"request_id": f"pg-resume-{uuid.uuid4().hex[:8]}", "decisions": [{"type": "approve"}]},
        headers=approver_headers,
    )
    assert decision.status_code == 200, decision.text
    deadline = time.monotonic() + 15.0
    status = ""
    while time.monotonic() < deadline:
        status = str(client2.get(f"/api/v1/agent-runtime/runs/{run_id}", headers=user_headers).json()["status"])
        if status == "succeeded":
            break
        assert status not in {"failed", "cancelled"}, status
        time.sleep(0.05)
    assert status == "succeeded"
    assert captured, "expected resume execution to compile graph on restarted instance"
    resumed_ref = next(s for s in captured[-1]["subagents"] if s["name"] == "b_pinned_member")
    assert resumed_ref["system_prompt"] == B_V1_PROMPT


def test_pg_live_delegation_interrupt_cancel_and_cross_restart_pin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "t08_git_registry"))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "t08_pg_owner,t08_pg_tech")
    tag = uuid.uuid4().hex[:10]
    b_id = f"t08pg_b_{tag}"
    a_id = f"t08pg_a_{tag}"
    uid = f"t08pg_user_{tag}"
    user_headers = {"X-User-Id": uid}
    thread_ids: list[str] = []
    captured: list[dict[str, Any]] = []

    b_spec = _agent_base(b_id, system_prompt=B_V1_PROMPT, model="pg-script-b", tools=[TOOL_PIN])
    original_cda = gf_module.create_deep_agent

    def _spy(**kwargs: Any) -> CompiledStateGraph:
        captured.append(kwargs)
        return original_cda(**kwargs)

    monkeypatch.setattr(gf_module, "create_deep_agent", _spy)
    try:
        with TestClient(create_app(settings=_settings())) as client1:
            _run_first_instance(client1, b_id=b_id, a_id=a_id, b_spec=b_spec, user_headers=user_headers, thread_ids=thread_ids)
        with TestClient(create_app(settings=_settings())) as client2:
            _verify_second_instance(client2, b_id=b_id, thread_id=thread_ids[0], user_headers=user_headers, captured=captured)
    finally:
        _cleanup_pg([a_id, b_id], thread_ids)
        asyncio.run(_cleanup_store_keys(uid))


def _new_thread(client: TestClient, agent_id: str, headers: dict[str, str]) -> str:
    resp = client.post("/api/v1/agent-runtime/threads", json={"agent_id": agent_id, "use_draft": True}, headers=headers)
    assert resp.status_code == 200, resp.text
    return str(resp.json()["thread_id"])


def _publish_b_v1_and_create_a(
    client1: TestClient,
    b_id: str,
    b_spec: dict[str, Any],
    a_spec: dict[str, Any],
    a_id: str,
) -> None:
    created = client1.post("/api/v1/agents", json={"spec": b_spec})
    assert created.status_code == 200, created.text
    r1 = client1.post(
        f"/api/v1/agents/{b_id}/publish",
        json={"target_status": "staging", "change_note": "T08成员首发", "approver_comment": "同意"},
        headers=_PUB_HEADERS,
    )
    assert r1.status_code == 200 and r1.json()["published"] is True and r1.json()["version"] == 1, r1.text
    a_created = client1.post("/api/v1/agents", json={"spec": a_spec})
    assert a_created.status_code == 200 and a_created.json()["revision"] == 1 and a_created.json()["agent_id"] == a_id, a_created.text
