"""Stream transport helpers for background workflow runs.

Subscribes atomically to `/runs/stream` at run start and buffers body events in
a local queue so events emitted before a watcher begins are never dropped.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from deepagents_code.client.workflow_control import (
    safe_workflow_callback,
    valid_usd,
)
from deepagents_code.workflow_store import WORKFLOW_RUNNER_GRAPH_ID

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

MIN_STREAM_PART_LEN = 2
"""Minimum tuple length of a `(mode, data)` stream part."""

_WORKFLOW_RUN_RECURSION_LIMIT = 50
_WORKFLOW_STREAM_MODES = ["custom", "updates"]
_START_TIMEOUT_SECONDS = 10.0


async def start_workflow_stream(
    client: Any,  # noqa: ANN401  # untyped LangGraph SDK client
    wf_thread_id: str,
    *,
    payload: Mapping[str, Any],
    workspace: Mapping[str, Any],
    name: str,
    parent_thread_id: str,
    headers: Mapping[str, str],
) -> tuple[dict[str, Any], str]:
    """Start streaming a new run atomically and return once `run_id` arrives.

    Subscribing through `/runs/stream` avoids the event gap between
    `runs.create` returning and a later `join_stream` attaching. `run_id` comes
    from the response headers (`on_run_created`), before any SSE body events,
    while all body events are buffered in a local queue.

    Args:
        client: LangGraph SDK client.
        wf_thread_id: Newly created background thread id.
        payload: Input mapping for the `workflow_runner` graph.
        workspace: Workspace payload bound to the background thread.
        name: Workflow name metadata tag.
        parent_thread_id: Main conversation thread id.
        headers: Ownership headers for the run request.

    Returns:
        Tuple of `(feed, run_id)` where `feed` holds the queue and pump task.

    Raises:
        RuntimeError: If the server lacks `workflow_runner` or does not report
            a `run_id` within the startup budget.
    """
    from langgraph_sdk.errors import NotFoundError

    loop = asyncio.get_running_loop()
    run_id_future: asyncio.Future[str] = loop.create_future()
    queue: asyncio.Queue[Any] = asyncio.Queue()

    def _capture_run_id(meta: Mapping[str, Any]) -> None:
        rid = meta.get("run_id")
        if isinstance(rid, str) and rid and not run_id_future.done():
            run_id_future.set_result(rid)

    feed: dict[str, Any] = {"queue": queue, "task": None}
    feed["task"] = asyncio.create_task(
        pump_workflow_stream(
            client,
            wf_thread_id,
            input_payload=payload,
            context={"workspace": workspace},
            metadata={
                "workflow_name": name,
                "parent_thread_id": parent_thread_id,
            },
            headers=headers,
            queue=queue,
            run_id_future=run_id_future,
            on_metadata=_capture_run_id,
        ),
        name=f"workflow-stream:{wf_thread_id}",
    )
    pump_task: asyncio.Task[None] = feed["task"]
    try:
        run_id = await asyncio.wait_for(run_id_future, timeout=_START_TIMEOUT_SECONDS)
    except NotFoundError as exc:
        await _cleanup_failed_start(client, wf_thread_id, pump_task)
        msg = (
            "This server does not support background workflows "
            "(workflow_runner graph is not registered). Update the "
            "built-in dcode server."
        )
        raise RuntimeError(msg) from exc
    except TimeoutError as exc:
        await _cleanup_failed_start(client, wf_thread_id, pump_task)
        msg = "Timed out waiting for background workflow run to start."
        raise RuntimeError(msg) from exc
    except BaseException:
        await _cleanup_failed_start(client, wf_thread_id, pump_task)
        raise
    return feed, run_id


async def _cleanup_failed_start(
    client: Any,  # noqa: ANN401  # untyped LangGraph SDK client
    wf_thread_id: str,
    pump_task: asyncio.Task[None],
) -> None:
    """Stop local pump and cancel any server runs on the dedicated thread."""
    await stop_workflow_pump(pump_task)
    await _cancel_thread_active_runs(client, wf_thread_id)


async def stop_workflow_pump(pump: asyncio.Task[None] | None) -> None:
    """Cancel a local pump task and await its cleanup within 3s.

    Only stops local stream consumption; server runs continue (`on_disconnect`
    is `"continue"`) unless separately cancelled. Never raises on outer task
    cancellation so callers can safely await it inside `finally`.
    """
    if pump is None:
        return
    if not pump.done():
        pump.cancel()
    cleanup = asyncio.gather(pump, return_exceptions=True)
    try:
        await asyncio.wait_for(asyncio.shield(cleanup), timeout=3.0)
    except TimeoutError, asyncio.CancelledError:
        logger.debug("Workflow pump task did not settle promptly")


async def _cancel_thread_active_runs(
    client: Any,  # noqa: ANN401  # untyped LangGraph SDK client
    wf_thread_id: str,
) -> None:
    """Best-effort cancel runs left on a dedicated thread after failed startup.

    Prevents an orphaned background workflow from continuing to spend on a
    thread that never received a tracked `run_id` handle on the client.
    """
    try:
        async with asyncio.timeout(5.0):
            for status_filter in ("running", "pending"):
                runs = await client.runs.list(
                    wf_thread_id, status=status_filter, limit=20
                )
                for run in runs or []:
                    rid = run.get("run_id") if isinstance(run, Mapping) else None
                    if isinstance(rid, str) and rid:
                        await client.runs.cancel(
                            wf_thread_id,
                            rid,
                            wait=False,
                            action="interrupt",
                        )
    except Exception:
        logger.debug(
            "Could not cancel failed-start runs on %s", wf_thread_id, exc_info=True
        )


async def pump_workflow_stream(
    client: Any,  # noqa: ANN401  # untyped LangGraph SDK client
    wf_thread_id: str,
    *,
    input_payload: Mapping[str, Any],
    context: Mapping[str, Any],
    metadata: Mapping[str, Any],
    headers: Mapping[str, str],
    queue: asyncio.Queue[Any],
    run_id_future: asyncio.Future[str],
    on_metadata: Callable[[Mapping[str, Any]], None],
) -> None:
    """Forward one `/runs/stream` SSE body into the run's local queue.

    Args:
        client: LangGraph SDK client.
        wf_thread_id: Background thread id.
        input_payload: Graph input mapping.
        context: Run context mapping (`workspace`).
        metadata: Run metadata tags.
        headers: Request headers (thread ownership).
        queue: Destination local queue receiving parts and terminal `None`.
        run_id_future: Future resolved once `run_id` is known.
        on_metadata: Callback from SDK response headers carrying `run_id`.
    """
    stream = None
    try:
        stream = client.runs.stream(
            wf_thread_id,
            assistant_id=WORKFLOW_RUNNER_GRAPH_ID,
            input=dict(input_payload),
            config={"recursion_limit": _WORKFLOW_RUN_RECURSION_LIMIT},
            context=dict(context),
            stream_mode=list(_WORKFLOW_STREAM_MODES),
            metadata=dict(metadata),
            on_disconnect="continue",
            headers=dict(headers) or None,
            on_run_created=on_metadata,
        )
        async for part in stream:
            queue.put_nowait(part)
            if (
                not run_id_future.done()
                and isinstance(part, (tuple, list))
                and len(part) >= MIN_STREAM_PART_LEN
                and part[0] == "metadata"
                and isinstance(part[1], Mapping)
                and isinstance(part[1].get("run_id"), str)
            ):
                run_id_future.set_result(str(part[1]["run_id"]))
    except Exception as exc:  # noqa: BLE001 — surface startup/stream error
        if not run_id_future.done():
            run_id_future.set_exception(exc)
    finally:
        close = getattr(stream, "aclose", None) if stream is not None else None
        if close is not None:
            with suppress(Exception, asyncio.CancelledError):
                await close()
        if not run_id_future.done():
            msg = "Workflow stream ended before run metadata arrived."
            run_id_future.set_exception(RuntimeError(msg))
        queue.put_nowait(None)


async def consume_workflow_feed(
    run_id: str,
    queue: asyncio.Queue[Any],
    deadline: float,
    on_part: Callable[[Any], None],
) -> None:
    """Drain buffered stream parts until the pump signals stream completion.

    Args:
        run_id: Run identifier for timeout logging.
        queue: Local queue receiving pump stream parts (`None` sentinel ends).
        deadline: Monotonic deadline after which consumption pauses to polling.
        on_part: Callback receiving each stream part.
    """
    while True:
        remaining = max(0.05, deadline - time.monotonic())
        try:
            item = await asyncio.wait_for(queue.get(), timeout=remaining)
        except TimeoutError:
            logger.debug("Workflow %s feed timed out; polling status", run_id)
            return
        if item is None:
            return
        on_part(item)


async def join_workflow_stream(
    client: Any,  # noqa: ANN401  # untyped LangGraph SDK client
    wf_thread_id: str,
    run_id: str,
    headers: Mapping[str, str],
    deadline: float,
    on_part: Callable[[Any], None],
) -> None:
    """Join an already running workflow via `join_stream` for external runs.

    Args:
        client: LangGraph SDK client.
        wf_thread_id: Background thread id.
        run_id: Background run id.
        headers: Ownership headers for stream request.
        deadline: Monotonic stream deadline.
        on_part: Callback receiving each stream part.
    """
    remaining = max(0.05, deadline - time.monotonic())
    stream = client.runs.join_stream(
        wf_thread_id,
        run_id,
        stream_mode=list(_WORKFLOW_STREAM_MODES),
        headers=dict(headers) or None,
    )
    try:
        async with asyncio.timeout(remaining):
            async for part in stream:
                on_part(part)
    except TimeoutError:
        logger.debug("Workflow %s stream timed out; polling run status", run_id)
    except Exception:
        logger.debug(
            "Workflow %s stream ended before clean close; reconciling",
            run_id,
            exc_info=True,
        )
    finally:
        close = getattr(stream, "aclose", None)
        if close is not None:
            with suppress(Exception, asyncio.CancelledError):
                await close()


def apply_workflow_part(
    run_id: str,
    part: Any,  # noqa: ANN401  # SDK StreamPart or plain tuple/list
    record: dict[str, Any],
    *,
    on_subagent_event: Callable[[dict[str, Any]], None] | None,
    on_phase_event: Callable[[dict[str, Any]], None] | None,
    bridge_cost: Callable[[str, Mapping[str, Any]], None],
) -> None:
    """Apply one stream part to a run record and forward panel/cost callbacks.

    Native `subagent` event dicts are forwarded unchanged to `on_subagent_event`.
    `session_cost` absolute totals are monotonic-max merged into `record` and
    forwarded via `bridge_cost` for parent-thread ledger bridging.

    Args:
        run_id: Background workflow run id.
        part: Stream part tuple `(mode, data)` from the SDK.
        record: Mutable run record dict updated in place.
        on_subagent_event: Optional receiver for native subagent events.
        on_phase_event: Optional receiver for phase events tagged with run_id.
        bridge_cost: Callback bridging run cost into parent session ledger.
    """
    if not isinstance(part, (tuple, list)) or len(part) < MIN_STREAM_PART_LEN:
        return
    event, data = part[0], part[1]
    if event == "custom" and isinstance(data, Mapping):
        kind = data.get("type")
        if kind == "subagent":
            safe_workflow_callback(on_subagent_event, dict(data))
        elif kind == "workflow_phase":
            phase = data.get("phase")
            if isinstance(phase, str):
                record["current_phase"] = phase
                if phase not in record["phases"]:
                    record["phases"].append(phase)
            payload = {
                **dict(data),
                "run_id": run_id,
                "workflow_id": data.get("workflow_id")
                or record.get("thread_id")
                or run_id,
            }
            if record.get("workflow_name") and not payload.get("workflow_name"):
                payload["workflow_name"] = record["workflow_name"]
            safe_workflow_callback(on_phase_event, payload)
        elif kind == "session_cost":
            cost = valid_usd(data.get("total"))
            if cost is not None:
                # Total and breakdown come from one emitter as a pair; update
                # them together so breakdown can never lag or omit `total`.
                record["cost_usd"] = cost
                raw_breakdown = data.get("breakdown")
                record["breakdown"] = (
                    dict(raw_breakdown) if isinstance(raw_breakdown, Mapping) else None
                )
                bridge_cost(run_id, record)
    elif event == "updates" and isinstance(data, Mapping):
        for update in data.values():
            if isinstance(update, Mapping) and isinstance(
                update.get("workflow_result"), Mapping
            ):
                record["result"] = dict(update["workflow_result"])
