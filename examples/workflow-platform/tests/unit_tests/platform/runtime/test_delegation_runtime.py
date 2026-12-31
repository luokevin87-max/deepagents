"""End-to-end scripted model delegation, shared budget merge/ceiling, and stream decoder tests."""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, ToolMessage
from pydantic import Field

from workflow_platform.platform.model_resolver import OfflineDemoChatModel
from workflow_platform.platform.stream_decoder import RunStreamDecoder
from workflow_platform.server.app import create_app

TOOL_T1 = {"tool_id": "contract_risk_check", "tool_version": 1}
TOOL_T2 = {"tool_id": "expense_policy_check", "tool_version": 1}
BUILTIN_NAMES = frozenset({"write_file", "read_file", "edit_file", "delete", "ls", "glob", "grep", "write_todos", "task", "execute"})


class DelegationScriptModel(OfflineDemoChatModel):
    """Role-driven deterministic offline model with optional shared observation log."""

    observations: list[dict[str, Any]] = Field(default_factory=list)

    def _tool_names(self) -> list[str]:
        names: list[str] = []
        for item in self.bound_tools:
            fn = item.get("function") if isinstance(item.get("function"), dict) else item
            if isinstance(fn, dict) and isinstance(fn.get("name"), str):
                names.append(str(fn["name"]))
        return names

    def _decide(self, messages: list[BaseMessage]) -> tuple[str, list[dict[str, Any]]]:
        last = messages[-1] if messages else None
        self.observations.append(
            {
                "model": self.model_name,
                "roles": [type(m).__name__ for m in messages],
                "human_texts": [str(m.content) for m in messages if type(m).__name__ == "HumanMessage"],
                "tool_msg_names": [str(m.name) for m in messages if isinstance(m, ToolMessage)],
                "business_tools": sorted(n for n in self._tool_names() if n not in BUILTIN_NAMES),
            }
        )
        cid = f"call_{uuid4().hex[:10]}"
        if self.model_name == "script-member":
            if isinstance(last, ToolMessage):
                return "成员A结论: 核验完成", []
            return "成员A调用专属工具", [{"name": "contract_risk_check", "args": {"contract_no": "HT-1", "amount": 100}, "id": cid}]
        if self.model_name == "script-ctrl":
            return "主管未委派直接答复", []
        if isinstance(last, ToolMessage) and last.name == "task":
            return f"主管汇总: {last.content}", []
        return "主管派发子任务", [{"name": "task", "args": {"subagent_type": "researcher", "description": "处理子任务"}, "id": cid}]


def _sse_frames(raw: str) -> list[tuple[str, dict[str, Any]]]:
    frames: list[tuple[str, dict[str, Any]]] = []
    for block in raw.replace("\r\n", "\n").split("\n\n"):
        event_name = ""
        data_obj: dict[str, Any] = {}
        for line in block.splitlines():
            if line.startswith("event: "):
                event_name = line[7:].strip()
            elif line.startswith("data: "):
                parsed = json.loads(line[6:])
                if isinstance(parsed, dict):
                    data_obj = parsed
        if event_name:
            frames.append((event_name, data_obj))
    return frames


def test_decoder_maps_real_member_names_and_closes_failed_status() -> None:
    dec = RunStreamDecoder()
    ns = ("tools:11112222-3333-4444-5555-666677778888",)
    ev1 = dec.feed(ns, "messages", (_chunk(), {"lc_agent_name": "researcher"}))
    assert ev1[0][0] == "subagent.started" and ev1[0][1]["name"] == "researcher"
    assert ev1[1][0] == "message.delta" and ev1[1][1]["agent_name"] == "researcher" and ev1[1][1]["role"] == "subagent"

    # Fallback then real name upgrade keeps one subagent span and consistent names.
    dec2 = RunStreamDecoder()
    ns2 = ("tools:uuid-child-2",)
    dec2.feed(ns2, "updates", {"model": {"messages": [_msg()]}})
    ev_delta = dec2.feed(ns2, "messages", (_chunk(), {"lc_agent_name": "analyst_x"}))
    deltas = [d for t, d in ev_delta if t == "message.delta"]
    assert deltas and deltas[0]["agent_name"] == "analyst_x"
    finished = dec2.finish_subagents(status="failed")
    assert finished and all(d["status"] == "failed" for _t, d in finished)
    assert any(d["name"] == "analyst_x" for _t, d in finished)


def _chunk() -> AIMessageChunk:
    return AIMessageChunk(content="成员片段", id=f"m-{uuid4().hex[:8]}")


def _msg() -> AIMessage:
    return AIMessage(content="成员片段", id=f"m-{uuid4().hex[:8]}")


def _post_run(client: TestClient, tid: str, input_text: str, tag: str) -> str:
    resp = client.post(f"/api/v1/agent-runtime/threads/{tid}/runs/stream", json={"input": input_text, "request_id": f"{tag}-{uuid4().hex}"})
    assert resp.status_code == 200
    return resp.text


def _register_model_client(client: TestClient, obs: list[dict[str, Any]]) -> None:
    def _make_model(name: str) -> OfflineDemoChatModel:
        m = DelegationScriptModel(model_name=name, chunk_delay=0)
        object.__setattr__(m, "observations", obs)
        return m

    client.app.state.agent_platform.extras["chat_model_factory"] = _make_model


def _member_cfg() -> dict[str, Any]:
    return {
        "name": "researcher",
        "description": "合同研究员",
        "system_prompt": "成员专属提示词",
        "model": "script-member",
        "tools": [TOOL_T1],
        "skills": [],
    }


def _sup_cfg(agent_id: str) -> dict[str, Any]:
    return {
        "agent_id": agent_id,
        "title": "委派主管",
        "model": "script-sup",
        "system_prompt": "主管提示词",
        "tools": [TOOL_T1, TOOL_T2],
        "subagents": [_member_cfg()],
        "memory_enabled": False,
        "no_progress_threshold": 0,
    }


def _create_and_thread(client: TestClient, spec: dict[str, Any]) -> str:
    assert client.post("/api/v1/agents", json={"spec": spec}).status_code == 200
    resp = client.post("/api/v1/agent-runtime/threads", json={"agent_id": spec["agent_id"], "use_draft": True})
    return str(resp.json()["thread_id"])


def _assert_delegation_frames(frames: list[tuple[str, dict[str, Any]]]) -> None:
    types = [t for t, _ in frames]
    assert "run.completed" in types and "run.failed" not in types
    starts = [d for t, d in frames if t == "subagent.started"]
    finishes = [d for t, d in frames if t == "subagent.finished"]
    assert len(starts) == 1 and starts[0]["name"] == "researcher" and starts[0]["subagent_id"].startswith("tools:")
    assert len(finishes) == 1 and finishes[0]["name"] == "researcher" and finishes[0]["status"] == "succeeded"
    assert isinstance(finishes[0]["duration_ms"], (int, float))

    sub_deltas = [d for t, d in frames if t == "message.delta" and d.get("role") == "subagent"]
    assert sub_deltas and all(d["agent_name"] == "researcher" for d in sub_deltas)
    sub_completed = [d for t, d in frames if t == "message.completed" and d.get("role") == "subagent"]
    assert any(d["agent_name"] == "researcher" and "成员A结论: 核验完成" in d["text"] for d in sub_completed)
    main_completed = [d for t, d in frames if t == "message.completed" and d.get("role") == "main"]
    assert main_completed and "主管汇总" in main_completed[-1]["text"] and "成员A结论" in main_completed[-1]["text"]
    assert types.index("subagent.finished") < max(i for i, t in enumerate(types) if t == "run.completed")

    sub_start_idx = types.index("subagent.started")
    member_tool_fin = [d for t, d in frames if t == "tool.finished" and d["name"] == "contract_risk_check"]
    task_tool_fin = [(i, d) for i, (t, d) in enumerate(frames) if t == "tool.finished" and d["name"] == "task"]
    assert len(member_tool_fin) == 1 and len(task_tool_fin) == 1
    assert task_tool_fin[0][0] > sub_start_idx


def test_scripted_delegation_events_tools_and_independent_context() -> None:
    obs: list[dict[str, Any]] = []
    suffix = uuid4().hex[:8]
    with TestClient(create_app()) as client:
        _register_model_client(client, obs)
        sup_spec = _sup_cfg(f"sup_e2e_{suffix}")
        tid = _create_and_thread(client, sup_spec)
        frames = _sse_frames(_post_run(client, tid, "请处理复杂合同", "deleg"))
        _assert_delegation_frames(frames)

        member_calls = [o for o in obs if o["model"] == "script-member"]
        assert len(member_calls) == 2
        assert member_calls[0]["human_texts"] == ["处理子任务"] and "请处理复杂合同" not in str(member_calls[0]["human_texts"])
        assert member_calls[0]["business_tools"] == ["contract_risk_check"]  # strict whitelist, no supervisor t2 leak
        assert member_calls[1]["tool_msg_names"] == ["contract_risk_check"]  # member tool really executed once
        sup_first = next(o for o in obs if o["model"] == "script-sup")
        assert sorted(sup_first["business_tools"]) == ["contract_risk_check", "expense_policy_check"]
        runs_del = client.get("/api/v1/agent-runtime/runs", params={"thread_id": tid}).json()["runs"]
        assert runs_del[0]["status"] == "succeeded" and int(runs_del[0]["total_tokens"] or 0) > 0


def test_shared_budget_merge_total_and_ceiling_blocks_subagent_overspend() -> None:
    obs: list[dict[str, Any]] = []
    suffix = uuid4().hex[:8]
    with TestClient(create_app()) as client:
        _register_model_client(client, obs)
        tid_del = _create_and_thread(client, _sup_cfg(f"sup_bud_{suffix}"))
        _post_run(client, tid_del, "请处理复杂合同", "del")
        del_row = client.get("/api/v1/agent-runtime/runs", params={"thread_id": tid_del}).json()["runs"][0]
        del_tokens = int(del_row["total_tokens"] or 0)
        assert del_row["status"] == "succeeded" and del_tokens > 0

        ctrl_spec = {**_sup_cfg(f"sup_ctrl_{suffix}"), "model": "script-ctrl", "subagents": []}
        tid_ctrl = _create_and_thread(client, ctrl_spec)
        _post_run(client, tid_ctrl, "请处理复杂合同", "ctrl")
        ctrl_row = client.get("/api/v1/agent-runtime/runs", params={"thread_id": tid_ctrl}).json()["runs"][0]
        ctrl_tokens = int(ctrl_row["total_tokens"] or 0)
        assert ctrl_tokens > 0 and del_tokens > ctrl_tokens  # shared tracker merges member tokens

        ceil_spec = {**_sup_cfg(f"sup_ceil_{suffix}"), "budget_ceiling": {"max_total_tokens": ctrl_tokens + 40}}
        tid_ceil = _create_and_thread(client, ceil_spec)
        ceil_frames = _sse_frames(_post_run(client, tid_ceil, "请处理复杂合同", "ceil"))
        assert "run.failed" in [t for t, _ in ceil_frames]
        failed_data = next(d for t, d in ceil_frames if t == "run.failed")
        assert "预算超限" in failed_data["error"]
        ceil_finishes = [d for t, d in ceil_frames if t == "subagent.finished"]
        assert any(d["name"] == "researcher" and d["status"] == "failed" for d in ceil_finishes)
        failed_idx = next(i for i, (t, _) in enumerate(ceil_frames) if t == "run.failed")
        sub_fail_idx = next(i for i, (t, d) in enumerate(ceil_frames) if t == "subagent.finished" and d["status"] == "failed")
        assert sub_fail_idx < failed_idx
        ceil_row = client.get("/api/v1/agent-runtime/runs", params={"thread_id": tid_ceil}).json()["runs"][0]
        assert ceil_row["status"] == "failed" and "预算超限" in (ceil_row.get("error") or "")
