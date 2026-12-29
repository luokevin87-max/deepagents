"""Offline tests for Claude-style index + free-form scene topic notes (`playbook_format='index'`)."""

from __future__ import annotations

import re
import warnings
from collections.abc import Callable  # noqa: TC003  # runtime import: Pydantic resolves field annotation
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, cast

import pytest
import yaml
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import BaseTool, InjectedToolCallId, tool
from langgraph.store.memory import InMemoryStore
from langgraph.types import Command
from pydantic import Field

from deepagents import SceneMemoryMiddleware, SceneMemoryStore, create_deep_agent
from deepagents.backends.filesystem import FilesystemBackend
from deepagents.backends.state import StateBackend
from deepagents.backends.store import StoreBackend
from deepagents.middleware._scene_contracts import validate_segment
from deepagents.middleware._scene_distill import text_from_content
from deepagents.middleware._scene_notes import (
    NOTE_TYPES,
    is_note_id,
    note_id_for,
    parse_note_markdown,
    render_note_markdown,
    sanitize_summary,
    validate_note_type,
)
from deepagents.middleware.scene_memory import (
    PLAYBOOK_SECTION_HEADINGS,
)
from tests.unit_tests.chat_model import GenericFakeChatModel

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from langchain_core.callbacks import CallbackManagerForLLMRun
    from langchain_core.language_models import LanguageModelInput
    from langchain_core.runnables import Runnable
    from langgraph.graph.state import CompiledStateGraph

    from deepagents.backends.protocol import BackendProtocol

SECTION_LABELS = ("触发条件", "前置检查", "步骤序列", "已知坑", "验证方式", "适用边界", "最近 N 次结果摘要")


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


class _PolicyModel(BaseChatModel):
    """Deterministic offline policy chat model driven by system prompt and message history."""

    policy: Callable[[list[BaseMessage]], AIMessage] = Field(exclude=True)
    system_prompts: list[str] = Field(default_factory=list, exclude=True)

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | BaseTool] | Sequence[Any],
        *,
        tool_choice: str | None = None,
        **kwargs: Any,
    ) -> Runnable[LanguageModelInput, AIMessage]:
        return self

    @property
    def _llm_type(self) -> str:
        return "index-policy-model"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        system_text = "\n".join(text_from_content(m.content) for m in messages if isinstance(m, SystemMessage))
        self.system_prompts.append(system_text)
        msg = self.policy(messages)
        return ChatResult(generations=[ChatGeneration(message=msg)])


def _make_agent(
    *,
    model: BaseChatModel,
    tools: Sequence[BaseTool | Callable[..., Any]] | None = None,
    middleware: Sequence[Any] = (),
    backend: BackendProtocol | None = None,
) -> CompiledStateGraph:
    kwargs: dict[str, Any] = {"model": model, "tools": tools, "middleware": list(middleware)}
    if backend is not None:
        kwargs["backend"] = backend
    return create_deep_agent(**kwargs)


def _call_ai(name: str, args: dict[str, Any], call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}])


def _seed_run_via_mw(
    mw: SceneMemoryMiddleware,
    scene_id: str,
    run_id: str,
    messages: Sequence[BaseMessage],
    *,
    tags: Sequence[str] | None = None,
    outcome: str = "success",
) -> None:
    mw.store.record_pre_compact(scene_id, run_id, messages, tags=tags)
    mw.store.archive_run_messages(scene_id, run_id, messages)
    mw.store.record_run_receipt(scene_id, run_id, cast("Any", outcome), todos=[{"content": "verify ledger", "status": "completed"}])


def _seed_note(
    store: SceneMemoryStore,
    scene_id: str,
    *,
    note_type: str,
    summary: str,
    body: str,
    tags: Sequence[str] = ("billing",),
    run_id: str | None = None,
) -> str:
    """Write a custom note via index consolidation and return its note ID."""
    store.consolidate(
        scene_id,
        run_id=run_id,
        tags=list(tags),
        playbook_format="index",
        distiller=lambda _p: [{"type": note_type, "summary": summary, "body": body, "tags": list(tags)}],
    )
    expected_summary = sanitize_summary(summary)
    matches = [n for n in store.list_notes(scene_id, status=None) if n.summary == expected_summary]
    assert len(matches) == 1
    return matches[0].id


def test_index_default_middleware_layout_frontmatter_and_types(tmp_path: Path) -> None:
    mw = SceneMemoryMiddleware(
        backend=_fs_backend(tmp_path),
        enable_distill=True,
        enable_playbook=True,
        scene_tags=["billing"],
    )
    assert [t.name for t in mw.tools] == ["read_scene_note"]
    scene_id = "index-default-scene"
    _seed_run_via_mw(mw, scene_id, "run-1", _rich_messages(), tags=["billing"])

    mw.consolidate(scene_id, run_id="run-1", tags=["billing"])
    store = mw.store
    assert store.get_playbook_markdown(scene_id) is None
    assert store.get_playbook(scene_id) is None
    assert not (tmp_path / "memory" / "scenes" / scene_id / "playbook.json").exists()

    memory_md = store.get_memory_index_markdown(scene_id)
    assert memory_md is not None and memory_md.startswith(f"# Scene Memory Index: {scene_id}\n\n")
    entry_lines = [ln for ln in memory_md.splitlines() if ln.startswith("- [")]
    assert entry_lines

    notes = store.list_notes(scene_id)
    types = {n.type for n in notes}
    assert "procedure" in types and "feedback" in types and types <= NOTE_TYPES
    for note in notes:
        path = tmp_path / "memory" / "scenes" / scene_id / "notes" / f"{note.id}.md"
        assert path.exists() and note.id.startswith("nt-") and len(note.id) == 15
        validate_segment(note.id, "note_id")
        raw = path.read_text(encoding="utf-8")
        meta = yaml.safe_load(raw[len("---\n") : raw.find("\n---\n")])
        assert list(meta.keys()) == ["id", "type", "tags", "summary", "source_run_ids"]
        assert meta["id"] == note.id and meta["type"] == note.type
        assert isinstance(meta["summary"], str) and "\n" not in meta["summary"] and meta["summary"].strip()
        assert "run-1" in note.source_run_ids and note.source_run_ids == meta["source_run_ids"]
        assert all(heading not in note.body for heading in PLAYBOOK_SECTION_HEADINGS.values())
        assert not all(label in note.body for label in SECTION_LABELS)

        ledger_entries = [e for e in store.list_entries(scene_id) if e["memory_id"] == note.id]
        assert len(ledger_entries) == 1
        assert ledger_entries[0]["status"] == "active" and ledger_entries[0]["content"] == note.summary
        rel_link = f"(notes/{note.id}.md)"
        assert any(rel_link in ln for ln in entry_lines)
        assert f"— {note.type}" in next(ln for ln in entry_lines if rel_link in ln)

    # Notes are registered alongside (not clobbering) unrelated manual entries.
    store.upsert_entry(scene_id, "Unrelated manual entry", memory_id="manual-1")
    _seed_run_via_mw(mw, scene_id, "run-2", _rich_messages(), tags=["billing"])
    mw.consolidate(scene_id, run_id="run-2", tags=["billing"])
    assert any(e["memory_id"] == "manual-1" for e in store.list_entries(scene_id))


def test_note_contract_validation_roundtrip_and_custom_types(tmp_path: Path) -> None:
    store = SceneMemoryStore(backend=_fs_backend(tmp_path))
    for good_type in ("user", "feedback", "project", "reference", "procedure", "runbook-v2", "custom_x"):
        assert validate_note_type(good_type) == good_type
    for bad_type in ("../bad", "Procedure", "", "bad type", "a" * 33, "a/b", "a\\b", "x\n", "1leading"):
        with pytest.raises(ValueError, match="note type"):
            validate_note_type(bad_type)

    note_id = note_id_for("scene-a", "procedure", "billing workflow")
    assert is_note_id(note_id) and note_id == note_id_for("scene-a", "procedure", "  Billing   Workflow ")
    assert note_id != note_id_for("scene-a", "procedure", "other topic")
    validate_segment(note_id, "note_id")

    body_with_delim = "# Heading\n\nFirst para\n\n---\n\nSecond para after delimiter\n- item\n"
    md = render_note_markdown(
        note_id=note_id,
        note_type="project",
        tags=["Billing"],
        summary="Multi\nline\r\nsummary",
        source_run_ids=["run-b", "run-a", "run-b"],
        body=body_with_delim,
    )
    parsed = parse_note_markdown(md)
    assert parsed.summary == "Multi line summary" and parsed.tags == ["billing"]
    assert parsed.source_run_ids == ["run-b", "run-a"]
    assert parsed.body == body_with_delim.rstrip("\n")
    assert (
        render_note_markdown(
            note_id=parsed.id,
            note_type=parsed.type,
            tags=parsed.tags,
            summary=parsed.summary,
            source_run_ids=parsed.source_run_ids,
            body=parsed.body,
        )
        == md
    )
    assert "First para\n\n---\n\nSecond para" in parsed.content

    with pytest.raises(ValueError, match="summary"):
        render_note_markdown(note_id=note_id, note_type="user", tags=[], summary=" \n ", source_run_ids=[], body="ok")
    with pytest.raises(ValueError, match="body"):
        render_note_markdown(note_id=note_id, note_type="user", tags=[], summary="ok", source_run_ids=[], body="\x00\x01")
    with pytest.raises(ValueError, match="frontmatter"):
        parse_note_markdown("no frontmatter here")

    # Store read APIs validate IDs and statuses and distinguish missing notes.
    assert store.get_note("s", note_id) is None
    with pytest.raises(ValueError, match="note_id"):
        store.get_note("s", "../bad")
    with pytest.raises(ValueError, match="status"):
        store.list_notes("s", status="weird")  # type: ignore[arg-type]


def test_multiline_summary_produces_single_line_index_entries(tmp_path: Path) -> None:
    mw = SceneMemoryMiddleware(backend=_fs_backend(tmp_path), enable_playbook=True, scene_tags=["billing"])
    summary = "Line one\nLine two\r\nLine three — with separators"
    note_id = _seed_note(mw.store, "ml-scene", note_type="reference", summary=summary, body="Body only detail")
    note = mw.store.get_note("ml-scene", note_id)
    assert note is not None and note.summary == "Line one Line two Line three — with separators"
    memory_md = mw.store.get_memory_index_markdown("ml-scene")
    assert memory_md is not None
    bullet_lines = [ln for ln in memory_md.splitlines() if ln.startswith("- ")]
    assert len(bullet_lines) == 1 and summary.split("\n", maxsplit=1)[0] in bullet_lines[0]
    assert "Line two" in bullet_lines[0] and bullet_lines[0].count("Line three") == 1

    initial = mw.before_agent(cast("Any", {"scene_id": "ml-scene", "scene_tags": ["billing"]}), cast("Any", None))
    assert initial is not None
    ctx = initial["playbook_context"]
    assert ctx.count("Line one Line two Line three") == 1
    ctx_lines = ctx.splitlines()
    assert len(ctx_lines) == 3  # header + purpose hint + 1 note line
    assert initial["injected_playbook_ids"] == [note_id]


@pytest.mark.parametrize("backend_kind", ["filesystem", "store"])
def test_index_consolidation_idempotency_and_merge_sync(tmp_path: Path, backend_kind: str) -> None:
    backend = _fs_backend(tmp_path) if backend_kind == "filesystem" else StoreBackend(store=InMemoryStore(), namespace=lambda _rt: ("idx-sync",))
    store = SceneMemoryStore(backend=backend)
    scene_id = "merge-scene"
    for i in range(1, 4):
        msgs = [
            HumanMessage(content=f"Reconcile feed batch {i} /data/batch_{i}.csv", id=f"h-{i}"),
            AIMessage(
                content=f"Rejected flag option_{i} because it drops columns\nFailure reason: ERR_CURRENCY_{i % 2} mismatch",
                id=f"a-{i}",
                tool_calls=[{"name": "execute", "args": {"command": "python /opt/reconcile.py --run"}, "id": f"c{i}a", "type": "tool_call"}],
            ),
            ToolMessage(content="Error ERR_CURRENCY: currency mismatch on ledger", tool_call_id=f"c{i}a", status="error"),
            AIMessage(
                content="",
                tool_calls=[{"name": "verify_ledger", "args": {"path": f"/data/batch_{i}.csv"}, "id": f"c{i}b", "type": "tool_call"}],
            ),
            ToolMessage(content="pytest verify_ledger OK", tool_call_id=f"c{i}b", status="success"),
        ]
        store.record_pre_compact(scene_id, f"run-{i}", msgs, tags=["billing"])
        store.record_run_receipt(scene_id, f"run-{i}", "success", todos=[{"content": "verify_ledger", "status": "completed"}])
        store.archive_run_messages(scene_id, f"run-{i}", msgs)
        store.consolidate(scene_id, run_id=f"run-{i}", tags=["billing"], playbook_format="index")
        if i == 1:
            count_after_one = len(store.list_notes(scene_id))

    notes = store.list_notes(scene_id)
    assert count_after_one == 2  # cohesive procedure + feedback notes, not fragments
    assert len(notes) <= count_after_one  # sublinear growth across 3 runs (stays bounded)
    all_runs = set().union(*(set(n.source_run_ids) for n in notes))
    assert {"run-1", "run-2", "run-3"} <= all_runs
    assert any({"run-1", "run-2", "run-3"} <= set(n.source_run_ids) for n in notes if n.type == "procedure")
    assert store.inbox_merge_rate(scene_id) >= 0.5 and store.inbox_merge_rate(scene_id) == pytest.approx(1.0)
    assert store.inbox_stats(scene_id)["merged_entries"] == store.inbox_stats(scene_id)["total_entries"]

    for note in notes:
        bullets = [ln.lower() for ln in note.body.splitlines() if ln.startswith("- ")]
        # Check per-block uniqueness.
        block_seen: set[str] = set()
        for ln in note.body.splitlines():
            if ln.startswith("#"):
                block_seen = set()
            elif ln.startswith("- "):
                assert ln.lower() not in block_seen
                block_seen.add(ln.lower())
        assert bullets

    # Re-running consolidate on last run produces byte-identical note files and MEMORY.md.
    snapshots = {n.id: n.content for n in notes}
    memory_before = store.get_memory_index_markdown(scene_id)
    ledger_before = store.list_entries(scene_id)
    store.consolidate(scene_id, run_id="run-3", tags=["billing"], playbook_format="index")
    assert store.get_memory_index_markdown(scene_id) == memory_before
    assert store.list_entries(scene_id) == ledger_before
    assert {n.id: n.content for n in store.list_notes(scene_id)} == snapshots


async def test_index_consolidation_async_store_backend_and_tags() -> None:
    backend = StoreBackend(store=InMemoryStore(), namespace=lambda _rt: ("idx-async",))
    mw = SceneMemoryMiddleware(backend=backend, enable_distill=True, enable_playbook=True)
    scene_id = "async-idx"
    for idx, tag in enumerate(("alpha-tag", "beta-tag", "alpha-tag"), start=1):
        msgs = [
            HumanMessage(content=f"Process feed {idx} /data/f_{idx}.csv"),
            AIMessage(
                content="",
                tool_calls=[{"name": f"verify_tool_{idx}", "args": {"tag": tag}, "id": f"t{idx}", "type": "tool_call"}],
            ),
            ToolMessage(
                content="Error ERR_X: failed" if idx == 1 else "verify OK", tool_call_id=f"t{idx}", status="error" if idx == 1 else "success"
            ),
        ]
        await mw.arecord_pre_compact(msgs, scene_id=scene_id, run_id=f"run-{idx}", tags=[tag])
        await mw.store.arecord_run_receipt(scene_id, f"run-{idx}", "success", todos=[{"content": "verify", "status": "completed"}])
        await mw.store.aarchive_run_messages(scene_id, f"run-{idx}", msgs)
        await mw.aconsolidate(scene_id, run_id=f"run-{idx}", tags=[tag])

    notes = await mw.store.alist_notes(scene_id)
    assert len(notes) == 2
    assert await mw.ainbox_merge_rate(scene_id) >= 0.5

    m_all = await mw.store.aget_memory_index(scene_id, tags=None)
    assert m_all["scene_id"] == scene_id and set(m_all["note_ids"]) == {n.id for n in notes}
    m_alpha = await mw.store.aget_memory_index(scene_id, tags=["alpha-tag"])
    assert set(m_alpha["note_ids"]) <= {n.id for n in notes if "alpha-tag" in n.tags} and m_alpha["note_ids"]
    m_missing = await mw.store.aget_memory_index(scene_id, tags=["no-overlap-tag"])
    assert m_missing["content"] == "" and m_missing["note_ids"] == []

    first_id = m_all["note_ids"][0]
    got = await mw.store.aget_note(scene_id, first_id)
    assert got is not None and got.id == first_id
    assert (await mw.store.aget_note(scene_id, "nt-" + "0" * 12)) is None
    active_only = await mw.store.alist_notes(scene_id, status="active")
    assert len(active_only) == len(notes)
    rebuilt = await mw.store.arebuild_memory_index(scene_id)
    assert rebuilt == await mw.store.aget_memory_index_markdown(scene_id)


def test_repeated_after_agent_and_inline_note_citations_idempotent(tmp_path: Path) -> None:
    mw = SceneMemoryMiddleware(backend=_fs_backend(tmp_path), enable_distill=True, enable_playbook=True)
    scene_id = "rep-idx"
    mw.record_pre_compact(_rich_messages(), scene_id=scene_id, run_id="r-seed", tags=["billing"])
    mw.store.record_run_receipt(scene_id, "r-seed", "success")
    mw.store.archive_run_messages(scene_id, "r-seed", _rich_messages())
    mw.consolidate(scene_id, run_id="r-seed")
    note_ids = [n.id for n in mw.store.list_notes(scene_id)]
    assert note_ids
    cited_target = note_ids[0]

    state = {
        "messages": [
            HumanMessage(content="task"),
            AIMessage(content=f"Applied notes/nt-{cited_target[3:]}.md and also `nt-{'0' * 12}`"),
        ],
        "scene_id": scene_id,
        "run_id": "r-next",
        "outcome": "success",
        "todos": [{"content": "verify", "status": "completed"}],
    }
    mw.store.archive_run_messages(scene_id, "r-next", state["messages"])
    mw.after_agent(cast("Any", state), cast("Any", None))
    first_notes = {n.id: n.content for n in mw.store.list_notes(scene_id, status=None)}
    first_md = mw.store.get_memory_index_markdown(scene_id)
    first_entries = mw.store.list_entries(scene_id)

    mw.after_agent(cast("Any", state), cast("Any", None))
    assert {n.id: n.content for n in mw.store.list_notes(scene_id, status=None)} == first_notes
    assert mw.store.get_memory_index_markdown(scene_id) == first_md
    assert mw.store.list_entries(scene_id) == first_entries

    case = mw.store.replay_plan(scene_id, "r-next")
    assert case["cited"].count(cited_target) == 1
    assert ("nt-" + "0" * 12) in case["cited"]  # inline note ID extraction supports any cited nt- token
    target_entry = next(e for e in first_entries if e["memory_id"] == cited_target)
    assert next(r for r in target_entry["runs"] if r["run_id"] == "r-next")["cited"] is True


def test_index_injection_budget_body_disclosure_and_tag_ranking(tmp_path: Path) -> None:
    mw = SceneMemoryMiddleware(backend=_fs_backend(tmp_path, "main"), enable_playbook=True, injection_max_bytes=4000, injection_max_lines=80)
    scene_id = "big-index-scene"
    markers = [f"BODY_SECRET_MARKER_{i}" for i in range(8)]
    specs = [
        {
            "type": "procedure" if i % 2 == 0 else "reference",
            "summary": f"Topic summary number {i} for billing tasks",
            "tags": ["billing"] + (["alpha-tag", "common"] if i == 0 else ["common"] if i == 1 else []),
            "body": f"# Natural topic {i}\n\nSome intro text.\n\n## Details\n\n- Detail bullet {i} {markers[i]} " + ("padding body words " * 120),
        }
        for i in range(8)
    ]
    mw.store.consolidate(
        scene_id,
        run_id="seed-big",
        tags=["billing"],
        playbook_format="index",
        distiller=lambda _p: specs,
        max_note_chars=10_000,
    )
    notes = mw.store.list_notes(scene_id)
    assert len(notes) == 8
    total_body_bytes = sum(len(n.body.encode("utf-8")) for n in notes)
    assert total_body_bytes >= 8_000

    mw_agent = SceneMemoryMiddleware(store=mw.store, enable_playbook=True, scene_tags=["billing"])
    model = _PolicyModel(policy=lambda _ms: AIMessage(content="ack"))
    agent = _make_agent(model=model, middleware=[mw_agent])
    result = agent.invoke({"messages": [HumanMessage(content="task")], "scene_id": scene_id, "run_id": "r1", "scene_tags": ["billing"]})
    ctx = result["playbook_context"]
    assert "read_scene_note" in ctx and "Prior experience for this scene is indexed below" in ctx
    assert "notes/nt-" in ctx
    assert model.system_prompts and ctx in model.system_prompts[-1]
    assert len(ctx.encode("utf-8")) / total_body_bytes < 0.30
    assert all(marker not in ctx and marker not in model.system_prompts[-1] for marker in markers)
    # Merely injected index notes are NOT cited by default.
    assert result["injected_playbook_ids"] and result["injected_playbook_ids"] == mw_agent.get_memory_index(scene_id, tags=["billing"])["note_ids"]
    for note_id in result["injected_playbook_ids"]:
        entry = next(e for e in mw.store.list_entries(scene_id) if e["memory_id"] == note_id)
        assert entry["runs"][-1]["run_id"] == "r1" and entry["runs"][-1]["cited"] is False

    # Tight custom byte and line budgets: strict adherence, complete lines only, no partial lines.
    tight_mw = SceneMemoryMiddleware(store=mw.store, enable_playbook=True, injection_max_bytes=480, injection_max_lines=4)
    before = tight_mw.before_agent(cast("Any", {"scene_id": scene_id, "scene_tags": ["billing"]}), cast("Any", None))
    assert before is not None
    tight_ctx = before["playbook_context"]
    assert len(tight_ctx.encode("utf-8")) <= 480
    assert len(tight_ctx.splitlines()) <= 4
    full_index = mw.store.get_memory_index(scene_id, tags=["billing"], max_bytes=100_000, max_lines=200)["content"]
    for ln in tight_ctx.splitlines():
        assert ln in full_index.splitlines()
    if before["injected_playbook_ids"]:
        for nid in before["injected_playbook_ids"]:
            assert any(nid in ln for ln in tight_ctx.splitlines())

    tiny_match = mw.store.get_memory_index(scene_id, max_bytes=50, max_lines=2)
    assert tiny_match["content"] == "" and tiny_match["note_ids"] == []

    # Tag overlap ranking: note 0 shares 2 tags ('alpha-tag', 'common'), note 1 shares 1 ('common').
    ranked = mw.store.get_memory_index(scene_id, tags=["alpha-tag", "common"], max_bytes=100_000, max_lines=200)
    notes_by_id = {n.id: n for n in notes}
    overlaps = [len(set(notes_by_id[nid].tags) & {"alpha-tag", "common"}) for nid in ranked["note_ids"]]
    assert overlaps and overlaps == sorted(overlaps, reverse=True) and overlaps[0] == 2

    # Cross-scene isolation: scene B notes never appear in scene A index.
    _seed_note(mw.store, "other-scene-B", note_type="procedure", summary="Foreign scene B summary", body="B body", tags=["billing"])
    a_index = mw.store.get_memory_index(scene_id, tags=["billing"])["content"]
    assert "Foreign scene B summary" not in a_index
    assert "other-scene-B" not in a_index


def test_index_cross_scene_tag_isolation_and_memory_md_active_only(tmp_path: Path) -> None:
    store = SceneMemoryStore(backend=_fs_backend(tmp_path))
    for scene, tag in (("scene-a", "alpha"), ("scene-b", "beta")):
        _seed_note(store, scene, note_type="procedure", summary=f"{tag} summary", body=f"{tag} body", tags=[tag])
    a_md = store.get_memory_index_markdown("scene-a")
    assert a_md is not None and "alpha summary" in a_md and "beta summary" not in a_md
    assert store.get_memory_index("scene-a", tags=["beta"])["content"] == ""  # no cross-tag or cross-scene fallback
    assert store.get_memory_index("scene-a", tags=["alpha"])["note_ids"]


def _read_note_policy(messages: list[BaseMessage]) -> AIMessage:
    """Pick two relevant index entries (by summary keywords) and read both sequentially."""
    system_text = "\n".join(text_from_content(m.content) for m in messages if isinstance(m, SystemMessage))
    lines = system_text.splitlines()
    alpha_line = next((ln for ln in lines if "Alpha billing procedure summary" in ln), "")
    beta_line = next((ln for ln in lines if "Beta endpoint reference summary" in ln), "")
    m1 = re.search(r"\((notes/nt-[0-9a-f]{12}\.md)\)", alpha_line)
    m2 = re.search(r"\((notes/nt-[0-9a-f]{12}\.md)\)", beta_line)
    assert m1 is not None and m2 is not None
    rel1 = m1.group(1)
    bare2 = m2.group(1).rsplit("/", 1)[-1][:-3]
    called_paths = [
        str(tc["args"].get("path")) for msg in messages if isinstance(msg, AIMessage) for tc in msg.tool_calls if tc["name"] == "read_scene_note"
    ]
    if rel1 not in called_paths:
        return _call_ai("read_scene_note", {"path": rel1}, f"read-1-{len(called_paths)}")
    if bare2 not in called_paths:
        return _call_ai("read_scene_note", {"path": bare2}, f"read-2-{len(called_paths)}")
    bodies = "\n".join(text_from_content(m.content) for m in messages if isinstance(m, ToolMessage) and m.name == "read_scene_note")
    assert "BODY_MARK_ONE_ALPHA" in bodies and "BODY_MARK_TWO_BETA" in bodies
    return AIMessage(content="Answer assembled from note bodies: delta-value-7734 and endpoint-value-9912")


async def test_read_scene_note_tool_e2e_backend_independence_and_citations(tmp_path: Path) -> None:
    mw_backend = _fs_backend(tmp_path, "store-backend")
    agent_backend = _fs_backend(tmp_path, "agent-backend")
    store = SceneMemoryStore(backend=mw_backend)
    scene_id = "tool-e2e-scene"
    specs = [
        {
            "type": "procedure",
            "summary": "Alpha billing procedure summary",
            "tags": ["billing"],
            "body": "# Alpha note\n\nExact internal value delta-value-7734. BODY_MARK_ONE_ALPHA.\n" + ("detail " * 40),
        },
        {
            "type": "reference",
            "summary": "Beta endpoint reference summary",
            "tags": ["billing"],
            "body": "# Beta note\n\nEndpoint code endpoint-value-9912. BODY_MARK_TWO_BETA.\n" + ("ref " * 40),
        },
        {
            "type": "feedback",
            "summary": "Gamma unrelated pitfall summary",
            "tags": ["misc"],
            "body": "# Gamma note\n\nUnrelated BODY_MARK_THREE_GAMMA secret.",
        },
    ]
    store.consolidate(scene_id, run_id="seed", playbook_format="index", distiller=lambda _p: specs, tags=["billing"])
    notes = store.list_notes(scene_id)
    assert len(notes) == 3
    id_by_summary = {n.summary: n.id for n in notes}
    id1 = id_by_summary["Alpha billing procedure summary"]
    id2 = id_by_summary["Beta endpoint reference summary"]
    id3 = id_by_summary["Gamma unrelated pitfall summary"]

    mw = SceneMemoryMiddleware(store=store, enable_playbook=True)
    for mode in ("sync", "async"):
        run_id = f"run-read-{mode}"
        model = _PolicyModel(policy=_read_note_policy)
        agent = _make_agent(model=model, middleware=[mw], backend=agent_backend)
        payload = {"messages": [HumanMessage(content="reconcile task")], "scene_id": scene_id, "run_id": run_id, "scene_tags": ["billing"]}
        if mode == "sync":
            result = agent.invoke(payload)
        else:
            result = await agent.ainvoke(payload)

        assert model.system_prompts and "read_scene_note" in model.system_prompts[0]
        assert "Alpha billing procedure summary" in model.system_prompts[0]
        joined_sys = "\n".join(model.system_prompts)
        assert all(marker not in joined_sys for marker in ("BODY_MARK_ONE_ALPHA", "BODY_MARK_TWO_BETA", "BODY_MARK_THREE_GAMMA"))
        # Neither note bodies nor note files exist in the agent's own filesystem backend.
        assert not agent_backend.ls(f"/memory/scenes/{scene_id}/notes").entries

        tool_msgs = [m for m in result["messages"] if isinstance(m, ToolMessage) and m.name == "read_scene_note"]
        assert len(tool_msgs) == 2
        all_tool_text = "\n".join(text_from_content(m.content) for m in tool_msgs)
        assert "BODY_MARK_ONE_ALPHA" in all_tool_text and "BODY_MARK_TWO_BETA" in all_tool_text
        assert "BODY_MARK_THREE_GAMMA" not in all_tool_text

        assert result["cited_memory_ids"] == [id1, id2]  # sequential reads accumulate (no overwrite)
        assert result["messages"][-1].content == "Answer assembled from note bodies: delta-value-7734 and endpoint-value-9912"

        entries = {e["memory_id"]: e for e in store.list_entries(scene_id)}
        for nid in (id1, id2):
            rec = next(r for r in entries[nid]["runs"] if r["run_id"] == run_id)
            assert rec["cited"] is True and rec["outcome"] == "success"
        rec3 = next(r for r in entries[id3]["runs"] if r["run_id"] == run_id)
        assert rec3["cited"] is False


def _security_paths(scene_id: str, cur_id: str, other_id: str) -> dict[str, str]:
    return {
        "traversal_rel": "../other/x",
        "traversal_deep": "../../etc/passwd",
        "backslash": f"notes\\..\\{cur_id}.md",
        "foreign_full_path": f"/memory/scenes/other-scene/notes/{other_id}.md",
        "foreign_full_memory_md": "/memory/scenes/other-scene/MEMORY.md",
        "memory_md": "MEMORY.md",
        "memory_md_full": f"/memory/scenes/{scene_id}/MEMORY.md",
        "entries_json": f"/memory/scenes/{scene_id}/entries.json",
        "non_md_ext": f"{cur_id}.json",
        "non_md_notes": f"notes/{cur_id}.txt",
        "nested_subdir": f"notes/sub/{cur_id}.md",
        "control_null": f"{cur_id}\x00",
        "control_newline": f"notes/{cur_id}\n.md",
        "foreign_bare_id": other_id,
        "other_id_in_cur_dir": f"notes/{other_id}.md",
        "cur_scene_but_foreign_note_id": f"nt-{'f' * 12}",
    }


async def test_read_scene_note_security_and_full_path_sync_async(tmp_path: Path) -> None:
    mw_backend = _fs_backend(tmp_path, "sec-store")
    store = SceneMemoryStore(backend=mw_backend)
    cur_scene = "cur-scene"
    cur_id = _seed_note(store, cur_scene, note_type="procedure", summary="Current note summary", body="CUR_SECRET_BODY", tags=["t"])
    other_id = _seed_note(store, "other-scene", note_type="procedure", summary="Other note summary", body="FOREIGN_SECRET_BODY", tags=["t"])

    mw = SceneMemoryMiddleware(store=store, enable_playbook=True)
    paths = _security_paths(cur_scene, cur_id, other_id)
    for label, bad_path in paths.items():
        for mode in ("sync", "async"):
            run_id = f"sec-{label}-{mode}"
            script = [
                _call_ai("read_scene_note", {"path": bad_path}, f"tc-{run_id}"),
                AIMessage(content="finished without note"),
            ]
            agent = _make_agent(model=GenericFakeChatModel(messages=iter(script)), middleware=[mw])
            payload = {"messages": [HumanMessage(content="go")], "scene_id": cur_scene, "run_id": run_id}
            result = agent.invoke(payload) if mode == "sync" else await agent.ainvoke(payload)

            tool_msgs = [m for m in result["messages"] if isinstance(m, ToolMessage) and m.tool_call_id == f"tc-{run_id}"]
            assert len(tool_msgs) == 1, (label, mode, result["messages"])
            tm = tool_msgs[0]
            assert tm.status == "error", (label, mode, tm.content)
            assert (
                tm.content and "FOREIGN_SECRET_BODY" not in text_from_content(tm.content) and "CUR_SECRET_BODY" not in text_from_content(tm.content)
            )
            assert result.get("cited_memory_ids", []) == []
            assert mw.store.replay_plan(cur_scene, run_id)["cited"] == []

    # Valid forms succeed: full virtual path, notes/ relative path, bare nt- ID, bare filename.
    good_paths = [
        f"/memory/scenes/{cur_scene}/notes/{cur_id}.md",
        f"notes/{cur_id}.md",
        cur_id,
        f"{cur_id}.md",
    ]
    for idx, good_path in enumerate(good_paths):
        run_id = f"good-{idx}"
        script = [_call_ai("read_scene_note", {"path": good_path}, f"tcg-{idx}"), AIMessage(content="ok")]
        agent = _make_agent(model=GenericFakeChatModel(messages=iter(script)), middleware=[mw])
        result = await agent.ainvoke({"messages": [HumanMessage(content="go")], "scene_id": cur_scene, "run_id": run_id})
        assert result["cited_memory_ids"] == [cur_id]
        assert mw.store.replay_plan(cur_scene, run_id)["cited"] == [cur_id]

    # Custom memory_root enforced strictly in full-path form too.
    custom_mw = SceneMemoryMiddleware(backend=_fs_backend(tmp_path, "custom-root"), memory_root="/custom-root", enable_playbook=True)
    custom_id = _seed_note(custom_mw.store, cur_scene, note_type="reference", summary="Custom root note", body="CUSTOM_ROOT_SECRET", tags=["t"])
    assert custom_mw.store.get_memory_index(cur_scene)
    ok_script = [
        _call_ai("read_scene_note", {"path": f"/custom-root/scenes/{cur_scene}/notes/{custom_id}.md"}, "tc-ok"),
        AIMessage(content="done"),
    ]
    res_ok = _make_agent(model=GenericFakeChatModel(messages=iter(ok_script)), middleware=[custom_mw]).invoke(
        {"messages": [HumanMessage(content="go")], "scene_id": cur_scene, "run_id": "cr-ok"}
    )
    assert "CUSTOM_ROOT_SECRET" in "\n".join(text_from_content(m.content) for m in res_ok["messages"] if isinstance(m, ToolMessage))
    bad_script = [
        _call_ai("read_scene_note", {"path": f"/memory/scenes/{cur_scene}/notes/{custom_id}.md"}, "tc-bad"),
        AIMessage(content="done"),
    ]
    res_bad = _make_agent(model=GenericFakeChatModel(messages=iter(bad_script)), middleware=[custom_mw]).invoke(
        {"messages": [HumanMessage(content="go")], "scene_id": cur_scene, "run_id": "cr-bad"}
    )
    assert res_bad.get("cited_memory_ids", []) == []
    assert custom_mw.store.replay_plan(cur_scene, "cr-bad")["cited"] == []


def _run_read_then_answer(
    mw: SceneMemoryMiddleware, scene_id: str, run_id: str, note_id: str, *, outcome: str = "success", extra_text: str = ""
) -> dict[str, Any]:
    script = [
        _call_ai("read_scene_note", {"path": f"notes/{note_id}.md"}, f"tc-{run_id}"),
        AIMessage(content=f"Done {extra_text}".strip()),
    ]
    agent = _make_agent(model=GenericFakeChatModel(messages=iter(script)), middleware=[mw])
    return agent.invoke({"messages": [HumanMessage(content="go")], "scene_id": scene_id, "run_id": run_id, "outcome": outcome})


def test_note_receipt_suspect_lifecycle_and_inline_citation(tmp_path: Path) -> None:
    mw = SceneMemoryMiddleware(
        backend=_fs_backend(tmp_path),
        enable_playbook=True,
        suspect_failure_threshold=2,
        stale_after_runs=None,
    )
    scene_id = "life-suspect"
    t_id = _seed_note(mw.store, scene_id, note_type="procedure", summary="Target procedure summary", body="Target body", tags=["billing"])
    o_id = _seed_note(mw.store, scene_id, note_type="reference", summary="Other reference summary", body="Other body", tags=["billing"])
    mw.store.rebuild_memory_index(scene_id)

    res1 = _run_read_then_answer(mw, scene_id, "f1", t_id, outcome="failure")
    assert t_id in res1["cited_memory_ids"]
    t_entry = next(e for e in mw.store.list_entries(scene_id) if e["memory_id"] == t_id)
    assert t_entry["status"] == "active" and t_entry["consecutive_failures"] == 1  # single failure does not kill
    o_entry = next(e for e in mw.store.list_entries(scene_id) if e["memory_id"] == o_id)
    assert o_entry["runs"][-1]["run_id"] == "f1" and o_entry["runs"][-1]["cited"] is False  # injected only != cited
    md1 = mw.store.get_memory_index_markdown(scene_id)
    assert md1 is not None and f"notes/{t_id}.md" in md1

    res2 = _run_read_then_answer(mw, scene_id, "f2", t_id, outcome="failure")
    assert res2["outcome"] == "failure"
    t_entry = next(e for e in mw.store.list_entries(scene_id) if e["memory_id"] == t_id)
    assert t_entry["status"] == "suspect" and t_entry["consecutive_failures"] == 2 and t_entry["pending_review"] is True
    md2 = mw.store.get_memory_index_markdown(scene_id)
    assert md2 is not None and f"notes/{t_id}.md" not in md2 and f"notes/{o_id}.md" in md2
    before = mw.before_agent(cast("Any", {"scene_id": scene_id}), cast("Any", None))
    assert before is not None and t_id not in before["injected_playbook_ids"] and "Target procedure summary" not in before["playbook_context"]
    assert mw.store.get_note(scene_id, t_id) is not None  # still readable on disk for audit

    # Inline AI citation of nt-... or notes/nt-...md marks note cited without tool read.
    inline_model = GenericFakeChatModel(messages=iter([AIMessage(content=f"Using {o_id} and notes/{t_id}.md directly")]))
    inline_agent = _make_agent(model=inline_model, middleware=[mw])
    inline_agent.invoke({"messages": [HumanMessage(content="go")], "scene_id": scene_id, "run_id": "inline-1", "outcome": "success"})
    o_after = next(e for e in mw.store.list_entries(scene_id) if e["memory_id"] == o_id)
    assert next(r for r in o_after["runs"] if r["run_id"] == "inline-1")["cited"] is True

    # Revision via public middleware API restores active note and refreshes MEMORY.md.
    mw.revise_entry(scene_id, t_id, "Revised safe procedure summary", reason="verified fix")
    t_rev = next(e for e in mw.store.list_entries(scene_id) if e["memory_id"] == t_id)
    assert t_rev["status"] == "active" and t_rev["pending_review"] is False
    md3 = mw.store.get_memory_index_markdown(scene_id)
    assert md3 is not None and f"notes/{t_id}.md" in md3 and "Revised safe procedure summary" in md3
    assert mw.store.get_note(scene_id, t_id).summary == "Revised safe procedure summary"
    assert t_id in mw.get_memory_index(scene_id)["note_ids"]


async def test_note_stale_lifecycle_false_suspect_zero_and_async_revision(tmp_path: Path) -> None:
    mw = SceneMemoryMiddleware(
        backend=_fs_backend(tmp_path),
        enable_playbook=True,
        stale_after_runs=3,
        suspect_failure_threshold=2,
    )
    scene_id = "life-stale"
    hot_id = _seed_note(mw.store, scene_id, note_type="procedure", summary="Hot procedure summary", body="Hot body", tags=["billing"])
    cold_id = _seed_note(mw.store, scene_id, note_type="reference", summary="Cold reference summary", body="Cold body", tags=["billing"])
    mw.store.rebuild_memory_index(scene_id)

    for i in range(1, 5):
        # Alternate read via read_scene_note tool and explicit cited_memory_ids state.
        if i % 2 == 1:
            _run_read_then_answer(mw, scene_id, f"u{i}", hot_id, outcome="success")
        else:
            agent = _make_agent(model=GenericFakeChatModel(messages=iter([AIMessage(content="ok")])), middleware=[mw])
            agent.invoke(
                {
                    "messages": [HumanMessage(content="go")],
                    "scene_id": scene_id,
                    "run_id": f"u{i}",
                    "cited_memory_ids": [hot_id],
                    "outcome": "success",
                }
            )
        entries = {e["memory_id"]: e for e in mw.store.list_entries(scene_id)}
        assert entries[hot_id]["status"] == "active" and entries[hot_id]["consecutive_failures"] == 0
        if i < 3:
            assert entries[cold_id]["status"] == "active"
        else:
            assert entries[cold_id]["status"] == "stale" and entries[cold_id]["zero_citation_runs"] == i

    md = await mw.store.aget_memory_index_markdown(scene_id)
    assert md is not None and f"notes/{cold_id}.md" not in md and f"notes/{hot_id}.md" in md
    m_async = await mw.store.aget_memory_index(scene_id)
    assert hot_id in m_async["note_ids"] and cold_id not in m_async["note_ids"]
    false_suspect = sum(1 for e in mw.store.list_entries(scene_id) if e["memory_id"] == hot_id and e["status"] in {"suspect", "stale"})
    assert false_suspect / 1 < 0.05

    # Async mark_suspect -> arevise_entry recovery keeps MEMORY.md in sync.
    await mw.store.amark_suspect(scene_id, hot_id, reason="manual audit")
    assert f"notes/{hot_id}.md" not in (await mw.store.aget_memory_index_markdown(scene_id))
    await mw.store.arevise_entry(scene_id, hot_id, "Async restored summary", reason="verified")
    assert f"notes/{hot_id}.md" in (await mw.store.aget_memory_index_markdown(scene_id))
    assert (await mw.store.aget_note(scene_id, hot_id)).summary == "Async restored summary"


def test_custom_note_distiller_validation_section_compat_and_model(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    mw = SceneMemoryMiddleware(backend=_fs_backend(tmp_path, "custom"), enable_distill=True, enable_playbook=True, scene_tags=["billing"])
    scene_id = "custom-distill"

    def custom_distiller(_payload: object) -> list[Any]:
        return [
            {
                "type": "procedure",
                "summary": "Custom summary\nwith newline",
                "tags": ["t", "../bad-tag"],
                "title": "Custom natural heading",
                "body": "Step one body\n\n---\n\nStep two after hr with \x00 control",
            },
            {"type": "../bad", "summary": "evil summary", "body": "evil body"},
            {"type": "feedback", "summary": "   ", "body": "x"},
            {"type": "project", "summary": "empty body", "body": "  \n "},
            "not-a-mapping",
        ]

    mw.store.record_pre_compact(scene_id, "r1", _rich_messages(), tags=["billing"])
    mw.store.record_run_receipt(scene_id, "r1", "success")
    mw.store.archive_run_messages(scene_id, "r1", _rich_messages())
    mw.consolidate(scene_id, run_id="r1", distiller=custom_distiller)

    notes = mw.store.list_notes(scene_id, status=None)
    assert len(notes) == 1  # one valid spec kept, invalid items skipped, no extra deterministic notes on success
    note = notes[0]
    assert note.type == "procedure" and note.summary == "Custom summary with newline" and note.tags == ["t"]
    assert note.body.startswith("# Custom natural heading") and "\n---\n" in note.body and "\x00" not in note.body
    fetched = mw.store.get_note(scene_id, note.id)
    assert fetched is not None and fetched.content == note.content and "Step two after hr with  control" in fetched.body
    notes_dir = Path(tmp_path) / "custom" / "memory" / "scenes" / scene_id / "notes"
    assert sorted(p.name for p in notes_dir.iterdir()) == [f"{note.id}.md"]
    assert not (Path(tmp_path) / "custom" / "memory" / "scenes" / scene_id / "playbook.md").exists()

    # Legacy section-mapping Distiller works via documented conversion to natural notes.
    mw.store.consolidate(
        scene_id,
        run_id="r2",
        playbook_format="index",
        distiller=lambda _p: {"steps": ["Legacy distilled step A"], "pitfalls": ["Legacy distilled pitfall B"]},
    )
    bodies = "\n".join(n.body for n in mw.store.list_notes(scene_id, status=None))
    assert "Legacy distilled step A" in bodies and "Legacy distilled pitfall B" in bodies

    # distill_model JSON notes list in index mode.
    llm_model = GenericFakeChatModel(
        messages=iter(
            [AIMessage(content='```json\n{"notes": [{"type": "user", "summary": "User preference note", "body": "Prefers concise summaries"}]}\n```')]
        )
    )
    mw.store.consolidate(scene_id, run_id="r3", playbook_format="index", model=llm_model)
    assert any(n.type == "user" and n.summary == "User preference note" for n in mw.store.list_notes(scene_id, status=None))

    # Distiller raising -> warning + deterministic fallback, agent run never crashes.
    def broken_distiller(_payload: object) -> list[Any]:
        msg = "distiller boom"
        raise RuntimeError(msg)

    mw_broken = SceneMemoryMiddleware(
        backend=_fs_backend(tmp_path, "broken-distill"),
        enable_distill=True,
        enable_playbook=True,
        distiller=broken_distiller,
        scene_tags=["billing"],
    )
    script = [
        _call_ai("execute", {"command": "python /opt/reconcile.py"}, "c1"),
        AIMessage(content="Recovered and finished"),
    ]
    agent = _make_agent(model=GenericFakeChatModel(messages=iter(script)), tools=[_execute_ok_tool()], middleware=[mw_broken])
    with caplog.at_level("WARNING"):
        res = agent.invoke({"messages": [HumanMessage(content="go")], "scene_id": "fallback-scene", "run_id": "r-fb"})
    assert res["messages"][-1].content == "Recovered and finished"
    assert "distiller boom" in caplog.text or "LLM note distillation failed" in caplog.text
    assert mw_broken.store.get_playbook_markdown("fallback-scene") is None

    # All-invalid output also falls back to deterministic notes.
    mw.store.consolidate(scene_id, run_id="r4", playbook_format="index", distiller=lambda _p: [{"type": "../bad", "summary": "", "body": ""}])


async def test_async_custom_note_distiller_and_sync_async_callable_handling(tmp_path: Path) -> None:
    mw = SceneMemoryMiddleware(backend=_fs_backend(tmp_path, "async-custom"), enable_distill=True, enable_playbook=True)
    scene_id = "async-custom"
    mw.store.record_pre_compact(scene_id, "ar1", _rich_messages(), tags=["billing"])
    mw.store.archive_run_messages(scene_id, "ar1", _rich_messages())
    await mw.store.arecord_run_receipt(scene_id, "ar1", "success")

    async def a_distiller(_payload: object) -> list[dict[str, Any]]:
        return [{"type": "reference", "summary": "Async reference summary", "body": "Async custom body"}]

    await mw.aconsolidate(scene_id, run_id="ar1", distiller=a_distiller)
    assert any(n.summary == "Async reference summary" and "Async custom body" in n.body for n in await mw.store.alist_notes(scene_id))

    # Passing an async-only callable to sync consolidate must not leak unawaited-coroutine warnings.
    scene2 = "sync-with-async-distiller"
    mw.store.record_pre_compact(scene2, "sr1", _rich_messages(), tags=["billing"])
    mw.store.archive_run_messages(scene2, "sr1", _rich_messages())
    mw.store.record_run_receipt(scene2, "sr1", "success")
    with _no_warning_ctx():
        mw.store.consolidate(scene2, run_id="sr1", playbook_format="index", distiller=a_distiller)
    assert mw.store.list_notes(scene2)  # deterministic fallback still wrote notes


@contextmanager
def _no_warning_ctx() -> Iterator[None]:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        yield


def _execute_ok_tool() -> BaseTool:
    @tool
    def execute(command: str) -> str:
        """Run a shell command."""
        if "fix" in command or "verify" in command:
            return "verify OK"
        return "Error ERR_TOOL: initial command failed"

    return execute


def _make_box() -> dict[str, Any]:
    return {"steps": 0, "errors": 0, "preflight": False, "reconciled": False, "verified": False}


def _scenario_tools(box: dict[str, Any]) -> list[BaseTool]:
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


def _index_reconcile_policy(messages: list[BaseMessage], *, allow_explore: bool) -> AIMessage:
    system_text = "\n".join(text_from_content(m.content) for m in messages if isinstance(m, SystemMessage))
    read_bodies = "\n".join(
        text_from_content(m.content) for m in messages if isinstance(m, ToolMessage) and m.name == "read_scene_note" and m.status != "error"
    )
    prior_read_calls = [tc for m in messages if isinstance(m, AIMessage) for tc in m.tool_calls if tc["name"] == "read_scene_note"]
    index_paths = list(dict.fromkeys(re.findall(r"\(notes/(nt-[0-9a-f]{12}\.md)\)", system_text)))

    # Progressive disclosure: only when the scene index offers notes do we pull details on demand.
    if index_paths and "read_scene_note" in system_text and len(prior_read_calls) < min(2, len(index_paths)):
        next_rel = "notes/" + index_paths[len(prior_read_calls)]
        return _call_ai("read_scene_note", {"path": next_rel}, f"read-note-{len(prior_read_calls)}")

    guided = '"normalize": true' in read_bodies and "preflight_check" in read_bodies
    called = [tc["name"] for m in messages if isinstance(m, AIMessage) for tc in m.tool_calls]
    has_preflight = "preflight_check" in called
    reconciled = any(isinstance(m, ToolMessage) and "Reconciled 42 rows" in str(m.content) for m in messages)
    verified = any(isinstance(m, ToolMessage) and "Verified:" in str(m.content) for m in messages)

    if verified:
        return AIMessage(content="Task verified complete")
    if reconciled:
        return _call_ai("verify_ledger", {}, f"tc-{len(called)}")
    return _index_reconcile_step2(called, has_preflight=has_preflight, guided=guided, allow_explore=allow_explore)


def _index_reconcile_step2(called: list[str], *, has_preflight: bool, guided: bool, allow_explore: bool) -> AIMessage:
    if has_preflight and (guided or allow_explore):
        return _call_ai("reconcile_feed", {"normalize": True}, f"tc-{len(called)}")
    if guided:
        return _call_ai("preflight_check", {"source": "raw"}, f"tc-{len(called)}")
    limit = 2 if allow_explore else 3
    if len([n for n in called if n == "reconcile_feed"]) < limit:
        return _call_ai("reconcile_feed", {"normalize": False}, f"tc-{len(called)}")
    if allow_explore and not has_preflight:
        return _call_ai("preflight_check", {"source": "raw"}, f"tc-{len(called)}")
    return AIMessage(content="Giving up without verification")


def test_same_scene_improvement_index_mode_vs_no_memory_baseline(tmp_path: Path) -> None:
    mw = SceneMemoryMiddleware(
        backend=_fs_backend(tmp_path, "mem"),
        enable_distill=True,
        enable_playbook=True,
        scene_tags=["billing"],
    )  # playbook_format omitted -> default 'index'
    scene_id = "invoice-reconcile-index"

    box1 = _make_box()
    agent1 = _make_agent(
        model=_PolicyModel(policy=lambda ms: _index_reconcile_policy(ms, allow_explore=True)),
        tools=_scenario_tools(box1),
        middleware=[mw],
    )
    res1 = agent1.invoke(
        {"messages": [HumanMessage(content="Reconcile the monthly ledger")], "scene_id": scene_id, "run_id": "run-1", "scene_tags": ["billing"]}
    )
    assert res1["outcome"] == "success" and box1["verified"] is True
    assert mw.store.get_playbook_markdown(scene_id) is None
    notes_after_discovery = mw.store.list_notes(scene_id)
    assert len(notes_after_discovery) >= 2
    note_bodies_all = "\n".join(n.body for n in notes_after_discovery)
    assert '"normalize": true' in note_bodies_all  # exact detail lives in note bodies

    memory_outcomes: list[str] = []
    memory_steps: list[int] = []
    memory_errors: list[int] = []
    for i in range(2, 7):
        box = _make_box()
        model = _PolicyModel(policy=lambda ms: _index_reconcile_policy(ms, allow_explore=False))
        agent = _make_agent(model=model, tools=_scenario_tools(box), middleware=[mw])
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
        assert res["injected_playbook_ids"] and "read_scene_note" in "\n".join(model.system_prompts)
        joined_sys = "\n".join(model.system_prompts)
        assert '"normalize": true' not in joined_sys  # full parameters not in short index prompt
        assert res["cited_memory_ids"]  # progressive-disclosure reads counted as cited
        assert mw.store.replay_plan(scene_id, f"run-{i}")["cited"] == res["cited_memory_ids"]

    base_mw = SceneMemoryMiddleware(backend=_fs_backend(tmp_path, "baseline"), enable_distill=False, enable_playbook=False)
    baseline_outcomes: list[str] = []
    baseline_errors: list[int] = []
    for i in range(5):
        box = _make_box()
        agent = _make_agent(
            model=_PolicyModel(policy=lambda ms: _index_reconcile_policy(ms, allow_explore=False)),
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


def test_cross_scene_index_misuse_rate_index_mode(tmp_path: Path) -> None:
    # Cross-scene index misuse across >= 4 overlapping-wording scenes in default index mode.
    multi_mw = SceneMemoryMiddleware(backend=_fs_backend(tmp_path, "multi-idx"), enable_distill=True, enable_playbook=True)
    scenes = [
        ("sc-alpha", "alpha-tag", "alpha_exclusive_token"),
        ("sc-beta", "beta-tag", "beta_exclusive_token"),
        ("sc-gamma", "gamma-tag", "gamma_exclusive_token"),
        ("sc-delta", "delta-tag", "delta_exclusive_token"),
    ]
    for sid, tag, token in scenes:
        msgs = [
            HumanMessage(content="shared generic wording task reconcile ledger", id=f"{sid}-h"),
            AIMessage(
                content=f"Use {token} for shared generic wording; run verify",
                tool_calls=[{"name": "execute", "args": {"command": f"python /opt/{token}.py"}, "id": f"{sid}-c", "type": "tool_call"}],
            ),
            ToolMessage(content=f"Error ERR_GENERIC on /data/common.csv ({token})", tool_call_id=f"{sid}-c", status="error"),
        ]
        multi_mw.store.record_pre_compact(sid, f"{sid}-r0", msgs, tags=[tag, token])
        multi_mw.store.record_run_receipt(sid, f"{sid}-r0", "success")
        multi_mw.store.archive_run_messages(sid, f"{sid}-r0", msgs)
        multi_mw.consolidate(sid, run_id=f"{sid}-r0", tags=[tag, token])
        assert multi_mw.store.get_playbook_markdown(sid) is None

    total_runs = 0
    cross_scene_misuses = 0
    for sid, tag, own_token in scenes:
        foreign_tokens = [t for _, _, t in scenes if t != own_token]
        for run_idx in range(5):
            model = _PolicyModel(policy=lambda _ms: AIMessage(content="ack"))
            agent = _make_agent(model=model, middleware=[multi_mw])
            res = agent.invoke(
                {
                    "messages": [HumanMessage(content="shared generic wording task; run verify")],
                    "scene_id": sid,
                    "run_id": f"{sid}-held-{run_idx}",
                    "scene_tags": [tag],
                }
            )
            all_sys = "\n".join(model.system_prompts)
            assert own_token in all_sys and "read_scene_note" in all_sys
            total_runs += 1
            if any(ft in all_sys for ft in foreign_tokens):
                cross_scene_misuses += 1
            m = multi_mw.store.get_memory_index(sid, tags=[tag])
            assert m["scene_id"] == sid and own_token in m["content"]
            assert not any(ft in m["content"] for ft in foreign_tokens)
            assert res["injected_playbook_ids"]

    misuse_rate = cross_scene_misuses / total_runs
    assert misuse_rate == 0.0 and misuse_rate < 0.05, f"cross_scene_misuses={cross_scene_misuses}/{total_runs}"


async def test_state_backend_index_mode_sync_and_async_with_tool_reads() -> None:
    scene_id = "st-idx-scene"

    def run_policy(messages: list[BaseMessage]) -> AIMessage:
        system_text = "\n".join(text_from_content(m.content) for m in messages if isinstance(m, SystemMessage))
        paths = re.findall(r"\(notes/(nt-[0-9a-f]{12}\.md)\)", system_text)
        prior_reads = [tc for m in messages if isinstance(m, AIMessage) for tc in m.tool_calls if tc["name"] == "read_scene_note"]
        if paths and not prior_reads:
            return _call_ai("read_scene_note", {"path": "notes/" + paths[0]}, "st-read-1")
        return AIMessage(content="state backend done")

    for mode in ("sync", "async"):
        mw = SceneMemoryMiddleware(backend=StateBackend(), enable_distill=True, enable_playbook=True, scene_tags=["billing"])
        rich_script = [
            AIMessage(
                content="Rejected approach: avoid raw sync",
                tool_calls=[{"name": "execute", "args": {"command": "python /opt/run_bad.py"}, "id": "s1c1", "type": "tool_call"}],
            ),
            AIMessage(
                content="",
                tool_calls=[{"name": "execute", "args": {"command": "python /opt/fix_encoding.py"}, "id": "s1c2", "type": "tool_call"}],
            ),
            AIMessage(content="run one finished"),
        ]

        @tool
        def execute(command: str) -> str:
            """Run a command."""
            return "Error ERR_ST: failed" if "run_bad" in command else "Converted OK"

        agent1 = _make_agent(model=GenericFakeChatModel(messages=iter(rich_script)), tools=[execute], middleware=[mw])
        p1 = {"messages": [HumanMessage(content="Reconcile /data/ledger.csv")], "scene_id": scene_id, "run_id": f"st-{mode}-seed"}
        res1 = agent1.invoke(p1) if mode == "sync" else await agent1.ainvoke(p1)
        files = res1["files"]
        paths_in_files = list(files.keys())
        assert any(k.endswith("MEMORY.md") for k in paths_in_files)
        assert any("/notes/nt-" in k and k.endswith(".md") for k in paths_in_files)
        assert not any(k.endswith("playbook.md") for k in paths_in_files)

        # Second run with files in state: index injected in system prompt and read_scene_note reads from StateBackend.
        model2 = _PolicyModel(policy=run_policy)
        agent2 = _make_agent(model=model2, middleware=[mw])
        p2 = {"messages": [HumanMessage(content="follow-up")], "scene_id": scene_id, "run_id": f"{res1['run_id']}-next", "files": files}
        res2 = agent2.invoke(p2) if mode == "sync" else await agent2.ainvoke(p2)
        assert model2.system_prompts and "notes/nt-" in model2.system_prompts[0]
        assert res2["cited_memory_ids"] and len(res2["cited_memory_ids"]) == 1
        tms = [m for m in res2["messages"] if isinstance(m, ToolMessage) and m.name == "read_scene_note"]
        assert len(tms) == 1 and tms[0].status != "error" and "---\n" in text_from_content(tms[0].content)


def test_index_preserves_existing_sections_files_and_success_only_notes(tmp_path: Path) -> None:
    store = SceneMemoryStore(backend=_fs_backend(tmp_path))
    scene_id = "mixed-formats"
    ok_msgs = [
        HumanMessage(content="Load monthly ledger feed /data/ledger.csv", id="ok-h"),
        AIMessage(
            content="",
            tool_calls=[{"name": "preflight_check", "args": {"source": "ledger"}, "id": "ok-c1", "type": "tool_call"}],
            id="ok-a1",
        ),
        ToolMessage(content="Preflight schema check passed", tool_call_id="ok-c1", status="success", id="ok-t1"),
        AIMessage(
            content="",
            tool_calls=[{"name": "verify_ledger", "args": {"path": "/data/ledger.csv"}, "id": "ok-c2", "type": "tool_call"}],
            id="ok-a2",
        ),
        ToolMessage(content="Balances match 42 rows verified", tool_call_id="ok-c2", status="success", id="ok-t2"),
    ]
    store.record_pre_compact(scene_id, "sec-run", ok_msgs, tags=["billing"])
    store.record_run_receipt(scene_id, "sec-run", "success", todos=[{"content": "verify ledger", "status": "completed"}])
    store.archive_run_messages(scene_id, "sec-run", ok_msgs)
    store.consolidate(scene_id, run_id="sec-run", tags=["billing"])  # store default sections
    pb_before = store.get_playbook_markdown(scene_id)
    pj_before = store.get_playbook(scene_id)
    assert pb_before is not None and pj_before is not None

    # Switch to index format on same store: pre-existing playbook files untouched, notes written.
    store.consolidate(scene_id, run_id="sec-run", tags=["billing"], playbook_format="index")
    assert store.get_playbook_markdown(scene_id) == pb_before
    assert store.get_playbook(scene_id) == pj_before
    notes = store.list_notes(scene_id)
    assert notes and {n.type for n in notes} == {"procedure"}  # no failure/rejection evidence -> no feedback note


def test_memory_md_size_budget_and_empty_tags_formatting(tmp_path: Path) -> None:
    mw = SceneMemoryMiddleware(backend=_fs_backend(tmp_path), enable_playbook=True)
    store = mw.store
    scene_id = "md-budget"
    specs = [
        {
            "type": "procedure" if i % 2 == 0 else "reference",
            "summary": f"Summary {i} " + ("详单核账" * 5),
            "tags": [] if i == 0 else ["billing"],
            "body": f"Body {i} content",
        }
        for i in range(10)
    ]
    store.consolidate(
        scene_id,
        run_id="r1",
        playbook_format="index",
        distiller=lambda _p: specs,
        index_max_bytes=400,
    )
    md = store.get_memory_index_markdown(scene_id)
    assert md is not None and len(md.encode("utf-8")) <= 400
    assert len(md.splitlines()) <= 200

    full_md = store.rebuild_memory_index(scene_id)
    entry_lines = [ln for ln in full_md.splitlines() if ln.startswith("- [")]
    assert len(entry_lines) == 10
    assert all(ln.endswith(("procedure", "reference")) or " | tags: billing" in ln for ln in entry_lines)
    untagged_line = next(ln for ln in entry_lines if "Summary 0" in ln)
    assert "tags:" not in untagged_line and untagged_line.endswith("— procedure")

    rebuilt = store.rebuild_memory_index(scene_id, max_bytes=260, max_lines=4)
    assert len(rebuilt.encode("utf-8")) <= 260 and len(rebuilt.splitlines()) <= 4
    assert rebuilt == store.get_memory_index_markdown(scene_id)


async def test_read_scene_note_size_cap_and_store_backend_tool() -> None:
    for mode in ("sync", "async"):
        backend = StoreBackend(store=InMemoryStore(), namespace=lambda _rt, m=mode: ("note-tool", m))
        mw = SceneMemoryMiddleware(backend=backend, enable_playbook=True, max_note_read_chars=220)
        scene_id = f"store-tool-{mode}"
        note_id = _seed_note(
            mw.store,
            scene_id,
            note_type="procedure",
            summary="Capped note summary",
            body="START_CAP_MARKER " + ("x" * 900) + " END_CAP_MARKER",
        )
        script = [
            _call_ai("read_scene_note", {"path": note_id}, f"cap-{mode}"),
            AIMessage(content="used capped note"),
        ]
        agent = _make_agent(model=GenericFakeChatModel(messages=iter(script)), middleware=[mw])
        payload = {"messages": [HumanMessage(content="go")], "scene_id": scene_id, "run_id": f"run-{mode}"}
        result = agent.invoke(payload) if mode == "sync" else await agent.ainvoke(payload)
        assert result["cited_memory_ids"] == [note_id]
        tms = [m for m in result["messages"] if isinstance(m, ToolMessage) and m.tool_call_id == f"cap-{mode}"]
        assert len(tms) == 1 and tms[0].status != "error"
        text = text_from_content(tms[0].content)
        assert "START_CAP_MARKER" in text and "END_CAP_MARKER" not in text
        assert len(text) < 400
        assert mw.store.replay_plan(scene_id, f"run-{mode}")["cited"] == [note_id]


def test_custom_spec_body_cap_and_model_exception_fallback(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    mw = SceneMemoryMiddleware(backend=_fs_backend(tmp_path, "cap"), enable_distill=True, enable_playbook=True)
    scene_id = "custom-cap"
    mw.store.record_pre_compact(scene_id, "r1", _rich_messages(), tags=["billing"])
    mw.store.record_run_receipt(scene_id, "r1", "success")
    mw.store.archive_run_messages(scene_id, "r1", _rich_messages())

    long_spec = [{"type": "procedure", "summary": "Capped custom summary", "body": "# T\n\n" + ("bullet line content\n" * 200)}]
    mw.consolidate(scene_id, run_id="r1", distiller=lambda _p: long_spec, max_note_chars=300)
    capped = next(n for n in mw.store.list_notes(scene_id) if n.summary == "Capped custom summary")
    assert len(capped.body) <= 300

    class BrokenNoteModel(GenericFakeChatModel):
        def _generate(self, *args: Any, **kwargs: Any) -> ChatResult:
            msg = "note model offline"
            raise RuntimeError(msg)

    mw2 = SceneMemoryMiddleware(backend=_fs_backend(tmp_path, "model-fallback"), enable_distill=True, enable_playbook=True)
    mw2.store.record_pre_compact(scene_id, "mr1", _rich_messages(), tags=["billing"])
    mw2.store.record_run_receipt(scene_id, "mr1", "success")
    mw2.store.archive_run_messages(scene_id, "mr1", _rich_messages())
    with caplog.at_level("WARNING"):
        mw2.consolidate(scene_id, run_id="mr1", model=BrokenNoteModel(messages=iter([])))
    assert "LLM note distillation failed" in caplog.text
    assert {n.type for n in mw2.store.list_notes(scene_id)} >= {"procedure", "feedback"}


async def test_async_section_mapping_distiller_converted_in_index_mode(tmp_path: Path) -> None:
    mw = SceneMemoryMiddleware(backend=_fs_backend(tmp_path, "async-sec-dist"), enable_distill=True)
    scene_id = "async-sec"
    mw.store.record_pre_compact(scene_id, "r1", _rich_messages(), tags=["billing"])
    mw.store.archive_run_messages(scene_id, "r1", _rich_messages())

    async def legacy_async_distiller(_payload: object) -> dict[str, list[str]]:
        return {"verification": ["Async legacy verification item"], "boundaries": ["Async boundary item"]}

    await mw.aconsolidate(scene_id, run_id="r1", distiller=legacy_async_distiller)
    notes = await mw.store.alist_notes(scene_id)
    assert notes and all(isinstance(n.id, str) for n in notes)
    bodies = "\n".join(n.body for n in notes)
    assert "Async legacy verification item" in bodies and "Async boundary item" in bodies
