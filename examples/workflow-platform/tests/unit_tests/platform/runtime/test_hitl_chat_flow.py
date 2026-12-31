"""Offline end-to-end HITL chat flow tests with real create_deep_agent and side-effect counter."""

from __future__ import annotations

import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
from langchain_core.messages import ToolMessage

from workflow_platform.platform.chat_service import ChatRunConflictError
from workflow_platform.platform.model_resolver import OfflineDemoChatModel
from workflow_platform.platform.runtime_helpers import content_text
from workflow_platform.platform.store_base import ThreadBusyError
from workflow_platform.registry import ToolDefinition, default_tool_registry
from workflow_platform.server.app import create_app

TOOL_ID = "ops_pay_demo"


class _PayModel(OfflineDemoChatModel):
    pay_tool: str = TOOL_ID
    dual: bool = False
    chunk_delay: float = 0.0

    def _decide(self, messages: list[Any]) -> tuple[str, list[dict[str, Any]]]:
        tool_msgs = [m for m in messages if isinstance(m, ToolMessage)]
        if tool_msgs:
            return f"最终答复: {content_text(tool_msgs[-1].content)}", []
        if self.dual:
            return "请求两笔支付", [
                {"name": self.pay_tool, "args": {"amount": 100}, "id": "tc_pay_1"},
                {"name": self.pay_tool, "args": {"amount": 200}, "id": "tc_pay_2"},
            ]
        return "请求支付", [{"name": self.pay_tool, "args": {"amount": 100}, "id": "tc_pay_1"}]


def _register_tool(client: TestClient, calls: list[dict[str, Any]], *, tool_id: str = TOOL_ID, delay: float = 0.0) -> None:
    registry = getattr(client.app.state, "tool_registry", None)
    if registry is None:
        registry = default_tool_registry()
        client.app.state.tool_registry = registry

    def runner(inputs: dict[str, Any]) -> dict[str, Any]:
        if delay > 0:
            time.sleep(delay)
        calls.append(dict(inputs))
        return {"paid_amount": inputs.get("amount"), "seq_no": len(calls)}

    registry.register(
        ToolDefinition(
            tool_id=tool_id,
            title="演示支付工具",
            input_schema={"type": "object", "properties": {"amount": {"type": "integer"}}, "required": ["amount"]},
            output_schema={"type": "object"},
            runner=runner,
            side_effect="write",
        )
    )


def _install_model(client: TestClient, tool_id: str = TOOL_ID, *, dual: bool = False) -> None:
    ctx = client.app.state.agent_platform
    ctx.extras["chat_model_factory"] = lambda _name, t=tool_id, d=dual: _PayModel(pay_tool=t, dual=d)


def _make_agent(
    client: TestClient,
    agent_id: str,
    *,
    tool_id: str = TOOL_ID,
    interrupt_cfg: object = True,
) -> None:
    spec = {
        "agent_id": agent_id,
        "title": f"审批测试 {agent_id}",
        "model": "offline-demo",
        "system_prompt": "你是支付审批测试助手",
        "tools": [{"tool_id": tool_id, "tool_version": 1}],
        "interrupt_on": {tool_id: interrupt_cfg},
        "no_progress_threshold": 0,
        "memory_enabled": False,
    }
    resp = client.post("/api/v1/agents", json={"spec": spec})
    assert resp.status_code == 200, resp.text


def _parse_sse_text(text: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        if not block.strip() or block.startswith(":"):
            continue
        fid = ""
        event = ""
        data = ""
        for line in block.split("\n"):
            if line.startswith("id:"):
                fid = line[3:].strip()
            elif line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data += line[5:].strip()
        if event:
            frames.append({"id": int(fid) if fid.isdigit() else 0, "event": event, "data": json.loads(data) if data else {}})
    return frames


def _read_stream_until(
    client: TestClient,
    method: str,
    url: str,
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    targets: tuple[str, ...],
) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    with client.stream(method, url, json=body, headers=headers) as resp:
        if resp.status_code != 200:
            msg = f"unexpected SSE status {resp.status_code}: {resp.read()!r}"
            raise AssertionError(msg)
        cur_id, cur_event, cur_data = "", "", ""
        for raw_line in resp.iter_lines():
            line = raw_line.rstrip("\r")
            if line == "":
                if cur_event:
                    frames.append(
                        {
                            "id": int(cur_id) if cur_id.isdigit() else 0,
                            "event": cur_event,
                            "data": json.loads(cur_data) if cur_data else {},
                        }
                    )
                    cur_id, cur_event, cur_data = "", "", ""
                    if frames[-1]["event"] in targets:
                        break
                continue
            if line.startswith(":"):
                continue
            key, _, value = line.partition(":")
            if key == "id":
                cur_id = value.strip()
            elif key == "event":
                cur_event = value.strip()
            elif key == "data":
                cur_data += value.strip()
    return frames


def _start_interrupted(client: TestClient, agent_id: str) -> tuple[str, str, int, list[dict[str, Any]]]:
    created = client.post("/api/v1/agent-runtime/threads", json={"agent_id": agent_id, "use_draft": True})
    assert created.status_code == 200, created.text
    tid = str(created.json()["thread_id"])
    frames = _read_stream_until(
        client,
        "POST",
        f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
        body={"input": "执行支付工具", "request_id": f"in_{uuid4().hex}"},
        targets=("run.interrupted", "run.failed"),
    )
    assert frames and frames[-1]["event"] == "run.interrupted", frames
    last_seq = int(frames[-1]["id"])
    runs = client.get("/api/v1/agent-runtime/runs", params={"thread_id": tid}).json()["runs"]
    assert len(runs) == 1 and runs[0]["status"] == "interrupted"
    run_id = str(runs[0]["run_id"])
    approvals = client.get("/api/v1/agent-approvals", params={"run_id": run_id}).json()["approvals"]
    assert len(approvals) >= 1 and all(a["status"] == "pending" for a in approvals)
    return tid, run_id, last_seq, approvals


def _wait_status(client: TestClient, run_id: str, target: str, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    row: dict[str, Any] = {}
    while time.monotonic() < deadline:
        row = client.get(f"/api/v1/agent-runtime/runs/{run_id}").json()
        if row.get("status") == target:
            return row
        time.sleep(0.05)
    msg = f"运行 {run_id} 未在超时内达到 {target}, 当前 {row}"
    raise AssertionError(msg)


def _audit_events(client: TestClient, action: str) -> list[dict[str, Any]]:
    store = client.app.state.audit_store
    return client.portal.call(lambda: store.list_events(action=action, limit=200))


def test_approve_resume_reuses_run_seq_continues_side_effect_and_audit_once() -> None:
    calls: list[dict[str, Any]] = []
    aid = f"hitl_ap_{uuid4().hex[:8]}"
    with TestClient(create_app()) as client:
        _register_tool(client, calls)
        _install_model(client)
        _make_agent(client, aid)
        tid, run_id, last_seq, approvals = _start_interrupted(client, aid)
        assert calls == []
        lid = approvals[0]["lg_interrupt_id"]
        assert len(lid) == 32 and approvals[0]["action_summaries"][0]["name"] == TOOL_ID
        assert approvals[0]["approver_role"] == "dept_manager"
        assert approvals[0]["action_requests"][0]["args"] == {"amount": 100}

        req_id = f"res_{uuid4().hex}"
        resp = client.post(
            f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
            json={"resume_decisions": {lid: [{"type": "approve"}]}, "request_id": req_id},
            headers={"Last-Event-ID": str(last_seq)},
        )
        assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/event-stream")
        frames = _parse_sse_text(resp.text)
        assert frames[-1]["event"] == "run.completed", resp.text[-1000:]
        assert [f["id"] for f in frames] == list(range(last_seq + 1, last_seq + len(frames) + 1))
        assert "run.started" not in [f["event"] for f in frames]
        assert calls == [{"amount": 100}]
        assert "100" in str(frames[-1]["data"]["output_summary_redacted"])

        row = client.get(f"/api/v1/agent-runtime/runs/{run_id}").json()
        assert row["status"] == "succeeded"
        all_runs = client.get("/api/v1/agent-runtime/runs", params={"thread_id": tid}).json()["runs"]
        assert [r["run_id"] for r in all_runs] == [run_id]

        stored = client.get(f"/api/v1/agent-approvals/{lid}").json()
        assert stored["status"] == "approved"
        assert stored["decisions"] == [{"type": "approve"}]
        assert stored["resolved_by"]

        audits = [a for a in _audit_events(client, "approval.resume") if a["target_id"] == run_id]
        assert len(audits) == 1
        detail = audits[0]["detail"]
        assert detail["request_id"] == req_id and detail["decision"] == "approve"
        assert audits[0]["actor_id"] and audits[0]["ts"]


def test_facade_same_request_id_twice_is_idempotent_and_single_audit() -> None:
    calls: list[dict[str, Any]] = []
    aid = f"hitl_idem_{uuid4().hex[:8]}"
    with TestClient(create_app()) as client:
        _register_tool(client, calls)
        _install_model(client)
        _make_agent(client, aid)
        tid, run_id, _last_seq, approvals = _start_interrupted(client, aid)
        lid = approvals[0]["lg_interrupt_id"]
        rid = f"fac_{uuid4().hex}"
        body = {"request_id": rid, "decisions": [{"type": "approve"}]}
        r1 = client.post(f"/api/v1/agent-approvals/{lid}/decision", json=body)
        assert r1.status_code == 200 and r1.json()["idempotent"] is False
        assert r1.json()["run_id"] == run_id and r1.json()["request_id"] == rid
        r2 = client.post(f"/api/v1/agent-approvals/{lid}/decision", json=body)
        assert r2.status_code == 200 and r2.json()["idempotent"] is True
        _wait_status(client, run_id, "succeeded")
        assert calls == [{"amount": 100}]
        assert len([a for a in _audit_events(client, "approval.resume") if a["target_id"] == run_id]) == 1
        assert tid


def test_concurrent_two_request_ids_only_one_resumes() -> None:
    calls: list[dict[str, Any]] = []
    aid = f"hitl_race_{uuid4().hex[:8]}"
    with TestClient(create_app()) as client:
        _register_tool(client, calls)
        _install_model(client)
        _make_agent(client, aid)
        tid, run_id, _last_seq, approvals = _start_interrupted(client, aid)
        lid = approvals[0]["lg_interrupt_id"]
        service = client.app.state.agent_platform.chat_service

        async def _race() -> list[Any]:
            return await asyncio.gather(
                service.resume_run(
                    thread_id=tid,
                    resume_decisions={lid: [{"type": "approve"}]},
                    request_id=f"race_a_{uuid4().hex}",
                    user_id="u_a",
                ),
                service.resume_run(
                    thread_id=tid,
                    resume_decisions={lid: [{"type": "approve"}]},
                    request_id=f"race_b_{uuid4().hex}",
                    user_id="u_b",
                ),
                return_exceptions=True,
            )

        results = client.portal.call(_race)
        winners = [r for r in results if isinstance(r, dict) and r.get("idempotent") is False]
        losers = [r for r in results if isinstance(r, (ChatRunConflictError, ThreadBusyError))]
        assert len(winners) == 1 and len(losers) == 1, results
        _wait_status(client, run_id, "succeeded")
        assert calls == [{"amount": 100}]
        assert len([a for a in _audit_events(client, "approval.resume") if a["target_id"] == run_id]) == 1


def test_concurrent_http_facade_decisions_one_200_one_409() -> None:
    calls: list[dict[str, Any]] = []
    aid = f"hitl_httprace_{uuid4().hex[:8]}"
    with TestClient(create_app()) as client:
        _register_tool(client, calls)
        _install_model(client)
        _make_agent(client, aid)
        tid, run_id, _last_seq, approvals = _start_interrupted(client, aid)
        lid = approvals[0]["lg_interrupt_id"]
        url = f"/api/v1/agent-approvals/{lid}/decision"

        def _send(tag: str) -> int:
            resp = client.post(url, json={"request_id": f"{tag}_{uuid4().hex}", "decisions": [{"type": "approve"}]})
            return resp.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = sorted(pool.map(_send, ["t1", "t2"]))
        assert codes == [200, 409], codes
        _wait_status(client, run_id, "succeeded")
        assert calls == [{"amount": 100}] and tid


def test_running_resume_blocks_new_chat_with_409_thread_busy() -> None:
    calls: list[dict[str, Any]] = []
    aid = f"hitl_busy_{uuid4().hex[:8]}"
    with TestClient(create_app()) as client:
        _register_tool(client, calls, delay=0.4)
        _install_model(client)
        _make_agent(client, aid)
        tid, run_id, _last_seq, approvals = _start_interrupted(client, aid)
        lid = approvals[0]["lg_interrupt_id"]
        r = client.post(f"/api/v1/agent-approvals/{lid}/decision", json={"decisions": [{"type": "approve"}]})
        assert r.status_code == 200
        busy = client.post(
            f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
            json={"input": "再来一笔", "request_id": f"busy_{uuid4().hex}"},
        )
        assert busy.status_code == 409
        detail = busy.json()["detail"]
        assert isinstance(detail, dict) and detail.get("code") == "thread_busy"
        _wait_status(client, run_id, "succeeded")
        assert len(calls) == 1


def test_four_decision_types_end_to_end_behavior() -> None:
    aid = f"hitl_types_{uuid4().hex[:8]}"
    with TestClient(create_app()) as client:
        calls: list[dict[str, Any]] = []
        _register_tool(client, calls)
        _install_model(client)
        _make_agent(client, aid)

        # 1) approve -> tool executes with original args.
        tid1, run1, _s1, ap1 = _start_interrupted(client, aid)
        client.post(f"/api/v1/agent-approvals/{ap1[0]['lg_interrupt_id']}/decision", json={"decisions": [{"type": "approve"}]})
        _wait_status(client, run1, "succeeded")
        assert [c["amount"] for c in calls] == [100]

        # 2) edit -> modified args really reach tool.
        calls.clear()
        tid2, run2, _s2, ap2 = _start_interrupted(client, aid)
        edit_dec = {"type": "edit", "edited_action": {"name": TOOL_ID, "args": {"amount": 999}}}
        r_edit = client.post(f"/api/v1/agent-approvals/{ap2[0]['lg_interrupt_id']}/decision", json={"decisions": [edit_dec]})
        assert r_edit.status_code == 200, r_edit.text
        _wait_status(client, run2, "succeeded")
        assert calls == [{"amount": 999}]
        assert client.get(f"/api/v1/agent-approvals/{ap2[0]['lg_interrupt_id']}").json()["status"] == "approved"
        st2 = client.get(f"/api/v1/agent-runtime/threads/{tid2}/state").json()
        assert "999" in str(st2["messages"])

        # 3) reject -> tool NOT executed, model sees rejection reason and answers.
        calls.clear()
        tid3, run3, _s3, ap3 = _start_interrupted(client, aid)
        rej = [{"type": "reject", "message": "预算超标拒绝"}]
        r_rej = client.post(f"/api/v1/agent-approvals/{ap3[0]['lg_interrupt_id']}/decision", json={"decisions": rej})
        assert r_rej.status_code == 200
        _wait_status(client, run3, "succeeded")
        assert calls == []
        assert client.get(f"/api/v1/agent-approvals/{ap3[0]['lg_interrupt_id']}").json()["status"] == "rejected"
        st3 = client.get(f"/api/v1/agent-runtime/threads/{tid3}/state").json()
        assert any("预算超标拒绝" in str(m.get("content")) for m in st3["messages"])

        # 4) respond -> tool skipped, human text handed to model and continued.
        calls.clear()
        tid4, run4, _s4, ap4 = _start_interrupted(client, aid)
        resp_dec = [{"type": "respond", "message": "已线下转账完成"}]
        r_resp = client.post(f"/api/v1/agent-approvals/{ap4[0]['lg_interrupt_id']}/decision", json={"decisions": resp_dec})
        assert r_resp.status_code == 200
        _wait_status(client, run4, "succeeded")
        assert calls == []
        assert client.get(f"/api/v1/agent-approvals/{ap4[0]['lg_interrupt_id']}").json()["status"] == "resolved"
        st4 = client.get(f"/api/v1/agent-runtime/threads/{tid4}/state").json()
        assert any("已线下转账完成" in str(m.get("content")) for m in st4["messages"])
        assert tid1 and tid3


def test_allowed_decisions_violation_422_does_not_consume_interrupt() -> None:
    calls: list[dict[str, Any]] = []
    aid = f"hitl_allow_{uuid4().hex[:8]}"
    with TestClient(create_app()) as client:
        _register_tool(client, calls)
        _install_model(client)
        _make_agent(client, aid, interrupt_cfg={"allowed_decisions": ["approve"]})
        tid, run_id, last_seq, approvals = _start_interrupted(client, aid)
        lid = approvals[0]["lg_interrupt_id"]

        bad = client.post(
            f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
            json={"resume_decisions": {lid: [{"type": "reject", "message": "no"}]}, "request_id": f"b_{uuid4().hex}"},
        )
        assert bad.status_code == 422 and isinstance(bad.json()["detail"], str) and "允许" in bad.json()["detail"]
        bad_edit = client.post(
            f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
            json={
                "resume_decisions": {lid: [{"type": "edit", "edited_action": {"name": TOOL_ID, "args": {"amount": 5}}}]},
                "request_id": f"b2_{uuid4().hex}",
            },
        )
        assert bad_edit.status_code == 422

        extra = client.post(
            f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
            json={
                "resume_decisions": {lid: [{"type": "approve"}], "f" * 32: [{"type": "approve"}]},
                "request_id": f"b3_{uuid4().hex}",
            },
        )
        assert extra.status_code in (404, 422)

        row = client.get(f"/api/v1/agent-runtime/runs/{run_id}").json()
        assert row["status"] == "interrupted"
        assert client.get(f"/api/v1/agent-approvals/{lid}").json()["status"] == "pending"
        assert calls == []
        assert last_seq > 0

        ok = client.post(f"/api/v1/agent-approvals/{lid}/decision", json={"decisions": [{"type": "approve"}]})
        assert ok.status_code == 200
        _wait_status(client, run_id, "succeeded")
        assert calls == [{"amount": 100}]


def test_stream_resume_validation_and_not_found_mappings() -> None:
    aid = f"hitl_val_{uuid4().hex[:8]}"
    with TestClient(create_app()) as client:
        _register_tool(client, [])
        _make_agent(client, aid)
        tid = client.post("/api/v1/agent-runtime/threads", json={"agent_id": aid}).json()["thread_id"]
        url = f"/api/v1/agent-runtime/threads/{tid}/runs/stream"
        assert client.post(url, json={"request_id": "r1"}).status_code == 400
        assert client.post(url, json={"input": "hi", "resume_decisions": {"x": [{"type": "approve"}]}, "request_id": "r2"}).status_code == 400
        assert client.post(url, json={"resume_decisions": {"x": [{"type": "approve"}]}}).status_code == 400
        missing_run = client.post(url, json={"resume_decisions": {"f" * 32: [{"type": "approve"}]}, "request_id": "r3"})
        assert missing_run.status_code == 404
        assert client.post("/api/v1/agent-approvals/nonexistent_id/decision", json={"decisions": [{"type": "approve"}]}).status_code == 404
        assert client.get("/api/v1/agent-approvals/nonexistent_id").status_code == 404
