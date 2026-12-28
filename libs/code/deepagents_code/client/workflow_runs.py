"""Background workflow run orchestration on behalf of `RemoteAgent`."""

from __future__ import annotations

import time
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from deepagents_code.client.workflow_control import (
    TERMINAL_RUN_STATUSES,
    cancel_workflow_run,
    finalize_workflow_result,
    new_workflow_record,
    poll_workflow_terminal,
    release_matching_lease,
    require_workflow_thread_id,
    watch_timeout_for,
)
from deepagents_code.client.workflow_stream import (
    apply_workflow_part,
    consume_workflow_feed,
    join_workflow_stream,
    start_workflow_stream,
    stop_workflow_pump,
)
from deepagents_code.workflow_store import WORKFLOW_RUNNER_GRAPH_ID

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from deepagents_code.client.session_cost import SessionCostTracker


class WorkflowRunBridge:
    """Run background workflow orchestration on behalf of `RemoteAgent`."""

    def __init__(
        self,
        *,
        client_getter: Callable[[], Any],
        ensure_thread: Callable[[dict[str, Any]], Awaitable[None]],
        workspace_for_thread: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        bind_workspace: Callable[
            [dict[str, Any], str], Awaitable[tuple[dict[str, Any], Any]]
        ],
        prepare_mutation: Callable[[Mapping[str, Any] | None], dict[str, Any]],
        ownership_headers: Callable[[Mapping[str, Any]], dict[str, str]],
        cost_tracker: Callable[[str], SessionCostTracker],
        ownership_tokens: dict[str, str],
        local_ownership: bool,
        graph_name: str,
        cancel_wait_seconds: float,
        fallback_cwd: Callable[[], str | None],
    ) -> None:
        """Initialize bridge dependencies and empty run/feed registries.

        Args:
            client_getter: Returns the LangGraph SDK client for RPC calls.
            ensure_thread: Registers a conversation thread on the server.
            workspace_for_thread: Resolves the bound workspace payload.
            bind_workspace: Binds a new background thread to a workspace cwd.
            prepare_mutation: Prepares a config with thread ownership.
            ownership_headers: Builds ownership headers from a prepared config.
            cost_tracker: Returns the `SessionCostTracker` for a thread.
            ownership_tokens: Shared thread-id to owner-token map of the host.
            local_ownership: Whether thread ownership leases are enforced.
            graph_name: Name of the main graph (for parent metadata).
            cancel_wait_seconds: Default seconds to await `runs.cancel`.
            fallback_cwd: Returns host's configured workspace cwd fallback.
        """
        self._client_getter = client_getter
        self._ensure_thread = ensure_thread
        self._workspace_for_thread = workspace_for_thread
        self._bind_workspace = bind_workspace
        self._prepare_mutation = prepare_mutation
        self._ownership_headers = ownership_headers
        self._cost_tracker = cost_tracker
        self._tokens = ownership_tokens
        self._local_ownership = local_ownership
        self._graph_name = graph_name
        self._cancel_wait_seconds = cancel_wait_seconds
        self._fallback_cwd = fallback_cwd
        self._runs: dict[str, dict[str, Any]] = {}
        self._feeds: dict[str, dict[str, Any]] = {}
        self._watching: set[str] = set()

    @property
    def runs(self) -> dict[str, dict[str, Any]]:
        """Live run-record mapping tracked by this bridge."""
        return self._runs

    async def run_workflow(
        self,
        script: str,
        *,
        workflow_name: str,
        config: Mapping[str, Any],
        budget: Mapping[str, Any] | None = None,
        inputs: object = None,
    ) -> dict[str, Any]:
        """Start a workflow in the background and await its result envelope.

        Returns:
            Terminal workflow result envelope with `cost` populated.
        """
        handle = await self.astart_workflow(
            script,
            workflow_name=workflow_name,
            config=config,
            budget=budget,
            inputs=inputs,
        )
        return await self.awatch_workflow(
            handle["run_id"], thread_id=handle["thread_id"]
        )

    async def astart_workflow(
        self,
        script: str,
        *,
        workflow_name: str,
        config: Mapping[str, Any],
        budget: Mapping[str, Any] | None = None,
        inputs: object = None,
    ) -> dict[str, Any]:
        """Start a workflow script as a background run and return immediately.

        Returns:
            Handle dict with `run_id`, background `thread_id`, `workflow_name`,
            `parent_thread_id`, and initial `status`.

        Raises:
            ValueError: If `script`/`workflow_name` empty or `thread_id` missing.
            RuntimeError: If workspace is unconfigured or run fails to start.
        """
        name = workflow_name.strip()
        if not script.strip() or not name:
            msg = "workflow script and workflow_name must be non-empty"
            raise ValueError(msg)
        parent_thread_id = require_workflow_thread_id(config)
        await self._ensure_thread(dict(config))
        parent_workspace = await self._workspace_for_thread(dict(config))
        cwd = str(parent_workspace.get("cwd") or self._fallback_cwd() or "")
        if not cwd:
            msg = "RemoteAgent workspace is not configured."
            raise RuntimeError(msg)

        wf_thread_id = str(uuid.uuid4())
        prepared = self._prepare_mutation({"configurable": {"thread_id": wf_thread_id}})
        headers = self._ownership_headers(prepared)
        token = self._tokens.get(wf_thread_id)
        client = self._client_getter()
        created = False
        try:
            await client.threads.create(
                thread_id=wf_thread_id,
                graph_id=WORKFLOW_RUNNER_GRAPH_ID,
                if_exists="do_nothing",
                metadata={
                    "parent_thread_id": parent_thread_id,
                    "parent_assistant_id": self._graph_name,
                    "workflow_name": name,
                },
                headers=headers or None,
            )
            workspace, _ = await self._bind_workspace(
                {"configurable": {"thread_id": wf_thread_id}}, cwd
            )
            payload: dict[str, Any] = {
                "messages": [],
                "script": script,
                "workflow_name": name,
            }
            if budget is not None:
                payload["budget"] = dict(budget)
            if inputs is not None:
                payload["inputs"] = inputs
            feed, run_id = await start_workflow_stream(
                client,
                wf_thread_id,
                payload=payload,
                workspace=workspace,
                name=name,
                parent_thread_id=parent_thread_id,
                headers=headers,
            )
            self._feeds[run_id] = feed
            created = True
        finally:
            if not created:
                self._tokens.pop(wf_thread_id, None)
                release_matching_lease(wf_thread_id, token)

        record = new_workflow_record(
            run_id=run_id,
            thread_id=wf_thread_id,
            workflow_name=name,
            parent_thread_id=parent_thread_id,
            status="pending",
            budget=dict(budget or {}),
        )
        self._runs[run_id] = record
        return {
            key: record[key]
            for key in (
                "run_id",
                "thread_id",
                "workflow_name",
                "parent_thread_id",
                "status",
            )
        }

    async def awatch_workflow(
        self,
        run_id: str,
        *,
        thread_id: str | None = None,
        on_subagent_event: Callable[[dict[str, Any]], None] | None = None,
        on_phase_event: Callable[[dict[str, Any]], None] | None = None,
        wait_timeout: float | None = None,
    ) -> dict[str, Any]:
        """Watch one background workflow run and return its result envelope.

        Returns:
            Final workflow result envelope with `cost`, `run_id` and `thread_id`.

        Raises:
            ValueError: If the background thread id cannot be resolved.
            RuntimeError: If another watcher is already active for `run_id`.
            TimeoutError: If run is still non-terminal after `wait_timeout`;
                local pump/feed are reaped and the run stays cancellable.
        """
        if run_id in self._watching:
            msg = f"Workflow run {run_id!r} is already being watched."
            raise RuntimeError(msg)
        record = self._runs.get(run_id)
        wf_thread_id = thread_id or (record or {}).get("thread_id")
        if not isinstance(wf_thread_id, str) or not wf_thread_id:
            msg = f"Unknown workflow run {run_id!r}; pass thread_id."
            raise ValueError(msg)
        if (
            record is not None
            and record.get("status") in TERMINAL_RUN_STATUSES
            and isinstance(record.get("result"), Mapping)
        ):
            return dict(record["result"])
        if record is None:
            record = new_workflow_record(
                run_id=run_id,
                thread_id=wf_thread_id,
                workflow_name=None,
                parent_thread_id=None,
                status="running",
                budget={},
            )
            self._runs[run_id] = record

        timeout_s = (
            wait_timeout if wait_timeout is not None else watch_timeout_for(record)
        )
        deadline = time.monotonic() + max(0.05, timeout_s)
        client = self._client_getter()
        headers = self._workflow_headers(wf_thread_id)
        terminal_reached = False
        self._watching.add(run_id)
        try:

            def on_part(part: Any) -> None:  # noqa: ANN401
                apply_workflow_part(
                    run_id,
                    part,
                    record,
                    on_subagent_event=on_subagent_event,
                    on_phase_event=on_phase_event,
                    bridge_cost=self._bridge_workflow_cost,
                )

            feed = self._feeds.get(run_id)
            if feed is not None:
                await consume_workflow_feed(run_id, feed["queue"], deadline, on_part)
            else:
                await join_workflow_stream(
                    client, wf_thread_id, run_id, headers, deadline, on_part
                )
            status = await poll_workflow_terminal(
                client, wf_thread_id, run_id, headers, deadline, record
            )
            terminal_reached = True
            return await finalize_workflow_result(
                client,
                wf_thread_id,
                run_id,
                headers,
                status,
                record,
                self._bridge_workflow_cost,
            )
        except TimeoutError as exc:
            status_label = record.get("status") or "unknown"
            msg = (
                f"Timed out watching workflow run {run_id} after {timeout_s:.1f}s "
                f"(last status: {status_label}). The server run may still be "
                f"running and can be cancelled with `/workflow cancel {run_id}`."
            )
            raise TimeoutError(msg) from exc
        finally:
            self._watching.discard(run_id)
            feed = self._feeds.pop(run_id, None)
            if not terminal_reached:
                pump = feed.get("task") if feed is not None else None
                await stop_workflow_pump(pump)
            else:
                token = self._tokens.pop(wf_thread_id, None)
                release_matching_lease(wf_thread_id, token)

    async def acancel_workflow(
        self,
        run_id: str,
        *,
        thread_id: str | None = None,
        wait_timeout: float | None = None,
    ) -> dict[str, Any]:
        """Request cancellation of a background workflow via `runs.cancel`.

        Returns:
            Dict with `run_id`, `thread_id`, latest `status`, and `cancelled`.

        Raises:
            ValueError: If the background thread id cannot be resolved.
        """
        wait_s = self._cancel_wait_seconds if wait_timeout is None else wait_timeout
        record = self._runs.get(run_id)
        wf_thread_id = thread_id or (record or {}).get("thread_id")
        if not isinstance(wf_thread_id, str) or not wf_thread_id:
            msg = f"Unknown workflow run {run_id!r}; pass thread_id."
            raise ValueError(msg)
        headers = self._workflow_headers(wf_thread_id)
        client = self._client_getter()
        result = await cancel_workflow_run(
            client, wf_thread_id, run_id, headers, wait_s, record
        )
        if (
            result.get("status") in TERMINAL_RUN_STATUSES
            and run_id not in self._watching
        ):
            self._feeds.pop(run_id, None)
            token = self._tokens.pop(wf_thread_id, None)
            release_matching_lease(wf_thread_id, token)
        return result

    def get_workflow_runs(self) -> list[dict[str, Any]]:
        """Return snapshots of workflow runs tracked by this bridge.

        Returns:
            List of run info dicts with copied `phases` lists.
        """
        return [
            {**item, "phases": list(item.get("phases") or [])}
            for item in self._runs.values()
        ]

    def _workflow_headers(self, thread_id: str) -> dict[str, str]:
        if not self._local_ownership:
            return {}
        from deepagents_code.thread_ownership import OWNER_KEY

        token = self._tokens.get(thread_id)
        return {OWNER_KEY: token} if token else {}

    def _bridge_workflow_cost(self, run_id: str, record: Mapping[str, Any]) -> None:
        parent_thread_id = record.get("parent_thread_id")
        if not isinstance(parent_thread_id, str) or not parent_thread_id:
            return
        self._cost_tracker(parent_thread_id).record_workflow_cost(
            run_id,
            record.get("cost_usd"),
            record.get("breakdown"),
        )
