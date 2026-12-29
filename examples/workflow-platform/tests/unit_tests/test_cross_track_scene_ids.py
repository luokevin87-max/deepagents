"""Scene ID encoding, receipt/plan truthfulness, subgraph mount receipts, and RBAC."""

from __future__ import annotations

import time
import urllib.parse
import uuid
from typing import Any

from deepagents import SceneMemoryStore
from deepagents.backends import StoreBackend
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import MemorySaver
from langgraph.store.memory import InMemoryStore
from langgraph.types import Command

from workflow_platform.compiler import compile_workflow
from workflow_platform.cross_track.memory_bridge import CrossTrackMemoryBridge
from workflow_platform.cross_track.scene_ids import node_scene_id, phase_scene_id, workflow_scene_id
from workflow_platform.registry import AgentTemplate, default_agent_registry
from workflow_platform.server import create_app


def _store() -> SceneMemoryStore:
    return SceneMemoryStore(backend=StoreBackend(store=InMemoryStore(), namespace=lambda _rt: ("t21-extra-scenes",)))


def _seed_sync(store: SceneMemoryStore, scene_id: str, marker: str) -> None:
    store.consolidate(scene_id, playbook_format="sections", distiller=lambda _p: {"steps": [marker]})


def test_scene_id_percent_encoding_is_injective_and_ascii() -> None:
    store = _store()
    assert node_scene_id("invoice_approval", "extract_invoice") == "node:invoice_approval:extract_invoice"
    assert workflow_scene_id("wf_1-a") == "flow:wf_1-a"
    dot_pair = (node_scene_id("wf", "a..b"), node_scene_id("wf", "a.b"))
    assert dot_pair[0] != dot_pair[1]
    assert all(".." not in s and "." not in s and s.isascii() for s in dot_pair)
    assert node_scene_id("wf", "a...b") not in dot_pair

    long_a = node_scene_id("p" * 180 + "A", "node")
    long_b = node_scene_id("p" * 180 + "B", "node")
    assert long_a != long_b and len(long_a) <= 200 and len(long_b) <= 200

    tricky = ["", "..", "...", ".", " . ", "/", "\\", "%2E", "a/b", "a\\b", "unnamed", "a..b", "a.b"]
    encoded = [node_scene_id("wf", item) for item in tricky]
    assert len(set(encoded)) == len(encoded)
    for scene in encoded:
        assert ".." not in scene and "/" not in scene and "\\" not in scene
        store.list_runs(scene)

    zh = phase_scene_id("报告流程", "起草")
    assert zh != phase_scene_id("报告流程", "起草 ")
    assert zh == "phase:报告流程:起草" and "%" not in zh and "~" not in zh
    store.list_runs(zh)


def test_non_agent_nodes_skip_receipts_and_playbook_flags_truthful() -> None:
    marker = "PLAYBOOK_MARKER_NON_MODEL_77"
    wf_id = "wf_truthful_fixture"
    store = _store()
    agent_node = node_scene_id(wf_id, "ext")
    _seed_sync(store, agent_node, marker)

    plain_registry = default_agent_registry()
    plain_registry.register(
        AgentTemplate(
            agent_ref="plain_fixture",
            title="普通夹具",
            input_schema={"type": "object"},
            output_schema={"type": "object"},
            runner=lambda inputs: {"echo": inputs.get("v"), "got_pb": False},
        )
    )
    accepting_calls: list[str | None] = []

    def _pb_runner(inputs: dict[str, Any], *, playbook_context: str | None = None) -> dict[str, Any]:
        accepting_calls.append(playbook_context)
        return {"v": inputs.get("v"), "pb_echo": playbook_context or ""}

    plain_registry.register(
        AgentTemplate(
            agent_ref="pb_fixture",
            title="接收 playbook 的夹具",
            input_schema={"type": "object"},
            output_schema={"type": "object"},
            runner=_pb_runner,
        )
    )
    ir = {
        "schema_version": "1.0",
        "workflow_id": wf_id,
        "title": "playbook 真实性",
        "nodes": [
            {"id": "start", "type": "start", "config": {"title": "开始"}},
            {
                "id": "ext",
                "type": "agent",
                "config": {
                    "agent_ref": "plain_fixture",
                    "inputs": {"v": {"type": "ref", "content": ["start", "v"]}},
                },
            },
            {
                "id": "acc",
                "type": "agent",
                "config": {
                    "agent_ref": "pb_fixture",
                    "inputs": {"v": {"type": "ref", "content": ["ext", "echo"]}},
                },
            },
            {"id": "end", "type": "end", "config": {"outputs": {}}},
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "ext"},
            {"id": "e2", "source": "ext", "target": "acc"},
            {"id": "e3", "source": "acc", "target": "end"},
        ],
    }
    _seed_sync(store, node_scene_id(wf_id, "acc"), marker + "_ACC")
    app = create_app(agent_registry=plain_registry, scene_memory_store=store)
    with TestClient(app) as client:
        assert client.put(f"/api/v1/workflows/{wf_id}/draft", json={"draft_ir": ir}).status_code == 200
        assert client.post(f"/api/v1/workflows/{wf_id}/publish", json={"change_note": "t21"}).status_code == 200
        rid = client.post(f"/api/v1/modules/{wf_id}/runs", json={"input": {"v": "hello"}}).json()["run_id"]
        detail = None
        for _ in range(300):
            detail = client.get(f"/api/v1/runs/{rid}").json()
            if detail["status"] in ("succeeded", "failed"):
                break

            time.sleep(0.03)
        assert detail is not None and detail["status"] == "succeeded", detail
        ext_state = detail["node_states"]["ext"]
        assert ext_state["playbook_available"] is True and ext_state["playbook_injected"] is False
        acc_state = detail["node_states"]["acc"]
        assert acc_state["playbook_available"] is True and acc_state["playbook_injected"] is True
        assert accepting_calls and accepting_calls[0] and marker + "_ACC" in accepting_calls[0]

        ext_case = client.get(f"/api/v1/scenes/{agent_node}/runs/{rid}/replay").json()
        assert ext_case["todos"] and "ext" in str(ext_case["todos"])
        for non_agent in ("start", "end"):
            missing = client.get(f"/api/v1/scenes/{node_scene_id(wf_id, non_agent)}/runs/{rid}/replay")
            assert missing.status_code == 404
        flow_replay = client.get(f"/api/v1/scenes/{workflow_scene_id(wf_id)}/runs/{rid}/replay")
        assert flow_replay.status_code == 200 and flow_replay.json()["outcome"] == "success"


def _child_ir(wf_id: str) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "workflow_id": wf_id,
        "title": "子流程",
        "nodes": [
            {"id": "start", "type": "start", "config": {"title": "开始"}},
            {"id": "appr", "type": "approval", "config": {"title": "子审批", "approver_role": "dept_manager"}},
            {"id": "end", "type": "end", "config": {"outputs": {"decision": {"type": "ref", "content": ["appr", "decision"]}}}},
            {"id": "end_rej", "type": "end", "config": {"outputs": {"decision": {"type": "constant", "content": "reject"}}}},
        ],
        "edges": [
            {"id": "c1", "source": "start", "target": "appr"},
            {"id": "c2", "source": "appr", "target": "end", "source_handle": "approve"},
            {"id": "c3", "source": "appr", "target": "end_rej", "source_handle": "reject"},
        ],
    }


def _parent_ir(parent_id: str, child_id: str) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "workflow_id": parent_id,
        "title": "父流程",
        "nodes": [
            {"id": "start", "type": "start", "config": {"title": "开始"}},
            {
                "id": "sub1",
                "type": "subgraph",
                "config": {"title": "挂载子流程", "target_workflow_id": child_id, "target_version": 1, "input_mapping": {}},
            },
            {"id": "end", "type": "end", "config": {"outputs": {}}},
        ],
        "edges": [{"id": "e1", "source": "start", "target": "sub1"}, {"id": "e2", "source": "sub1", "target": "end"}],
    }


async def test_subgraph_mount_receipt_once_across_interrupt_resume() -> None:
    bridge = CrossTrackMemoryBridge.create_default()
    child_id = f"child_sg_{uuid.uuid4().hex[:6]}"
    parent_id = f"parent_sg_{uuid.uuid4().hex[:6]}"
    child = _child_ir(child_id)
    parent = _parent_ir(parent_id, child_id)
    snaps = {child_id: {1: {"ir_snapshot": child, "version": 1}}}
    graph = compile_workflow(
        parent,
        subgraph_versions=snaps,
        node_hooks=bridge.node_hooks,
        run_id="sg_mount_run_1",
        checkpointer=MemorySaver(),
    )
    cfg = {"configurable": {"thread_id": f"sg-mount-{uuid.uuid4().hex}"}}
    paused = await graph.ainvoke({"inputs": {}, "node_outputs": {}, "meta": {}, "result": {}}, config=cfg)
    assert "__interrupt__" in paused
    assert not bridge._node_cited
    mount_scene = node_scene_id(parent_id, "sub1")
    assert await bridge.store.alist_runs(mount_scene) == []

    intr = paused["__interrupt__"][0]
    resumed = await graph.ainvoke(
        Command(resume={intr.id: {"interrupt_id": "x", "decision": "approve", "comment": "ok"}}),
        config=cfg,
    )
    assert "__interrupt__" not in resumed
    mount_runs = await bridge.store.alist_runs(mount_scene)
    assert len(mount_runs) == 1 and mount_runs[0]["outcome"] == "success"
    case = await bridge.store.areplay_plan(mount_scene, "sg_mount_run_1")
    assert case["todos"] and "sub1" in str(case["todos"])
    # Non-agent child nodes do not write node receipts by default.
    assert await bridge.store.alist_runs(node_scene_id(child_id, "start")) == []
    assert not bridge._node_cited


def test_scenes_rbac_viewer_403_and_percent_encoded_chinese_path() -> None:
    store = _store()
    scene = phase_scene_id("报告流程", "起草")
    store.record_run_receipt(scene, "run-rbac-1", "success", todos=[{"content": "起草", "status": "completed"}])
    store.upsert_entry(scene, "内部敏感经验", memory_id="rbac-note-1")
    app = create_app(scene_memory_store=store)
    quoted = urllib.parse.quote(scene, safe="")
    with TestClient(app) as client:
        assert client.get(f"/api/v1/scenes/{quoted}").status_code == 200
        assert client.get(f"/api/v1/scenes/{quoted}/runs").status_code == 200
        assert client.get(f"/api/v1/scenes/{quoted}/runs/run-rbac-1/replay").status_code == 200

        # Tilde-escaped scene_id with dots round-trips without double URL decoding.
        dot_scene = node_scene_id("wf.dot", "a..b")
        assert "~" in dot_scene and ".." not in dot_scene and "%" not in dot_scene
        store.record_run_receipt(dot_scene, "run-dot-1", "success", todos=[{"content": "a.b", "status": "completed"}])
        dq = urllib.parse.quote(dot_scene, safe="")
        dot_replay = client.get(f"/api/v1/scenes/{dq}/runs/run-dot-1/replay")
        assert dot_replay.status_code == 200 and dot_replay.json()["scene_id"] == dot_scene

        viewer = {"X-User-Role": "viewer"}
        for path in (
            f"/api/v1/scenes/{quoted}",
            f"/api/v1/scenes/{quoted}/runs",
            f"/api/v1/scenes/{quoted}/runs/run-rbac-1/replay",
        ):
            resp = client.get(path, headers=viewer)
            assert resp.status_code == 403, (path, resp.status_code, resp.text)
            # Pure viewer must not read notes/playbook evidence bodies either.
        for perm in ("run", "edit", "approve"):
            ok = client.get(f"/api/v1/scenes/{quoted}", headers={"X-User-Role": "viewer", "X-Permissions": perm})
            assert ok.status_code == 200 and ok.json()["runs"]
