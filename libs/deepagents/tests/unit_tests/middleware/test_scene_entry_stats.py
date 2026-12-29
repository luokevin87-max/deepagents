"""Offline tests for OP-01.14 scene memory per-entry `entry_stats` API."""

from pathlib import Path

import pytest

from deepagents import MemoryEntryStats, SceneMemoryStore
from deepagents.backends.filesystem import FilesystemBackend


def _store(root: Path) -> SceneMemoryStore:
    return SceneMemoryStore(backend=FilesystemBackend(root_dir=root, virtual_mode=True))


def _by_id(rows: list[MemoryEntryStats]) -> dict[str, MemoryEntryStats]:
    return {row["memory_id"]: row for row in rows}


def test_entry_stats_covers_receipts_suspect_provenance_and_zero_hit_bullets(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.upsert_entry("billing", "Alpha verified practice", memory_id="e-alpha")
    store.upsert_entry("billing", "Never cited custom rule", memory_id="e-uncited")
    store.record_run_receipt("billing", "r-ok", "success", cited_memory_ids=["e-alpha"])
    # Later uncited failure updates last_outcome while last_cited_outcome stays success.
    store.record_run_receipt("billing", "r-miss", "failure", cited_memory_ids=["e-other"])

    store.upsert_entry("billing", "Flaky failing rule", memory_id="e-flaky")
    store.record_run_receipt("billing", "r-f1", "failure", cited_memory_ids=["e-flaky"])
    store.record_run_receipt("billing", "r-f2", "failure", cited_memory_ids=["e-flaky"])

    store.append_inbox_entries(
        "billing",
        [
            {"kind": "path", "content": "/data/alpha.csv", "message_id": "m1"},
            {"kind": "path", "content": "/data/beta.csv", "message_id": "m2"},
            {"kind": "path", "content": "/data/gamma.csv", "message_id": "m3"},
        ],
        run_id="r-prep",
        tags=["billing"],
    )
    store.consolidate("billing", run_id="r-prep", tags=["billing"], playbook_format="sections")

    rows = store.entry_stats("billing")
    assert all(set(MemoryEntryStats.__annotations__) <= set(row) for row in rows)
    by_id = _by_id(rows)

    alpha = by_id["e-alpha"]
    assert alpha["scene_id"] == "billing" and alpha["entry_id"] == "e-alpha"
    assert alpha["citation_count"] == 1 and alpha["run_count"] == 4
    assert alpha["last_outcome"] == "failure" and alpha["last_cited_outcome"] == "success"
    assert alpha["status"] == "active" and alpha["suspect"] is False
    assert alpha["last_modified_by"] == "upsert"
    assert alpha["injected"] is False and alpha["zero_hit"] is False

    uncited = by_id["e-uncited"]
    assert uncited["citation_count"] == 0 and uncited["last_outcome"] == "failure" and uncited["last_cited_outcome"] is None
    assert uncited["injected"] is False and uncited["zero_hit"] is False

    flaky = by_id["e-flaky"]
    assert flaky["status"] == "suspect" and flaky["suspect"] is True
    assert flaky["citation_count"] == 2 and flaky["last_cited_outcome"] == "failure"

    bullets = [r for r in rows if r["kind"] == "playbook"]
    injected_bullets = [r for r in bullets if r["injected"]]
    assert len(injected_bullets) >= 3
    assert all(r["section"] == "preconditions" for r in injected_bullets)

    cited_pb = injected_bullets[0]
    store.record_run_receipt("billing", "r-pb", "success", cited_memory_ids=[cited_pb["memory_id"]])
    zero_hit_candidates = [r for r in store.entry_stats("billing") if r["kind"] == "playbook" and r["zero_hit"]]
    assert len(zero_hit_candidates) == len(injected_bullets) - 1

    after_cite = _by_id(store.entry_stats("billing"))
    cited_row = after_cite[cited_pb["memory_id"]]
    assert cited_row["citation_count"] == 1 and cited_row["zero_hit"] is False
    assert cited_row["last_outcome"] == "success" and cited_row["last_cited_outcome"] == "success"
    assert cited_row["last_modified_by"] == "consolidate" and cited_row["section"] == "preconditions"
    assert cited_row["char_count"] == len(cited_row["content"]) and cited_row["preview"] == cited_row["content"]
    assert all(r["injected"] and r["citation_count"] == 0 for r in zero_hit_candidates)

    # Suspecting one bullet removes it from active injection, clearing zero_hit too.
    victim = zero_hit_candidates[0]["memory_id"]
    store.mark_suspect("billing", victim, reason="Manual review")
    victim_row = _by_id(store.entry_stats("billing"))[victim]
    assert victim_row["suspect"] is True and victim_row["status"] == "suspect"
    assert victim_row["injected"] is False and victim_row["zero_hit"] is False
    assert victim_row["last_modified_by"] == "mark_suspect"


def test_entry_stats_provenance_and_index_note_zero_hit(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.upsert_entry("s1", "First version", memory_id="m-rev")
    store.revise_entry("s1", "m-rev", "Second version")
    store.apply_correction("s1", "m-rev", "Third corrected version")
    assert _by_id(store.entry_stats("s1"))["m-rev"]["last_modified_by"] == "correction"
    store.revise_entry("s1", "m-rev", "Fourth version")
    assert _by_id(store.entry_stats("s1"))["m-rev"]["last_modified_by"] == "revise"

    store.consolidate(
        "s1",
        playbook_format="index",
        distiller=lambda _p: [
            {"type": "procedure", "summary": "Alpha cited note", "body": "Alpha body", "tags": ["ops"]},
            {"type": "reference", "summary": "Beta never read note", "body": "Beta body", "tags": ["ops"]},
        ],
    )
    notes = {n.summary: n.id for n in store.list_notes("s1")}
    alpha_id, beta_id = notes["Alpha cited note"], notes["Beta never read note"]
    store.record_run_receipt("s1", "n-run-1", "success", cited_memory_ids=[alpha_id])
    store.record_run_receipt("s1", "n-run-2", "failure", cited_memory_ids=[])

    by_id = _by_id(store.entry_stats("s1"))
    alpha, beta = by_id[alpha_id], by_id[beta_id]
    assert alpha["kind"] == "note" and alpha["injected"] is True
    assert alpha["citation_count"] == 1 and alpha["last_outcome"] == "failure" and alpha["last_cited_outcome"] == "success"
    assert alpha["zero_hit"] is False

    assert beta["kind"] == "note" and beta["injected"] is True
    assert beta["citation_count"] == 0 and beta["zero_hit"] is True
    assert beta["last_outcome"] == "failure" and beta["last_cited_outcome"] is None and beta["last_modified_by"] == "consolidate"

    # Middle-stale non-active note is not injected and therefore not zero_hit.
    store.mark_suspect("s1", beta_id, reason="Never read")
    beta_after = _by_id(store.entry_stats("s1"))[beta_id]
    assert beta_after["injected"] is False and beta_after["zero_hit"] is False


async def test_aentry_stats_matches_sync_entry_stats(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.upsert_entry("s1", "Reusable rule", memory_id="m1")
    store.append_inbox_entries("s1", [{"kind": "path", "content": "/data/x.csv", "message_id": "mm"}], run_id="r1")
    await store.aconsolidate("s1", run_id="r1", playbook_format="sections")
    await store.arecord_run_receipt("s1", "r2", "success", cited_memory_ids=["m1"])
    assert await store.aentry_stats("s1") == store.entry_stats("s1")
    assert len(await store.aentry_stats("s1")) == len(store.entry_stats("s1"))


def test_entry_stats_validates_arguments(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(ValueError, match="scene_id"):
        store.entry_stats("../bad")
    with pytest.raises(ValueError, match="max_bytes"):
        store.entry_stats("s1", max_bytes=0)
