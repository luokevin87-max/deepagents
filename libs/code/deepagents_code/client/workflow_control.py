"""Status, cancellation, cost helpers, and result reconciliation for workflows."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

TERMINAL_RUN_STATUSES = frozenset(
    {"success", "error", "interrupted", "timeout", "cancelled"}
)
"""Server run statuses that terminate background workflow execution."""

_WATCH_POLL_SECONDS = 0.25
_DEFAULT_WATCH_TIMEOUT = 2 * 60 * 60.0 + 120.0
_CANCEL_STATUS_TIMEOUT = 3.0
_FINAL_STATE_TIMEOUT = 10.0


def valid_usd(value: object) -> float | None:
    """Return a finite non-negative dollar amount, or `None`.

    Returns:
        The validated float amount or `None`.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) and number >= 0 else None


def watch_timeout_for(record: Mapping[str, Any]) -> float:
    """Pick a watch timeout slightly beyond the run's `max_wall_clock` budget.

    Returns:
        Maximum watch duration in seconds.
    """
    budget = record.get("budget")
    raw = budget.get("max_wall_clock") if isinstance(budget, Mapping) else None
    wall_clock = valid_usd(raw)
    if wall_clock is not None and wall_clock > 0:
        return wall_clock + 120.0
    return _DEFAULT_WATCH_TIMEOUT


def safe_workflow_callback(
    callback: Callable[[dict[str, Any]], None] | None,
    payload: dict[str, Any],
) -> None:
    """Invoke an optional UI callback without letting it break run tracking."""
    if callback is None:
        return
    try:
        callback(payload)
    except Exception:
        logger.debug("Workflow UI callback failed", exc_info=True)


async def poll_workflow_terminal(
    client: Any,  # noqa: ANN401  # untyped LangGraph SDK client
    wf_thread_id: str,
    run_id: str,
    headers: Mapping[str, str],
    deadline: float,
    record: dict[str, Any],
) -> str:
    """Poll `runs.get` until the run reaches a terminal status or `deadline`.

    Returns:
        Terminal status string reported by the server.
    """
    async with asyncio.timeout(max(0.05, deadline - time.monotonic())):
        while True:
            run = await client.runs.get(
                wf_thread_id,
                run_id,
                headers=dict(headers) or None,
            )
            status = str(run.get("status") or "") if isinstance(run, Mapping) else ""
            if status:
                record["status"] = status
            if status in TERMINAL_RUN_STATUSES:
                return status
            await asyncio.sleep(_WATCH_POLL_SECONDS)


async def read_run_status(
    client: Any,  # noqa: ANN401  # untyped LangGraph SDK client
    wf_thread_id: str,
    run_id: str,
    headers: Mapping[str, str],
) -> str:
    """Read the latest status of a run best-effort (3s cap).

    Returns:
        Status string, or `""` when the status read fails or is malformed.
    """
    try:
        async with asyncio.timeout(_CANCEL_STATUS_TIMEOUT):
            run = await client.runs.get(
                wf_thread_id,
                run_id,
                headers=dict(headers) or None,
            )
        if isinstance(run, Mapping) and run.get("status"):
            return str(run["status"])
    except Exception:
        logger.debug("Could not read workflow run %s status", run_id, exc_info=True)
    return ""


async def cancel_workflow_run(
    client: Any,  # noqa: ANN401  # untyped LangGraph SDK client
    wf_thread_id: str,
    run_id: str,
    headers: Mapping[str, str],
    wait_seconds: float,
    record: dict[str, Any] | None,
) -> dict[str, Any]:
    """Request `runs.cancel` with interrupt and bound the convergence wait.

    Returns:
        Dict with `run_id`, `thread_id`, latest `status`, and `cancelled`.
    """
    if record is not None:
        record["cancelled"] = True
    confirmed = True
    try:
        await asyncio.wait_for(
            client.runs.cancel(
                wf_thread_id,
                run_id,
                wait=True,
                action="interrupt",
                headers=dict(headers) or None,
            ),
            timeout=wait_seconds,
        )
    except TimeoutError:
        confirmed = False
        logger.warning(
            "Timed out after %.1fs waiting for workflow run %s to cancel",
            wait_seconds,
            run_id,
        )
    status = await read_run_status(client, wf_thread_id, run_id, headers)
    if record is not None and status:
        record["status"] = status
    return {
        "run_id": run_id,
        "thread_id": wf_thread_id,
        "status": status,
        "cancelled": confirmed,
    }


async def finalize_workflow_result(
    client: Any,  # noqa: ANN401  # untyped LangGraph SDK client
    wf_thread_id: str,
    run_id: str,
    headers: Mapping[str, str],
    status: str,
    record: dict[str, Any],
    bridge_cost: Callable[[str, Mapping[str, Any]], None],
) -> dict[str, Any]:
    """Build the final result envelope from checkpoint state or stream fallback.

    Cost is `max(checkpoint `_session_cost_usd`, streamed cumulative total)` so
    spend already streamed before a cancel never disappears and is bridged once.

    Returns:
        `WorkflowResult`-shaped envelope with `cost`, `run_id`, `thread_id`.
    """
    values: dict[str, Any] = {}
    try:
        async with asyncio.timeout(_FINAL_STATE_TIMEOUT):
            snapshot = await client.threads.get_state(
                wf_thread_id,
                headers=dict(headers) or None,
            )
        if isinstance(snapshot, Mapping) and isinstance(
            snapshot.get("values"), Mapping
        ):
            values = dict(snapshot["values"])
    except Exception:
        logger.debug(
            "Could not read final state for workflow %s", run_id, exc_info=True
        )

    per_run_cost = valid_usd(values.get("workflow_cost_usd"))
    checkpoint_cost = valid_usd(values.get("_session_cost_usd"))
    streamed_cost = valid_usd(record.get("cost_usd"))
    if per_run_cost is not None:
        cost_usd = max(c for c in (per_run_cost, streamed_cost) if c is not None)
    else:
        candidates = [c for c in (checkpoint_cost, streamed_cost) if c is not None]
        cost_usd = max(candidates) if candidates else 0.0

    raw = values.get("workflow_result") or record.get("result")
    envelope: dict[str, Any]
    if isinstance(raw, Mapping):
        envelope = dict(raw)
    else:
        cancelled = bool(record.get("cancelled")) or status in {
            "interrupted",
            "cancelled",
        }
        error_type = "WorkflowCancelled" if cancelled else "WorkflowRunError"
        label = record.get("workflow_name") or run_id
        message = (
            f"Workflow '{label}' was cancelled."
            if cancelled
            else f"Background workflow run ended with status {status!r}."
        )
        envelope = {
            "result": None,
            "phases": list(record.get("phases") or []),
            "error": {"type": error_type, "message": message},
            "outcome": "error",
            "task_count": 0,
            "duration_ms": 0,
            "workflow_name": record.get("workflow_name"),
            "result_truncated": False,
            "stdout": "",
        }
    envelope["cost"] = cost_usd
    if envelope.get("outcome") == "error":
        error = envelope.get("error")
        err_map = dict(error) if isinstance(error, Mapping) else {}
        failed_phase = (
            envelope.get("failed_phase")
            or err_map.get("stage")
            or record.get("current_phase")
        )
        if failed_phase is not None:
            envelope["failed_phase"] = failed_phase
            if err_map and not err_map.get("stage"):
                err_map["stage"] = failed_phase
        if err_map:
            envelope["error"] = err_map
    envelope["run_id"] = run_id
    envelope["thread_id"] = wf_thread_id

    record["status"] = status
    record["result"] = envelope
    record["cost_usd"] = cost_usd
    breakdown = values.get("_session_cost_breakdown")
    if record.get("breakdown") is None and isinstance(breakdown, Mapping):
        record["breakdown"] = breakdown
    bridge_cost(run_id, record)
    return envelope


def new_workflow_record(
    *,
    run_id: str,
    thread_id: str,
    workflow_name: str | None,
    parent_thread_id: str | None,
    status: str,
    budget: dict[str, Any],
    declared_phases: list[str] | None = None,
    resumed_from: str | None = None,
) -> dict[str, Any]:
    """Build one initial run record dict.

    Returns:
        Initial run record mapping.
    """
    return {
        "run_id": run_id,
        "thread_id": thread_id,
        "workflow_name": workflow_name,
        "parent_thread_id": parent_thread_id,
        "status": status,
        "phases": [],
        "declared_phases": list(declared_phases or []),
        "resumed_from": resumed_from,
        "resume_from_phase": None,
        "current_phase": None,
        "cost_usd": 0.0,
        "breakdown": None,
        "cancelled": False,
        "budget": budget,
        "result": None,
    }


def require_workflow_thread_id(config: Mapping[str, Any] | None) -> str:
    """Extract `configurable.thread_id` from a config mapping.

    Returns:
        Non-empty thread id string.

    Raises:
        ValueError: If `thread_id` is missing or not a non-empty string.
    """
    thread_id = (config or {}).get("configurable", {}).get("thread_id")
    if not isinstance(thread_id, str) or not thread_id:
        msg = "configurable.thread_id is required"
        raise ValueError(msg)
    return thread_id


def release_matching_lease(thread_id: str, token: str | None) -> None:
    """Release a local thread lease only when it still holds `token`."""
    if not token:
        return
    from deepagents_code.thread_ownership import held_lease

    lease = held_lease(thread_id)
    if lease is not None and lease.token == token:
        lease.release()
