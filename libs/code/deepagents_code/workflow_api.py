"""dcode-owned HTTP boundary for model-drafted dynamic workflows (M4).

`POST /dcode/threads/{thread_id}/workflows/draft` generates a candidate script
with the thread's resolved chat model, registered subagent roster, static
validator, and dry-run gate. It NEVER writes `.deepagents/workflows/`: the
client receives the validated draft and persists it only after human approval.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from starlette.responses import JSONResponse

from deepagents_code.btw import BTW_OPERATION_ATTR, BtwOperation
from deepagents_code.model_config import ModelConfigError
from deepagents_code.workflow_draft import MAX_GOAL_CHARS, draft_workflow
from deepagents_code.workflow_plan import build_workflow_launch_plan
from deepagents_code.workflow_store import validate_workflow_name
from deepagents_code.workspace import WorkspaceConflictError, require_thread_workspace

if TYPE_CHECKING:
    from starlette.requests import Request

logger = logging.getLogger(__name__)

_DRAFT_ROUTE_TIMEOUT_SECONDS = 540.0
_MAX_NAME_REQUEST_LENGTH = 64
_draft_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def _parse_payload(payload: object) -> tuple[object, str, str | None]:
    if not isinstance(payload, dict):
        msg = "Expected a JSON object."
        raise TypeError(msg)
    data: dict[str, object] = {str(key): value for key, value in payload.items()}
    if not {"workspace", "goal"} <= data.keys() or data.keys() - {
        "workspace",
        "goal",
        "name",
    }:
        msg = "Expected workspace, goal, and optional name."
        raise ValueError(msg)
    workspace = data["workspace"]
    goal = data["goal"]
    name = data.get("name")
    if not isinstance(goal, str) or not 0 < len(goal.strip()) <= MAX_GOAL_CHARS:
        msg = f"goal must contain 1 to {MAX_GOAL_CHARS} non-whitespace characters."
        raise ValueError(msg)
    if name is not None:
        if not isinstance(name, str) or len(name) > _MAX_NAME_REQUEST_LENGTH:
            msg = "name must be a string of at most 64 characters."
            raise ValueError(msg)
        name = validate_workflow_name(name)
    return workspace, goal.strip(), name


async def _thread_values(thread_id: str) -> dict[str, object]:
    from deepagents_code.offload_api import _thread_client

    try:
        snapshot = await _thread_client().threads.get_state(thread_id)
    except Exception:
        logger.debug("Could not read thread state for draft", exc_info=True)
        return {}
    values = snapshot.get("values") if isinstance(snapshot, dict) else None
    return dict(values) if isinstance(values, dict) else {}


async def _run_draft_for_workspace(
    thread_id: str, goal: str, name: str | None, workspace: object
) -> JSONResponse:
    from langchain_quickjs import extract_workflow_subagent_roster

    from deepagents_code.offload_api import get_server_runtime
    from deepagents_code.workflow_runner import collect_agent_tools

    binding = await require_thread_workspace(thread_id, workspace)
    server = await get_server_runtime(binding)
    btw = getattr(server.backend, BTW_OPERATION_ATTR, None)
    if not isinstance(btw, BtwOperation):
        return JSONResponse(
            {"detail": "This server does not support /workflow draft."},
            status_code=503,
        )
    state = await _thread_values(thread_id)
    model, settings = await btw.model_for_thread(thread_id, state)
    roster = extract_workflow_subagent_roster(collect_agent_tools(server.agent))
    result = await draft_workflow(
        model,
        goal,
        roster=roster,
        workflow_name=name,
        model_settings=settings,
    )
    payload: dict[str, object] = dict(result)
    wf_name = result.get("workflow_name")
    if result["ok"] and isinstance(wf_name, str) and wf_name:
        payload["plan"] = build_workflow_launch_plan(
            result["script"], wf_name, roster=roster
        )
    else:
        payload["plan"] = None
    return JSONResponse(payload)


async def create_workflow_draft(request: Request) -> JSONResponse:
    """Generate and gate a workflow draft in memory without saving it.

    Returns:
        JSON result from `draft_workflow` (plus `plan` on success), or a
        structured HTTP error status with `detail`.

    Raises:
        asyncio.CancelledError: Propagated on request/server cancellation.
    """
    thread_id = request.path_params["thread_id"]
    try:
        workspace, goal, name = _parse_payload(await request.json())
        lock = _draft_locks.setdefault(thread_id, asyncio.Lock())
        async with lock, asyncio.timeout(_DRAFT_ROUTE_TIMEOUT_SECONDS):
            return await _run_draft_for_workspace(thread_id, goal, name, workspace)
    except WorkspaceConflictError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=409)
    except (ModelConfigError, ValueError, TypeError) as exc:
        return JSONResponse({"detail": str(exc)}, status_code=422)
    except TimeoutError:
        return JSONResponse(
            {"detail": "Workflow draft timed out. Try again."}, status_code=504
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Workflow draft failed on server")
        return JSONResponse(
            {"detail": ("Workflow draft failed on the server; see the server log.")},
            status_code=500,
        )
