"""Server-side foreground execution for the CLI `/workflow run` command."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from starlette.responses import JSONResponse

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response

logger = logging.getLogger(__name__)

_PAYLOAD_KEYS = frozenset({"script", "workflow_name", "workspace"})


async def workflow_run(request: Request) -> Response:
    """Run one workflow script against the thread's agent tools, in the foreground.

    Returns:
        JSON carrying the workflow outcome, or an error detail with a 4xx/5xx
        status.
    """
    from langchain_core.messages import convert_to_messages

    from deepagents_code.offload_api import _thread_client, get_server_runtime
    from deepagents_code.workflow_runner import run_workflow_for_agent
    from deepagents_code.workspace import (
        WorkspaceConflictError,
        require_thread_workspace,
    )

    try:
        payload = await request.json()
    except TypeError, ValueError:
        return JSONResponse({"detail": "Invalid JSON body."}, status_code=422)
    if (
        not isinstance(payload, dict)
        or payload.keys() != _PAYLOAD_KEYS
        or not isinstance(payload.get("script"), str)
        or not payload["script"].strip()
        or not isinstance(payload.get("workflow_name"), str)
        or not payload["workflow_name"].strip()
    ):
        return JSONResponse(
            {"detail": "Expected non-empty script and workflow_name plus workspace."},
            status_code=422,
        )
    thread_id = request.path_params["thread_id"]
    try:
        binding = await require_thread_workspace(thread_id, payload["workspace"])
    except (TypeError, ValueError) as exc:
        return JSONResponse({"detail": str(exc)}, status_code=422)
    except WorkspaceConflictError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=409)
    try:
        server = await get_server_runtime(binding)
        client = _thread_client()
        snapshot = await client.threads.get_state(thread_id)
        state = dict(snapshot.get("values") or {})
        if "messages" in state:
            state["messages"] = convert_to_messages(state.get("messages") or [])
        result = await run_workflow_for_agent(
            server.agent,
            payload["script"],
            workflow_name=payload["workflow_name"].strip(),
            state=state,
            config={"configurable": {"thread_id": thread_id}},
        )
    except Exception, SystemExit:
        logger.exception("Workflow run failed")
        return JSONResponse(
            {"detail": "Workflow run failed on the server; see the server log."},
            status_code=500,
        )
    return JSONResponse(result)
