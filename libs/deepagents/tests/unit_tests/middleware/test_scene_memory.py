"""Offline tests for scene memory trails, scene_id resolution, and plan replay."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from langchain.agents.middleware.todo import TodoListMiddleware
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool

from deepagents import SceneMemoryMiddleware, SceneMemoryStore, create_deep_agent
from deepagents.backends.filesystem import FilesystemBackend
from deepagents.middleware.scene_memory import DEFAULT_SCENE_ID, SCENE_CASE_SCHEMA_VERSION
from tests.unit_tests.chat_model import GenericFakeChatModel

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def backend(tmp_path: Path) -> FilesystemBackend:
    return FilesystemBackend(root_dir=tmp_path, virtual_mode=True)


@pytest.fixture
def store(backend: FilesystemBackend) -> SceneMemoryStore:
    return SceneMemoryStore(backend=backend)


def test_unsafe_scene_and_run_ids_are_rejected(store: SceneMemoryStore) -> None:
    bad_ids = ["", "   ", ".", "..", "../x", "a/b", "a\\b", "a\x00b", "a\nb", "a\x7fb"]
    for bad in bad_ids:
        with pytest.raises(ValueError, match="scene_id"):
            store.list_runs(bad)
        with pytest.raises(ValueError, match="run_id"):
            store.record_run_receipt("ok-scene", bad, "success")


@pytest.mark.parametrize(
    "bad_root",
    ["relative", "/memory/../escape", "/memory\\escape", "/memory\n"],
)
def test_unsafe_memory_root_is_rejected(backend: FilesystemBackend, bad_root: str) -> None:
    with pytest.raises(ValueError, match="memory_root"):
        SceneMemoryStore(backend=backend, memory_root=bad_root)


def test_scene_id_state_and_default_resolution(tmp_path: Path) -> None:
    backend = FilesystemBackend(root_dir=tmp_path, virtual_mode=True)
    middleware = SceneMemoryMiddleware(backend=backend, agent_id="agent-default", suspect_failure_threshold=2)
    model = GenericFakeChatModel(messages=iter([AIMessage(content="one"), AIMessage(content="two"), AIMessage(content="three")]))
    agent = create_deep_agent(model=model, middleware=[middleware], name="graph-name")

    first = agent.invoke({"messages": [HumanMessage(content="hi")], "scene_id": "explicit-scene"}, config={"run_id": "run-explicit"})
    assert first["scene_id"] == "explicit-scene"
    assert first["run_id"] == "run-explicit"

    second = agent.invoke({"messages": [HumanMessage(content="hi")]}, config={"run_id": "run-agent-default"})
    assert second["scene_id"] == "agent-default"

    graph_fallback = SceneMemoryMiddleware(backend=backend)
    model_two = GenericFakeChatModel(messages=iter([AIMessage(content="a"), AIMessage(content="b")]))
    agent_two = create_deep_agent(model=model_two, middleware=[graph_fallback], name="named-graph")
    third = agent_two.invoke({"messages": [HumanMessage(content="hi")]})
    assert third["scene_id"] == "named-graph"
    assert third["run_id"]
    fourth = agent_two.invoke({"messages": [HumanMessage(content="hi")]})
    assert fourth["scene_id"] == "named-graph"
    assert fourth["run_id"] != third["run_id"]

    bare_backend = FilesystemBackend(root_dir=tmp_path / "bare", virtual_mode=True)
    middleware_bare = SceneMemoryMiddleware(backend=bare_backend)
    agent_bare = create_deep_agent(model=GenericFakeChatModel(messages=iter([AIMessage(content="b")])), middleware=[middleware_bare])
    bare = agent_bare.invoke({"messages": [HumanMessage(content="hi")]})
    assert bare["scene_id"] == DEFAULT_SCENE_ID


def test_scene_recall_replay_and_idempotency(store: SceneMemoryStore, tmp_path: Path) -> None:
    todos_one = [{"content": "collect", "status": "completed"}, {"content": "verify", "status": "in_progress"}]
    tools_one = [
        {"index": 0, "name": "search", "args": {"q": "x"}, "status": "success", "result": "found"},
        {"index": 1, "name": "write", "args": {"path": "a.txt"}, "status": "success", "result": "ok"},
    ]
    first = store.record_run_receipt(
        "invoice",
        "run-1",
        "success",
        cited_memory_ids=["m1"],
        evidence_chunk_ids=["c1", "c2"],
        evidence=["invoice total matched"],
        todos=todos_one,
        tool_calls=tools_one,
        agent_id="agent-a",
    )
    store.record_run_receipt("other-scene", "other-run", "success", todos=[{"content": "other", "status": "completed"}])
    store.record_run_receipt("invoice", "run-2", "failure", cited_memory_ids=["m1"], todos=[{"content": "second", "status": "pending"}])

    # Idempotent rewrite updates run-1 without moving or duplicating it.
    updated = store.record_run_receipt(
        "invoice",
        "run-1",
        "success",
        cited_memory_ids=["m1"],
        evidence_chunk_ids=["c1", "c2"],
        evidence=["invoice total matched"],
        todos=todos_one,
        tool_calls=tools_one,
        agent_id="agent-a",
    )
    runs = store.list_runs("invoice")
    assert [item["run_id"] for item in runs] == ["run-1", "run-2"]
    assert [item["sequence"] for item in runs] == [1, 2]
    assert [item["outcome"] for item in runs] == ["success", "failure"]

    replayed = store.replay_plan("invoice", "run-1")
    assert replayed == first == updated
    assert replayed["todos"] == todos_one
    assert replayed["tool_calls"] == tools_one
    assert replayed["schema_version"] == SCENE_CASE_SCHEMA_VERSION
    assert replayed["outcome"] == "success"
    assert replayed["cited"] == ["m1"]

    case_text = (tmp_path / "memory" / "scenes" / "invoice" / "cases" / "run-1.md").read_text(encoding="utf-8")
    assert "# Run run-1" in case_text
    assert "```json\n" in case_text
    payload = json.loads(case_text.split("```json\n", 1)[1].rsplit("\n```", 1)[0])
    assert payload["run_id"] == "run-1"
    assert payload["scene_id"] == "invoice"
    assert payload["outcome"] == "success"
    assert payload["evidence_chunk_ids"] == ["c1", "c2"]


async def test_async_store_and_custom_root(backend: FilesystemBackend, tmp_path: Path) -> None:
    custom = SceneMemoryStore(backend=backend, memory_root="/custom-memory/")
    await custom.aupsert_entry("review", "Check totals", memory_id="m1")
    await custom.arecord_run_receipt(
        "review",
        "arun-1",
        "success",
        cited_memory_ids=["m1"],
        todos=[{"content": "step", "status": "completed"}],
        tool_calls=[{"index": 0, "name": "t", "args": {}}],
    )
    runs = await custom.alist_runs("review")
    assert [r["run_id"] for r in runs] == ["arun-1"]
    replayed = await custom.areplay_plan("review", "arun-1")
    assert replayed["todos"] == [{"content": "step", "status": "completed"}]
    assert replayed["tool_calls"] == [{"index": 0, "name": "t", "args": {}}]
    assert (tmp_path / "custom-memory" / "scenes" / "review" / "cases" / "arun-1.md").exists()


async def test_create_deep_agent_async_and_sync_persist_plan(tmp_path: Path) -> None:
    @tool
    def lookup(code: str) -> str:
        """Look up an invoice code."""
        return f"total for {code}: 100"

    todos = [
        {"content": "look up total", "status": "in_progress"},
        {"content": "report total", "status": "pending"},
    ]
    scripted = [
        AIMessage(
            content="",
            tool_calls=[
                {"name": "write_todos", "args": {"todos": todos}, "id": "tc0", "type": "tool_call"},
                {"name": "lookup", "args": {"code": "INV-1"}, "id": "tc1", "type": "tool_call"},
            ],
        ),
        AIMessage(
            content="",
            tool_calls=[{"name": "lookup", "args": {"code": "INV-2"}, "id": "tc2", "type": "tool_call"}],
        ),
        AIMessage(content="done"),
    ]
    for mode in ("sync", "async"):
        root = tmp_path / mode
        backend_local = FilesystemBackend(root_dir=root, virtual_mode=True)
        middleware = SceneMemoryMiddleware(backend=backend_local)
        model = GenericFakeChatModel(messages=iter(list(scripted)))
        agent = create_deep_agent(model=model, tools=[lookup], middleware=[TodoListMiddleware(), middleware])
        payload = {"messages": [HumanMessage(content="go")], "scene_id": "billing", "run_id": f"r-{mode}"}
        if mode == "sync":
            result = agent.invoke(payload)
        else:
            result = await agent.ainvoke(payload)
        assert result["scene_id"] == "billing"
        assert result["run_id"] == f"r-{mode}"

        replay = middleware.store.replay_plan("billing", f"r-{mode}")
        assert replay["todos"] == todos
        names = [step["name"] for step in replay["tool_calls"]]
        assert names == ["write_todos", "lookup", "lookup"]
        assert [step["args"] for step in replay["tool_calls"][1:]] == [{"code": "INV-1"}, {"code": "INV-2"}]
        assert replay["tool_calls"][1]["result"] == "total for INV-1: 100"
