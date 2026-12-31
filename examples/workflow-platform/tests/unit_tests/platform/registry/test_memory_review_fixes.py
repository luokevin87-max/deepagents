"""Regression tests for ticket 06 independent review findings."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from deepagents.middleware.scene_memory import SceneMemoryMiddleware
from fastapi.testclient import TestClient

from workflow_platform.platform.memory_service import collect_scene_ids
from workflow_platform.server.app import create_app

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    import pytest
    from langchain_core.messages import BaseMessage


class _FakeBackend:
    def __init__(self, entries: list[dict[str, Any]]) -> None:
        self.entries = entries
        self.calls: list[str] = []

    async def als(self, path: str) -> SimpleNamespace:
        self.calls.append(path)
        return SimpleNamespace(entries=self.entries if path.endswith("/scenes") else [], error=None)


async def test_collect_scene_ids_preserves_percent_literals() -> None:
    raw_ids = ["50%20折扣", "场景%2F测试", "团队场景A"]
    entries = [{"path": f"/memory/scenes/{s}/", "is_dir": True} for s in raw_ids]
    entries.append({"path": "/memory/scenes/meta.json", "is_dir": False})
    entries.append({"path": "/memory/scenes/nested/deeper/", "is_dir": True})
    backend = _FakeBackend(entries)
    assert await collect_scene_ids(backend) == sorted(raw_ids)
    assert backend.calls == ["/memory/scenes", "/memory/inbox"]


def test_percent_scene_ids_overview_and_detail_200() -> None:
    scene_ids = ["50%20折扣", "场景%2F测试", "团队场景A"]
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform

        async def _seed() -> None:
            for sid in scene_ids:
                await ctx.scene_memory_store.aadd_entry(sid, f"{sid} 的专属经验")

        client.portal.call(_seed)
        overview = client.get("/api/v1/agent-memory/overview")
        assert overview.status_code == 200
        for sid in scene_ids:
            assert sid in overview.json()["scene_ids"]
            # Starlette TestClient unquotes httpx-decoded path a second time, so double-encode for literal %25.
            resp = client.get(f"/api/v1/agent-memory/scenes/{quote(quote(sid, safe=''), safe='')}")
            assert resp.status_code == 200, resp.text
            assert any(f"{sid} 的专属经验" in e["content"] for e in resp.json()["entries"])


def test_ownerless_thread_hidden_from_non_admin() -> None:
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform

        async def _make() -> None:
            await ctx.relational.create_agent_thread(
                thread_id="th_no_owner",
                agent_id="agent_x",
                agent_version=0,
                user_id="",
                title="无主会话",
            )

        client.portal.call(_make)
        viewer = client.get(
            "/api/v1/agent-memory/sessions/th_no_owner",
            headers={"X-User-Id": "bob", "X-User-Role": "viewer"},
        )
        assert viewer.status_code == 404
        admin = client.get("/api/v1/agent-memory/sessions/th_no_owner", headers={"X-User-Role": "admin"})
        assert admin.status_code == 200


def test_light_consolidate_empty_scene_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform
        sm = ctx.scene_memory_store
        scene_id = "scene_empty_no_material"
        before = client.portal.call(lambda: sm.alist_inbox_entries(scene_id, limit=200))

        async def _spy(self: SceneMemoryMiddleware, messages: Sequence[BaseMessage], **kwargs: Any) -> object:
            _ = (self, messages, kwargs)
            msg = "alight_distill should not run without real messages"
            raise AssertionError(msg)

        monkeypatch.setattr(SceneMemoryMiddleware, "alight_distill", _spy)
        resp = client.post(f"/api/v1/agent-memory/scenes/{scene_id}/consolidate", json={"mode": "light"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True and body["mode"] == "light"
        added = body.get("added", body.get("result", {}).get("added"))
        assert added == 0
        after = client.portal.call(lambda: sm.alist_inbox_entries(scene_id, limit=200))
        assert len(before) == 0 and len(after) == 0
        assert "message_zh" in body or "message_zh" in body.get("result", {})


def test_light_consolidate_real_thread_material_no_fake_path(monkeypatch: pytest.MonkeyPatch) -> None:
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform
        sm = ctx.scene_memory_store
        scene_id = "scene_with_real_msgs"

        async def _seed_thread() -> None:
            await ctx.relational.create_agent_thread(
                thread_id="th_real_mat",
                agent_id="agent_x",
                agent_version=0,
                user_id="u1",
                scene_id=scene_id,
            )

        client.portal.call(_seed_thread)
        assert ctx.chat_service is not None

        async def _fake_state(thread_id: str) -> dict[str, Any]:
            return {
                "thread_id": thread_id,
                "messages": [{"id": "m1", "role": "user", "content": "请核对真实文件 /data/orders_2026.csv", "tool_calls": []}],
                "todos": [],
                "interrupts": [],
                "summary": "",
            }

        monkeypatch.setattr(ctx.chat_service, "get_thread_state", _fake_state)
        calls: list[int] = []
        original = SceneMemoryMiddleware.alight_distill

        async def _counting(self: SceneMemoryMiddleware, messages: Sequence[BaseMessage], **kwargs: Any) -> object:
            calls.append(len(messages))
            return await original(self, messages, **kwargs)

        monkeypatch.setattr(SceneMemoryMiddleware, "alight_distill", _counting)
        resp = client.post(f"/api/v1/agent-memory/scenes/{scene_id}/consolidate", json={"mode": "light"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        added = body.get("added", body.get("result", {}).get("added"))
        assert calls and added >= 1
        inbox = client.portal.call(lambda: sm.alist_inbox_entries(scene_id, limit=200))
        contents = [str(item.get("content") or "") for item in inbox]
        assert any("orders_2026.csv" in c for c in contents)
        assert not any(c == "/memories/AGENTS.md" for c in contents)


def test_heavy_consolidate_custom_distiller_and_env_model(monkeypatch: pytest.MonkeyPatch) -> None:
    with TestClient(create_app()) as client:
        ctx = client.app.state.agent_platform
        sm = ctx.scene_memory_store
        scene_id = "scene_heavy_real"

        async def _seed() -> None:
            await sm.aadd_entry(scene_id, "核对库存快照的经验")

        client.portal.call(_seed)
        seen_payloads: list[dict[str, Any]] = []

        def _custom_distiller(payload: Mapping[str, object]) -> dict[str, Any]:
            seen_payloads.append(dict(payload))
            return {"notes": [{"type": "workflow", "summary": "库存核对自定义流程", "body": "先核对库存快照再调整数量"}]}

        ctx.extras["distill_model"] = _custom_distiller
        try:
            heavy = client.post(f"/api/v1/agent-memory/scenes/{scene_id}/consolidate", json={"mode": "heavy"})
            assert heavy.status_code == 200, heavy.text
            assert heavy.json()["mode"] == "heavy" and seen_payloads
            detail = client.get(f"/api/v1/agent-memory/scenes/{scene_id}").json()
            assert "库存核对自定义流程" in detail["memory_index_markdown"]

            ctx.extras.pop("distill_model", None)
            monkeypatch.setenv("PLATFORM_DISTILL_MODEL", "offline-demo")
            env_ok = client.post(f"/api/v1/agent-memory/scenes/{scene_id}/consolidate", json={"mode": "heavy"})
            assert env_ok.status_code == 200 and env_ok.json()["mode"] == "heavy"

            monkeypatch.setenv("PLATFORM_DISTILL_MODEL", "missing-gateway-model")
            bad_env = client.post(f"/api/v1/agent-memory/scenes/{scene_id}/consolidate", json={"mode": "heavy"})
            assert bad_env.status_code == 400
            assert "蒸馏模型" in bad_env.json()["detail"] and "Traceback" not in bad_env.text
        finally:
            ctx.extras.pop("distill_model", None)


def test_real_graph_run_receipt_binds_thread_scene_id() -> None:
    with TestClient(create_app()) as client:
        agent_id = "agent_scene_offline_bind"
        scene_id = "我的专属场景"
        spec = {
            "agent_id": agent_id,
            "title": "场景回执绑定测试",
            "model": "offline-demo",
            "system_prompt": "测试助手",
            "scene_memory": {"enabled": True},
            "no_progress_threshold": 0,
        }
        created_agent = client.post("/api/v1/agents", json={"spec": spec})
        assert created_agent.status_code == 200, created_agent.text
        thread = client.post("/api/v1/agent-runtime/threads", json={"agent_id": agent_id, "use_draft": True, "scene_id": scene_id})
        assert thread.status_code == 200
        tid = thread.json()["thread_id"]
        run = client.post(
            f"/api/v1/agent-runtime/threads/{tid}/runs/stream",
            json={"input": "制定计划", "request_id": "req-scene-bind-1"},
        )
        assert "run.completed" in run.text

        overview = client.get("/api/v1/agent-memory/overview").json()
        assert scene_id in overview["scene_ids"]
        detail = client.get(f"/api/v1/agent-memory/scenes/{quote(scene_id, safe='')}").json()
        assert len(detail["runs"]) >= 1
        sm = client.app.state.agent_platform.scene_memory_store
        agent_runs = client.portal.call(sm.alist_runs, agent_id)
        assert len(agent_runs) == 0
