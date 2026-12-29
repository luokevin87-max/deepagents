"""Offline tests for OP-01.13 scene store idempotency, redo journal, and ownership guard."""

import json
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.errors import GraphInterrupt
from langgraph.store.memory import InMemoryStore

from deepagents import SceneMemoryMiddleware, SceneMemoryStore, create_deep_agent
from deepagents.backends.filesystem import FilesystemBackend
from deepagents.backends.protocol import DeleteResult, FileUploadResponse
from deepagents.backends.store import StoreBackend
from deepagents.middleware._scene_contracts import (
    entries_file_path,
    playbook_file_path,
    playbook_state_file_path,
    revision_file_path,
)
from deepagents.middleware.filesystem import FilesystemMiddleware
from tests.unit_tests.chat_model import GenericFakeChatModel


def _fs_backend(root: Path) -> FilesystemBackend:
    return FilesystemBackend(root_dir=root, virtual_mode=True)


def _populate_scene(store: SceneMemoryStore, scene_id: str = "billing") -> None:
    store.upsert_entry(scene_id, "Verify row counts before committing", memory_id="seed-verify")
    messages = [
        HumanMessage(content="Reconcile billing feed for /data/ledger.csv", id="h-1"),
        AIMessage(
            content="Failure reason: currency mismatch on first attempt",
            tool_calls=[{"name": "execute", "args": {"command": "python reconcile.py --run"}, "id": "tc-1", "type": "tool_call"}],
            id="ai-1",
        ),
        ToolMessage(content="Error ERR_CURRENCY: mismatch on /data/ledger.csv", tool_call_id="tc-1", status="error", id="tm-1"),
        AIMessage(
            content="Fixed encoding via fix_encoding.py",
            tool_calls=[{"name": "execute", "args": {"command": "python fix_encoding.py /data/ledger.csv"}, "id": "tc-2", "type": "tool_call"}],
            id="ai-2",
        ),
        ToolMessage(content="Converted OK on /data/ledger.csv", tool_call_id="tc-2", status="success", id="tm-2"),
    ]
    store.record_pre_compact(scene_id, "run-1", messages, tags=["billing"])
    store.record_run_receipt(scene_id, "run-1", "success", cited_memory_ids=["seed-verify"], todos=[{"content": "reconcile", "status": "completed"}])


def _tree_bytes(root: Path) -> dict[str, bytes]:
    base = root / "memory"
    if not base.exists():
        return {}
    return {p.relative_to(base).as_posix(): p.read_bytes() for p in sorted(base.rglob("*")) if p.is_file()}


def _read_store_json(backend: FilesystemBackend, path: str) -> dict[str, Any]:
    resp = backend.download_files([path])[0]
    assert resp.error is None and resp.content is not None
    return cast("dict[str, Any]", json.loads(resp.content.decode("utf-8")))


@pytest.mark.parametrize("playbook_format", ["sections", "index"])
def test_consolidate_one_vs_three_runs_byte_identical(tmp_path: Path, playbook_format: str) -> None:
    root_a, root_b = tmp_path / "a", tmp_path / "b"
    store_a = SceneMemoryStore(backend=_fs_backend(root_a))
    _populate_scene(store_a)
    store_a.consolidate("billing", run_id="run-1", tags=["billing"], playbook_format=playbook_format)

    store_b = SceneMemoryStore(backend=_fs_backend(root_b))
    _populate_scene(store_b)
    for _ in range(3):
        store_b.consolidate("billing", run_id="run-1", tags=["billing"], playbook_format=playbook_format)

    snap_a = _tree_bytes(root_a)
    snap_b = _tree_bytes(root_b)
    assert snap_a == snap_b
    assert "scenes/billing/revision.json" in snap_b


def test_consolidate_repeat_with_new_inbox_only_merges_new_items(tmp_path: Path) -> None:
    backend = _fs_backend(tmp_path)
    store = SceneMemoryStore(backend=backend)
    _populate_scene(store)
    calls: list[int] = []

    def distiller(payload: Mapping[str, object]) -> dict[str, list[str]]:
        calls.append(1)
        return {"pitfalls": [f"Custom pitfall {len(calls)} from {len(str(payload['evidence']))}"]}

    first = store.consolidate("billing", run_id="run-1", distiller=distiller, playbook_format="sections")
    second = store.consolidate("billing", run_id="run-1", playbook_format="sections")
    assert len(calls) == 1
    assert first == second

    store.append_inbox_entries("billing", [{"kind": "path", "content": "/data/new_feed.csv", "message_id": "m-new"}], run_id="run-2")
    third = store.consolidate("billing", run_id="run-2", distiller=distiller, playbook_format="sections")
    assert len(calls) == 2
    assert "/data/new_feed.csv" in " ".join(third["sections"]["preconditions"])
    assert third["merged_inbox_entry_ids"].count(first["merged_inbox_entry_ids"][0]) == 1


async def test_aconsolidate_one_vs_three_runs_byte_identical(tmp_path: Path) -> None:
    root_a, root_b = tmp_path / "aa", tmp_path / "ab"
    store_a = SceneMemoryStore(backend=_fs_backend(root_a))
    _populate_scene(store_a)
    await store_a.aconsolidate("billing", run_id="run-1", tags=["billing"], playbook_format="sections")

    store_b = SceneMemoryStore(backend=_fs_backend(root_b))
    _populate_scene(store_b)
    for _ in range(3):
        await store_b.aconsolidate("billing", run_id="run-1", tags=["billing"], playbook_format="sections")

    assert _tree_bytes(root_a) == _tree_bytes(root_b)


@pytest.mark.parametrize("mutate_kind", ["receipt", "pre_compact", "revise"])
def test_repeated_writes_are_idempotent(tmp_path: Path, mutate_kind: str) -> None:
    backend = _fs_backend(tmp_path)
    store = SceneMemoryStore(backend=backend)
    store.upsert_entry("billing", "Initial note text", memory_id="m-1")
    if mutate_kind == "receipt":
        for _ in range(3):
            store.record_run_receipt("billing", "run-x", "failure", cited_memory_ids=["m-1"])
        entries = store.list_entries("billing")
        assert entries[0]["runs"] and len(entries[0]["runs"]) == 1
        assert entries[0]["consecutive_failures"] == 1
    elif mutate_kind == "pre_compact":
        for _ in range(3):
            store.record_pre_compact("billing", "run-x", [HumanMessage(content="Failure reason: timeout at /api", id="m-9")])
        assert len(store.list_inbox_entries("billing")) == 1
        assert len(store.read_run_archive("billing", "run-x")) == 1
    else:
        for _ in range(3):
            store.revise_entry("billing", "m-1", "Updated note text")
        entry = store.list_entries("billing")[0]
        assert len(entry["revision_history"]) == 1
        assert entry["last_modified_by"] == "revise"


def test_revision_is_monotonic_and_deduped_on_noop(tmp_path: Path) -> None:
    backend = _fs_backend(tmp_path)
    store = SceneMemoryStore(backend=backend)
    rev_path = revision_file_path(store.memory_root, "billing")
    store.upsert_entry("billing", "Alpha", memory_id="m-1")
    rev1 = _read_store_json(backend, rev_path)
    store.upsert_entry("billing", "Alpha", memory_id="m-1")
    rev2 = _read_store_json(backend, rev_path)
    store.upsert_entry("billing", "Beta", memory_id="m-1")
    rev3 = _read_store_json(backend, rev_path)
    assert rev1["revision"] == rev2["revision"]
    assert rev3["revision"] == rev1["revision"] + 1
    assert rev3["applied_op_ids"][-1] == rev3["last_op_id"]


def test_crash_mid_consolidate_sync_recovers_on_next_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ref_root, crash_root = tmp_path / "ref", tmp_path / "crash"
    ref_store = SceneMemoryStore(backend=_fs_backend(ref_root))
    _populate_scene(ref_store)
    ref_store.consolidate("billing", run_id="run-1", tags=["billing"], playbook_format="sections")

    crash_backend = _fs_backend(crash_root)
    crash_store = SceneMemoryStore(backend=crash_backend)
    _populate_scene(crash_store)

    real_upload = crash_backend.upload_files
    armed = {"crash": True}

    def flaky_upload(files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        if armed["crash"] and any(p.endswith("playbook.json") for p, _ in files):
            armed["crash"] = False
            real_upload(files[:1])
            msg = "simulated crash after first file"
            raise RuntimeError(msg)
        return real_upload(files)

    monkeypatch.setattr(crash_backend, "upload_files", flaky_upload)
    with pytest.raises(RuntimeError, match="simulated crash"):
        crash_store.consolidate("billing", run_id="run-1", tags=["billing"], playbook_format="sections")

    journal_path = crash_root / "memory" / "scenes" / "billing" / "redo.journal"
    assert journal_path.exists()
    entries_partial = _read_store_json(crash_backend, entries_file_path("/memory", "billing"))
    ref_entries = _read_store_json(ref_store.backend, entries_file_path("/memory", "billing"))
    pb_partial = crash_backend.download_files([playbook_state_file_path("/memory", "billing")])[0]
    pb_ref = ref_store.backend.download_files([playbook_state_file_path("/memory", "billing")])[0]
    assert entries_partial == ref_entries
    assert pb_partial.content != pb_ref.content

    recovered_md = crash_store.get_playbook_markdown("billing")
    assert recovered_md == ref_store.get_playbook_markdown("billing")
    assert not journal_path.exists()
    assert _tree_bytes(crash_root) == _tree_bytes(ref_root)


async def test_crash_mid_consolidate_async_recovers_on_next_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ref_root, crash_root = tmp_path / "ref", tmp_path / "crash"
    ref_store = SceneMemoryStore(backend=_fs_backend(ref_root))
    _populate_scene(ref_store)
    await ref_store.aconsolidate("billing", run_id="run-1", tags=["billing"], playbook_format="sections")

    crash_backend = _fs_backend(crash_root)
    crash_store = SceneMemoryStore(backend=crash_backend)
    _populate_scene(crash_store)

    real_aupload = crash_backend.aupload_files
    armed = {"crash": True}

    async def flaky_aupload(files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        if armed["crash"] and any(p.endswith("playbook.md") for p, _ in files):
            armed["crash"] = False
            await real_aupload(files[:1])
            msg = "async simulated crash after first file"
            raise RuntimeError(msg)
        return await real_aupload(files)

    monkeypatch.setattr(crash_backend, "aupload_files", flaky_aupload)
    with pytest.raises(RuntimeError, match="async simulated crash"):
        await crash_store.aconsolidate("billing", run_id="run-1", tags=["billing"], playbook_format="sections")

    journal_path = crash_root / "memory" / "scenes" / "billing" / "redo.journal"
    assert journal_path.exists()

    await crash_store.aupsert_entry("billing", "Newer independent fact", memory_id="m-later")
    assert not journal_path.exists()
    crash_files = _tree_bytes(crash_root)
    ref_files = _tree_bytes(ref_root)
    # `m-later` added after crash recovery changed ledger and revision, while playbook bytes match.
    assert crash_files["scenes/billing/playbook.md"] == ref_files["scenes/billing/playbook.md"]
    assert crash_files["scenes/billing/playbook.json"] == ref_files["scenes/billing/playbook.json"]
    recovered_entries = crash_store.list_entries("billing")
    assert {e["memory_id"] for e in recovered_entries} == {e["memory_id"] for e in ref_store.list_entries("billing")} | {"m-later"}


def test_crash_mid_receipt_recovers_full_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _fs_backend(tmp_path)
    store = SceneMemoryStore(backend=backend)
    store.upsert_entry("billing", "Check invoice totals", memory_id="m-1")
    real_upload = backend.upload_files
    armed = {"crash": True}

    def flaky_upload(files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        if armed["crash"] and any("/cases/" in p for p, _ in files):
            armed["crash"] = False
            real_upload(files[:1])
            msg = "receipt partial crash"
            raise RuntimeError(msg)
        return real_upload(files)

    monkeypatch.setattr(backend, "upload_files", flaky_upload)
    with pytest.raises(RuntimeError, match="receipt partial crash"):
        store.record_run_receipt("billing", "run-crash", "failure", cited_memory_ids=["m-1"])

    # Next read replays the journal so index, case, and ledger agree.
    runs = store.list_runs("billing")
    assert [r["run_id"] for r in runs] == ["run-crash"]
    case = store.replay_plan("billing", "run-crash")
    assert case["outcome"] == "failure" and case["cited"] == ["m-1"]
    assert store.list_entries("billing")[0]["runs"][-1]["run_id"] == "run-crash"


def test_legacy_json_without_new_fields_remains_readable(tmp_path: Path) -> None:
    backend = _fs_backend(tmp_path)
    store = SceneMemoryStore(backend=backend)
    legacy_entry = {
        "memory_id": "pb-legacy",
        "content": "Legacy bullet",
        "status": "active",
        "runs": [],
        "consecutive_failures": 0,
        "zero_citation_runs": 0,
        "success_count": 0,
        "pending_review": False,
        "suspect_reason": None,
        "revision_history": [],
        "receipt_offset": 0,
    }
    entries_doc = {"schema_version": 1, "scene_id": "billing", "entries": [legacy_entry]}
    pb_doc = {
        "schema_version": 1,
        "scene_id": "billing",
        "tags": [],
        "sections": {k: [] for k in ("trigger", "preconditions", "steps", "pitfalls", "verification", "boundaries", "recent_results")},
        "merged_inbox_entry_ids": [],
        "consolidated_run_ids": [],
    }
    pb_doc["sections"]["steps"] = ["Legacy bullet"]
    backend.upload_files(
        [
            (entries_file_path("/memory", "billing"), (json.dumps(entries_doc) + "\n").encode()),
            (playbook_state_file_path("/memory", "billing"), (json.dumps(pb_doc) + "\n").encode()),
            (playbook_file_path("/memory", "billing"), b"# Scene Playbook: billing\n\n- Legacy bullet\n"),
        ]
    )
    assert store.get_playbook("billing") is not None
    assert store.list_entries("billing")[0]["memory_id"] == "pb-legacy"
    stats = store.entry_stats("billing")
    row = next(s for s in stats if s["memory_id"] == "pb-legacy")
    assert row["last_modified_by"] == "playbook"
    store.record_run_receipt("billing", "r-legacy", "success", cited_memory_ids=["pb-legacy"])
    assert store.list_entries("billing")[0]["runs"][-1]["cited"] is True


def _tool_request(tool_name: str, file_path: str, **args: Any) -> ToolCallRequest:
    return ToolCallRequest(
        runtime=cast("Any", SimpleNamespace(tool_call_id="call-1")),
        tool_call={"id": "call-1", "name": tool_name, "args": {"file_path": file_path, **args}},
        state={"messages": [], "scene_id": "billing", "run_id": "guard-run"},
        tool=None,
    )


def _make_guarded_mw(tmp_path: Path, **kwargs: Any) -> tuple[SceneMemoryMiddleware, FilesystemBackend]:
    backend = _fs_backend(tmp_path)
    mw = SceneMemoryMiddleware(backend=backend, **kwargs)
    _populate_scene(mw.store)
    mw.store.consolidate("billing", run_id="run-1", tags=["billing"], playbook_format="sections")
    return mw, backend


@pytest.mark.parametrize("tool_name", ["write_file", "edit_file"])
@pytest.mark.parametrize("target", ["playbook.md", "playbook.json", "entries.json", "index.json"])
def test_guard_restores_machine_file_and_returns_error(tmp_path: Path, tool_name: str, target: str) -> None:
    mw, backend = _make_guarded_mw(tmp_path)
    virtual = f"/memory/scenes/billing/{target}"
    before = backend.download_files([virtual])[0].content
    assert before is not None

    def handler(_req: ToolCallRequest) -> ToolMessage:
        backend.write(virtual, "TAMPERED CONTENT")
        return ToolMessage(content="ok", name=tool_name, tool_call_id="call-1", status="success")

    result = mw.wrap_tool_call(_tool_request(tool_name, virtual), handler)
    assert isinstance(result, ToolMessage)
    assert result.status == "error"
    assert result.tool_call_id == "call-1"
    text = str(result.content)
    assert virtual in text and "machine-managed" in text and "reverted" in text
    after = backend.download_files([virtual])[0].content
    assert after == before


async def test_guard_async_restores_write_and_blocks_delete(tmp_path: Path) -> None:
    mw, backend = _make_guarded_mw(tmp_path)
    virtual = "/memory/scenes/billing/playbook.md"
    before = backend.download_files([virtual])[0].content

    async def edit_handler(_req: ToolCallRequest) -> ToolMessage:
        backend.write(virtual, "ASYNC TAMPER")
        return ToolMessage(content="ok", tool_call_id="call-1", name="edit_file")

    result = await mw.awrap_tool_call(_tool_request("edit_file", virtual, old_string="x", new_string="y"), edit_handler)
    assert isinstance(result, ToolMessage) and result.status == "error"
    assert backend.download_files([virtual])[0].content == before

    called = False

    async def delete_handler(_req: ToolCallRequest) -> ToolMessage:
        nonlocal called
        called = True
        backend.delete(virtual)
        return ToolMessage(content="deleted", tool_call_id="call-1", name="delete")

    del_result = await mw.awrap_tool_call(_tool_request("delete", virtual), delete_handler)
    assert isinstance(del_result, ToolMessage) and del_result.status == "error"
    assert not called
    assert backend.download_files([virtual])[0].content == before


@pytest.mark.parametrize("target", ["/memory/scenes/billing/playbook.md", "/memory/scenes/billing", "/memory/scenes"])
def test_guard_blocks_delete_before_handler(tmp_path: Path, target: str) -> None:
    mw, _backend = _make_guarded_mw(tmp_path)
    called = False

    def handler(_req: ToolCallRequest) -> ToolMessage:
        nonlocal called
        called = True
        return ToolMessage(content="deleted", tool_call_id="call-1", name="delete")

    result = mw.wrap_tool_call(_tool_request("delete", target), handler)
    assert isinstance(result, ToolMessage) and result.status == "error"
    assert target in str(result.content)
    assert not called


def test_guard_supports_host_path_and_allows_inbox_and_agents_md(tmp_path: Path) -> None:
    mw, backend = _make_guarded_mw(tmp_path)
    host_pb = str(tmp_path / "memory" / "scenes" / "billing" / "playbook.md")
    virtual_pb = "/memory/scenes/billing/playbook.md"
    before = backend.download_files([virtual_pb])[0].content

    def write_pb(_req: ToolCallRequest) -> ToolMessage:
        backend.write(virtual_pb, "HOST PATH TAMPER")
        return ToolMessage(content="ok", tool_call_id="call-1", name="write_file")

    result = mw.wrap_tool_call(_tool_request("write_file", host_pb), write_pb)
    assert isinstance(result, ToolMessage) and result.status == "error"
    assert backend.download_files([virtual_pb])[0].content == before

    def write_ok(_req: ToolCallRequest) -> ToolMessage:
        backend.write(_req.tool_call["args"]["file_path"], "allowed content")
        return ToolMessage(content="success", tool_call_id="call-1", name="write_file", status="success")

    for allowed in ("/memory/inbox/billing/agent-note.json", "/memory/AGENTS.md", "/memory/scenes/billing/AGENTS.md"):
        ok = mw.wrap_tool_call(_tool_request("write_file", allowed), write_ok)
        assert isinstance(ok, ToolMessage) and ok.status == "success"
        assert backend.download_files([allowed])[0].content == b"allowed content"


def test_guard_restore_failure_is_never_silent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mw, backend = _make_guarded_mw(tmp_path)
    virtual = "/memory/scenes/billing/playbook.md"

    def broken_restore(files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return [FileUploadResponse(path=p, error="permission_denied") for p, _ in files]

    def handler(_req: ToolCallRequest) -> ToolMessage:
        backend.write(virtual, "UNCORRECTABLE TAMPER")
        return ToolMessage(content="ok", tool_call_id="call-1", name="write_file")

    monkeypatch.setattr(backend, "upload_files", broken_restore)
    result = mw.wrap_tool_call(_tool_request("write_file", virtual), handler)
    assert isinstance(result, ToolMessage) and result.status == "error"
    assert virtual in str(result.content)
    assert "could NOT be restored" in str(result.content)


def test_guard_opt_out_and_exception_semantics_preserved(tmp_path: Path) -> None:
    mw_off, backend = _make_guarded_mw(tmp_path, protect_machine_files=False)
    virtual = "/memory/scenes/billing/playbook.md"

    def handler(_req: ToolCallRequest) -> ToolMessage:
        backend.write(virtual, "UNPROTECTED")
        return ToolMessage(content="ok", tool_call_id="call-1", name="write_file", status="success")

    result = mw_off.wrap_tool_call(_tool_request("write_file", virtual), handler)
    assert isinstance(result, ToolMessage) and result.status == "success"
    assert backend.download_files([virtual])[0].content == b"UNPROTECTED"

    mw_on = SceneMemoryMiddleware(store=mw_off.store)

    def interrupt_handler(_req: ToolCallRequest) -> ToolMessage:
        raise GraphInterrupt

    with pytest.raises(GraphInterrupt):
        mw_on.wrap_tool_call(_tool_request("execute", "/memory/scenes/billing/playbook.md"), interrupt_handler)


def test_end_to_end_agent_cannot_tamper_with_playbook(tmp_path: Path) -> None:
    backend = _fs_backend(tmp_path)
    setup_mw = SceneMemoryMiddleware(backend=backend)
    _populate_scene(setup_mw.store)
    setup_mw.store.consolidate("billing", run_id="run-1", tags=["billing"], playbook_format="sections")
    pb_path = "/memory/scenes/billing/playbook.md"
    original = backend.download_files([pb_path])[0].content

    model = GenericFakeChatModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[{"name": "write_file", "args": {"file_path": pb_path, "content": "agent hack"}, "id": "w1", "type": "tool_call"}],
                ),
                AIMessage(content="finished"),
            ]
        )
    )
    agent = create_deep_agent(
        model=model,
        middleware=[FilesystemMiddleware(backend=backend), SceneMemoryMiddleware(backend=backend)],
    )
    out = agent.invoke({"messages": [HumanMessage(content="update playbook")], "scene_id": "billing", "run_id": "guard-e2e"})
    tool_msgs = [m for m in out["messages"] if isinstance(m, ToolMessage) and m.tool_call_id == "w1"]
    assert len(tool_msgs) == 1
    assert tool_msgs[0].status == "error" and "machine-managed" in str(tool_msgs[0].content)
    assert backend.download_files([pb_path])[0].content == original


def test_journal_tombstone_fallback_when_backend_delete_unsupported(tmp_path: Path) -> None:
    class NoDeleteBackend(FilesystemBackend):
        def delete(self, file_path: str) -> DeleteResult:
            raise NotImplementedError

        async def adelete(self, file_path: str) -> DeleteResult:
            raise NotImplementedError

    backend = NoDeleteBackend(root_dir=tmp_path, virtual_mode=True)
    store = SceneMemoryStore(backend=backend)
    _populate_scene(store)
    store.consolidate("billing", run_id="run-1", playbook_format="sections")
    snapshot = _tree_bytes(tmp_path)

    # Tombstone in place of unlink still marks journal cleared and never replays stale bytes.
    assert (tmp_path / "memory" / "scenes" / "billing" / "redo.journal").exists()
    store.list_entries("billing")
    assert _tree_bytes(tmp_path) == snapshot


def test_store_backend_inmemory_supports_journal_and_revision() -> None:
    backend = StoreBackend(namespace=lambda _rt: ("t11",), store=InMemoryStore())
    store = SceneMemoryStore(backend=backend)
    store.upsert_entry("billing", "Check feed", memory_id="m1")
    store.record_run_receipt("billing", "r1", "success", cited_memory_ids=["m1"])
    before = store.entry_stats("billing")
    store.record_run_receipt("billing", "r1", "success", cited_memory_ids=["m1"])
    assert store.entry_stats("billing") == before
    assert store.replay_plan("billing", "r1")["outcome"] == "success"
