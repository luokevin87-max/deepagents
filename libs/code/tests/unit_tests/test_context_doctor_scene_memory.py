"""Tests for scene memory entry observability in `/context-doctor`."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from deepagents import SceneMemoryMiddleware, SceneMemoryStore, create_deep_agent
from deepagents.backends.filesystem import FilesystemBackend

from deepagents_code.app import DeepAgentsApp
from deepagents_code.context_doctor import (
    ContextDoctorReport,
    build_context_doctor_report,
    collect_scene_memory_entry_stats,
    render_context_doctor_report,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path


def _seed_scene_store(root: Path) -> tuple[SceneMemoryStore, str, str]:
    store = SceneMemoryStore(
        backend=FilesystemBackend(root_dir=root, virtual_mode=True)
    )
    store.append_inbox_entries(
        "billing",
        [
            {"kind": "path", "content": "/data/cited-alpha.csv", "message_id": "a1"},
            {"kind": "path", "content": "/data/unused-beta.csv", "message_id": "b2"},
        ],
        run_id="r-prep",
        tags=["billing"],
    )
    store.consolidate(
        "billing", run_id="r-prep", tags=["billing"], playbook_format="sections"
    )
    stats = store.entry_stats("billing")
    pb_ids = [
        r["memory_id"] for r in stats if r["kind"] == "playbook" and r["injected"]
    ]
    assert len(pb_ids) >= 2
    cited_id, zero_hit_id = pb_ids[0], pb_ids[1]
    store.record_run_receipt(
        "billing", "r-cite", "success", cited_memory_ids=[cited_id]
    )
    store.upsert_entry("billing", "Operator flagged entry", memory_id="m-suspect")
    store.mark_suspect("billing", "m-suspect", reason="Needs review")
    return store, cited_id, zero_hit_id


def _build_report(
    memory_entries: Sequence[Mapping[str, object]] | None = None,
) -> ContextDoctorReport:
    return build_context_doctor_report(
        system_prompt="You are a helpful agent.",
        memory_prompt="Memory body",
        memory_files=1,
        skills_prompt="Skills body",
        skills=[],
        built_in_tools=[],
        mcp_servers=[],
        conversation_tokens=10,
        provider_tokens=None,
        memory_entries=memory_entries,
    )


def test_report_without_memory_entries_is_unchanged() -> None:
    report = _build_report()
    assert report.memory_entries == ()
    rendered = render_context_doctor_report(report)
    assert "Scene memory entries" not in rendered
    assert "Zero-hit injected entries" not in rendered

    rows = list(report.rows)
    rows[0] = replace(rows[0], label="System prompt (configured)")
    rows[3] = replace(rows[3], label=rows[3].label.replace("Built-in", "Active"))
    replaced = render_context_doctor_report(replace(report, rows=tuple(rows)))
    assert "System prompt (configured)" in replaced


def test_report_renders_entry_details_and_zero_hit_recommendations(
    tmp_path: Path,
) -> None:
    store, cited_id, zero_hit_id = _seed_scene_store(tmp_path)
    entries = store.entry_stats("billing")
    report = _build_report(entries)
    text = render_context_doctor_report(report)

    for label in (
        "Scene memory entries (",
        "citations=",
        "last cited=",
        "last result=",
        "suspect=",
        "last modified by=",
        "tokens",
        "chars",
    ):
        assert label in text
    assert cited_id in text
    assert zero_hit_id in text
    assert "suspect=true" in text
    assert "Zero-hit injected entries (" in text
    assert "mark_suspect" in text
    assert "injection index" in text

    zero_section = text.split("Zero-hit injected entries (", 1)[1]
    assert zero_hit_id in zero_section
    assert cited_id not in zero_section

    narrow = render_context_doctor_report(report, width=80)
    assert narrow
    assert all(len(line) <= 80 for line in narrow.splitlines())
    assert zero_hit_id in narrow


def test_report_with_no_zero_hit_entries_prints_positive_confirmation(
    tmp_path: Path,
) -> None:
    store, cited_id, _ = _seed_scene_store(tmp_path)
    entries = [
        dict(r)
        for r in store.entry_stats("billing")
        if r["memory_id"] == cited_id or not r["injected"]
    ]
    report = _build_report(entries)
    text = render_context_doctor_report(report)
    assert "Zero-hit injected entries: none" in text


def test_collect_scene_memory_entry_stats_from_middleware_and_graph(
    tmp_path: Path,
) -> None:
    store, _, _ = _seed_scene_store(tmp_path)
    mw = SceneMemoryMiddleware(store=store, default_scene_id="billing")
    expected = [dict(r) for r in store.entry_stats("billing")]

    assert collect_scene_memory_entry_stats(mw) == expected
    assert collect_scene_memory_entry_stats(mw, scene_id="billing") == expected
    assert collect_scene_memory_entry_stats(object()) == []

    agent = create_deep_agent(model="claude-sonnet-4-6", middleware=[mw])
    assert collect_scene_memory_entry_stats(agent) == expected
    assert collect_scene_memory_entry_stats(agent, scene_id="nonexistent-scene") == []


@pytest.mark.parametrize("with_scene_middleware", [True, False])
async def test_app_context_doctor_command_includes_scene_memory_section(
    tmp_path: Path, with_scene_middleware: bool
) -> None:
    store, _, zero_hit_id = _seed_scene_store(tmp_path)
    if with_scene_middleware:
        mw = SceneMemoryMiddleware(store=store, default_scene_id="billing")
        agent: Any = create_deep_agent(model="claude-sonnet-4-6", middleware=[mw])
    else:
        agent = create_deep_agent(model="claude-sonnet-4-6")

    app = DeepAgentsApp(agent=agent)
    async with app.run_test() as pilot:
        await pilot.pause()
        app._server_kwargs = {}
        with patch.object(app, "_mount_message", new_callable=AsyncMock) as mount:
            await app._handle_command("/context-doctor")

    content = str(mount.await_args_list[-1].args[0]._content)
    if with_scene_middleware:
        assert "Scene memory entries" in content
        assert zero_hit_id in content
        assert "Zero-hit injected entries" in content
    else:
        assert "Scene memory entries" not in content
