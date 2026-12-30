"""Live Postgres cross-track integration tests (Ticket 21).

Runs ONLY against `WORKFLOW_PLATFORM_TEST_PG_DSN` when its database name is
`workflow_t21`; skips cleanly in CI without the env var or reachable database.
Never touches `workflow_test` or any other database.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections import Counter
from typing import TYPE_CHECKING, Self

import psycopg
import pytest
from deepagents import SceneMemoryStore
from deepagents.backends import StoreBackend
from fastapi.testclient import TestClient
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.memory import InMemoryStore

from workflow_platform.cross_track.scene_ids import node_scene_id, phase_scene_id, workflow_scene_id
from workflow_platform.registry import AgentTemplate, default_agent_registry
from workflow_platform.server import PlatformSettings, create_app

if TYPE_CHECKING:
    from langchain_core.messages import BaseMessage

DSN = os.environ.get("WORKFLOW_PLATFORM_TEST_PG_DSN", "")


def _dsn_dbname(dsn: str) -> str:
    if not dsn:
        return ""
    parts = dict(item.split("=", 1) for item in dsn.split() if "=" in item) if "://" not in dsn else {}
    if parts:
        return parts.get("dbname", "")
    tail = dsn.split("?", 1)[0].rstrip("/")
    return tail.rsplit("/", 1)[-1]


def _pg_reachable(dsn: str) -> bool:
    if not dsn:
        return False
    try:
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
    except psycopg.Error:
        return False
    return True


if not DSN:
    pytest.skip("WORKFLOW_PLATFORM_TEST_PG_DSN not set", allow_module_level=True)
if _dsn_dbname(DSN) != "workflow_t21":
    pytest.skip("Refusing to run cross-track PG tests outside database workflow_t21", allow_module_level=True)
if not _pg_reachable(DSN):
    pytest.skip("Configured workflow_t21 Postgres is unreachable", allow_module_level=True)


def _sys_text(messages: list[BaseMessage]) -> str:
    return "\n".join(str(m.content) for m in messages if isinstance(m, SystemMessage))


class _FnModel(BaseChatModel):
    fn: object = None

    def __init__(self, fn) -> None:
        super().__init__(fn=fn)

    @property
    def _llm_type(self) -> str:
        return "pg-t21-fn"

    def bind_tools(self, tools: object, **kwargs: object) -> Self:
        del tools, kwargs
        return self

    def _generate(self, messages: list[BaseMessage], stop: object = None, run_manager: object = None, **kwargs: object) -> ChatResult:
        del stop, run_manager, kwargs
        return ChatResult(generations=[ChatGeneration(message=self.fn(list(messages)))])


def _usage(content: str = "", tool_calls: list[dict] | None = None, tokens: int = 30) -> AIMessage:
    return AIMessage(
        content=content,
        tool_calls=tool_calls or [],
        usage_metadata={"input_tokens": tokens - 8, "output_tokens": 8, "total_tokens": tokens},
        response_metadata={"model_name": "pg-t21-fake"},
    )


def _wait_status(client: TestClient, run_id: str, wanted: str, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    detail: dict = {}
    while time.monotonic() < deadline:
        detail = client.get(f"/api/v1/runs/{run_id}").json()
        if detail.get("status") == wanted:
            return detail
        if wanted != "failed" and detail.get("status") == "failed":
            pytest.fail(f"run failed unexpectedly: {detail}")
        time.sleep(0.05)
    pytest.fail(f"run {run_id} did not reach {wanted}: {detail}")


def _store() -> SceneMemoryStore:
    return SceneMemoryStore(backend=StoreBackend(store=InMemoryStore(), namespace=lambda _rt: ("t21-pg-scene",)))


async def _seed(store: SceneMemoryStore, scene_id: str, marker: str) -> None:
    await store.aconsolidate(scene_id, playbook_format="sections", distiller=lambda _p: {"steps": [marker]})


def test_pg_fixed_model_agent_scene_receipts_playbook_and_limits() -> None:
    suffix = uuid.uuid4().hex[:10]
    wf_id = f"pgt21_fixed_{suffix}"
    marker = f"PG_FIXED_MARKER_{suffix}"
    store = _store()
    node_scene = node_scene_id(wf_id, "ai_step")
    systems: list[str] = []

    def _respond(messages: list[BaseMessage]) -> AIMessage:
        systems.append(_sys_text(messages))
        return _usage('{"text": "pg ok"}')

    registry = default_agent_registry()
    registry.register(
        AgentTemplate(
            agent_ref="pg_guarded",
            title="PG 护栏代理",
            input_schema={"type": "object"},
            output_schema={"type": "object"},
            runner=lambda _i: {"text": "fallback"},
            model=_FnModel(_respond),
        )
    )
    settings = PlatformSettings(checkpointer_mode="postgres", database_url=DSN)
    app = create_app(settings, agent_registry=registry, scene_memory_store=store, playbook_format="sections")
    with TestClient(app) as client:
        assert isinstance(client.app.state.checkpointer, AsyncPostgresSaver)
        client.portal.call(_seed, store, node_scene, marker)
        ir = {
            "schema_version": "1.0",
            "workflow_id": wf_id,
            "title": "PG 跨轨固定流程",
            "input_schema": {"type": "object", "properties": {"topic": {"type": "string"}}, "required": ["topic"]},
            "output_schema": {"type": "object", "properties": {"text": {"type": "string"}}},
            "nodes": [
                {"id": "start", "type": "start", "config": {"title": "开始"}},
                {
                    "id": "ai_step",
                    "type": "agent",
                    "config": {
                        "title": "AI 节点",
                        "agent_ref": "pg_guarded",
                        "inputs": {"topic": {"type": "ref", "content": ["start", "topic"]}},
                        "limits": {"model_call_run_limit": 4, "tool_call_run_limit": 4},
                        "model_exit_behavior": "error",
                    },
                },
                {
                    "id": "end",
                    "type": "end",
                    "config": {"title": "结束", "outputs": {"text": {"type": "ref", "content": ["ai_step", "text"]}}},
                },
            ],
            "edges": [{"id": "e1", "source": "start", "target": "ai_step"}, {"id": "e2", "source": "ai_step", "target": "end"}],
        }
        assert client.put(f"/api/v1/workflows/{wf_id}/draft", json={"draft_ir": ir}).status_code == 200
        assert client.post(f"/api/v1/workflows/{wf_id}/publish", json={"change_note": "t21 pg"}).status_code == 200
        rid = client.post(f"/api/v1/modules/{wf_id}/runs", json={"input": {"topic": "pg"}}).json()["run_id"]
        detail = _wait_status(client, rid, "succeeded")
        assert detail["node_states"]["ai_step"]["playbook_injected"] is True
        assert systems and marker in systems[0]
        replay = client.get(f"/api/v1/scenes/{node_scene}/runs/{rid}/replay").json()
        assert replay["outcome"] == "success" and replay["todos"]
        flow_runs = client.get(f"/api/v1/scenes/{workflow_scene_id(wf_id)}/runs").json()["runs"]
        assert [r["run_id"] for r in flow_runs].count(rid) == 1
        with psycopg.connect(DSN) as conn:
            row = conn.execute("SELECT status, workflow_id FROM runs WHERE run_id=%s", (rid,)).fetchone()
        assert row is not None and row[0] == "succeeded"


def _pg_subagents(counters: Counter[str], systems_seen: list[str]) -> list[dict]:
    @tool
    def work(q: str) -> str:
        """Read-only query."""
        counters["work"] += 1
        return f"ok:{q}"

    @tool
    def sensitive_write(path: str) -> str:
        """Write requiring approval."""
        counters["write"] += 1
        return f"wrote:{path}"

    def _child(messages: list[BaseMessage]) -> AIMessage:
        systems_seen.append(_sys_text(messages))
        names = [str(m.name) for m in messages if m.type == "tool"]
        counters["model"] += 1
        if "work" not in names:
            return _usage(tool_calls=[{"name": "work", "args": {"q": "pg"}, "id": "pg_w1"}])
        if "sensitive_write" not in names:
            return _usage(tool_calls=[{"name": "sensitive_write", "args": {"path": "pg.txt"}, "id": "pg_s1"}], tokens=35)
        return _usage("child complete", tokens=25)

    return [
        {
            "name": "analyst",
            "description": "pg analyst",
            "model": _FnModel(_child),
            "tools": [work, sensitive_write],
            "interrupt_on": {"sensitive_write": True},
        }
    ]


def test_pg_dynamic_launch_and_runtime_approval_scene_receipts() -> None:
    suffix = uuid.uuid4().hex[:10]
    name = f"pgt21_dyn_{suffix}"
    store = _store()
    marker = f"PG_DYN_MARKER_{suffix}"
    counters: Counter[str] = Counter()
    systems_seen: list[str] = []
    subagents = _pg_subagents(counters, systems_seen)
    script = (
        f'const meta = {{ name: "{name}", description: "pg", phases: ["起草", "交付"] }};\n'
        'phase("起草");\n'
        'const a = await task({ description: "draft", subagentType: "analyst" });\n'
        'phase("交付");\n'
        "return { a };\n"
    )
    settings = PlatformSettings(checkpointer_mode="postgres", database_url=DSN)
    app = create_app(settings, subagents=subagents, scene_memory_store=store, model_call_run_limit=8, tool_call_run_limit=8)
    with TestClient(app) as client:
        client.portal.call(_seed, store, phase_scene_id(name, "起草"), marker)
        reg = client.post(
            "/api/v1/dynamic-workflows",
            json={"name": name, "script": script, "owner": "pg-t21", "risk": "medium", "approved": True, "approval_required": True},
        )
        assert reg.status_code == 200, reg.text
        started = client.post(f"/api/v1/dynamic-workflows/{name}/runs", json={"input": {}, "version": 1})
        assert started.status_code == 200, started.text
        rid = started.json()["run_id"]
        assert started.json()["status"] == "interrupted"

        # Launch approval via approval center API.
        launch_pending = client.get(f"/api/v1/interrupts?status=pending&run_id={rid}").json()["interrupts"]
        assert len(launch_pending) == 1 and launch_pending[0]["node_id"] == "workflow_launch"
        r1 = client.post(
            f"/api/v1/runs/{rid}/interrupts/{launch_pending[0]['interrupt_id']}/resume",
            json={"decision": "approve", "comment": "launch ok", "request_id": f"{suffix}-l"},
        )
        assert r1.status_code == 200, r1.text

        # Runtime nested HITL interrupt_on pause.
        deadline = time.monotonic() + 15.0
        rt_pending: list[dict] = []
        while time.monotonic() < deadline:
            rt_pending = [
                i for i in client.get(f"/api/v1/interrupts?status=pending&run_id={rid}").json()["interrupts"] if i["node_id"] != "workflow_launch"
            ]
            if rt_pending:
                break
            time.sleep(0.05)
        assert len(rt_pending) == 1
        assert any(marker in s for s in systems_seen)
        assert counters["work"] == 1 and counters["write"] == 0

        r2 = client.post(
            f"/api/v1/runs/{rid}/interrupts/{rt_pending[0]['interrupt_id']}/resume",
            json={"decision": "approve", "comment": "write ok", "request_id": f"{suffix}-r"},
        )
        assert r2.status_code == 200, r2.text
        detail = _wait_status(client, rid, "succeeded")
        assert detail["total_tokens"] > 0 and detail["cost_usd"] > 0
        assert counters["work"] == 1 and counters["write"] == 1

        for phase in ("起草", "交付"):
            replay = client.get(f"/api/v1/scenes/{phase_scene_id(name, phase)}/runs/{rid}/replay")
            assert replay.status_code == 200 and replay.json()["outcome"] == "success"
        flow_runs = client.get(f"/api/v1/scenes/{workflow_scene_id(name)}/runs").json()["runs"]
        assert [r["run_id"] for r in flow_runs].count(rid) == 1


def _sse_json_events(client: TestClient, run_id: str) -> list[dict]:
    text = client.get(f"/api/v1/runs/{run_id}/stream?last_event_id=0").text
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


def test_pg_dynamic_restart_resume_task_cache_and_settled_cost_once() -> None:
    suffix = uuid.uuid4().hex[:10]
    name = f"pgt21_restart_{suffix}"
    counters: Counter[str] = Counter()

    @tool
    def step_one_tool(step: str) -> str:
        """Side-effect step one tool."""
        counters["step_one"] += 1
        return f"did:{step}"

    @tool
    def sensitive_write(path: str) -> str:
        """Gated write tool."""
        counters["write"] += 1
        return f"wrote:{path}"

    def _model(messages: list[BaseMessage]) -> AIMessage:
        human = next((str(m.content) for m in reversed(messages) if m.type == "human"), "")
        names = [str(m.name) for m in messages if m.type == "tool"]
        if "first task" in human:
            if "step_one_tool" not in names:
                return _usage(tool_calls=[{"name": "step_one_tool", "args": {"step": "s1"}, "id": "s1"}])
            return _usage("t1 done")
        if "sensitive_write" not in names:
            return _usage(tool_calls=[{"name": "sensitive_write", "args": {"path": "pg-out.txt"}, "id": "s2"}])
        return _usage("t2 done")

    subagents = [
        {
            "name": "worker",
            "description": "pg restart worker",
            "model": _FnModel(_model),
            "tools": [step_one_tool, sensitive_write],
            "interrupt_on": {"sensitive_write": {"allowed_decisions": ["approve", "reject"]}},
        }
    ]
    script = (
        f'const meta = {{ name: "{name}", description: "pg restart", phases: ["准备", "执行"] }};\n'
        'phase("准备");\n'
        'const a = await task({ description: "first task job", subagentType: "worker" });\n'
        'phase("执行");\n'
        'const b = await task({ description: "second write job", subagentType: "worker" });\n'
        "return { a, b };\n"
    )
    settings = PlatformSettings(checkpointer_mode="postgres", database_url=DSN)
    run_id = ""
    thread_id = ""
    interrupt_id = ""

    with TestClient(create_app(settings, subagents=subagents, scene_memory_store=_store(), model_call_run_limit=8, tool_call_run_limit=8)) as client1:
        reg = client1.post(
            "/api/v1/dynamic-workflows",
            json={"name": name, "script": script, "owner": "pg-t21", "risk": "high", "approved": True, "approval_required": False},
        )
        assert reg.status_code == 200, reg.text
        rid = client1.post(f"/api/v1/dynamic-workflows/{name}/runs", json={"input": {}, "require_launch_approval": False}).json()["run_id"]
        run_id = rid
        paused = _wait_status(client1, rid, "interrupted")
        interrupt_id = str(paused["interrupt_id"])
        detail_row = client1.get(f"/api/v1/runs/{rid}").json()
        thread_id = str(detail_row["thread_id"])
        assert counters["step_one"] == 1 and counters["write"] == 0

    # First app fully closed: rebuild a brand new FastAPI app over the same Postgres DSN.
    store2 = _store()
    with TestClient(create_app(settings, subagents=subagents, scene_memory_store=store2, model_call_run_limit=8, tool_call_run_limit=8)) as client2:
        resumed = client2.post(
            f"/api/v1/runs/{run_id}/interrupts/{interrupt_id}/resume",
            json={"decision": "approve", "comment": "restart ok", "request_id": f"{suffix}-restart"},
        )
        assert resumed.status_code == 200, resumed.text
        final = _wait_status(client2, run_id, "succeeded")
        assert counters["step_one"] == 1 and counters["write"] == 1
        assert final["output"]["result"] == {"a": "t1 done", "b": "t2 done"}

        events = _sse_json_events(client2, run_id)
        settled = [e for e in events if e.get("type") == "cost.settled"]
        assert len(settled) == 1
        sdata = settled[0]["data"]
        assert sdata["total_tokens"] == final["total_tokens"] and final["total_tokens"] > 0
        root_cost = client2.get(f"/api/v1/runs/{run_id}/root-cost").json()
        assert root_cost["settled"] is True and root_cost["total_tokens"] == final["total_tokens"]

    with psycopg.connect(DSN) as conn:
        row = conn.execute("SELECT COUNT(*) FROM dynamic_task_cache WHERE thread_id=%s", (thread_id,)).fetchone()
    assert row is not None and int(row[0]) >= 1
