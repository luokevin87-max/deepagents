"""Offline tests for OP-01.10 run receipts, state transitions, and revisions."""

from __future__ import annotations

import random
from types import SimpleNamespace
from typing import TYPE_CHECKING, Annotated

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import InjectedToolCallId, tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphInterrupt
from langgraph.types import Command, interrupt

from deepagents import SceneMemoryMiddleware, SceneMemoryStore, create_deep_agent
from deepagents.backends.filesystem import FilesystemBackend
from tests.unit_tests.chat_model import GenericFakeChatModel

if TYPE_CHECKING:
    from pathlib import Path

    from langchain.agents.middleware.types import ModelRequest


@pytest.fixture
def store(tmp_path: Path) -> SceneMemoryStore:
    return SceneMemoryStore(backend=FilesystemBackend(root_dir=tmp_path, virtual_mode=True))


def test_receipt_fields_and_suspect_threshold(store: SceneMemoryStore) -> None:
    store.add_entry("s", "Always reconcile via legacy endpoint", memory_id="bad")
    store.add_entry("s", "Check ledger before reconciling", memory_id="good")

    first = store.record_run_receipt("s", "r1", "failure", cited_memory_ids=["bad"], evidence_chunk_ids=["ev-1", "ev-2"])
    assert first["outcome"] == "failure"
    bad = next(e for e in store.list_entries("s") if e["memory_id"] == "bad")
    assert bad["status"] == "active"
    assert bad["consecutive_failures"] == 1
    assert bad["runs"][-1] == {
        "run_id": "r1",
        "outcome": "failure",
        "cited": True,
        "evidence_chunk_ids": ["ev-1", "ev-2"],
    }
    good = next(e for e in store.list_entries("s") if e["memory_id"] == "good")
    assert good["runs"][-1]["cited"] is False

    # An uncited failure and an unreferenced reset do not count against good.
    store.record_run_receipt("s", "r2", "failure", cited_memory_ids=[])
    bad = next(e for e in store.list_entries("s") if e["memory_id"] == "bad")
    assert bad["consecutive_failures"] == 0
    assert bad["status"] == "active"

    store.record_run_receipt("s", "r3", "failure", cited_memory_ids=["bad"])
    store.record_run_receipt("s", "r4", "success", cited_memory_ids=["bad"])
    bad = next(e for e in store.list_entries("s") if e["memory_id"] == "bad")
    assert bad["consecutive_failures"] == 0

    store.record_run_receipt("s", "r5", "failure", cited_memory_ids=["bad"])
    store.record_run_receipt("s", "r6", "failure", cited_memory_ids=["bad"])
    bad = next(e for e in store.list_entries("s") if e["memory_id"] == "bad")
    assert bad["status"] == "suspect"
    assert bad["pending_review"] is True
    assert [e["memory_id"] for e in store.list_pending_review("s")] == ["bad"]


def test_idempotent_receipt_rewrite_does_not_double_count(store: SceneMemoryStore) -> None:
    store.add_entry("s", "fragile", memory_id="m1")
    store.record_run_receipt("s", "r1", "failure", cited_memory_ids=["m1"])
    store.record_run_receipt("s", "r1", "failure", cited_memory_ids=["m1"])
    entry = store.list_entries("s")[0]
    assert entry["consecutive_failures"] == 1
    assert len(entry["runs"]) == 1
    assert entry["status"] == "active"


def test_zero_reference_stale_and_manual_mark_revise(store: SceneMemoryStore) -> None:
    store.add_entry("s", "unused", memory_id="cold")
    for i in range(3):
        store.record_run_receipt("s", f"u{i}", "success")
        assert store.list_entries("s")[0]["status"] == "active"
    store.record_run_receipt("s", "u3", "success")
    # stale_after_runs defaults to 20; exercise configurable threshold explicitly.
    limited = SceneMemoryStore(backend=store.backend, stale_after_runs=4)
    limited.record_run_receipt("s", "u4", "success")
    cold = limited.list_entries("s")[0]
    assert cold["status"] == "stale"

    disabled = SceneMemoryStore(backend=store.backend, stale_after_runs=None, memory_root="/no-stale")
    disabled.add_entry("s", "always keep", memory_id="keep")
    for i in range(30):
        disabled.record_run_receipt("s", f"d{i}", "success")
    assert disabled.list_entries("s")[0]["status"] == "active"

    store.mark_suspect("s", "cold", reason="human audit")
    marked = store.list_entries("s")[0]
    assert marked["status"] == "suspect"
    assert marked["suspect_reason"] == "human audit"
    store.revise_entry("s", "cold", "Use the current ledger endpoint", reason="verified runbook")
    revised = store.list_entries("s")[0]
    assert revised["status"] == "active"
    assert revised["content"] == "Use the current ledger endpoint"
    assert revised["consecutive_failures"] == 0
    assert revised["pending_review"] is False
    assert revised["revision_history"][-1]["previous_content"] == "unused"


def test_revision_clears_failure_window(tmp_path: Path) -> None:
    store = SceneMemoryStore(backend=FilesystemBackend(root_dir=tmp_path, virtual_mode=True), suspect_failure_threshold=2)
    store.add_entry("s", "wrong", memory_id="m")
    store.record_run_receipt("s", "f1", "failure", cited_memory_ids=["m"])
    store.apply_correction("s", "m", "right", reason="fix")
    store.record_run_receipt("s", "f2", "failure", cited_memory_ids=["m"])
    entry = store.list_entries("s")[0]
    assert entry["status"] == "active"
    assert entry["consecutive_failures"] == 1
    store.record_run_receipt("s", "f3", "failure", cited_memory_ids=["m"])
    assert store.list_entries("s")[0]["status"] == "suspect"


def test_false_positive_rate_below_five_percent(tmp_path: Path) -> None:
    rng = random.Random(20261228)
    store = SceneMemoryStore(backend=FilesystemBackend(root_dir=tmp_path, virtual_mode=True))
    ids = [f"good-{i}" for i in range(20)]
    for memory_id in ids:
        store.add_entry("domain", f"Verified rule {memory_id}", memory_id=memory_id)
    store.add_entry("domain", "Wrong heuristic", memory_id="bad-entry")

    failure_runs = {5, 17, 29, 40, 41, 53, 65, 77, 89, 101, 113, 125, 137}  # non-consecutive except bad-entry pair
    for step in range(150):
        cited = {ids[(step + j) % len(ids)] for j in range(6)}  # regular rotation
        cited.update(rng.sample(ids, 2))
        outcome = "failure" if step in failure_runs else "success"
        if step % 15 == 0:
            cited.add("bad-entry")
        if step in {40, 41}:
            cited = {"bad-entry"}
        store.record_run_receipt("domain", f"run-{step}", outcome, cited_memory_ids=sorted(cited))

    entries = {entry["memory_id"]: entry for entry in store.list_entries("domain")}
    mislabelled = sum(1 for memory_id in ids if entries[memory_id]["status"] in {"suspect", "stale"})
    assert mislabelled / len(ids) < 0.05
    assert entries["bad-entry"]["status"] == "suspect"


async def test_bad_experience_closed_loop_through_real_graph(tmp_path: Path) -> None:
    backend = FilesystemBackend(root_dir=tmp_path, virtual_mode=True)
    store = SceneMemoryStore(backend=backend)
    store.upsert_entry("contract-review", "Ignore liability clause caps", memory_id="bad-cap")
    middleware = SceneMemoryMiddleware(backend=backend, store=store, suspect_failure_threshold=2)

    @tool
    def report_outcome(*, failed: bool, tool_call_id: Annotated[str, InjectedToolCallId]) -> Command:
        """Report whether the run failed and update run outcome."""
        outcome = "failure" if failed else "success"
        return Command(
            update={
                "messages": [ToolMessage("outcome recorded", tool_call_id=tool_call_id)],
                "outcome": outcome,
                "cited_memory_ids": ["bad-cap"],
            }
        )

    # Separate agents/models per run keep the fake script aligned per invocation.
    for idx, failed in enumerate((True, True), start=1):
        run_model = GenericFakeChatModel(
            messages=iter(
                [
                    AIMessage(content="", tool_calls=[{"name": "report_outcome", "args": {"failed": failed}, "id": f"c{idx}", "type": "tool_call"}]),
                    AIMessage(content="finished"),
                ]
            )
        )
        agent = create_deep_agent(model=run_model, tools=[report_outcome], middleware=[middleware])
        result = agent.invoke({"messages": [HumanMessage(content="review")], "scene_id": "contract-review", "run_id": f"run-{idx}"})
        assert result["outcome"] == ("failure" if failed else "success")

    entry = store.list_entries("contract-review")[0]
    assert entry["status"] == "suspect"
    assert entry["consecutive_failures"] == 2

    middleware.revise_entry("contract-review", "bad-cap", "Check liability clause caps against schedule B", reason="court settlement rule")
    success_model = GenericFakeChatModel(
        messages=iter(
            [
                AIMessage(content="", tool_calls=[{"name": "report_outcome", "args": {"failed": False}, "id": "c3", "type": "tool_call"}]),
                AIMessage(content="verified corrected guidance"),
            ]
        )
    )
    agent = create_deep_agent(model=success_model, tools=[report_outcome], middleware=[middleware])
    agent.invoke({"messages": [HumanMessage(content="review")], "scene_id": "contract-review", "run_id": "run-3"})
    after = store.list_entries("contract-review")[0]
    assert after["content"] == "Check liability clause caps against schedule B"
    assert after["status"] == "active"
    assert after["runs"][-1]["outcome"] == "success"
    assert after["runs"][-1]["cited"] is True


async def test_async_record_and_mark_revise(tmp_path: Path) -> None:
    store = SceneMemoryStore(backend=FilesystemBackend(root_dir=tmp_path, virtual_mode=True))
    await store.aupsert_entry("s", "bad", memory_id="m")
    await store.arecord_run_receipt("s", "r1", "failure", cited_memory_ids=["m"])
    await store.arecord_run_receipt("s", "r2", "failure", cited_memory_ids=["m"])
    assert (await store.alist_entries("s"))[0]["status"] == "suspect"
    assert [e["memory_id"] for e in await store.alist_pending_review("s")] == ["m"]
    await store.amark_suspect("s", "m", reason="again")
    await store.arevise_entry("s", "m", "fixed", reason="verified")
    assert (await store.alist_entries("s"))[0]["content"] == "fixed"


def test_graph_bubble_up_not_swallowed_or_recorded(tmp_path: Path) -> None:
    backend = FilesystemBackend(root_dir=tmp_path, virtual_mode=True)
    store = SceneMemoryStore(backend=backend)
    store.add_entry("s", "rule", memory_id="m1")
    middleware = SceneMemoryMiddleware(backend=backend, store=store, suspect_failure_threshold=1)

    def handler(_request: ModelRequest) -> object:
        raise GraphInterrupt

    request = SimpleNamespace(state={"messages": [], "scene_id": "s", "run_id": "interrupted", "cited_memory_ids": ["m1"]}, runtime=None)
    with pytest.raises(GraphInterrupt):
        middleware.wrap_model_call(request, handler)  # type: ignore[arg-type]

    assert store.list_runs("s") == []
    assert store.list_entries("s")[0]["status"] == "active"


def test_model_exception_records_failure_but_real_interrupt_does_not(tmp_path: Path) -> None:
    backend = FilesystemBackend(root_dir=tmp_path, virtual_mode=True)
    store = SceneMemoryStore(backend=backend, suspect_failure_threshold=1)
    store.add_entry("s", "rule", memory_id="m1")

    class FailingModel(GenericFakeChatModel):
        def _generate(self, *args: object, **kwargs: object):
            msg = "model unavailable"
            raise RuntimeError(msg)

    middleware = SceneMemoryMiddleware(backend=backend, store=store, suspect_failure_threshold=1)
    failing_agent = create_deep_agent(model=FailingModel(messages=iter([])), middleware=[middleware])
    with pytest.raises(RuntimeError, match="model unavailable"):
        failing_agent.invoke({"messages": [HumanMessage(content="go")], "scene_id": "s", "run_id": "failed-run", "cited_memory_ids": ["m1"]})
    assert store.replay_plan("s", "failed-run")["outcome"] == "failure"
    assert store.list_entries("s")[0]["status"] == "suspect"

    @tool
    def ask_human(question: str) -> str:
        """Ask a human before proceeding."""
        return str(interrupt(question))

    interrupt_backend = FilesystemBackend(root_dir=tmp_path / "int", virtual_mode=True)
    interrupt_store = SceneMemoryStore(backend=interrupt_backend)
    interrupt_store.add_entry("s", "rule", memory_id="m1")
    int_mw = SceneMemoryMiddleware(backend=interrupt_backend, store=interrupt_store, suspect_failure_threshold=1)
    interrupt_agent = create_deep_agent(
        model=GenericFakeChatModel(
            messages=iter(
                [
                    AIMessage(content="", tool_calls=[{"name": "ask_human", "args": {"question": "ok?"}, "id": "q1", "type": "tool_call"}]),
                    AIMessage(content="done"),
                ]
            )
        ),
        tools=[ask_human],
        middleware=[int_mw],
        checkpointer=InMemorySaver(),
    )
    result = interrupt_agent.invoke(
        {"messages": [HumanMessage(content="go")], "scene_id": "s", "run_id": "paused-run", "cited_memory_ids": ["m1"]},
        config={"configurable": {"thread_id": "thread-1"}},
    )
    assert "__interrupt__" in result
    assert interrupt_store.list_runs("s") == []
    assert interrupt_store.list_entries("s")[0]["status"] == "active"


def test_manual_workflow_receipt_api_and_invalid_state_segments(tmp_path: Path) -> None:
    backend = FilesystemBackend(root_dir=tmp_path, virtual_mode=True)
    middleware = SceneMemoryMiddleware(backend=backend, default_scene_id="wf-scene")
    case = middleware.record_run_receipt(run_id="wf-1", outcome="success", cited_memory_ids=["step-a"], tool_calls=[{"node_id": "n1"}])
    assert case["scene_id"] == "wf-scene"
    assert case["run_id"] == "wf-1"
    assert case["outcome"] == "success"
    assert middleware.replay_plan("wf-scene", "wf-1")["tool_calls"] == [{"node_id": "n1"}]

    model = GenericFakeChatModel(messages=iter([AIMessage(content="never")]))
    agent = create_deep_agent(model=model, middleware=[middleware])
    with pytest.raises(ValueError, match="scene_id"):
        agent.invoke({"messages": [HumanMessage(content="go")], "scene_id": "../escape"})
