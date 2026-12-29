"""Scene-memory benchmarks selected by `make bench-memory` (`-m memory_benchmark`).

Run under CodSpeed (memory mode in CI or wall-time locally):
    `pytest ./tests/benchmarks -m memory_benchmark --codspeed`
Run with plain pytest-benchmark (no CodSpeed):
    `pytest ./tests/benchmarks -m memory_benchmark`

All benchmarks are offline and deterministic, using `FilesystemBackend` in
virtual mode so store writes exercise real backend persistence.
"""

from __future__ import annotations

from itertools import count
from typing import TYPE_CHECKING

import pytest

from deepagents.backends.filesystem import FilesystemBackend
from deepagents.middleware.scene_memory import SceneMemoryStore

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_benchmark.fixture import BenchmarkFixture


def _seed_store(root: Path, scene_id: str, *, rounds: int = 6, items_per_round: int = 12) -> SceneMemoryStore:
    store = SceneMemoryStore(backend=FilesystemBackend(root_dir=root, virtual_mode=True))
    store.upsert_entry(scene_id, "Always verify ledger row count before reconciliation", memory_id="seed-check")
    for r in range(rounds):
        items = [
            {"kind": "command", "content": f"python reconcile.py --batch {r}-{i} --strict", "message_id": f"m-{r}-{i}"}
            for i in range(items_per_round)
        ]
        store.append_inbox_entries(scene_id, items, run_id=f"seed-{r}", tags=["billing", "reconcile"])
        store.record_run_receipt(
            scene_id,
            f"seed-{r}",
            "success" if r % 3 else "failure",
            cited_memory_ids=["seed-check"] if r % 2 == 0 else [],
        )
    return store


@pytest.mark.memory_benchmark
class TestSceneMemoryBenchmarks:
    """Memory and runtime benchmarks for scene memory write and read paths."""

    def test_consolidate_sections_ingest_memory(self, benchmark: BenchmarkFixture, tmp_path: Path) -> None:
        """Consolidate fresh inbox batches into a growing sections playbook."""
        store = _seed_store(tmp_path / "sections", "billing")
        rounds = count()

        @benchmark  # type: ignore[misc]
        def _() -> None:
            n = next(rounds)
            items = [
                {"kind": "failure", "content": f"ERR_RATE_LIMIT batch {n}-{i}: backoff and retry", "message_id": f"live-{n}-{i}"} for i in range(16)
            ]
            store.append_inbox_entries("billing", items, run_id=f"live-{n}", tags=["billing"])
            store.record_run_receipt("billing", f"live-{n}", "success", cited_memory_ids=["seed-check"])
            store.consolidate("billing", run_id=f"live-{n}", tags=["billing"], playbook_format="sections")

    @pytest.mark.parametrize("extra_rounds", [0, 40], ids=["base-index", "grown-index"])
    def test_match_index_injection_memory(self, benchmark: BenchmarkFixture, tmp_path: Path, extra_rounds: int) -> None:
        """Read the budgeted index-mode `MEMORY.md` injection slice on a populated scene."""
        store = _seed_store(tmp_path / f"index-{extra_rounds}", "billing")
        if extra_rounds:
            store.consolidate("billing", tags=["billing"], playbook_format="index")
        for r in range(extra_rounds):
            store.append_inbox_entries(
                "billing",
                [{"kind": "detail", "content": f"Escalate mismatch class-{r} to finance ops", "message_id": f"g-{r}"}],
                run_id=f"g-{r}",
                tags=["billing", f"class-{r}"],
            )
        if extra_rounds:
            store.consolidate("billing", tags=["billing"], playbook_format="index")

        @benchmark
        def _() -> None:
            store.get_memory_index("billing", tags=["billing"], max_bytes=4_096, max_lines=80)

    def test_match_playbook_and_entry_stats_memory(self, benchmark: BenchmarkFixture, tmp_path: Path) -> None:
        """Match sections playbook and compute per-entry observability stats."""
        store = _seed_store(tmp_path / "stats", "billing", rounds=12, items_per_round=20)
        store.consolidate("billing", tags=["billing"], playbook_format="sections", max_inbox_items=500)
        store.record_run_receipt("billing", "cite-1", "success", cited_memory_ids=["seed-check"])

        @benchmark
        def _() -> None:
            store.match_playbooks("billing", tags=["billing"])
            store.entry_stats("billing")

        assert store.inbox_stats("billing")["merge_rate"] == pytest.approx(1.0)
