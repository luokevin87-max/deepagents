"""Live Postgres HITL resume persistence, idempotency, concurrency, and lease tests."""

from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import datetime
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import ToolMessage

from workflow_platform.platform import chat_store
from workflow_platform.platform.model_resolver import OfflineDemoChatModel
from workflow_platform.registry import ToolDefinition
from workflow_platform.server.app import PlatformSettings, create_app

DSN = os.environ.get("WORKFLOW_PLATFORM_TEST_PG_DSN", "")
TOOL_ID = "ops_pay_pg"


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


class _PGModel(OfflineDemoChatModel):
    chunk_delay: float = 0.0
    tool_name: str = TOOL_ID

    def _decide(self, messages: list[Any]) -> tuple[str, list[dict[str, Any]]]:
        tms = [m for m in messages if isinstance(m, ToolMessage)]
        if tms:
            return f"PG最终答复: {tms[-1].content}", []
        return "请求支付", [{"name": self.tool_name, "args": {"amount": 55}, "id": "tc_pg_1"}]


def _settings() -> PlatformSettings:
    return PlatformSettings(checkpointer_mode="postgres", database_url=DSN, single_instance_lock=False)


def _bind_app(client: TestClient, calls: list[dict[str, Any]], *, tool_id: str = TOOL_ID, delay: float = 0.0) -> None:
    registry = getattr(client.app.state, "tool_registry", None)
    if registry is None:
        from workflow_platform.registry import default_tool_registry  # noqa: PLC0415

        registry = default_tool_registry()
        client.app.state.tool_registry = registry

    def runner(inputs: dict[str, Any]) -> dict[str, Any]:
        if delay > 0:
            time.sleep(delay)
        calls.append(dict(inputs))
        return {"amount": inputs.get("amount"), "count": len(calls)}

    registry.register(
        ToolDefinition(
            tool_id=tool_id,
            title="PG支付测试",
            input_schema={"type": "object", "properties": {"amount": {"type": "integer"}}, "required": ["amount"]},
            output_schema={"type": "object"},
            runner=runner,
            side_effect="write",
        )
    )
    ctx = client.app.state.agent_platform
    ctx.extras["chat_model_factory"] = lambda _n, t=tool_id: _PGModel(tool_name=t)


def _create_agent_and_thread(client: TestClient, agent_id: str, tool_id: str = TOOL_ID) -> str:
    spec = {
        "agent_id": agent_id,
        "title": "PG审批测试",
        "model": "offline-demo",
        "system_prompt": "PG审批",
        "tools": [{"tool_id": tool_id, "tool_version": 1}],
        "interrupt_on": {tool_id: True},
        "no_progress_threshold": 0,
        "memory_enabled": False,
    }
    r = client.post("/api/v1/agents", json={"spec": spec})
    assert r.status_code == 200, r.text
    th = client.post("/api/v1/agent-runtime/threads", json={"agent_id": agent_id, "use_draft": True})
    assert th.status_code == 200, th.text
    return str(th.json()["thread_id"])


def _run_until_interrupted(client: TestClient, thread_id: str) -> tuple[str, str]:
    with client.stream(
        "POST",
        f"/api/v1/agent-runtime/threads/{thread_id}/runs/stream",
        json={"input": "执行支付", "request_id": f"pg_in_{uuid4().hex}"},
    ) as resp:
        assert resp.status_code == 200, resp.read()
        saw = False
        for line in resp.iter_lines():
            if line == "event: run.interrupted":
                saw = True
            elif saw and line == "":
                break
        assert saw
    runs = client.get("/api/v1/agent-runtime/runs", params={"thread_id": thread_id}).json()["runs"]
    run_id = str(runs[0]["run_id"])
    rows = client.get("/api/v1/agent-approvals", params={"run_id": run_id}).json()["approvals"]
    assert len(rows) == 1 and rows[0]["status"] == "pending"
    return run_id, str(rows[0]["lg_interrupt_id"])


def _wait_status(client: TestClient, run_id: str, expected: str, timeout: float = 12.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    row: dict[str, Any] = {}
    while time.monotonic() < deadline:
        row = client.get(f"/api/v1/agent-runtime/runs/{run_id}").json()
        if row.get("status") == expected:
            return row
        time.sleep(0.05)
    msg = f"PG 运行 {run_id} 未到 {expected}: {row}"
    raise AssertionError(msg)


def _cleanup(agent_ids: list[str], thread_ids: list[str]) -> None:
    if not DSN or (not agent_ids and not thread_ids):
        return
    with psycopg.connect(DSN, autocommit=True, connect_timeout=5) as conn:
        stmts = [
            ("DELETE FROM agent_chat_events WHERE thread_id = ANY(%s)", (thread_ids,)),
            ("DELETE FROM agent_run_requests WHERE thread_id = ANY(%s)", (thread_ids,)),
            ("DELETE FROM agent_approvals WHERE agent_id = ANY(%s)", (agent_ids,)),
            ("DELETE FROM agent_chat_runs WHERE agent_id = ANY(%s)", (agent_ids,)),
            ("DELETE FROM agent_threads WHERE agent_id = ANY(%s)", (agent_ids,)),
            ("DELETE FROM agent_drafts WHERE agent_id = ANY(%s)", (agent_ids,)),
            ("DELETE FROM checkpoint_writes WHERE thread_id = ANY(%s)", (thread_ids,)),
            ("DELETE FROM checkpoint_blobs WHERE thread_id = ANY(%s)", (thread_ids,)),
            ("DELETE FROM checkpoints WHERE thread_id = ANY(%s)", (thread_ids,)),
        ]
        for sql, params in stmts:
            with suppress(psycopg.Error):
                conn.execute(sql, params)


def _query_event_rows(run_id: str) -> list[tuple[int, str]]:
    with psycopg.connect(DSN, connect_timeout=5) as conn:
        rows = conn.execute("SELECT seq, type FROM agent_chat_events WHERE run_id=%s ORDER BY seq ASC", (run_id,)).fetchall()
        return [(int(r[0]), str(r[1])) for r in rows]


def test_pg_approve_side_effect_zero_to_one_and_persistent_seq() -> None:
    aid = f"pgt05_a_{uuid4().hex[:8]}"
    calls: list[dict[str, Any]] = []
    tid = ""
    try:
        with TestClient(create_app(settings=_settings())) as client:
            _bind_app(client, calls)
            tid = _create_agent_and_thread(client, aid)
            run_id, lid = _run_until_interrupted(client, tid)
            assert calls == []
            before = _query_event_rows(run_id)
            assert before and [seq for seq, _ in before] == list(range(1, len(before) + 1))
            assert "run.interrupted" in [t for _, t in before]

            req_id = f"pgt05_req_{uuid4().hex[:10]}"
            r1 = client.post(f"/api/v1/agent-approvals/{lid}/decision", json={"request_id": req_id, "decisions": [{"type": "approve"}]})
            assert r1.status_code == 200 and r1.json()["idempotent"] is False
            r2 = client.post(f"/api/v1/agent-approvals/{lid}/decision", json={"request_id": req_id, "decisions": [{"type": "approve"}]})
            assert r2.status_code == 200 and r2.json()["idempotent"] is True

            _wait_status(client, run_id, "succeeded")
            assert calls == [{"amount": 55}]
            after = _query_event_rows(run_id)
            assert [seq for seq, _ in after] == list(range(1, len(after) + 1))
            assert [t for _, t in after].count("run.completed") == 1
            assert [t for _, t in after].count("tool.finished") == 1
            assert len(after) > len(before)

        # Reopen with a fresh instance: persisted PG events and run state are readable without loss.
        with TestClient(create_app(settings=_settings())) as client2:
            row = client2.get(f"/api/v1/agent-runtime/runs/{run_id}").json()
            assert row["status"] == "succeeded" and row["total_tokens"] > 0
            ev = client2.get(f"/api/v1/agent-runtime/runs/{run_id}/events", params={"after_seq": 0}).json()["events"]
            assert len(ev) == len(after)
            runs = client2.get("/api/v1/agent-runtime/runs", params={"thread_id": tid}).json()["runs"]
            assert [r["run_id"] for r in runs] == [run_id]
    finally:
        with psycopg.connect(DSN, connect_timeout=5) as conn:
            tids = [str(r[0]) for r in conn.execute("SELECT thread_id FROM agent_threads WHERE agent_id=%s", (aid,)).fetchall()]
        _cleanup([aid], list({*tids, *([tid] if tid else [])}))


def test_pg_concurrent_distinct_request_ids_only_one_tool_execution() -> None:
    aid = f"pgt05_c_{uuid4().hex[:8]}"
    calls: list[dict[str, Any]] = []
    tids: list[str] = []
    try:
        with TestClient(create_app(settings=_settings())) as client:
            _bind_app(client, calls)
            tid = _create_agent_and_thread(client, aid)
            tids.append(tid)
            run_id, lid = _run_until_interrupted(client, tid)
            url = f"/api/v1/agent-approvals/{lid}/decision"

            def _post(tag: str) -> tuple[int, bool]:
                resp = client.post(url, json={"request_id": f"pgt05_{tag}_{uuid4().hex[:8]}", "decisions": [{"type": "approve"}]})
                if resp.status_code == 200:
                    return resp.status_code, bool(resp.json().get("idempotent"))
                return resp.status_code, False

            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(_post, ["a", "b"]))
            non_idem_success = [o for o in outcomes if o[0] == 200 and o[1] is False]
            assert len(non_idem_success) == 1, outcomes
            assert all(code in (200, 409) for code, _ in outcomes)
            _wait_status(client, run_id, "succeeded")
            assert calls == [{"amount": 55}]
            rows = client.get("/api/v1/agent-approvals", params={"status": "all", "run_id": run_id}).json()["approvals"]
            assert len(rows) == 1 and rows[0]["status"] == "approved"
    finally:
        with psycopg.connect(DSN, connect_timeout=5) as conn:
            tids = list({*tids, *[str(r[0]) for r in conn.execute("SELECT thread_id FROM agent_threads WHERE agent_id=%s", (aid,)).fetchall()]})
        _cleanup([aid], tids)


def test_pg_running_resume_rejects_new_chat_409_thread_busy() -> None:
    aid = f"pgt05_b_{uuid4().hex[:8]}"
    calls: list[dict[str, Any]] = []
    tids: list[str] = []
    try:
        with TestClient(create_app(settings=_settings())) as client:
            _bind_app(client, calls, delay=0.4)
            tid = _create_agent_and_thread(client, aid)
            tids.append(tid)
            run_id, lid = _run_until_interrupted(client, tid)
            r = client.post(f"/api/v1/agent-approvals/{lid}/decision", json={"decisions": [{"type": "approve"}]})
            assert r.status_code == 200
            busy = client.post(
                f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
                json={"input": "并发新对话", "request_id": f"pgt05_busy_{uuid4().hex[:8]}"},
            )
            assert busy.status_code == 409
            detail = busy.json()["detail"]
            assert isinstance(detail, dict) and detail.get("code") == "thread_busy"
            _wait_status(client, run_id, "succeeded")
            assert calls == [{"amount": 55}]
    finally:
        _cleanup([aid], tids)


def test_pg_cancel_interrupted_voids_todos_and_rejects_resume() -> None:
    aid = f"pgt05_x_{uuid4().hex[:8]}"
    calls: list[dict[str, Any]] = []
    tids: list[str] = []
    try:
        with TestClient(create_app(settings=_settings())) as client:
            _bind_app(client, calls)
            tid = _create_agent_and_thread(client, aid)
            tids.append(tid)
            run_id, lid = _run_until_interrupted(client, tid)
            r = client.post(f"/api/v1/agent-runtime/runs/{run_id}/cancel")
            assert r.status_code == 200
            with psycopg.connect(DSN, connect_timeout=5) as conn:
                statuses = [row[0] for row in conn.execute("SELECT status FROM agent_approvals WHERE run_id=%s", (run_id,)).fetchall()]
            assert statuses and all(s == "cancelled" for s in statuses)
            retry = client.post(f"/api/v1/agent-approvals/{lid}/decision", json={"decisions": [{"type": "approve"}]})
            assert retry.status_code in (404, 409)
            assert calls == []
    finally:
        _cleanup([aid], tids)


class _SubAgentPGModel(OfflineDemoChatModel):
    chunk_delay: float = 0.0

    def _decide(self, messages: list[Any]) -> tuple[str, list[dict[str, Any]]]:
        tms = [m for m in messages if isinstance(m, ToolMessage)]
        sys_txt = str(getattr(messages[0], "content", "")) if messages else ""
        if "财务子代理" in sys_txt or "法务子代理" in sys_txt:
            tag = "fin" if "财务子代理" in sys_txt else "legal"
            tool_name = "pg_sub_pay_fin" if tag == "fin" else "pg_sub_pay_legal"
            if any(m.name == tool_name for m in tms):
                return f"子代理完成 {tag}", []
            return "子代理请求工具", [{"name": tool_name, "args": {"amount": 11}, "id": f"tc_{tag}"}]
        task_tms = [m for m in tms if m.name == "task"]
        if task_tms:
            return f"主代理汇总完成 ({len(task_tms)} 子任务)", []
        return "并行委派两个子代理", [
            {"name": "task", "args": {"subagent_type": "fin_sub", "description": "财务子代理执行"}, "id": "task_1"},
            {"name": "task", "args": {"subagent_type": "legal_sub", "description": "法务子代理执行"}, "id": "task_2"},
        ]


def test_pg_multi_subagent_lid_partial_rejected_then_all_resumed_once() -> None:
    aid = f"pgt05_sub_{uuid4().hex[:8]}"
    tids: list[str] = []
    calls: list[dict[str, Any]] = []
    try:
        with TestClient(create_app(settings=_settings())) as client:
            registry = getattr(client.app.state, "tool_registry", None)
            for tool_id in ("pg_sub_pay_fin", "pg_sub_pay_legal"):

                def runner(inputs: dict[str, Any], _t: str = tool_id) -> dict[str, Any]:
                    calls.append({"tool": _t, **inputs})
                    return {"ok": inputs.get("amount")}

                registry.register(
                    ToolDefinition(
                        tool_id=tool_id,
                        title=tool_id,
                        input_schema={"type": "object", "properties": {"amount": {"type": "integer"}}, "required": ["amount"]},
                        output_schema={"type": "object"},
                        runner=runner,
                        side_effect="write",
                    )
                )
            client.app.state.agent_platform.extras["chat_model_factory"] = lambda _n: _SubAgentPGModel()
            spec = {
                "agent_id": aid,
                "title": "PG子代理审批",
                "model": "offline-demo",
                "system_prompt": "主代理",
                "tools": [{"tool_id": "pg_sub_pay_fin", "tool_version": 1}],
                "subagents": [
                    {
                        "name": "fin_sub",
                        "description": "财务子代理",
                        "system_prompt": "财务子代理 你是财务子代理",
                        "tools": [{"tool_id": "pg_sub_pay_fin", "tool_version": 1}],
                        "interrupt_on": {"pg_sub_pay_fin": True},
                        "mode": "isolated",
                    },
                    {
                        "name": "legal_sub",
                        "description": "法务子代理",
                        "system_prompt": "法务子代理 你是法务子代理",
                        "tools": [{"tool_id": "pg_sub_pay_legal", "tool_version": 1}],
                        "interrupt_on": {"pg_sub_pay_legal": True},
                        "mode": "isolated",
                    },
                ],
                "no_progress_threshold": 0,
                "memory_enabled": False,
            }
            r = client.post("/api/v1/agents", json={"spec": spec})
            assert r.status_code == 200, r.text
            th = client.post("/api/v1/agent-runtime/threads", json={"agent_id": aid, "use_draft": True}).json()
            tid = str(th["thread_id"])
            tids.append(tid)
            with client.stream(
                "POST",
                f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
                json={"input": "委派支付", "request_id": f"pgt05_sub_in_{uuid4().hex[:8]}"},
            ) as resp:
                assert resp.status_code == 200
                hit = False
                for line in resp.iter_lines():
                    if line == "event: run.interrupted":
                        hit = True
                    elif hit and line == "":
                        break
                assert hit
            run_id = str(client.get("/api/v1/agent-runtime/runs", params={"thread_id": tid}).json()["runs"][0]["run_id"])
            rows = client.get("/api/v1/agent-approvals", params={"run_id": run_id}).json()["approvals"]
            assert len(rows) == 2 and len({r["lg_interrupt_id"] for r in rows}) == 2, rows
            assert calls == []
            lid1, lid2 = sorted(str(r["lg_interrupt_id"]) for r in rows)

            part = client.post(
                f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
                json={"resume_decisions": {lid1: [{"type": "approve"}]}, "request_id": f"pgt05_part_{uuid4().hex[:8]}"},
            )
            assert part.status_code in (409, 422)
            part_facade = client.post(f"/api/v1/agent-approvals/{lid1}/decision", json={"decisions": [{"type": "approve"}]})
            assert part_facade.status_code == 409
            assert client.get(f"/api/v1/agent-runtime/runs/{run_id}").json()["status"] == "interrupted"
            assert calls == []
            with psycopg.connect(DSN, connect_timeout=5) as conn:
                statuses = sorted(row[0] for row in conn.execute("SELECT status FROM agent_approvals WHERE run_id=%s", (run_id,)).fetchall())
            assert statuses == ["pending", "pending"]

            ok = client.post(
                f"/api/v1/agent-approvals/{lid1}/decision",
                json={
                    "request_id": f"pgt05_all_{uuid4().hex[:8]}",
                    "decisions": [{"type": "approve"}],
                    "other_decisions": {lid2: [{"type": "approve"}]},
                },
            )
            assert ok.status_code == 200, ok.text
            _wait_status(client, run_id, "succeeded")
            sorted_tools = sorted(str(c["tool"]) for c in calls)
            assert sorted_tools == ["pg_sub_pay_fin", "pg_sub_pay_legal"], calls
            runs_after = client.get("/api/v1/agent-runtime/runs", params={"thread_id": tid}).json()["runs"]
            assert len(runs_after) == 1 and runs_after[0]["run_id"] == run_id
            rows_after = client.get("/api/v1/agent-approvals", params={"status": "all", "run_id": run_id}).json()["approvals"]
            assert all(r["status"] == "approved" for r in rows_after) and len(rows_after) == 2
    finally:
        _cleanup([aid], tids)


def test_pg_active_lease_renewal_extends_lease_until_and_survives_reaper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_store, "_RESUME_LEASE_SECONDS", 1.2)
    aid = f"pgt05_ren_{uuid4().hex[:8]}"
    tids: list[str] = []
    calls: list[dict[str, Any]] = []
    try:
        with TestClient(create_app(settings=_settings())) as client:
            _bind_app(client, calls, delay=2.8)
            tid = _create_agent_and_thread(client, aid)
            tids.append(tid)
            run_id, lid = _run_until_interrupted(client, tid)
            ctx = client.app.state.agent_platform
            r = client.post(f"/api/v1/agent-approvals/{lid}/decision", json={"decisions": [{"type": "approve"}]})
            assert r.status_code == 200
            initial_lease = datetime.fromisoformat(str(client.get(f"/api/v1/agent-approvals/{lid}").json()["lease_until"]))
            time.sleep(1.7)
            mid_row = client.get(f"/api/v1/agent-approvals/{lid}").json()
            assert mid_row["status"] == "resuming"
            assert datetime.fromisoformat(str(mid_row["lease_until"])) > initial_lease
            reaped = client.portal.call(ctx.relational.reap_expired_agent_approval_leases)
            assert reaped == 0
            assert client.get(f"/api/v1/agent-runtime/runs/{run_id}").json()["status"] == "running"
            _wait_status(client, run_id, "succeeded")
            assert calls == [{"amount": 55}]
            assert client.get(f"/api/v1/agent-approvals/{lid}").json()["status"] == "approved"
    finally:
        _cleanup([aid], tids)
