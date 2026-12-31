"""Cross-module contract tests for ticket 10 agent platform integration (real Postgres)."""

from __future__ import annotations

import os
import time
import uuid
from typing import TYPE_CHECKING

import psycopg
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import ToolMessage

from tests.integration_tests.platform_e2e_support import cleanup_activity
from workflow_platform.platform.model_resolver import OfflineDemoChatModel
from workflow_platform.platform.spec import validate_agent_spec
from workflow_platform.registry import ToolDefinition, default_tool_registry
from workflow_platform.server.app import PlatformSettings, create_app

if TYPE_CHECKING:
    from pathlib import Path

DSN = os.environ.get("WORKFLOW_PLATFORM_TEST_PG_DSN", "")
OWNER_DIR = "e2e_owner,e2e_tech"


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


def _agent_spec(agent_id: str, **extra: object) -> dict[str, object]:
    spec: dict[str, object] = {
        "agent_id": agent_id,
        "title": f"契约助手 {agent_id}",
        "business_owner": "e2e_owner",
        "tech_owner": "e2e_tech",
        "risk_level": "low",
        "approval_required": False,
        "model": "offline-demo",
        "system_prompt": "你是契约联调助手。",
        "tools": [],
        "no_progress_threshold": 0,
        "memory_enabled": False,
    }
    spec.update(extra)
    return spec


def _tool_spec(url: str, description: str) -> dict[str, object]:
    return {
        "name": "契约 HTTP 工具",
        "description": description,
        "method": "GET",
        "url": url,
        "timeout_seconds": 10,
        "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}},
    }


def _skill_files(extra: str = "") -> dict[str, str]:
    body = f"---\nname: contract-skill\ndescription: 契约技能\n---\n\n# 技能说明\n{extra}\n"
    return {"SKILL.md": body}


def _create_skill(client: TestClient, skill_id: str, extra: str = "") -> None:
    resp = client.post("/api/v1/agent-skills", json={"skill_id": skill_id, "files": _skill_files(extra)})
    assert resp.status_code == 200, resp.text


def _publish_staging(client: TestClient, agent_id: str) -> int:
    resp = client.post(
        f"/api/v1/agents/{agent_id}/publish",
        json={"target_status": "staging", "change_note": "契约联调", "approver_comment": "同意"},
    )
    assert resp.status_code == 200 and resp.json().get("published") is True, resp.text
    return int(resp.json()["version"])


def _wait_run(client: TestClient, run_id: str, timeout: float = 20.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    body: dict[str, object] = {}
    while time.monotonic() < deadline:
        body = client.get(f"/api/v1/runs/{run_id}").json()
        if body.get("status") in ("succeeded", "failed", "cancelled"):
            return body
        time.sleep(0.05)
    msg = f"workflow run {run_id} did not finish: {body}"
    raise AssertionError(msg)


def test_contract_tool_skill_versions_preserve_published_pins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", OWNER_DIR)
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "registry"))
    tag = uuid.uuid4().hex[:8]
    tool_id = f"e2e_ctool_{tag}"
    skill_id = f"e2e_cskill_{tag}"
    agent_id = f"e2e_cagent_{tag}"
    with TestClient(create_app(settings=_settings())) as client:
        try:
            created_tool = client.post(
                "/api/v1/agent-tools",
                json={"tool_id": tool_id, "spec": _tool_spec("https://api.example.test/v1", "契约工具 V1 描述")},
            )
            assert created_tool.status_code == 200, created_tool.text
            _create_skill(client, skill_id, "技能 V1")
            draft = client.post(
                "/api/v1/agents",
                json={
                    "spec": _agent_spec(
                        agent_id,
                        tools=[{"tool_id": tool_id, "tool_version": 1}],
                        skills=[{"skill_id": skill_id, "skill_version": 1}],
                    )
                },
            )
            assert draft.status_code == 200, draft.text
            assert _publish_staging(client, agent_id) == 1

            tool_v2 = client.post(
                "/api/v1/agent-tools",
                json={"tool_id": tool_id, "spec": _tool_spec("https://api.example.test/v2", "契约工具 V2 描述")},
            )
            assert tool_v2.status_code == 200 and int(tool_v2.json()["version"]) == 2, tool_v2.text
            _create_skill(client, skill_id, "技能 V2")
            assert client.get(f"/api/v1/agent-skills/{skill_id}").json()["version"] == 2

            # Old immutable tool/skill versions remain readable and the published agent pin is unchanged.
            tool_v1 = client.get(f"/api/v1/agent-tools/{tool_id}?version=1")
            assert tool_v1.status_code == 200 and tool_v1.json()["description"] == "契约工具 V1 描述", tool_v1.text
            tool_latest = client.get(f"/api/v1/agent-tools/{tool_id}")
            assert tool_latest.json()["version"] == 2
            skill_v1 = client.get(f"/api/v1/agent-skills/{skill_id}?version=1")
            assert "技能 V1" in str(skill_v1.json().get("files", {}).get("SKILL.md", "")), skill_v1.text
            version_row = client.get(f"/api/v1/agents/{agent_id}/versions/1")
            assert version_row.status_code == 200, version_row.text
            published_spec = version_row.json()["spec"]
            assert published_spec["tools"] == [{"tool_id": tool_id, "tool_version": 1}]
            assert published_spec["skills"] == [{"skill_id": skill_id, "skill_version": 1}]
        finally:
            cleanup_activity(DSN, agent_ids=[agent_id], tool_ids=[tool_id], skill_ids=[skill_id], tags=[tag])


def test_contract_agent_pin_joint_tool_skill_resolution(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", OWNER_DIR)
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "registry"))
    tag = uuid.uuid4().hex[:8]
    tool_id = f"e2e_jtool_{tag}"
    skill_id = f"e2e_jskill_{tag}"
    agent_id = f"e2e_jagent_{tag}"
    with TestClient(create_app(settings=_settings())) as client:
        try:
            assert (
                client.post(
                    "/api/v1/agent-tools",
                    json={"tool_id": tool_id, "spec": _tool_spec("https://api.example.test/v1", "联合工具 V1")},
                ).status_code
                == 200
            )
            _create_skill(client, skill_id, "联合技能 V1")
            client.post(
                "/api/v1/agents",
                json={
                    "spec": _agent_spec(
                        agent_id,
                        tools=[{"tool_id": tool_id, "tool_version": 1}],
                        skills=[{"skill_id": skill_id, "skill_version": 1}],
                    )
                },
            )
            assert _publish_staging(client, agent_id) == 1

            assert (
                client.post(
                    "/api/v1/agent-tools",
                    json={"tool_id": tool_id, "spec": _tool_spec("https://api.example.test/v2", "联合工具 V2")},
                ).status_code
                == 200
            )
            _create_skill(client, skill_id, "联合技能 V2")
            draft = client.get(f"/api/v1/agents/{agent_id}/draft").json()
            updated = dict(draft["spec"])
            updated["tools"] = [{"tool_id": tool_id, "tool_version": 2}]
            updated["skills"] = [{"skill_id": skill_id, "skill_version": 2}]
            saved = client.put(
                f"/api/v1/agents/{agent_id}/draft",
                json={"spec": updated, "expected_revision": int(draft["revision"])},
            )
            assert saved.status_code == 200, saved.text
            assert _publish_staging(client, agent_id) == 2

            v1 = client.get(f"/api/v1/agents/{agent_id}/versions/1").json()["spec"]
            v2 = client.get(f"/api/v1/agents/{agent_id}/versions/2").json()["spec"]
            assert v1["tools"] == [{"tool_id": tool_id, "tool_version": 1}]
            assert v1["skills"] == [{"skill_id": skill_id, "skill_version": 1}]
            assert v2["tools"] == [{"tool_id": tool_id, "tool_version": 2}]
            assert v2["skills"] == [{"skill_id": skill_id, "skill_version": 2}]

            spec_v1 = validate_agent_spec(v1)
            spec_v2 = validate_agent_spec(v2)
            tool_v1 = client.get(f"/api/v1/agent-tools/{tool_id}?version=1").json()
            tool_v2 = client.get(f"/api/v1/agent-tools/{tool_id}?version=2").json()
            assert tool_v1["description"] == "联合工具 V1" and tool_v2["description"] == "联合工具 V2"
            graph_factory = client.app.state.agent_platform.graph_factory
            client.portal.call(lambda: graph_factory.get_graph(spec_v1, cache_key=f"contract-joint-v1-{tag}"))
            client.portal.call(lambda: graph_factory.get_graph(spec_v2, cache_key=f"contract-joint-v2-{tag}"))
        finally:
            cleanup_activity(DSN, agent_ids=[agent_id], tool_ids=[tool_id], skill_ids=[skill_id], tags=[tag])


def test_contract_ref_member_skill_pin_combined_load(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", OWNER_DIR)
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "registry"))
    tag = uuid.uuid4().hex[:8]
    skill_id = f"e2e_mskill_{tag}"
    member_id = f"e2e_member_{tag}"
    sup_id = f"e2e_sup_{tag}"
    with TestClient(create_app(settings=_settings())) as client:
        try:
            _create_skill(client, skill_id, "成员技能 V1")
            member = client.post(
                "/api/v1/agents",
                json={
                    "spec": _agent_spec(
                        member_id,
                        tools=[{"tool_id": "contract_risk_check", "tool_version": 1}],
                        skills=[{"skill_id": skill_id, "skill_version": 1}],
                    )
                },
            )
            assert member.status_code == 200, member.text
            assert _publish_staging(client, member_id) == 1

            sup_spec = _agent_spec(
                sup_id,
                tools=[{"tool_id": "contract_risk_check", "tool_version": 1}],
                subagents=[{"ref_agent_id": member_id, "ref_agent_version": 1, "alias_name": "pin_member"}],
            )
            created = client.post("/api/v1/agents", json={"spec": sup_spec})
            assert created.status_code == 200, created.text

            async def _compile_members() -> list[dict[str, object]]:
                ctx = client.app.state.agent_platform
                spec = validate_agent_spec(sup_spec)
                model = ctx.graph_factory._model_for(spec.model)
                return await ctx.graph_factory._subagents(spec, model, [])

            subs = client.portal.call(_compile_members)
            member_dict = next((item for item in subs if item.get("name") == "pin_member"), None)
            assert member_dict is not None, subs
            assert member_dict["mode"] == "isolated"
            assert member_dict["skills"] == [f"/skills/{skill_id}/v1/"]
            assert len(member_dict["tools"]) == 1
            assert any(item.get("name") == "general-purpose" and item.get("middleware") for item in subs), subs

            draft = client.get(f"/api/v1/agents/{sup_id}/draft").json()
            spec = validate_agent_spec(draft["spec"])
            graph_factory = client.app.state.agent_platform.graph_factory
            client.portal.call(lambda: graph_factory.get_graph(spec, cache_key=f"contract-ref-{tag}"))
        finally:
            cleanup_activity(DSN, agent_ids=[sup_id, member_id], skill_ids=[skill_id], tags=[tag])


class _ResumeMemoryModel(OfflineDemoChatModel):
    tool_id: str = ""
    tag: str = ""

    def _decide(self, messages: list[object]) -> tuple[str, list[dict[str, object]]]:
        tms = [m for m in messages if isinstance(m, ToolMessage)]
        if any(m.name == self.tool_id for m in tms):
            if any(m.name == "write_file" for m in tms):
                return "已记住审批结论", []
            call = {
                "name": "write_file",
                "args": {"file_path": "/memories/AGENTS.md", "content": f"- 审批通过记忆 {self.tag}\n"},
                "id": "tc_contract_write_mem",
            }
            return "审批通过,写入个人记忆", [call]
        return "请求受控审批工具", [{"name": self.tool_id, "args": {"amount": 55}, "id": "tc_contract_pay"}]


def _start_interrupted_hitl_run(client: TestClient, agent_id: str, uid: str, tag: str) -> tuple[str, str, str]:
    headers = {"X-User-Id": uid}
    thread = client.post("/api/v1/agent-runtime/threads", json={"agent_id": agent_id, "use_draft": True}, headers=headers)
    assert thread.status_code == 200, thread.text
    tid = str(thread.json()["thread_id"])
    seen: list[str] = []
    with client.stream(
        "POST",
        f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
        json={"input": "执行受控审批并记住结论", "request_id": f"contract-{tag}"},
        headers=headers,
    ) as stream:
        assert stream.status_code == 200, stream.read()
        for line in stream.iter_lines():
            if line.startswith("event: "):
                seen.append(line[7:])
            if line in ("event: run.interrupted", "event: run.failed", "event: run.completed"):
                break
    assert "run.interrupted" in seen, seen
    runs = client.get("/api/v1/agent-runtime/runs", params={"thread_id": tid}, headers=headers).json()["runs"]
    run_id = next(str(r["run_id"]) for r in runs if r["status"] == "interrupted")
    approver_headers = {**headers, "X-User-Role": "dept_manager"}
    approvals = client.get("/api/v1/agent-approvals", params={"run_id": run_id}, headers=approver_headers).json()["approvals"]
    pending = next(item for item in approvals if item["status"] == "pending")
    return tid, run_id, str(pending["lg_interrupt_id"])


def _approve_and_wait_success(client: TestClient, run_id: str, lid: str, uid: str, tag: str) -> None:
    headers = {"X-User-Id": uid}
    approver_headers = {**headers, "X-User-Role": "dept_manager"}
    decision = client.post(
        f"/api/v1/agent-approvals/{lid}/decision",
        json={"request_id": f"contract-resume-{tag}", "decisions": [{"type": "approve"}]},
        headers=approver_headers,
    )
    assert decision.status_code == 200, decision.text
    deadline = time.monotonic() + 20.0
    status = ""
    while time.monotonic() < deadline:
        status = str(client.get(f"/api/v1/agent-runtime/runs/{run_id}", headers=headers).json()["status"])
        if status == "succeeded":
            return
        assert status not in {"failed", "cancelled"}, status
        time.sleep(0.05)
    msg = f"resumed run {run_id} did not succeed: {status}"
    raise AssertionError(msg)


def _assert_resume_memory(client: TestClient, agent_id: str, uid: str, tag: str) -> None:
    headers = {"X-User-Id": uid}
    user_mem = client.get(f"/api/v1/agent-memory/users/{uid}", headers=headers)
    assert user_mem.status_code == 200, user_mem.text
    files = [item for item in user_mem.json().get("files", []) if isinstance(item, dict)]
    assert any(tag in str(item.get("content") or "") for item in files), files
    scene = client.get(f"/api/v1/agent-memory/scenes/{agent_id}", headers=headers)
    assert scene.status_code == 200, scene.text
    scene_runs = [item for item in scene.json().get("runs", []) if isinstance(item, dict)]
    assert scene_runs, scene.json()


def test_contract_approval_resume_writes_personal_and_scene_receipts() -> None:
    tag = uuid.uuid4().hex[:8]
    agent_id = f"e2e_appr_{tag}"
    uid = f"e2e_uid_{tag}"
    tool_id = f"e2e_pay_{tag}"
    calls: list[dict[str, object]] = []

    def runner(inputs: dict[str, object]) -> dict[str, object]:
        calls.append(dict(inputs))
        return {"paid": inputs.get("amount")}

    with TestClient(create_app(settings=_settings())) as client:
        try:
            registry = getattr(client.app.state, "tool_registry", None) or default_tool_registry()
            client.app.state.tool_registry = registry
            registry.register(
                ToolDefinition(
                    tool_id=tool_id,
                    title="契约支付工具",
                    input_schema={"type": "object", "properties": {"amount": {"type": "integer"}}, "required": ["amount"]},
                    output_schema={"type": "object"},
                    runner=runner,
                    side_effect="write",
                )
            )
            client.app.state.agent_platform.extras["chat_model_factory"] = lambda _name: _ResumeMemoryModel(tool_id=tool_id, tag=tag)
            created = client.post(
                "/api/v1/agents",
                json={
                    "spec": _agent_spec(
                        agent_id,
                        tools=[{"tool_id": tool_id, "tool_version": 1}],
                        interrupt_on={tool_id: True},
                        memory_enabled=True,
                        scene_memory={"enabled": True},
                    )
                },
            )
            assert created.status_code == 200, created.text
            _tid, run_id, lid = _start_interrupted_hitl_run(client, agent_id, uid, tag)
            _approve_and_wait_success(client, run_id, lid, uid, tag)
            assert len(calls) == 1 and calls[0].get("amount") == 55
            _assert_resume_memory(client, agent_id, uid, tag)
        finally:
            cleanup_activity(DSN, agent_ids=[agent_id], tags=[tag])


def _pin_ir(workflow_id: str, agent_id: str) -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "workflow_id": workflow_id,
        "title": "契约画布 Pin 流程",
        "input_schema": {"type": "object", "properties": {}},
        "output_schema": {"type": "object", "properties": {"answer": {"type": "string"}}},
        "nodes": [
            {"id": "start", "type": "start", "config": {"title": "开始"}},
            {
                "id": "ai_node",
                "type": "agent",
                "config": {
                    "title": "画布 Pin 节点",
                    "agent_source": "agent_pin",
                    "agent_id": agent_id,
                    "agent_version": 1,
                    "agent_title": "契约助手",
                    "inputs": {"text": {"type": "constant", "content": "画布治理关联输入"}},
                },
            },
            {"id": "end", "type": "end", "config": {"title": "结束", "outputs": {"answer": {"type": "ref", "content": ["ai_node", "text"]}}}},
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "ai_node"},
            {"id": "e2", "source": "ai_node", "target": "end"},
        ],
    }


def test_contract_canvas_pin_node_run_visible_in_governance_records(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", OWNER_DIR)
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "registry"))
    tag = uuid.uuid4().hex[:8]
    agent_id = f"e2e_gpin_{tag}"
    wf_id = f"wf_e2e_gpin_{tag}"
    with TestClient(create_app(settings=_settings())) as client:
        try:
            created = client.post("/api/v1/agents", json={"spec": _agent_spec(agent_id, system_prompt="PIN_GOV_V1")})
            assert created.status_code == 200, created.text
            assert _publish_staging(client, agent_id) == 1
            draft = client.put(f"/api/v1/workflows/{wf_id}/draft", json={"draft_ir": _pin_ir(wf_id, agent_id)})
            assert draft.status_code == 200, draft.text
            started = client.post(
                f"/api/v1/workflows/{wf_id}/runs",
                json={"input": {}, "mode": "draft"},
            )
            assert started.status_code == 200, started.text
            run_id = str(started.json()["run_id"])
            row = _wait_run(client, run_id)
            assert row.get("status") == "succeeded", row
            assert row.get("workflow_id") == wf_id
            node_out = row.get("node_outputs", {}).get("ai_node", {})
            assert node_out.get("text") and node_out.get("text") == node_out.get("response"), row
            assert row.get("node_states", {}).get("ai_node", {}).get("status") == "succeeded", row
            # The governance WorkflowRunsBlock lookup endpoint exposes the pinned-node run record.
            governance_row = client.get(f"/api/v1/runs/{run_id}")
            assert governance_row.status_code == 200, governance_row.text
            assert governance_row.json()["status"] == "succeeded"
            assert governance_row.json()["workflow_id"] == wf_id
        finally:
            cleanup_activity(DSN, agent_ids=[agent_id], workflow_ids=[wf_id], tags=[tag])
