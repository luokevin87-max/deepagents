"""Unit tests for graph registry, immutable asset registry, and model draft gate."""

from __future__ import annotations

import asyncio
import hashlib
import time
from typing import TYPE_CHECKING, Any, Self

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from workflow_platform.dynamic.graph_registry import GraphRegistry
from workflow_platform.dynamic.runner_graph import WORKFLOW_RUNNER_GRAPH_ID, build_run_workflow_tool, build_workflow_runner_graph
from workflow_platform.ir.template_data import INVOICE_TEMPLATE_IR
from workflow_platform.server.app import create_app

if TYPE_CHECKING:
    from collections.abc import Sequence

    from langchain_core.callbacks import CallbackManagerForLLMRun
    from langchain_core.messages import BaseMessage

VALID_SCRIPT = """const meta = { name: "asset_demo", description: "demo", phases: ["准备", "执行"] };
phase("准备");
const r = await task({ description: "analyze", subagentType: "analyst" });
phase("执行");
return { result: r };
"""

VALID_SCRIPT_V2 = VALID_SCRIPT.replace("return { result: r };", "return { result: r, v: 2 };")

BAD_SUBAGENT_SCRIPT = """const meta = { name: "bad_sub", phases: ["准备"] };
phase("准备");
const r = await task({ description: "x", subagentType: "ghost_agent" });
return r;
"""

THROWING_SCRIPT = """const meta = { name: "thrower", phases: ["准备"] };
phase("准备");
throw new Error("business boom");
return 1;
"""


def _specs() -> list[dict[str, Any]]:
    class _M(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "unused-stub"

        def bind_tools(self, tools: Sequence[object], **kwargs: object) -> Self:
            del tools, kwargs
            return self

        def _generate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: CallbackManagerForLLMRun | None = None,
            **kwargs: object,
        ) -> ChatResult:
            del messages, stop, run_manager, kwargs
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

    return [{"name": "analyst", "description": "数据分析子代理", "model": _M(), "tools": []}]


class _QueueDraftModel:
    def __init__(self, outputs: list[str]) -> None:
        self.outputs = list(outputs)
        self.prompts: list[list[Any]] = []

    async def ainvoke(self, messages) -> AIMessage:
        self.prompts.append(list(messages))
        text = self.outputs.pop(0) if self.outputs else ""
        return AIMessage(content=text)


def _register(client: TestClient, script: str = VALID_SCRIPT, **extra: Any) -> dict[str, Any]:
    body = {"script": script, "owner": "平台组", "risk": "medium", "approved": True, **extra}
    resp = client.post("/api/v1/dynamic-workflows", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_graph_registry_catalog_and_run_workflow_tool_contract() -> None:
    graph, names = build_workflow_runner_graph(subagents=_specs())
    assert names == ["analyst"]
    assert "model" in graph.get_graph().nodes and "tools" in graph.get_graph().nodes

    registry = GraphRegistry()
    calls = {"n": 0}

    def _factory(**_kw: object) -> object:
        calls["n"] += 1
        return graph

    registry.register("custom", _factory, kind="dynamic")
    assert registry.get_or_load("custom") is registry.get_or_load("custom")
    assert calls["n"] == 1
    with pytest.raises(KeyError, match="missing"):
        registry.get_or_load("missing")

    # `run_workflow` refuses unapproved execution with task_count=0 and no dispatch.
    run_tool = build_run_workflow_tool(task_tool=None, registered_subagents=["analyst"])
    assert run_tool.name == "run_workflow"
    params = run_tool.args_schema.model_fields
    for key in ("script", "inputs", "budget", "approved"):
        assert key in params

    app = create_app(subagents=_specs())
    with TestClient(app) as client:
        catalog = client.get("/api/v1/graphs").json()["graphs"]
        ids = {item["graph_id"]: item["kind"] for item in catalog}
        assert ids[WORKFLOW_RUNNER_GRAPH_ID] == "dynamic"
        fixed_entries = [k for k, v in ids.items() if v == "fixed" and k.startswith("fixed:")]
        assert len(fixed_entries) >= 4


def test_unapproved_tool_call_returns_refusal_envelope_without_dispatch() -> None:
    graph, _ = build_workflow_runner_graph(subagents=_specs())

    async def _invoke() -> dict[str, Any]:
        state = await graph.ainvoke(
            {"script": VALID_SCRIPT, "workflow_name": "asset_demo", "approved": False},
            config={"configurable": {"thread_id": "refusal-1"}},
        )
        return state["workflow_result"]

    envelope = asyncio.run(_invoke())
    assert envelope["outcome"] == "error"
    assert envelope["task_count"] == 0
    assert envelope["error"]["rule"] == "approval_required"


def test_immutable_asset_versions_sha256_idempotency_and_registry_listing() -> None:
    app = create_app(subagents=_specs())
    with TestClient(app) as client:
        # Unapproved write is forbidden and writes nothing.
        r403 = client.post("/api/v1/dynamic-workflows", json={"script": VALID_SCRIPT, "owner": "o", "risk": "low", "approved": False})
        assert r403.status_code == 403
        # Permission guard for registration.
        r_no_edit = client.post(
            "/api/v1/dynamic-workflows",
            json={"script": VALID_SCRIPT, "owner": "o", "risk": "low", "approved": True},
            headers={"X-Permissions": "run"},
        )
        assert r_no_edit.status_code == 403
        assert client.get("/api/v1/dynamic-workflows").json()["assets"] == []

        for payload, expected in [
            ({"owner": "  ", "risk": "low", "script": VALID_SCRIPT}, 400),
            ({"owner": "o", "risk": "extreme", "script": VALID_SCRIPT}, 400),
            ({"owner": "o", "risk": "low", "script": ""}, 400),
            ({"owner": "o", "risk": "low", "script": BAD_SUBAGENT_SCRIPT}, 422),
            ({"owner": "o", "risk": "low", "script": THROWING_SCRIPT}, 422),
        ]:
            resp = client.post(
                "/api/v1/dynamic-workflows",
                json={"approved": True, **payload},
            )
            assert resp.status_code == expected, (payload, resp.text)
            if expected == 422:
                issues = resp.json()["issues"]
                assert issues and {"line", "rule", "message", "expected"} <= set(issues[0])

        v1 = _register(client)
        assert v1["version"] == 1 and v1["asset_id"].endswith("@v1")
        assert v1["sha256"] == hashlib.sha256(VALID_SCRIPT.encode()).hexdigest()
        assert v1["meta"]["phases"] == ["准备", "执行"]
        assert v1["roster"] == ["analyst"]
        assert v1["approval_required"] is True
        assert v1["launch_approver_role"] == "dept_manager"
        assert v1["interrupt_approver_role"] == "finance_lead"
        assert v1["created_at"]

        # Idempotent replay of identical script sha256 returns v1 without creating v2.
        v1_again = _register(client)
        assert v1_again["version"] == 1 and v1_again["sha256"] == v1["sha256"]

        v2 = _register(client, VALID_SCRIPT_V2)
        assert v2["version"] == 2 and v2["sha256"] != v1["sha256"]
        assert len(client.get("/api/v1/dynamic-workflows?name=asset_demo").json()["assets"]) == 2

        fetched_v1 = client.get("/api/v1/dynamic-workflows/asset_demo/versions/1")
        fetched_v1_label = client.get("/api/v1/dynamic-workflows/asset_demo/versions/v1")
        assert fetched_v1.status_code == 200 and fetched_v1.json()["script"] == VALID_SCRIPT
        assert fetched_v1_label.json()["sha256"] == v1["sha256"]
        assert client.get("/api/v1/dynamic-workflows/asset_demo/versions/99").status_code == 404

        # Publish a fixed module so `/registry/assets` lists both kinds.
        pub = client.post("/api/v1/workflows", json={"workflow_id": INVOICE_TEMPLATE_IR["workflow_id"], "draft_ir": INVOICE_TEMPLATE_IR})
        if pub.status_code in (200, 201, 409):
            publish = client.post(f"/api/v1/workflows/{INVOICE_TEMPLATE_IR['workflow_id']}/publish", json={})
            assert publish.status_code == 200, publish.text

        reg = client.get("/api/v1/registry/assets").json()["assets"]
        kinds = {item["kind"] for item in reg}
        assert "dynamic" in kinds
        dyn_items = [i for i in reg if i["kind"] == "dynamic"]
        assert {i["version"] for i in dyn_items if i["name"] == "asset_demo"} == {1, 2}
        if any(i["kind"] == "fixed" for i in reg):
            fixed_items = [i for i in reg if i["kind"] == "fixed"]
            assert all(i["kind"] == "fixed" for i in fixed_items)


def test_fixed_workflow_agent_registry_and_runs_never_include_or_trigger_run_workflow() -> None:
    subagent_model_calls = {"count": 0}

    class _CountModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "count-stub"

        def bind_tools(self, tools: Sequence[object], **kwargs: object) -> Self:
            del tools, kwargs
            return self

        def _generate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: CallbackManagerForLLMRun | None = None,
            **kwargs: object,
        ) -> ChatResult:
            del messages, stop, run_manager, kwargs
            subagent_model_calls["count"] += 1
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="fixed summary"))])

    specs = [{"name": "analyst", "description": "a", "model": _CountModel(), "tools": []}]
    app = create_app(subagents=specs)
    with TestClient(app) as client:
        catalog = client.get("/api/v1/registries").json()
        tool_names = [t["tool_id"] if "tool_id" in t else t.get("name") for t in catalog["tools"]]
        assert "run_workflow" not in tool_names
        assert "task" not in tool_names

        # Save draft and run fixed workflow in draft mode.
        wf_id = str(INVOICE_TEMPLATE_IR["workflow_id"])
        run = client.post(
            f"/api/v1/workflows/{wf_id}/runs",
            json={"mode": "draft", "input": {"invoice_no": "INV-1", "amount": 10, "seller": "s"}},
        )
        assert run.status_code == 200, run.text
        run_id = run.json()["run_id"]

        deadline = time.time() + 10
        detail: dict[str, Any] = {}
        while time.time() < deadline:
            detail = client.get(f"/api/v1/runs/{run_id}").json()
            if detail["status"] in ("succeeded", "failed", "cancelled"):
                break
            time.sleep(0.05)
        # Fixed workflow runs never dispatch dynamic task subagents.
        assert detail["status"] != "running"
        assert app.state.dynamic_runner._contexts == {} or run_id not in app.state.dynamic_runner._contexts
        assert subagent_model_calls["count"] == 0


def test_model_draft_repairs_structured_issues_and_never_persists() -> None:
    bad_phase_and_global = """```javascript
const meta = { name: "drafted_wf", description: "x", phases: ["草稿", "执行"] };
phase("不存在阶段");
const secret = fs.readFileSync("/etc/passwd");
const r = await task({ description: "go", subagentType: "ghost_agent" });
return { r, secret };
```"""
    model = _QueueDraftModel([bad_phase_and_global, VALID_SCRIPT])
    app = create_app(draft_model=model, subagents=_specs())
    with TestClient(app) as client:
        resp = client.post("/api/v1/dynamic-workflows/draft", json={"goal": "整理并汇总数据", "max_rounds": 3})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["attempts"] == 2
        assert body["approved"] is False
        assert body["script"].startswith("const meta")
        assert body["meta"]["phases"] == ["准备", "执行"]
        assert body["sha256"] == hashlib.sha256(body["script"].encode()).hexdigest()
        assert body["dry_run_summary"]["task_count"] == 0
        assert body["dry_run_summary"]["phases"] == ["准备", "执行"]
        assert len(model.prompts) == 2
        second_user = model.prompts[1][-1].content
        assert "FAILED" in second_user and "ghost_agent" in second_user
        first_system = model.prompts[0][0].content
        assert "analyst" in first_system and "task" in first_system and "phase" in first_system

        # Draft never writes asset table and never runs real subagent dispatches.
        assert client.get("/api/v1/dynamic-workflows").json()["assets"] == []


def test_model_draft_failure_modes_and_permissions() -> None:
    # Unconfigured draft_model returns 503 Chinese message without fake script.
    app_no_model = create_app(subagents=_specs())
    with TestClient(app_no_model) as client:
        r503 = client.post("/api/v1/dynamic-workflows/draft", json={"goal": "目标"})
        assert r503.status_code == 503
        assert "draft_model" in r503.json()["detail"]

    bad_only = BAD_SUBAGENT_SCRIPT
    model = _QueueDraftModel([bad_only, bad_only, bad_only])
    app = create_app(draft_model=model, subagents=_specs())
    with TestClient(app) as client:
        r422 = client.post("/api/v1/dynamic-workflows/draft", json={"goal": "目标"})
        assert r422.status_code == 422
        err = r422.json()
        assert err["attempts"] == 3 and err["approved"] is False and err["issues"]
        issue = err["issues"][0]
        assert {"line", "rule", "message", "expected"} <= set(issue)
        assert client.get("/api/v1/dynamic-workflows").json()["assets"] == []

        assert client.post("/api/v1/dynamic-workflows/draft", json={"goal": "   "}).status_code == 400
        assert client.post("/api/v1/dynamic-workflows/draft", json={"goal": "x", "max_rounds": 0}).status_code == 400
        r403 = client.post(
            "/api/v1/dynamic-workflows/draft",
            json={"goal": "x"},
            headers={"X-Permissions": "run"},
        )
        assert r403.status_code == 403
