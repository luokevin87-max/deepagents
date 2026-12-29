"""Offline tests for OP-01.12 light/heavy distillation and OP-01.11 scene playbooks."""

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, cast

import pytest
from langchain.agents.middleware.types import AgentState, ModelRequest, ModelResponse, ToolCallRequest
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import LanguageModelInput
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable
from langchain_core.tools import BaseTool, InjectedToolCallId, tool
from langgraph.errors import GraphInterrupt
from langgraph.graph.state import CompiledStateGraph
from langgraph.store.memory import InMemoryStore
from langgraph.types import Command
from pydantic import Field

from deepagents import SceneMemoryMiddleware, SceneMemoryStore, create_deep_agent
from deepagents.backends.filesystem import FilesystemBackend
from deepagents.backends.state import StateBackend
from deepagents.backends.store import StoreBackend
from deepagents.middleware.scene_memory import PLAYBOOK_SECTION_HEADINGS, InboxEntry, PlaybookState
from deepagents.middleware.summarization import SummarizationMiddleware, SummarizationToolMiddleware
from tests.unit_tests.chat_model import GenericFakeChatModel

SECTION_LABELS = (
    "触发条件",
    "前置检查",
    "步骤序列",
    "已知坑",
    "验证方式",
    "适用边界",
    "最近 N 次结果摘要",
)


def _fs_backend(root: Path, sub: str = "") -> FilesystemBackend:
    return FilesystemBackend(root_dir=root / sub if sub else root, virtual_mode=True)


def _rich_messages() -> list[BaseMessage]:
    return [
        HumanMessage(content="Reconcile monthly feed for /data/ledger.csv", id="h1"),
        AIMessage(
            content=(
                "Rejected approach: `bash /opt/sync_feed.sh --force` duplicates rows; avoid it.\n"
                "Failure reason: initial currency encoding check failed"
            ),
            id="ai1",
            tool_calls=[{"name": "execute", "args": {"command": "python /opt/reconcile.py --run"}, "id": "c1", "type": "tool_call"}],
        ),
        ToolMessage(
            content="Error ERR_CURRENCY: currency mismatch on /data/ledger.csv",
            tool_call_id="c1",
            status="error",
            id="tm1",
        ),
        AIMessage(
            content="",
            id="ai2",
            tool_calls=[{"name": "execute", "args": {"command": "python /opt/fix_encoding.py /data/ledger.csv"}, "id": "c2", "type": "tool_call"}],
        ),
        ToolMessage(content="Converted encoding OK at /data/ledger.csv", tool_call_id="c2", status="success", id="tm2"),
        AIMessage(
            content="",
            id="ai3",
            tool_calls=[{"name": "verify_ledger", "args": {"path": "/data/ledger.csv"}, "id": "c3", "type": "tool_call"}],
        ),
        ToolMessage(content="pytest verification passed: 42 rows checked", tool_call_id="c3", status="success", id="tm3"),
    ]


def _archive_full_text(archive: Sequence[Mapping[str, object]]) -> str:
    return "\n".join(f"{r['content']}\n{json.dumps(r['tool_calls'], ensure_ascii=False)}" for r in archive)


def _make_agent(
    *,
    model: str | BaseChatModel | None = None,
    tools: Sequence[BaseTool | Callable | dict[str, Any]] | None = None,
    middleware: Sequence[object] = (),
) -> CompiledStateGraph:
    return create_deep_agent(model=model, tools=tools, middleware=cast("Any", middleware))


def _inbox_snapshot(root: Path, scene_id: str) -> dict[str, bytes]:
    inbox_dir = root / "memory" / "inbox" / scene_id
    if not inbox_dir.exists():
        return {}
    return {p.name: p.read_bytes() for p in sorted(inbox_dir.iterdir()) if p.is_file()}


def _execute_tool():
    @tool
    def execute(command: str) -> str:
        """Run a shell command."""
        if "fix_encoding" not in command:
            return "Error ERR_CURRENCY: currency mismatch on /data/ledger.csv"
        return "Converted /data/ledger.csv OK"

    return execute


def test_tags_and_path_traversal_rejected(tmp_path: Path) -> None:
    store = SceneMemoryStore(backend=_fs_backend(tmp_path))
    for bad_tag in ("../evil", "a/b", "a\\b", "..", "", " lead", "trail ", "x\ny", "a..b"):
        with pytest.raises(ValueError, match="tag"):
            store.match_playbooks("good-scene", tags=[bad_tag])
    with pytest.raises(TypeError, match="tags"):
        store.match_playbooks("good-scene", tags=cast("Sequence[str]", "../evil"))

    bad_scenes = ("../other", "a/b", "..", "")
    for bad_scene in bad_scenes:
        for fn in (
            lambda s=bad_scene: store.match_playbooks(s),
            lambda s=bad_scene: store.inbox_merge_rate(s),
            lambda s=bad_scene: store.consolidate(s),
            lambda s=bad_scene: store.record_pre_compact(s, "r1", _rich_messages()),
        ):
            with pytest.raises(ValueError, match="scene_id"):
                fn()

    mw = SceneMemoryMiddleware(backend=_fs_backend(tmp_path, "mw"))
    with pytest.raises(ValueError, match="run_id"):
        mw.record_pre_compact(_rich_messages(), scene_id="ok-scene", run_id="../escape")
    with pytest.raises(ValueError, match="scene_id"):
        mw.record_pre_compact(_rich_messages(), scene_id="../escape", run_id="r1")
    with pytest.raises(ValueError, match="playbook_format"):
        SceneMemoryMiddleware(backend=_fs_backend(tmp_path, "bad-fmt"), playbook_format="bogus")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="playbook_format"):
        store.consolidate("good-scene", playbook_format="bogus")  # type: ignore[arg-type]
    sec_mw = SceneMemoryMiddleware(backend=_fs_backend(tmp_path, "sec-tools"), enable_playbook=True, playbook_format="sections")
    assert sec_mw.tools == []


def test_default_flags_off_do_not_write_playbook_or_inbox(tmp_path: Path) -> None:
    backend = _fs_backend(tmp_path)
    mw = SceneMemoryMiddleware(backend=backend)
    model = GenericFakeChatModel(messages=iter([AIMessage(content="plain answer")]))
    agent = _make_agent(model=model, middleware=[mw])
    result = agent.invoke({"messages": [HumanMessage(content="hi")], "scene_id": "default-scene", "run_id": "r-default"})

    assert result["run_id"] == "r-default"
    assert mw.store.replay_plan("default-scene", "r-default")["outcome"] == "success"
    assert mw.store.get_playbook_markdown("default-scene") is None
    assert mw.store.list_inbox_entries("default-scene") == []
    assert mw.store.read_run_archive("default-scene", "r-default") == []
    assert mw.store.get_memory_index_markdown("default-scene") is None
    assert mw.store.list_notes("default-scene") == []
    assert mw.store.list_entries("default-scene") == []
    assert mw.tools == []
    assert "playbook_context" not in result


def test_record_pre_compact_append_only_dedup_and_light_alias(tmp_path: Path) -> None:
    backend = _fs_backend(tmp_path)
    mw = SceneMemoryMiddleware(backend=backend)
    messages = _rich_messages()
    written = mw.record_pre_compact(messages, scene_id="ops-scene", run_id="run-p1", tags=["Ops", "billing"])
    assert written
    kinds = {e["kind"] for e in written}
    assert {"command", "path", "rejected", "failure", "tool_error"} <= kinds
    assert all(e["scene_id"] == "ops-scene" and e["run_id"] == "run-p1" for e in written)
    assert all("ops" in e["tags"] for e in written)

    again = mw.record_pre_compact(messages, scene_id="ops-scene", run_id="run-p1")
    assert again == []
    assert mw.light_distill([HumanMessage(content="note")], scene_id="ops-scene", run_id="run-p2") == []

    snapshot_before = _inbox_snapshot(tmp_path, "ops-scene")
    assert snapshot_before
    raw_contents = [e["content"] for e in mw.store.list_inbox_entries("ops-scene")]
    assert any("python /opt/reconcile.py --run" in c for c in raw_contents)
    assert any("/data/ledger.csv" in c for c in raw_contents)
    assert any("ERR_CURRENCY" in c for c in raw_contents)
    assert any("sync_feed.sh --force" in c and "Rejected" in c for c in raw_contents)

    mw.store.record_run_receipt("ops-scene", "run-p1", "success", todos=[{"content": "verify ledger", "status": "completed"}])
    mw.store.archive_run_messages("ops-scene", "run-p1", messages)
    state = mw.consolidate("ops-scene", run_id="run-p1", playbook_format="sections")
    assert mw.store.inbox_merge_rate("ops-scene") >= 0.8
    assert _inbox_snapshot(tmp_path, "ops-scene") == snapshot_before
    assert state["sections"]["pitfalls"]


def test_auto_summarization_registered_hook_captures_before_summary(tmp_path: Path) -> None:
    backend = _fs_backend(tmp_path)
    store = SceneMemoryStore(backend=backend)

    summary_seen_inbox: list[int] = []
    misleading_summary = "SUMMARY ONLY: run /wrong/bogus.sh and ignore ledger; there were zero errors."

    def summarizer(_msgs: list) -> str:
        summary_seen_inbox.append(len(store.list_inbox_entries("fin-auto")))
        return misleading_summary

    summ_model = GenericFakeChatModel(messages=iter([AIMessage(content="unused")]))
    summ = SummarizationMiddleware(model=summ_model, backend=backend, trigger=("messages", 5), keep=("messages", 2), summarizer=summarizer)
    mw = SceneMemoryMiddleware(store=store, enable_distill=True, summarization=summ, playbook_format="sections")

    script = [
        AIMessage(
            content="Rejected approach: `bash /opt/sync_feed.sh --force`",
            tool_calls=[{"name": "execute", "args": {"command": "python /opt/reconcile.py --run"}, "id": "c1", "type": "tool_call"}],
        ),
        AIMessage(
            content="",
            tool_calls=[{"name": "execute", "args": {"command": "python /opt/fix_encoding.py /data/ledger.csv"}, "id": "c2", "type": "tool_call"}],
        ),
        AIMessage(
            content="", tool_calls=[{"name": "execute", "args": {"command": "python /opt/reconcile.py --run"}, "id": "c3", "type": "tool_call"}]
        ),
        AIMessage(content="Finished after compaction"),
    ]
    main_model = GenericFakeChatModel(messages=iter(script))
    agent = _make_agent(model=main_model, tools=[_execute_tool()], middleware=[summ, mw])
    agent.invoke({"messages": [HumanMessage(content="Reconcile /data/ledger.csv")], "scene_id": "fin-auto", "run_id": "run-auto"})

    assert summary_seen_inbox and summary_seen_inbox[0] > 0
    effective_msgs = main_model.call_history[-1]["messages"]
    assert any("SUMMARY ONLY" in str(m.content) for m in effective_msgs if isinstance(m, HumanMessage))
    archive = store.read_run_archive("fin-auto", "run-auto")
    raw_archive_text = _archive_full_text([r for r in archive if not r["is_summary"]])
    assert "python /opt/fix_encoding.py /data/ledger.csv" in raw_archive_text
    assert "ERR_CURRENCY" in raw_archive_text

    pb_text = store.get_playbook_markdown("fin-auto")
    assert pb_text is not None
    assert all(label in pb_text for label in SECTION_LABELS)
    assert all(heading in pb_text for heading in PLAYBOOK_SECTION_HEADINGS.values())
    assert "fix_encoding.py" in pb_text and "ERR_CURRENCY" in pb_text
    assert "bogus.sh" not in pb_text
    assert store.inbox_merge_rate("fin-auto") >= 0.5


def test_auto_summarization_auto_detect_without_listener_registration(tmp_path: Path) -> None:
    """Without `summarization` passed, wrap_model_call auto-detection still captures compacted messages."""
    backend = _fs_backend(tmp_path)
    mw = SceneMemoryMiddleware(backend=backend, enable_distill=True)
    main_model = GenericFakeChatModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "execute", "args": {"command": "python /opt/auto_detect_cmd.py /tmp/in.csv"}, "id": "c1", "type": "tool_call"}
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[{"name": "execute", "args": {"command": "python /opt/fix_encoding.py /tmp/in.csv"}, "id": "c2", "type": "tool_call"}],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "execute", "args": {"command": "python /opt/auto_detect_cmd.py /tmp/in.csv"}, "id": "c3", "type": "tool_call"}
                    ],
                ),
                AIMessage(content="done"),
            ]
        )
    )
    summ = SummarizationMiddleware(
        model=main_model,
        backend=backend,
        trigger=("messages", 5),
        keep=("messages", 2),
        summarizer=lambda _m: "condensed summary text",
    )
    agent = _make_agent(model=main_model, tools=[_execute_tool()], middleware=[summ, mw])
    agent.invoke({"messages": [HumanMessage(content="run batch")], "scene_id": "detect-scene", "run_id": "r-detect"})

    inbox = mw.store.list_inbox_entries("detect-scene")
    assert inbox
    assert any("auto_detect_cmd.py" in e["content"] for e in inbox)
    assert mw.store.inbox_merge_rate("detect-scene") >= 0.5
    archive_text = _archive_full_text(mw.store.read_run_archive("detect-scene", "r-detect"))
    assert "auto_detect_cmd.py" in archive_text
    # Compaction offloaded history and the main model saw compacted context (not full raw prefix).
    assert backend.ls("/conversation_history").entries


def test_compact_conversation_tool_captures_inbox_sync(tmp_path: Path) -> None:
    backend = _fs_backend(tmp_path, "sync")
    summ = SummarizationMiddleware(
        model=GenericFakeChatModel(messages=iter([AIMessage(content="unused")])),
        backend=backend,
        trigger=("messages", 4),
        keep=("messages", 2),
        summarizer=lambda _m: "tool compact summary",
    )
    summ_tool = SummarizationToolMiddleware(summ, system_prompt=None)
    mw = SceneMemoryMiddleware(backend=backend, enable_distill=True, summarization=summ_tool)
    script = [
        AIMessage(
            content="Rejected approach: running job without preflight on /tmp/raw.csv",
            tool_calls=[{"name": "execute", "args": {"command": "bash /scripts/prepare_data.sh --in /tmp/raw.csv"}, "id": "a1", "type": "tool_call"}],
        ),
        AIMessage(
            content="", tool_calls=[{"name": "execute", "args": {"command": "bash /scripts/run_job.sh --env prod"}, "id": "a2", "type": "tool_call"}]
        ),
        AIMessage(content="", tool_calls=[{"name": "compact_conversation", "args": {}, "id": "a3", "type": "tool_call"}]),
        AIMessage(content="all finished"),
    ]
    agent = _make_agent(model=GenericFakeChatModel(messages=iter(script)), tools=[_execute_tool()], middleware=[summ, summ_tool, mw])
    result = agent.invoke({"messages": [HumanMessage(content="long batch job")], "scene_id": "compact-sync", "run_id": "r-sync"})
    assert result["run_id"] == "r-sync"
    contents = [e["content"] for e in mw.store.list_inbox_entries("compact-sync")]
    assert any("prepare_data.sh --in /tmp/raw.csv" in c for c in contents)
    assert any("Rejected approach" in c for c in contents)
    assert any("ERR_CURRENCY" in c for c in contents)
    assert backend.ls("/conversation_history").entries
    assert mw.store.inbox_merge_rate("compact-sync") >= 0.5


async def test_compact_conversation_tool_async_native_hook(tmp_path: Path) -> None:
    backend = _fs_backend(tmp_path, "native-async")
    summ = SummarizationMiddleware(
        model=GenericFakeChatModel(messages=iter([AIMessage(content="unused")])),
        backend=backend,
        trigger=("messages", 4),
        keep=("messages", 2),
        summarizer=lambda _m: "async compact summary",
    )
    summ_tool = SummarizationToolMiddleware(summ, system_prompt=None)
    mw = SceneMemoryMiddleware(backend=backend, enable_distill=True, summarization=summ, playbook_format="sections")
    script = [
        AIMessage(
            content="",
            tool_calls=[{"name": "execute", "args": {"command": "python /opt/async_task.py /srv/a.json"}, "id": "a1", "type": "tool_call"}],
        ),
        AIMessage(content="", tool_calls=[{"name": "execute", "args": {"command": "python /opt/async_fail.py"}, "id": "a2", "type": "tool_call"}]),
        AIMessage(content="", tool_calls=[{"name": "compact_conversation", "args": {}, "id": "a3", "type": "tool_call"}]),
        AIMessage(content="done"),
    ]
    agent = _make_agent(model=GenericFakeChatModel(messages=iter(script)), tools=[_execute_tool()], middleware=[summ, summ_tool, mw])
    await agent.ainvoke({"messages": [HumanMessage(content="compact me")], "scene_id": "async-compact", "run_id": "r-ac"})
    inbox = await mw.store.alist_inbox_entries("async-compact")
    assert any("python /opt/async_task.py /srv/a.json" in e["content"] for e in inbox)
    assert await mw.ainbox_merge_rate("async-compact") >= 0.5
    assert (await mw.store.aget_playbook_markdown("async-compact")) is not None


def test_pre_compact_hook_error_isolation_and_graph_interrupt(tmp_path: Path) -> None:
    backend = _fs_backend(tmp_path)
    summ = SummarizationMiddleware(
        model=GenericFakeChatModel(messages=iter([])),
        backend=backend,
        trigger=("messages", 3),
        keep=("messages", 1),
        summarizer=lambda _m: "summary ok",
    )

    def flaky_hook(_ctx: object) -> None:
        msg = "transient inbox outage"
        raise RuntimeError(msg)

    summ.register_pre_compact_hook(flaky_hook)
    mw = SceneMemoryMiddleware(backend=backend, enable_distill=True, summarization=summ, playbook_format="sections")
    msgs = [HumanMessage(content=f"Run python /opt/task_{i}.py on /tmp/input_{i}.csv", id=f"m{i}") for i in range(6)]
    state = cast("AgentState", {"messages": msgs, "scene_id": "hook-scene", "run_id": "hook-run"})
    request = ModelRequest(model=GenericFakeChatModel(messages=iter([])), messages=state["messages"], state=state, runtime=None)

    captured: list[ModelRequest] = []

    def handler(req: ModelRequest) -> ModelResponse:
        captured.append(req)
        return ModelResponse(result=[AIMessage(content="ok")])

    summ.wrap_model_call(request, handler)
    assert captured and any("summary ok" in str(m.content) for m in captured[0].messages)
    assert mw.store.list_inbox_entries("hook-scene")

    def interrupt_hook(_ctx: object) -> None:
        raise GraphInterrupt

    summ.register_pre_compact_hook(interrupt_hook)
    with pytest.raises(GraphInterrupt):
        summ.wrap_model_call(request, handler)


def test_graph_interrupt_tool_not_recorded_with_distill_enabled(tmp_path: Path) -> None:
    mw = SceneMemoryMiddleware(backend=_fs_backend(tmp_path), enable_distill=True, enable_playbook=True)
    request = cast("ToolCallRequest", SimpleNamespace(state={"messages": [], "scene_id": "int-scene", "run_id": "int-run"}))

    def handler(_req: ToolCallRequest) -> ToolMessage:
        raise GraphInterrupt

    with pytest.raises(GraphInterrupt):
        mw.wrap_tool_call(request, handler)
    assert mw.store.list_runs("int-scene") == []
    assert mw.store.get_playbook("int-scene") is None


def test_inbox_and_heavy_failures_never_crash_runs(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    class FailingInboxStore(SceneMemoryStore):
        def append_inbox_entries(self, *args: object, **kwargs: object) -> list[InboxEntry]:
            msg = "inbox disk full"
            raise RuntimeError(msg)

    class FailingHeavyStore(SceneMemoryStore):
        def consolidate(self, *args: object, **kwargs: object) -> PlaybookState:
            msg = "heavy boom"
            raise RuntimeError(msg)

    backend = _fs_backend(tmp_path, "inbox-fail")
    summ = SummarizationMiddleware(
        model=GenericFakeChatModel(messages=iter([])),
        backend=backend,
        trigger=("messages", 2),
        keep=("messages", 1),
        summarizer=lambda _m: "summary despite inbox failure",
    )
    mw_broken = SceneMemoryMiddleware(store=FailingInboxStore(backend=backend), enable_distill=True, summarization=summ)
    script = [
        AIMessage(content="", tool_calls=[{"name": "execute", "args": {"command": "python /opt/run.sh"}, "id": "c1", "type": "tool_call"}]),
        AIMessage(content="completed"),
    ]
    agent = _make_agent(model=GenericFakeChatModel(messages=iter(script)), tools=[_execute_tool()], middleware=[summ, mw_broken])
    with caplog.at_level("WARNING"):
        result = agent.invoke({"messages": [HumanMessage(content="go")], "scene_id": "resilient", "run_id": "r-res"})
    assert result["messages"][-1].content == "completed"
    assert "Pre-compact hook failed" in caplog.text or "Light pre-compact inbox capture failed" in caplog.text

    caplog.clear()
    heavy_mw = SceneMemoryMiddleware(store=FailingHeavyStore(backend=_fs_backend(tmp_path, "heavy-fail")), enable_distill=True)
    agent2 = _make_agent(model=GenericFakeChatModel(messages=iter([AIMessage(content="done ok")])), middleware=[heavy_mw])
    with caplog.at_level("WARNING"):
        res2 = agent2.invoke({"messages": [HumanMessage(content="hi")], "scene_id": "heavy-scene", "run_id": "r-heavy"})
    assert res2["messages"][-1].content == "done ok"
    assert heavy_mw.store.replay_plan("heavy-scene", "r-heavy")["outcome"] == "success"
    assert "Heavy scene distillation failed" in caplog.text


def test_heavy_consolidation_honest_merge_rate_and_idempotency(tmp_path: Path) -> None:
    store = SceneMemoryStore(backend=_fs_backend(tmp_path))

    for i in range(5):
        items = [
            {"kind": "command", "content": f"python /opt/step_{i}.py /data/file_{i}.csv"},
            {"kind": "failure", "content": f"Error ERR_RUN_{i}: step failed on file_{i}.csv"},
            {"kind": "rejected", "content": f"rejected option_{i}.sh because it drops columns"},
        ]
        store.append_inbox_entries("billing", items, run_id=f"run-{i}", tags=["billing"])

    assert store.inbox_merge_rate("billing") == 0.0
    partial = store.consolidate("billing", run_id="run-0", tags=["billing"], max_inbox_items=2)
    partial_stats = store.inbox_stats("billing")
    assert partial_stats["total_entries"] == 15
    assert partial_stats["merged_entries"] == 2
    assert partial_stats["merge_rate"] == pytest.approx(2 / 15)
    assert partial_stats["merge_rate"] < 0.5

    store.record_run_receipt(
        "billing",
        "run-0",
        "success",
        todos=[{"content": "Run verify_ledger check", "status": "completed"}],
        tool_calls=[{"name": "verify_ledger", "args": {"path": "/data/file_0.csv"}, "status": "success", "result": "ok"}],
    )
    store.consolidate("billing", run_id="run-0", tags=["billing"])
    assert store.inbox_merge_rate("billing") >= 0.8
    assert store.inbox_merge_rate("billing") == pytest.approx(1.0)
    assert partial["consolidated_run_ids"] == ["run-0"]

    pb_path = tmp_path / "memory" / "scenes" / "billing" / "playbook.md"
    assert pb_path.exists() and (tmp_path / "memory" / "scenes" / "billing" / "cases" / "run-0.md").exists()
    text = pb_path.read_text(encoding="utf-8")
    assert all(label in text for label in SECTION_LABELS)
    assert "verify_ledger" in text and "ERR_RUN_" in text and "rejected option" in text

    text_before = pb_path.read_bytes()
    state_again = store.consolidate("billing", run_id="run-0", tags=["billing"])
    assert pb_path.read_bytes() == text_before
    for key, items in state_again["sections"].items():
        assert len(items) == len({i.lower() for i in items}), key


def test_seven_sections_with_raw_archive_and_todos_and_recent_results(tmp_path: Path) -> None:
    store = SceneMemoryStore(backend=_fs_backend(tmp_path))
    mw = SceneMemoryMiddleware(store=store, recent_runs=2)
    messages = [
        *_rich_messages(),
        AIMessage(
            content="Scope boundary: only applies when currency feed is monthly",
            tool_calls=[{"name": "preflight_check", "args": {"source": "raw"}, "id": "pc1", "type": "tool_call"}],
        ),
        ToolMessage(content="Preflight OK", tool_call_id="pc1", status="success"),
    ]
    mw.record_pre_compact(messages, scene_id="sc-x", run_id="run-a", tags=["finance"])
    mw.store.archive_run_messages("sc-x", "run-a", messages)
    mw.store.record_run_receipt(
        "sc-x",
        "run-a",
        "success",
        todos=[{"content": "Check totals", "status": "completed"}, {"content": "verify ledger balances", "status": "completed"}],
    )
    mw.store.record_run_receipt("sc-x", "run-b", "failure", todos=[{"content": "Check totals", "status": "in_progress"}])
    state = mw.store.consolidate("sc-x", run_id="run-a", tags=["finance"], recent_runs=2)
    pb = mw.store.get_playbook_markdown("sc-x")
    assert pb is not None
    for heading in PLAYBOOK_SECTION_HEADINGS.values():
        assert f"## {heading}" in pb
    sections = state["sections"]
    assert sections["preconditions"] and sections["steps"] and sections["pitfalls"]
    assert sections["verification"] and sections["boundaries"]
    assert len(sections["recent_results"]) == 2
    assert "run-b" in sections["recent_results"][-1] and "failure" in sections["recent_results"][-1]


def test_playbook_size_and_injection_budgets(tmp_path: Path) -> None:
    store = SceneMemoryStore(backend=_fs_backend(tmp_path))
    mw = SceneMemoryMiddleware(store=store, recent_runs=5)
    mw.record_pre_compact(_rich_messages(), scene_id="budget-scene", run_id="r-b", tags=["budget"])
    store.consolidate("budget-scene", run_id="r-b", tags=["budget"], max_section_items=20, max_playbook_bytes=1500)
    pb = store.get_playbook_markdown("budget-scene")
    assert pb is not None and len(pb.encode("utf-8")) <= 1500
    assert all(label in pb for label in SECTION_LABELS)

    matches = mw.match_playbooks("budget-scene", tags=["budget"], max_bytes=600, max_lines=12)
    assert len(matches) == 1
    m = matches[0]
    assert len(m["content"].encode("utf-8")) <= 600
    assert len(m["content"].splitlines()) <= 12
    assert m["scene_id"] == "budget-scene" and m["score"] > 0
    assert m["entry_ids"]
    assert m["path"].endswith("scenes/budget-scene/playbook.md")


def test_matching_scene_and_tag_isolation_and_suspect_filtering(tmp_path: Path) -> None:
    store = SceneMemoryStore(backend=_fs_backend(tmp_path))
    mw = SceneMemoryMiddleware(store=store)
    for scene, tag, marker in (("scene-alpha", "finance", "ALPHA_ONLY_MARKER"), ("scene-beta", "legal", "BETA_ONLY_MARKER")):
        msgs = [HumanMessage(content=f"{marker} shared generic task wording; run report"), *_rich_messages()[-3:]]
        mw.record_pre_compact(msgs, scene_id=scene, run_id=f"r-{scene}", tags=[tag])
        store.record_run_receipt(scene, f"r-{scene}", "success", todos=[{"content": "verify output", "status": "completed"}])
        store.consolidate(scene, run_id=f"r-{scene}", tags=[tag])

    alpha_matches = mw.match_playbooks("scene-alpha", tags=["finance"])
    assert len(alpha_matches) == 1 and alpha_matches[0]["score"] == 1.0
    assert "ALPHA_ONLY_MARKER" in alpha_matches[0]["content"] and "BETA_ONLY_MARKER" not in alpha_matches[0]["content"]
    assert mw.match_playbooks("scene-alpha", tags=["legal"]) == []
    assert mw.match_playbooks("scene-unknown", tags=["finance"]) == []
    beta_only = mw.match_playbooks("scene-beta")
    assert len(beta_only) == 1 and beta_only[0]["scene_id"] == "scene-beta"
    assert "BETA_ONLY_MARKER" in beta_only[0]["content"] and "ALPHA_ONLY_MARKER" not in beta_only[0]["content"]

    alpha_entries = [e for e in store.list_entries("scene-alpha", status="active") if e["memory_id"].startswith("pb-")]
    assert alpha_entries
    target = next((e for e in alpha_entries if e["content"] in alpha_matches[0]["content"]), None)
    if target is not None:
        store.mark_suspect("scene-alpha", target["memory_id"], reason="failed in cited runs")
        after_suspect = mw.match_playbooks("scene-alpha", tags=["finance"])
        assert after_suspect == [] or all(target["content"] not in line for line in after_suspect[0]["content"].splitlines())


def test_optional_distiller_and_model_and_fallback(tmp_path: Path) -> None:
    backend = _fs_backend(tmp_path, "llm")

    def custom_distiller(payload: object) -> dict:
        data = cast("dict", payload)
        assert "fix_encoding.py" in data["evidence"]
        assert "bogus.sh" not in data["evidence"]
        assert len(data["evidence"]) <= 5000
        return {
            "pitfalls": ["Custom distilled pitfall from distiller"],
            "steps": ["Custom distilled step from distiller"],
            "trigger": [12345, None],
        }

    store = SceneMemoryStore(backend=backend)
    mw = SceneMemoryMiddleware(store=store)
    mw.record_pre_compact(_rich_messages(), scene_id="llm-scene", run_id="r-llm")
    store.record_run_receipt("llm-scene", "r-llm", "success", todos=[])
    state = store.consolidate("llm-scene", run_id="r-llm", distiller=custom_distiller, transcript_char_budget=5000)
    assert "Custom distilled pitfall from distiller" in state["sections"]["pitfalls"]
    assert "Custom distilled step from distiller" in state["sections"]["steps"]

    model = GenericFakeChatModel(
        messages=iter([AIMessage(content='```json\n{"pitfalls": ["Model distilled pitfall"], "verification": ["Model verification step"]}\n```')])
    )
    state_model = store.consolidate("llm-scene", run_id="r-llm", model=model)
    assert "Model distilled pitfall" in state_model["sections"]["pitfalls"]
    assert "Model verification step" in state_model["sections"]["verification"]

    class BrokenModel(GenericFakeChatModel):
        def _generate(self, *args: Any, **kwargs: Any) -> ChatResult:
            msg = "model offline"
            raise RuntimeError(msg)

    state_fallback = store.consolidate("llm-scene", run_id="r-llm", model=BrokenModel(messages=iter([])))
    assert state_fallback["sections"]["pitfalls"]

    async def async_distiller(_payload: object) -> dict:
        return {"verification": ["Async custom verification bullet"]}

    state_sync_safe = store.consolidate("llm-scene", run_id="r-llm", distiller=async_distiller)
    assert isinstance(state_sync_safe["sections"]["verification"], list)


async def test_async_optional_model_and_async_distiller() -> None:
    backend = StoreBackend(store=InMemoryStore(), namespace=lambda _rt: ("distill-async",))
    store = SceneMemoryStore(backend=backend)
    mw = SceneMemoryMiddleware(store=store, playbook_format="sections")
    await mw.arecord_pre_compact(_rich_messages(), scene_id="ascene", run_id="ar-1", tags=["async-tag"])
    await store.arecord_run_receipt("ascene", "ar-1", "success", todos=[{"content": "verify", "status": "completed"}])

    async def async_distiller(_payload: object) -> dict:
        return {"verification": ["Async LLM verification bullet"]}

    state = await store.aconsolidate("ascene", run_id="ar-1", distiller=async_distiller)
    assert "Async LLM verification bullet" in state["sections"]["verification"]

    model = GenericFakeChatModel(messages=iter([AIMessage(content='{"steps": ["Async model step bullet"]}')]))
    state2 = await mw.aconsolidate("ascene", run_id="ar-1", model=model)
    assert "Async model step bullet" in state2["sections"]["steps"]
    assert (await store.ainbox_merge_rate("ascene")) >= 0.5
    amatches = await mw.amatch_playbooks("ascene", tags=["async-tag"])
    assert len(amatches) == 1 and amatches[0]["scene_id"] == "ascene"


async def test_async_graph_compaction_and_state_backend() -> None:
    sb = StoreBackend(store=InMemoryStore(), namespace=lambda _rt: ("async-graph",))
    main_model = GenericFakeChatModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[{"name": "execute", "args": {"command": "python /opt/async_p.py /tmp/x.csv"}, "id": "c1", "type": "tool_call"}],
                ),
                AIMessage(
                    content="",
                    tool_calls=[{"name": "execute", "args": {"command": "python /opt/fix_encoding.py /tmp/x.csv"}, "id": "c2", "type": "tool_call"}],
                ),
                AIMessage(
                    content="",
                    tool_calls=[{"name": "execute", "args": {"command": "python /opt/async_p.py /tmp/x.csv"}, "id": "c3", "type": "tool_call"}],
                ),
                AIMessage(content="done async"),
            ]
        )
    )
    summ = SummarizationMiddleware(
        model=main_model,
        backend=sb,
        trigger=("messages", 5),
        keep=("messages", 2),
        summarizer=lambda _m: "async summary",
    )
    mw = SceneMemoryMiddleware(backend=sb, enable_distill=True, enable_playbook=True, summarization=summ, playbook_format="sections")
    agent = _make_agent(model=main_model, tools=[_execute_tool()], middleware=[summ, mw])
    result = await agent.ainvoke({"messages": [HumanMessage(content="async reconcile")], "scene_id": "async-sc", "run_id": "as-1"})
    assert result["messages"][-1].content == "done async"
    assert await mw.ainbox_merge_rate("async-sc") >= 0.5
    assert (await mw.store.aget_playbook_markdown("async-sc")) is not None

    st_mw = SceneMemoryMiddleware(backend=StateBackend(), enable_distill=True, enable_playbook=True, playbook_format="sections")
    agent_st = _make_agent(model=GenericFakeChatModel(messages=iter([AIMessage(content="st ok"), AIMessage(content="st ok2")])), middleware=[st_mw])
    res_st = await agent_st.ainvoke({"messages": [HumanMessage(content="hi")], "scene_id": "st-sc", "run_id": "st-r"})
    assert res_st["messages"][-1].content == "st ok"
    assert any("playbook.md" in k for k in res_st["files"])
    res_st_sync = agent_st.invoke({"messages": [HumanMessage(content="hi")], "scene_id": "st-sc2", "run_id": "st-r2"})
    assert res_st_sync["messages"][-1].content == "st ok2"
    assert any("cases/st-r2.md" in k for k in res_st_sync["files"])


class _PolicyModel(BaseChatModel):
    """Deterministic offline policy chat model driven by system prompt and tool history."""

    policy: Callable[[list[BaseMessage]], AIMessage] = Field(exclude=True)
    system_prompts: list[str] = Field(default_factory=list, exclude=True)

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Callable | BaseTool],
        *,
        tool_choice: str | None = None,
        **kwargs: Any,
    ) -> Runnable[LanguageModelInput, AIMessage]:
        return self

    @property
    def _llm_type(self) -> str:
        return "policy-model"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        system_text = "\n".join(str(m.content) for m in messages if isinstance(m, SystemMessage))
        self.system_prompts.append(system_text)
        msg = self.policy(messages)
        return ChatResult(generations=[ChatGeneration(message=msg)])


def _make_box() -> dict[str, object]:
    return {"steps": 0, "errors": 0, "preflight": False, "reconciled": False, "verified": False}


def _scenario_tools(box: dict[str, object]) -> list:
    @tool
    def preflight_check(source: str) -> str:
        """Run schema preflight check before reconciling."""
        box["steps"] = cast("int", box["steps"]) + 1
        box["preflight"] = True
        return f"Preflight OK for {source}: schema valid"

    @tool
    def reconcile_feed(*, normalize: bool, tool_call_id: Annotated[str, InjectedToolCallId]) -> Command:
        """Reconcile feed rows with optional currency normalization."""
        box["steps"] = cast("int", box["steps"]) + 1
        if not box["preflight"] or not normalize:
            box["errors"] = cast("int", box["errors"]) + 1
            return Command(
                update={
                    "messages": [
                        ToolMessage(
                            content="Error ERR_CURRENCY: currency mismatch EUR/USD on /data/ledger.csv; run preflight_check and pass normalize=true",
                            tool_call_id=tool_call_id,
                            status="error",
                        )
                    ],
                    "outcome": "failure",
                }
            )
        box["reconciled"] = True
        return Command(update={"messages": [ToolMessage(content="Reconciled 42 rows successfully with --normalize", tool_call_id=tool_call_id)]})

    @tool
    def verify_ledger(*, tool_call_id: Annotated[str, InjectedToolCallId]) -> Command:
        """Verify reconciled ledger balances."""
        box["steps"] = cast("int", box["steps"]) + 1
        if box["reconciled"]:
            box["verified"] = True
            return Command(
                update={
                    "messages": [ToolMessage(content="Verified: all 42 balances match", tool_call_id=tool_call_id)],
                    "outcome": "success",
                }
            )
        box["errors"] = cast("int", box["errors"]) + 1
        return Command(
            update={"messages": [ToolMessage(content="Error verification failed", tool_call_id=tool_call_id, status="error")], "outcome": "failure"}
        )

    return [preflight_check, reconcile_feed, verify_ledger]


def _reconcile_policy(messages: list[BaseMessage], *, explore: bool) -> AIMessage:
    system_text = "\n".join(str(m.content) for m in messages if isinstance(m, SystemMessage))
    guided = "preflight_check" in system_text and "verify_ledger" in system_text and "playbook" in system_text.lower()
    called = [tc["name"] for m in messages if isinstance(m, AIMessage) for tc in m.tool_calls]
    has_preflight = "preflight_check" in called
    reconciled = any(isinstance(m, ToolMessage) and "Reconciled 42 rows" in str(m.content) for m in messages)
    verified = any(isinstance(m, ToolMessage) and "Verified:" in str(m.content) for m in messages)

    def call(name: str, args: dict[str, object]) -> AIMessage:
        return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"tc-{len(called)}-{name}", "type": "tool_call"}])

    if verified:
        return AIMessage(content="Task verified complete")
    if reconciled:
        return call("verify_ledger", {})
    if has_preflight and (guided or explore):
        return call("reconcile_feed", {"normalize": True})
    if guided:
        return call("preflight_check", {"source": "raw"})
    return _fallback_policy_step(called, has_preflight=has_preflight, explore=explore, call=call)


def _fallback_policy_step(
    called: list[str],
    *,
    has_preflight: bool,
    explore: bool,
    call: Callable[[str, dict[str, object]], AIMessage],
) -> AIMessage:
    if len([n for n in called if n == "reconcile_feed"]) < (2 if explore else 3):
        return call("reconcile_feed", {"normalize": False})
    if explore and not has_preflight:
        return call("preflight_check", {"source": "raw"})
    return AIMessage(content="Giving up without verification")


def test_same_scene_improvement_against_no_memory_baseline(tmp_path: Path) -> None:
    mw = SceneMemoryMiddleware(
        backend=_fs_backend(tmp_path, "mem"),
        enable_distill=True,
        enable_playbook=True,
        scene_tags=["billing"],
        playbook_format="sections",
    )
    scene_id = "invoice-reconcile"

    box1 = _make_box()
    agent1 = _make_agent(
        model=_PolicyModel(policy=lambda ms: _reconcile_policy(ms, explore=True)),
        tools=_scenario_tools(box1),
        middleware=[mw],
    )
    res1 = agent1.invoke(
        {"messages": [HumanMessage(content="Reconcile the monthly ledger")], "scene_id": scene_id, "run_id": "run-1", "scene_tags": ["billing"]}
    )
    assert res1["outcome"] == "success" and box1["verified"] is True
    pb_text = mw.store.get_playbook_markdown(scene_id)
    assert pb_text is not None and "preflight_check" in pb_text and "verify_ledger" in pb_text
    assert all(label in pb_text for label in SECTION_LABELS)

    memory_outcomes: list[str] = []
    memory_steps: list[int] = []
    memory_errors: list[int] = []
    for i in range(2, 7):
        box = _make_box()
        agent = _make_agent(
            model=_PolicyModel(policy=lambda ms: _reconcile_policy(ms, explore=False)),
            tools=_scenario_tools(box),
            middleware=[mw],
        )
        res = agent.invoke(
            {
                "messages": [HumanMessage(content="Reconcile the monthly ledger")],
                "scene_id": scene_id,
                "run_id": f"run-{i}",
                "scene_tags": ["billing"],
            }
        )
        memory_outcomes.append(res["outcome"])
        memory_steps.append(cast("int", box["steps"]))
        memory_errors.append(cast("int", box["errors"]))
        assert res["injected_playbook_ids"]
        assert mw.store.replay_plan(scene_id, f"run-{i}")["cited"] == []

    base_mw = SceneMemoryMiddleware(backend=_fs_backend(tmp_path, "baseline"), enable_distill=False, enable_playbook=False)
    baseline_outcomes: list[str] = []
    baseline_errors: list[int] = []
    for i in range(5):
        box = _make_box()
        agent = _make_agent(
            model=_PolicyModel(policy=lambda ms: _reconcile_policy(ms, explore=False)),
            tools=_scenario_tools(box),
            middleware=[base_mw],
        )
        res = agent.invoke({"messages": [HumanMessage(content="Reconcile the monthly ledger")], "scene_id": scene_id, "run_id": f"base-{i}"})
        baseline_outcomes.append(res["outcome"])
        baseline_errors.append(cast("int", box["errors"]))

    memory_success = sum(1 for o in memory_outcomes if o == "success") / len(memory_outcomes)
    baseline_success = sum(1 for o in baseline_outcomes if o == "success") / len(baseline_outcomes)
    mean_memory_steps = sum(memory_steps) / len(memory_steps)
    discovery_steps = cast("int", box1["steps"])
    step_reduction = (discovery_steps - mean_memory_steps) / discovery_steps
    mean_memory_errors = sum(memory_errors) / len(memory_errors)
    mean_baseline_errors = sum(baseline_errors) / len(baseline_errors)

    assert baseline_success == 0.0 and memory_success == 1.0, (
        f"baseline={baseline_success}, memory={memory_success}, step_reduction={step_reduction:.2%}"
    )
    assert memory_success - baseline_success >= 0.5
    assert step_reduction >= 0.30
    assert mean_memory_errors == 0.0 and mean_baseline_errors == 3.0

    ledger_pb = [e for e in mw.store.list_entries(scene_id) if e["memory_id"].startswith("pb-")]
    uncited_success_runs = {r["run_id"] for e in ledger_pb for r in e["runs"] if not r["cited"] and r["outcome"] == "success"}
    assert all(f"run-{i}" in uncited_success_runs for i in range(2, 7))


def test_cross_scene_misuse_rate_below_threshold(tmp_path: Path) -> None:
    mw = SceneMemoryMiddleware(backend=_fs_backend(tmp_path, "multi"), enable_distill=True, enable_playbook=True, playbook_format="sections")
    scenes = [
        ("sc-alpha", "alpha-tag", "ALPHA_EXCLUSIVE_TOKEN"),
        ("sc-beta", "beta-tag", "BETA_EXCLUSIVE_TOKEN"),
        ("sc-gamma", "gamma-tag", "GAMMA_EXCLUSIVE_TOKEN"),
        ("sc-delta", "delta-tag", "DELTA_EXCLUSIVE_TOKEN"),
    ]
    for scene_id, tag, token in scenes:
        msgs = [
            AIMessage(
                content=f"Rejected approach: use `{token}` instead of generic fallback for shared generic wording",
                tool_calls=[
                    {"name": "execute", "args": {"command": f"python /opt/{token}.py /data/common.csv"}, "id": f"{token}-1", "type": "tool_call"}
                ],
            ),
            ToolMessage(content=f"Error ERR_GENERIC on /data/common.csv ({token})", tool_call_id=f"{token}-1", status="error"),
        ]
        mw.record_pre_compact(msgs, scene_id=scene_id, run_id=f"{scene_id}-r0", tags=[tag])
        mw.store.record_run_receipt(scene_id, f"{scene_id}-r0", "success", todos=[{"content": "verify common output", "status": "completed"}])
        mw.store.consolidate(scene_id, run_id=f"{scene_id}-r0", tags=[tag])

    total_runs = 0
    cross_scene_misuses = 0
    for scene_id, tag, own_token in scenes:
        foreign_tokens = [t for _, _, t in scenes if t != own_token]
        for run_idx in range(5):
            model = _PolicyModel(policy=lambda _ms: AIMessage(content="ack"))
            agent = _make_agent(model=model, middleware=[mw])
            agent.invoke(
                {
                    "messages": [HumanMessage(content="shared generic wording task; run verify")],
                    "scene_id": scene_id,
                    "run_id": f"{scene_id}-held-{run_idx}",
                    "scene_tags": [tag],
                }
            )
            all_sys = "\n".join(model.system_prompts)
            assert own_token in all_sys
            total_runs += 1
            if any(ft in all_sys for ft in foreign_tokens):
                cross_scene_misuses += 1
            match = mw.match_playbooks(scene_id, tags=[tag])
            assert len(match) == 1 and match[0]["scene_id"] == scene_id

    misuse_rate = cross_scene_misuses / total_runs
    assert misuse_rate == 0.0 and misuse_rate < 0.05, f"cross_scene_misuses={cross_scene_misuses}/{total_runs}"


def test_repeated_after_agent_and_inline_citations(tmp_path: Path) -> None:
    mw = SceneMemoryMiddleware(backend=_fs_backend(tmp_path), enable_distill=True, enable_playbook=True, playbook_format="sections")
    mw.record_pre_compact(_rich_messages(), scene_id="rep-scene", run_id="r-rep")
    mw.store.record_run_receipt("rep-scene", "r-rep", "success")
    mw.consolidate("rep-scene", run_id="r-rep")
    first_bullet_id = mw.match_playbooks("rep-scene")[0]["entry_ids"][0]

    state = {
        "messages": [
            HumanMessage(content="task"),
            AIMessage(content=f"Using lesson `{first_bullet_id}` to solve this"),
        ],
        "scene_id": "rep-scene",
        "run_id": "r-next",
        "outcome": "success",
        "todos": [{"content": "verify", "status": "completed"}],
    }
    mw.store.archive_run_messages("rep-scene", "r-next", state["messages"])
    mw.after_agent(cast("Any", state), cast("Any", None))
    pb_after_once = mw.store.get_playbook_markdown("rep-scene")
    mw.after_agent(cast("Any", state), cast("Any", None))
    pb_after_twice = mw.store.get_playbook_markdown("rep-scene")
    assert pb_after_once == pb_after_twice
    case = mw.store.replay_plan("rep-scene", "r-next")
    assert case["cited"].count(first_bullet_id) == 1  # inline pb- citation deduplicated into receipt
    target_entry = next(e for e in mw.store.list_entries("rep-scene") if e["memory_id"] == first_bullet_id)
    receipt = next(r for r in target_entry["runs"] if r["run_id"] == "r-next")
    assert receipt["cited"] is True and receipt["outcome"] == "success"


def test_injected_playbook_bullets_not_marked_cited_by_default(tmp_path: Path) -> None:
    mw = SceneMemoryMiddleware(
        backend=_fs_backend(tmp_path),
        enable_distill=True,
        enable_playbook=True,
        suspect_failure_threshold=1,
        playbook_format="sections",
    )
    mw.record_pre_compact(_rich_messages(), scene_id="cite-scene", run_id="r-seed")
    mw.store.record_run_receipt("cite-scene", "r-seed", "success")
    mw.consolidate("cite-scene", run_id="r-seed")
    initial = mw.before_agent(cast("Any", {"scene_id": "cite-scene"}), cast("Any", None))
    injected = initial["injected_playbook_ids"]
    assert injected
    state = {
        **initial,
        "messages": [HumanMessage(content="task"), AIMessage(content="plain answer without lesson id")],
        "scene_id": "cite-scene",
        "run_id": "r-fail",
        "outcome": "failure",
    }
    mw.after_agent(cast("Any", state), cast("Any", None))
    case = mw.store.replay_plan("cite-scene", "r-fail")
    assert all(bid not in case["cited"] for bid in injected)
    for bid in injected:
        entry = next(e for e in mw.store.list_entries("cite-scene") if e["memory_id"] == bid)
        assert entry["status"] == "active"
        assert any(r["run_id"] == "r-fail" and not r["cited"] for r in entry["runs"])
