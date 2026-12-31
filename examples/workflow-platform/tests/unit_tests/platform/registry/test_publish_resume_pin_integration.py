"""Cross-ticket integration: resume of a v1 interrupted run still uses v1 snapshot and skill pin."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from fastapi.testclient import TestClient
from langchain_core.messages import ToolMessage

from workflow_platform.platform.model_resolver import OfflineDemoChatModel
from workflow_platform.platform.runtime_helpers import content_text
from workflow_platform.registry import ToolDefinition
from workflow_platform.server.app import create_app

if TYPE_CHECKING:
    from pathlib import Path

    from workflow_platform.platform.spec import AgentSpec

TOOL_ID = "pin_verify_pay"


class _PinModel(OfflineDemoChatModel):
    chunk_delay: float = 0.0

    def _decide(self, messages: list[Any]) -> tuple[str, list[dict[str, Any]]]:
        tool_msgs = [m for m in messages if isinstance(m, ToolMessage)]
        if tool_msgs:
            return f"支付完成结果: {content_text(tool_msgs[-1].content)}", []
        return "请求调用支付工具", [{"name": TOOL_ID, "args": {"amount": 42}, "id": "tc_pin_1"}]


def _read_until(client: TestClient, url: str, body: dict[str, Any], targets: set[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    with client.stream("POST", url, json=body) as resp:
        assert resp.status_code == 200, resp.read().decode("utf-8")
        buf = ""
        for chunk in resp.iter_text():
            buf += chunk.replace("\r\n", "\n")
            while "\n\n" in buf:
                block, buf = buf.split("\n\n", 1)
                if not block.strip() or block.startswith(":"):
                    continue
                ev_type = ""
                data_txt = ""
                for line in block.split("\n"):
                    if line.startswith("event:"):
                        ev_type = line[6:].strip()
                    elif line.startswith("data:"):
                        data_txt += line[5:].strip()
                if ev_type:
                    out.append({"event": ev_type, "data": json.loads(data_txt) if data_txt else {}})
                    if ev_type in targets:
                        return out
    return out


def _setup_skill_and_v1_agent(client: TestClient, skill_id: str, aid: str) -> dict[str, Any]:
    v1_skill_md = "---\nname: pin-skill\ndescription: v1 技能\n---\n# v1 内容\n"
    s1 = client.post("/api/v1/agent-skills", json={"skill_id": skill_id, "files": {"SKILL.md": v1_skill_md}})
    assert s1.status_code == 200 and s1.json()["version"] == 1
    spec = {
        "agent_id": aid,
        "title": "pin验证智能体",
        "model": "offline-demo",
        "system_prompt": "v1 提示词: 原始风控规则",
        "tools": [{"tool_id": TOOL_ID, "tool_version": 1}],
        "skills": [{"skill_id": skill_id, "skill_version": 1}],
        "interrupt_on": {TOOL_ID: True},
        "business_owner": "owner_a",
        "tech_owner": "owner_a",
        "risk_level": "low",
        "approval_required": False,
        "no_progress_threshold": 0,
        "memory_enabled": False,
    }
    assert client.post("/api/v1/agents", json={"spec": spec}).status_code == 200
    pub1 = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "staging", "change_note": "v1", "approver_comment": "同意"})
    assert pub1.status_code == 200 and pub1.json()["published"] is True and pub1.json()["version"] == 1
    return spec


def test_v1_interrupted_run_resume_keeps_v1_spec_and_skill_pin_after_v2_publish(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "reg"))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "owner_a")
    skill_id = "pin_skill_pkg"
    v2_skill_md = "---\nname: pin-skill\ndescription: v2 技能\n---\n# v2 内容\n"
    aid = "pin_verify_agent"

    with TestClient(create_app()) as client:
        calls: list[dict[str, Any]] = []

        def runner(inputs: dict[str, Any]) -> dict[str, Any]:
            calls.append(dict(inputs))
            return {"paid": inputs.get("amount")}

        client.app.state.tool_registry.register(
            ToolDefinition(
                tool_id=TOOL_ID,
                title="pin支付工具",
                input_schema={"type": "object", "properties": {"amount": {"type": "integer"}}, "required": ["amount"]},
                output_schema={"type": "object"},
                runner=runner,
                side_effect="write",
            )
        )
        ctx = client.app.state.agent_platform
        ctx.extras["chat_model_factory"] = lambda _name: _PinModel()
        spec = _setup_skill_and_v1_agent(client, skill_id, aid)

        th = client.post("/api/v1/agent-runtime/threads", json={"agent_id": aid, "use_draft": False, "agent_version": 1})
        assert th.status_code == 200 and th.json()["agent_version"] == 1
        tid = th.json()["thread_id"]

        ev1 = _read_until(
            client,
            f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
            {"input": "调用工具支付", "request_id": "pin_new_req_1"},
            {"run.interrupted", "run.failed"},
        )
        assert ev1[-1]["event"] == "run.interrupted", ev1
        lid = ev1[-1]["data"]["interrupts"][0]["id"]
        assert calls == []
        orig_run_id = client.get("/api/v1/agent-runtime/runs", params={"thread_id": tid}).json()["runs"][0]["run_id"]

        s2 = client.post("/api/v1/agent-skills", json={"skill_id": skill_id, "files": {"SKILL.md": v2_skill_md}})
        assert s2.status_code == 200 and s2.json()["version"] == 2
        spec_v2 = {**spec, "system_prompt": "v2 提示词: 全新版本", "skills": [{"skill_id": skill_id, "skill_version": 2}]}
        assert client.put(f"/api/v1/agents/{aid}/draft", json={"spec": spec_v2, "expected_revision": 1}).status_code == 200
        pub2 = client.post(f"/api/v1/agents/{aid}/publish", json={"target_status": "staging", "change_note": "v2", "approver_comment": "同意"})
        assert pub2.status_code == 200 and pub2.json()["published"] is True and pub2.json()["version"] == 2

        seen_specs: list[AgentSpec] = []
        orig_get_graph = ctx.graph_factory.get_graph

        async def recording_get_graph(sp: AgentSpec, *, cache_key: str | None = None) -> object:
            seen_specs.append(sp)
            return await orig_get_graph(sp, cache_key=cache_key)

        monkeypatch.setattr(ctx.graph_factory, "get_graph", recording_get_graph)
        ev2 = _read_until(
            client,
            f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
            {"resume_decisions": {lid: [{"type": "approve"}]}, "request_id": "pin_resume_req_2"},
            {"run.completed", "run.failed"},
        )

        assert ev2[-1]["event"] == "run.completed", ev2
        assert calls == [{"amount": 42}]
        runs_after = client.get("/api/v1/agent-runtime/runs", params={"thread_id": tid}).json()["runs"]
        assert [r["run_id"] for r in runs_after] == [orig_run_id]
        assert runs_after[0]["status"] == "succeeded"
        assert seen_specs
        for sp in seen_specs:
            assert sp.system_prompt == "v1 提示词: 原始风控规则"
            assert len(sp.skills) == 1 and sp.skills[0].skill_version == 1
