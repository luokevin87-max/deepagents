"""Regression tests for ticket 09 review findings (B1, M1-M4, m3)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from workflow_platform.compiler import compile_workflow
from workflow_platform.ir.canonical import build_variable_catalog
from workflow_platform.ir.schema import IRNode, WorkflowIR, WorkflowIRValidationError
from workflow_platform.ir.validate import validate_workflow
from workflow_platform.platform.canvas_agent_bridge import (
    build_canvas_agent_pin_runner,
    collect_agent_pin_issues,
)
from workflow_platform.server.app import PlatformSettings, create_app

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from workflow_platform.platform.store_base import PlatformStore

_NODE_ID = "pin_ai"
_OWNER = {"X-User-Role": "publisher", "X-User-Id": "o1"}
_ADMIN = {"X-User-Role": "admin", "X-User-Id": "admin_u"}
_OTHER_PUB = {"X-User-Role": "publisher", "X-User-Id": "other_pub"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[TestClient]:
    monkeypatch.setenv("PLATFORM_REGISTRY_DIR", str(tmp_path / "reg"))
    monkeypatch.setenv("PLATFORM_OWNER_DIRECTORY", "o1,t1")
    settings = PlatformSettings(checkpointer_mode="memory", database_url=None, single_instance_lock=False)
    with TestClient(create_app(settings=settings)) as test_client:
        yield test_client


def _insert_version(client: TestClient, aid: str, status: str, *, version: int = 1) -> None:
    store: PlatformStore = client.app.state.agent_platform.relational
    row = client.portal.call(
        lambda: store.insert_agent_version(
            agent_id=aid,
            version=version,
            spec={"agent_id": aid, "business_owner": "o1", "marker": f"spec-{version}"},
            status=status,
            owner="o1",
            published_by="publisher_x",
        )
    )
    assert row["status"] == status


def _pin_ir(workflow_id: str, pin_cfg: dict[str, object], *, output_schema: dict[str, object] | None = None) -> dict[str, object]:
    node: dict[str, object] = {
        "id": _NODE_ID,
        "type": "agent",
        "config": {
            "title": "Pin 助手",
            "agent_source": "agent_pin",
            "agent_id": "pin_ag",
            "agent_version": 1,
            "inputs": {"text": {"type": "ref", "content": ["start", "text"]}},
            **pin_cfg,
        },
    }
    if output_schema is not None:
        node["output_schema"] = output_schema
    return {
        "schema_version": "1.0",
        "workflow_id": workflow_id,
        "title": "Pin 返工测试流程",
        "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": []},
        "output_schema": {"type": "object", "properties": {"answer": {"type": "string"}}},
        "nodes": [
            {"id": "start", "type": "start", "config": {"title": "开始"}},
            node,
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


def test_status_api_blocks_production_deprecation_and_bypass(client: TestClient) -> None:
    aid = "st_b1_prod"
    _insert_version(client, aid, "staging")
    url = f"/api/v1/agents/{aid}/versions/1/status"

    bypass = client.post(url, json={"status": "production"}, headers=_OWNER)
    assert bypass.status_code == 422 and "六闸门" in bypass.json()["detail"]
    dep = client.post(url, json={"status": "deprecated"}, headers=_ADMIN)
    assert dep.status_code == 422
    still_staging = client.get(f"/api/v1/agents/{aid}/versions/1").json()
    assert still_staging["status"] == "staging" and still_staging["deprecated"] is False

    off = client.post(url, json={"status": "offline"}, headers=_OWNER)
    assert off.status_code == 200 and off.json()["status"] == "offline" and off.json()["deprecated"] is True
    recover = client.post(url, json={"status": "staging"}, headers=_OWNER)
    assert recover.status_code == 200 and recover.json()["status"] == "staging" and recover.json()["deprecated"] is False

    store: PlatformStore = client.app.state.agent_platform.relational
    client.portal.call(store.update_agent_version_status, aid, 1, "deprecated")
    for target in ("staging", "production", "offline"):
        res = client.post(url, json={"status": target}, headers=_ADMIN)
        assert res.status_code == 422
    after = client.get(f"/api/v1/agents/{aid}/versions/1").json()
    assert after["status"] == "deprecated" and after["deprecated"] is True


def test_status_api_enforces_owner_admin_and_publish_rbac(client: TestClient) -> None:
    aid = "st_b1_owner"
    _insert_version(client, aid, "production")
    url = f"/api/v1/agents/{aid}/versions/1/status"

    non_owner = client.post(url, json={"status": "offline"}, headers=_OTHER_PUB)
    assert non_owner.status_code == 403
    viewer = client.post(url, json={"status": "offline"}, headers={"X-User-Role": "viewer", "X-User-Id": "v1"})
    assert viewer.status_code == 403
    assert client.get(f"/api/v1/agents/{aid}/versions/1").json()["status"] == "production"

    admin_off = client.post(url, json={"status": "offline"}, headers=_ADMIN)
    assert admin_off.status_code == 200 and admin_off.json()["status"] == "offline"
    bad_transition = client.post(url, json={"status": "production"}, headers=_ADMIN)
    assert bad_transition.status_code == 422
    spec_unchanged = client.get(f"/api/v1/agents/{aid}/versions/1").json()["spec"]["marker"]
    assert spec_unchanged == "spec-1"


def test_pin_static_checks_bindings_templates_limits_and_output_catalog() -> None:
    stale_schema = {
        "type": "object",
        "properties": {"invoice_no": {"type": "string"}, "text": {"type": "string"}},
    }
    ir = _pin_ir(
        "wf_pin_m1",
        {
            "agent_ref": "invoice_extractor",
            "inputs": {
                "a": {"type": "ref", "content": ["ghost_node", "x"]},
                "b": {"type": "ref", "content": ["end", "answer"]},
                "c": {"type": "template", "content": "{{ call_func(1) }}"},
            },
            "limits": {"model_call_run_limit": 0},
            "instructions": 123,
        },
        output_schema=stale_schema,
    )
    parsed = WorkflowIR.model_validate(ir)
    report = validate_workflow(parsed)
    codes = {i.code for i in report.issues if i.node_id == _NODE_ID}
    assert {"ref_unknown_node", "ref_not_upstream", "template_placeholder_forbidden", "agent_limit_invalid", "agent_instructions_invalid"} <= codes
    assert "unknown_agent_ref" not in codes and report.valid is False

    catalog = build_variable_catalog(parsed)
    end_fields = {item["field"] for item in catalog["end"] if item["node_id"] == _NODE_ID}
    assert end_fields == {"text", "response"}

    good_end = _pin_ir("wf_pin_good_out", {"agent_id": "a", "agent_version": 1}, output_schema=stale_schema)
    assert validate_workflow(good_end).valid is True
    bad_ref = _pin_ir("wf_pin_bad_out", {"agent_id": "a", "agent_version": 1}, output_schema=stale_schema)
    end_node = next(n for n in bad_ref["nodes"] if n["id"] == "end")
    end_node["config"]["outputs"]["answer"] = {"type": "ref", "content": [_NODE_ID, "invoice_no"]}
    bad_report = validate_workflow(bad_ref)
    assert any(i.code == "ref_unknown_field" and i.node_id == "end" for i in bad_report.issues)


async def test_pin_without_runner_or_store_never_falls_back(client: TestClient) -> None:
    ir = _pin_ir("wf_pin_norunner", {"agent_id": "a", "agent_version": 1, "agent_ref": "invoice_extractor"})
    graph = compile_workflow(ir, checkpointer=False)
    with pytest.raises(RuntimeError, match=r"pin 执行器未初始化"):
        await graph.ainvoke({"inputs": {"text": "hi"}, "meta": {}}, config={"configurable": {"thread_id": "norun-1"}})

    manager = client.app.state.runner
    original_ctx = manager.platform_context
    manager.platform_context = None
    try:
        with pytest.raises(WorkflowIRValidationError, match=r"平台存储尚未初始化"):
            await manager.start_run(ir, {"text": "hi"}, created_by="tester")
    finally:
        manager.platform_context = original_ctx


def test_invalid_pin_draft_200_but_run_and_publish_rejected(client: TestClient) -> None:
    ir = _pin_ir("wf_pin_bad_limits", {"agent_id": "a", "agent_version": 1, "limits": {"tool_call_run_limit": -2}})
    saved = client.put("/api/v1/workflows/wf_pin_bad_limits/draft", json={"draft_ir": ir})
    assert saved.status_code == 200, saved.text
    run = client.post("/api/v1/workflows/wf_pin_bad_limits/runs", json={"ir": ir, "input": {}})
    assert run.status_code == 422 and any(i["node_id"] == _NODE_ID for i in run.json()["issues"])
    pub = client.post("/api/v1/workflows/wf_pin_bad_limits/publish", json={})
    assert pub.status_code == 422


class _CaptureFactory:
    def __init__(self) -> None:
        self.contexts: list[dict[str, object]] = []
        self.configs: list[dict[str, object]] = []

    async def get_graph(self, spec: object, *, cache_key: str | None = None) -> _CaptureGraph:
        return _CaptureGraph(self)


class _CaptureGraph:
    def __init__(self, owner: _CaptureFactory) -> None:
        self.owner = owner

    async def ainvoke(
        self,
        payload: dict[str, object],
        config: dict[str, object],
        *,
        context: dict[str, object],
    ) -> dict[str, object]:
        self.owner.contexts.append(dict(context))
        self.owner.configs.append(dict(config))
        return {"messages": [AIMessage(content="PIN_TEXT_RESULT")]}


async def test_bridge_isolates_user_memory_cleans_checkpoint_and_maps_output(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = client.app.state.agent_platform
    aid = "pin_bridge_users"
    await ctx.relational.insert_agent_version(
        agent_id=aid,
        version=1,
        spec={
            "agent_id": aid,
            "title": "隔离测试助手",
            "model": "offline-demo",
            "system_prompt": "系统提示",
            "business_owner": "o1",
            "memory_enabled": False,
        },
        status="production",
        owner="o1",
    )
    factory = _CaptureFactory()
    monkeypatch.setattr(ctx, "graph_factory", factory)
    run_cb = build_canvas_agent_pin_runner(ctx)
    node = IRNode(
        id=_NODE_ID,
        type="agent",
        config={"agent_source": "agent_pin", "agent_id": aid, "agent_version": 1},
        output_schema={"type": "object", "properties": {"invoice_no": {"type": "string"}}},
    )

    out_a = await run_cb(node=node, resolved_inputs={"text": "A"}, state={"meta": {"user_id": "alice"}}, run_id="run_a")
    out_b = await run_cb(node=node, resolved_inputs={"text": "B"}, state={}, run_id="run_b", user_id="bob")
    out_fallback = await run_cb(node=node, resolved_inputs={}, state={}, run_id="run_c")
    assert out_a == out_b == out_fallback == {"text": "PIN_TEXT_RESULT", "response": "PIN_TEXT_RESULT"}
    assert [c["user_id"] for c in factory.contexts] == ["alice", "bob", "workflow-run:run_c"]
    assert [c["configurable"]["user_id"] for c in factory.configs] == ["alice", "bob", "workflow-run:run_c"]
    assert all("invoice_no" not in out for out in (out_a, out_b, out_fallback))
    for cfg in factory.configs:
        tid = cfg["configurable"]["thread_id"]
        saved = await ctx.checkpointer.aget_tuple({"configurable": {"thread_id": tid}})
        assert saved is None


async def test_subagent_interrupt_static_guard_rejects_pin(client: TestClient) -> None:
    store: PlatformStore = client.app.state.agent_platform.relational
    await store.insert_agent_version(
        agent_id="pin_sub_hitl",
        version=1,
        spec={"agent_id": "pin_sub_hitl", "interrupt_on": {}, "subagents": [{"name": "inner", "subagents": [{"interrupt_on": {"tool_a": True}}]}]},
        status="production",
    )
    issues = await collect_agent_pin_issues(_pin_ir("wf_sub_hitl", {"agent_id": "pin_sub_hitl", "agent_version": 1}), store)
    assert len(issues) == 1 and issues[0].code == "agent_pin_interrupt_conflict" and issues[0].node_id == _NODE_ID
    assert "子代理" in issues[0].message_zh
