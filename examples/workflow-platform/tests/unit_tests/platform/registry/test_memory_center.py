"""Offline unit tests for the three-tier memory center service and routes."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import pytest
from deepagents import SceneMemoryStore
from deepagents.backends.utils import create_file_data
from fastapi.testclient import TestClient

from workflow_platform.platform.memory_service import collect_scene_ids
from workflow_platform.server.app import create_app

ALICE_HEADERS = {"X-User-Id": "alice"}
BOB_HEADERS = {"X-User-Id": "bob"}
ADMIN_HEADERS = {"X-User-Id": "root_admin", "X-User-Role": "admin"}
VIEWER_HEADERS = {"X-User-Id": "viewer_u", "X-User-Role": "viewer"}


class _FakeLsBackend:
    def __init__(self, mapping: dict[str, list[dict[str, Any]]]) -> None:
        self.mapping = mapping
        self.calls: list[str] = []

    async def als(self, path: str) -> SimpleNamespace:
        self.calls.append(path)
        return SimpleNamespace(entries=self.mapping.get(path, []), error=None)


async def test_collect_scene_ids_merges_literal_dirs_without_files() -> None:
    encoded_ops = quote("运营", safe="")
    backend = _FakeLsBackend(
        {
            "/memory/scenes": [
                {"path": "/memory/scenes/场景中文A/", "is_dir": True},
                {"path": "/memory/scenes/含 空格(括号)/"},
                {"path": "/memory/scenes/sales-ops/"},
                {"path": f"/memory/scenes/{encoded_ops}/"},
                {"path": "/memory/scenes/场景中文A/"},
                {"path": "/memory/scenes/playbook.json", "is_dir": False},
                {"path": "/memory/scenes/plain.json"},
                {"path": "/memory/scenes/nested/child/", "is_dir": True},
                {"path": "/memory/other/", "is_dir": True},
            ],
            "/memory/inbox": [
                {"path": "/memory/inbox/仅收件箱场景/"},
                {"path": "/memory/inbox/sales-ops/"},
                {"path": "/memory/inbox/inbox-file.json"},
                {"path": "/memory/inbox//"},
            ],
        }
    )
    result = await collect_scene_ids(backend)
    assert backend.calls == ["/memory/scenes", "/memory/inbox"]
    assert result == sorted(["场景中文A", "含 空格(括号)", "sales-ops", encoded_ops, "仅收件箱场景"])
    assert "场景中文A" in result


async def test_collect_scene_ids_empty_and_shared_root_prefixes() -> None:
    backend = _FakeLsBackend({})
    assert await collect_scene_ids(backend, memory_root="/custom/") == []
    assert backend.calls == ["/custom/scenes", "/custom/inbox"]


async def _create_thread(client: TestClient, thread_id: str, user_id: str, scene_id: str = "") -> None:
    ctx = client.app.state.agent_platform
    await ctx.relational.create_agent_thread(
        thread_id=thread_id,
        agent_id="agent_mem",
        agent_version=1,
        user_id=user_id,
        scene_id=scene_id,
        title=f"{user_id} 的会话",
    )


def test_overview_filters_sessions_and_includes_users_and_scenes() -> None:
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform
        assert app_store_is_shared(client)
        client.portal.call(_create_thread, client, "th_alice_1", "alice", "场景A")
        client.portal.call(_create_thread, client, "th_bob_1", "bob", "场景B")

        async def _seed() -> None:
            await ctx.store.aput(("agent_platform", "user_mem", "alice"), "/AGENTS.md", create_file_data("alice line\n"))
            await ctx.store.aput(("agent_platform", "user_mem", "bob"), "/AGENTS.md", create_file_data("bob line\n"))
            await ctx.scene_memory_store.aadd_entry("场景中文A", "团队经验")

        client.portal.call(_seed)
        resp = client.get("/api/v1/agent-memory/overview", headers=ALICE_HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert {s["thread_id"] for s in data["sessions"]} == {"th_alice_1"}
        assert {"alice", "bob"}.issubset(set(data["user_ids"]))
        assert "场景中文A" in data["scene_ids"]
        assert data["users"] == data["user_ids"] and data["scenes"] == data["scene_ids"]

        admin_data = client.get("/api/v1/agent-memory/overview", headers=ADMIN_HEADERS).json()
        assert {"th_alice_1", "th_bob_1"}.issubset({s["thread_id"] for s in admin_data["sessions"]})


def app_store_is_shared(client: TestClient) -> bool:
    ctx = client.app.state.agent_platform
    return client.app.state.memory_bridge.store is ctx.scene_memory_store and ctx.scene_memory_store.backend is ctx.scene_store_backend


def test_session_whitelist_owner_admin_and_viewer(monkeypatch: pytest.MonkeyPatch) -> None:
    with TestClient(create_app()) as client:
        client.portal.call(_create_thread, client, "th_owned", "alice")
        ctx = client.app.state.agent_platform
        assert ctx.chat_service is not None

        async def _fake_state(thread_id: str) -> dict[str, Any]:
            return {
                "thread_id": thread_id,
                "messages": [
                    {
                        "id": "m1",
                        "role": "user",
                        "content": "你好",
                        "internal": "drop-me",
                        "tool_calls": [{"name": "write_file", "id": "tc1", "args": {"path": "/a.md"}}],
                    }
                ],
                "todos": [{"content": "任务一", "status": "pending", "id": "td1", "secret_internal": 1}],
                "interrupts": [
                    {
                        "id": "int1",
                        "action_requests": [{"name": "bash", "args": {"cmd": "ls"}, "internal": 1}],
                        "review_configs": [{"action_name": "bash", "allowed_decisions": ["approve"], "internal": True}],
                        "internal_channels": {"hidden": True},
                    }
                ],
                "summary": "历史压缩摘要",
                "internal_channels": {"channel": object()},
                "checkpoint": {"ns": "secret-checkpoint"},
            }

        monkeypatch.setattr(ctx.chat_service, "get_thread_state", _fake_state)
        denied = client.get("/api/v1/agent-memory/sessions/th_owned", headers=BOB_HEADERS)
        assert denied.status_code == 404
        assert client.get("/api/v1/agent-memory/sessions/missing", headers=ALICE_HEADERS).status_code == 404
        assert client.get("/api/v1/agent-memory/sessions/th_owned", headers=VIEWER_HEADERS).status_code == 404

        ok = client.get("/api/v1/agent-memory/sessions/th_owned", headers={**ALICE_HEADERS, "X-User-Role": "viewer"})
        assert ok.status_code == 200
        body = ok.json()
        assert set(body) == {"thread_id", "title", "agent_id", "scene_id", "user_id", "messages", "todos", "interrupts", "summary"}
        assert set(body["todos"][0]) == {"content", "status", "id"}
        assert set(body["messages"][0]) == {"id", "role", "content", "tool_calls"}
        assert body["summary"] == "历史压缩摘要" and body["interrupts"][0]["action_names"] == ["bash"]
        dumped = json.dumps(body, ensure_ascii=False)
        assert "secret_internal" not in dumped and "internal_channels" not in dumped and "checkpoint" not in dumped and "drop-me" not in dumped

        admin_ok = client.get("/api/v1/agent-memory/sessions/th_owned", headers=ADMIN_HEADERS)
        assert admin_ok.status_code == 200 and admin_ok.json()["user_id"] == "alice"


def test_personal_memory_namespace_and_cross_user_rbac() -> None:
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform

        async def _seed() -> None:
            await ctx.store.aput(("agent_platform", "user_mem", "alice"), "/AGENTS.md", create_file_data("喜欢蓝色\n第二行\n"))
            await ctx.store.aput(("agent_platform", "user_mem", "bob"), "/AGENTS.md", create_file_data("喜欢绿色\n"))
            await ctx.store.aput(("agent_platform", "user_mem", "bob"), "/sub/extra.md", create_file_data("额外文件"))

        client.portal.call(_seed)
        alice = client.get("/api/v1/agent-memory/users/alice", headers=ALICE_HEADERS)
        assert alice.status_code == 200
        payload = alice.json()
        assert payload["count"] == 1
        f0 = payload["files"][0]
        assert f0["path"] == "/memories/AGENTS.md" and f0["key"] == "/AGENTS.md"
        assert f0["content"] == "喜欢蓝色\n第二行\n" and f0["lines"] == 2 and f0["chars"] == len(f0["content"])

        assert client.get("/api/v1/agent-memory/users/bob", headers=ALICE_HEADERS).status_code == 403
        bob = client.get("/api/v1/agent-memory/users/bob", headers=BOB_HEADERS)
        assert bob.status_code == 200 and "喜欢绿色" in bob.json()["files"][0]["content"]
        assert {f["path"] for f in bob.json()["files"]} == {"/memories/AGENTS.md", "/memories/sub/extra.md"}
        admin_bob = client.get("/api/v1/agent-memory/users/bob", headers=ADMIN_HEADERS)
        assert admin_bob.status_code == 200 and "喜欢绿色" in admin_bob.json()["files"][0]["content"]


def test_scene_detail_parallel_public_methods_and_legacy_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform
        sm = ctx.scene_memory_store
        scene_id = "mem_scene_详情"

        async def _seed() -> tuple[dict[str, Any], dict[str, Any]]:
            e1 = await sm.aadd_entry(scene_id, "有效经验内容")
            e2 = await sm.aadd_entry(scene_id, "存疑经验内容")
            marked = await sm.amark_suspect(scene_id, e2["memory_id"], reason="误伤复核")
            await sm.arecord_run_receipt(
                scene_id,
                "run_mem_1",
                "success",
                todos=[{"content": "计划步骤", "status": "completed"}],
                tool_calls=[{"name": "read_file", "args": {"file_path": "/a"}}],
                cited_memory_ids=[e1["memory_id"]],
            )
            return e1, marked

        e1, marked = client.portal.call(_seed)
        assert marked["status"] == "suspect"
        called: dict[str, int] = {}
        method_names = (
            "aget_playbook_markdown",
            "aget_playbook",
            "aget_memory_index_markdown",
            "alist_entries",
            "alist_runs",
            "alist_inbox_entries",
            "ainbox_stats",
            "aentry_stats",
            "alist_pending_review",
        )

        def _wrap(name: str) -> Callable[..., Awaitable[object]]:
            original = getattr(sm, name)
            called[name] = 0

            async def _wrapped(*args: Any, **kwargs: Any) -> object:
                called[name] += 1
                return await original(*args, **kwargs)

            return _wrapped

        for name in method_names:
            monkeypatch.setattr(sm, name, _wrap(name))

        detail = client.get(f"/api/v1/agent-memory/scenes/{quote(scene_id)}")
        assert detail.status_code == 200, detail.text
        assert all(count >= 1 for count in called.values()), called
        data = detail.json()
        statuses = {e["content"]: e["status"] for e in data["entries"]}
        assert statuses["有效经验内容"] == "active" and statuses["存疑经验内容"] == "suspect"
        assert len(data["runs"]) == 1 and isinstance(data["injection"]["index_bytes"], int)
        assert data["injection"]["budget_bytes"] > 0

        legacy_bundle = client.get(f"/api/v1/scenes/{quote(scene_id)}")
        assert legacy_bundle.status_code == 200 and len(legacy_bundle.json()["runs"]) == 1
        legacy_runs = client.get(f"/api/v1/scenes/{quote(scene_id)}/runs")
        assert legacy_runs.status_code == 200 and legacy_runs.json()["runs"][0]["run_id"] == "run_mem_1"
        replay = client.get(f"/api/v1/scenes/{quote(scene_id)}/runs/run_mem_1/replay")
        assert replay.status_code == 200 and replay.json()["tool_calls"][0]["name"] == "read_file"
        assert e1["memory_id"]


def test_scene_revise_and_suspect_rbac_validation_audit_and_persistence() -> None:
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform
        sm = ctx.scene_memory_store
        scene_id = "mem_govern"
        original = client.portal.call(sm.aadd_entry, scene_id, "原始经验内容")
        mid = original["memory_id"]
        base = f"/api/v1/agent-memory/scenes/{scene_id}"
        target_id = f"{scene_id}:{mid}"

        bad_scene = client.get("/api/v1/agent-memory/scenes/bad%2Fscene")
        assert bad_scene.status_code in (400, 404, 422)
        assert client.post(f"{base}/entries/{mid}/revise", json={"content": "x", "reason": "r"}, headers=VIEWER_HEADERS).status_code == 403
        assert client.post(f"{base}/entries/{mid}/suspect", json={"reason": "r"}, headers=VIEWER_HEADERS).status_code == 403

        assert client.post(f"{base}/entries/{mid}/revise", json={"content": "  ", "reason": "r"}).status_code == 422
        assert client.post(f"{base}/entries/{mid}/revise", json={"content": "新", "reason": ""}).status_code == 422
        assert client.post(f"{base}/entries/{mid}/suspect", json={"reason": ""}).status_code == 422
        assert client.post(f"{base}/entries/{mid}/revise", content="not-json", headers={"Content-Type": "application/json"}).status_code == 400
        assert client.post(f"{base}/entries/{mid}/suspect", json=["not-dict"]).status_code == 400

        async def _check_content() -> str:
            entries = await sm.alist_entries(scene_id)
            match = next((e for e in entries if e["memory_id"] == mid), None)
            return match["content"] if match is not None else ""

        assert client.portal.call(_check_content) == "原始经验内容"
        assert client.post(f"{base}/entries/missing_id/revise", json={"content": "新", "reason": "r"}).status_code == 404
        assert client.post(f"{base}/entries/missing_id/suspect", json={"reason": "r"}).status_code == 404

        revised = client.post(f"{base}/entries/{mid}/revise", json={"content": "修订后经验", "reason": "复核修正"})
        assert revised.status_code == 200, revised.text
        assert revised.json()["entry"]["content"] == "修订后经验" and revised.json()["entry"]["revision_history"]
        suspect = client.post(f"{base}/entries/{mid}/suspect", json={"reason": "误伤"})
        assert suspect.status_code == 200 and suspect.json()["entry"]["status"] == "suspect"

        detail = client.get(f"{base}").json()
        assert any(e["memory_id"] == mid and e["status"] == "suspect" and e["content"] == "修订后经验" for e in detail["entries"])
        fresh = SceneMemoryStore(backend=ctx.scene_store_backend)
        entries_after = client.portal.call(fresh.alist_entries, scene_id)
        assert any(e["memory_id"] == mid and e["status"] == "suspect" for e in entries_after)

        audit_revise = client.get("/api/v1/audit-events", params={"action": "memory.revise"}).json()["events"]
        assert any(e["target_id"] == target_id and e["detail"].get("reason") == "复核修正" for e in audit_revise)
        audit_suspect = client.get("/api/v1/audit-events", params={"action": "memory.mark_suspect"}).json()["events"]
        assert any(e["target_id"] == target_id for e in audit_suspect)


def test_scene_consolidate_modes_and_audit() -> None:
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform
        sm = ctx.scene_memory_store
        scene_id = "mem_govern_light"
        original = client.portal.call(sm.aadd_entry, scene_id, "原有经验不被破坏")
        base = f"/api/v1/agent-memory/scenes/{scene_id}"
        assert client.post(f"{base}/consolidate", json={"mode": "light"}, headers=VIEWER_HEADERS).status_code == 403

        heavy = client.post(f"{base}/consolidate", json={"mode": "heavy"})
        assert heavy.status_code == 400
        assert "未配置 distill_model（蒸馏模型）" in heavy.json()["detail"]  # noqa: RUF001
        assert client.post(f"{base}/consolidate", json={"mode": "bad"}).status_code == 422

        light = client.post(f"{base}/consolidate", json={})
        assert light.status_code == 200 and light.json()["mode"] == "light" and light.json()["result"]["added"] == 0
        light_default = client.post(f"{base}/consolidate")
        assert light_default.status_code == 200 and light_default.json()["mode"] == "light"

        scene_data = client.get(f"{base}").json()
        assert any(e["memory_id"] == original["memory_id"] for e in scene_data["entries"])
        assert scene_data["inbox"] == [] and scene_data["inbox_stats"]["unmerged_entries"] == 0
        audit_cons = client.get("/api/v1/audit-events", params={"action": "memory.consolidate"}).json()["events"]
        assert any(e["target_id"] == scene_id and e["detail"].get("mode") == "light" for e in audit_cons)


def test_heavy_consolidation_configured_and_model_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform
        sm = ctx.scene_memory_store

        async def _fake_aconsolidate(scene_id: str, **kwargs: Any) -> dict[str, Any]:
            _ = kwargs
            return {"markdown": "# 场景手册\n更新完成", "scene_id": scene_id}

        monkeypatch.setattr(sm, "aconsolidate", _fake_aconsolidate)
        ctx.extras["distill_model"] = lambda _payload: {}
        try:
            ok = client.post("/api/v1/agent-memory/scenes/hscene/consolidate", json={"mode": "heavy"})
            assert ok.status_code == 200 and ok.json()["mode"] == "heavy"

            async def _broken_aconsolidate(scene_id: str, **kwargs: Any) -> dict[str, Any]:
                _ = (scene_id, kwargs)
                msg = "provider auth token secret-key-123 failed"
                raise RuntimeError(msg)

            monkeypatch.setattr(sm, "aconsolidate", _broken_aconsolidate)
            failed = client.post("/api/v1/agent-memory/scenes/hscene/consolidate", json={"mode": "heavy"})
            assert failed.status_code == 502
            assert "secret-key-123" not in failed.text and "Traceback" not in failed.text
        finally:
            ctx.extras.pop("distill_model", None)
