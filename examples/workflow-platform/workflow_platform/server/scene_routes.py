"""Read-only `/api/v1/scenes` routes exposing scene playbooks, receipts, and replay.

Receipts are written by workflow runs into the shared `CrossTrackMemoryBridge`
store; these endpoints let the UI and tests verify that fixed node/flow and
dynamic phase/flow scene IDs actually received plans (`todos`) and receipts.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from fastapi import APIRouter, HTTPException, Request

from workflow_platform.cross_track.retrieval import fetch_playbook_bundle
from workflow_platform.server.permissions import resolve_request_context

if TYPE_CHECKING:
    from deepagents import SceneMemoryStore

    from workflow_platform.cross_track.guards import PlaybookFormat
    from workflow_platform.cross_track.memory_bridge import CrossTrackMemoryBridge

router = APIRouter(prefix="/api/v1/scenes")


def _store(request: Request) -> SceneMemoryStore:
    platform = getattr(request.app.state, "agent_platform", None)
    if platform is not None and getattr(platform, "scene_memory_store", None) is not None:
        return platform.scene_memory_store
    bridge = cast("CrossTrackMemoryBridge", request.app.state.memory_bridge)
    return bridge.store


def _format_options(request: Request) -> tuple[PlaybookFormat, int]:
    bridge = cast("CrossTrackMemoryBridge", request.app.state.memory_bridge)
    return bridge.playbook_format, bridge.injection_max_bytes


def _require_scene_access(request: Request) -> None:
    """Require `run`/`edit`/`approve` permission (aligned with `GET /runs/{id}`)."""
    ctx = resolve_request_context(request)
    if not (ctx.permissions & {"run", "edit", "approve"}):
        raise HTTPException(status_code=403, detail="当前身份无权查看场景记忆 (需要 run/edit/approve 权限)")


@router.get("/{scene_id}")
async def get_scene_bundle(request: Request, scene_id: str) -> dict[str, Any]:
    """Return playbook/index/notes, effective injection context, and run summaries."""
    _require_scene_access(request)
    store = _store(request)
    fmt, max_bytes = _format_options(request)
    try:
        bundle = await fetch_playbook_bundle(store, scene_id, playbook_format=fmt, injection_max_bytes=max_bytes)
        runs = await store.alist_runs(scene_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {**bundle, "runs": runs}


@router.get("/{scene_id}/runs")
async def list_scene_runs(request: Request, scene_id: str) -> dict[str, Any]:
    """List recorded scene run summaries in deterministic sequence order."""
    _require_scene_access(request)
    try:
        runs = await _store(request).alist_runs(scene_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"scene_id": scene_id, "runs": runs}


@router.get("/{scene_id}/runs/{run_id}/replay")
async def replay_scene_plan(request: Request, scene_id: str, run_id: str) -> dict[str, Any]:
    """Replay the persisted todos and tool calls for `(scene_id, run_id)`."""
    _require_scene_access(request)
    try:
        case = await _store(request).areplay_plan(scene_id, run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"场景 {scene_id} 下未找到运行 {run_id} 的回执") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "scene_id": scene_id,
        "run_id": run_id,
        "plan": list(case["todos"]),
        "todos": list(case["todos"]),
        "tool_calls": list(case["tool_calls"]),
        "evidence": list(case["evidence"]),
        "outcome": case["outcome"],
        "cited": list(case["cited"]),
        "case": dict(case),
    }
