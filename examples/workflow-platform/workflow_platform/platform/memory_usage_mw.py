"""Memory usage reporting middleware for the run inspector panel."""

from __future__ import annotations

import inspect
import json
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage

if TYPE_CHECKING:
    from collections.abc import Mapping

    from langgraph.runtime import Runtime

    from workflow_platform.cross_track.guards import RunTrackerRegistry


def _is_memory_path(path: object) -> bool:
    return isinstance(path, str) and path.startswith(("/memory/", "/memories/"))


def _collect_usage_fields(messages: list[Any], read_paths: list[str]) -> tuple[int, int]:
    model_calls = 0
    tool_calls = 0
    for msg in messages:
        if isinstance(msg, AIMessage):
            model_calls += 1
            for tc in msg.tool_calls or []:
                if tc.get("name") == "read_file":
                    path = (tc.get("args") or {}).get("file_path")
                    if _is_memory_path(path) and str(path) not in read_paths:
                        read_paths.append(str(path))
        elif isinstance(msg, ToolMessage):
            tool_calls += 1
    return model_calls, tool_calls


class MemoryUsageReporterMiddleware(AgentMiddleware):
    """Emit `memory_usage` custom stream payloads for inspector display."""

    def __init__(
        self,
        *,
        budget_registry: RunTrackerRegistry | None = None,
        model_call_run_limit: int | None = None,
        tool_call_run_limit: int | None = None,
    ) -> None:
        """Initialize middleware and optional shared budget registry and run limits."""
        super().__init__()
        self.budget_registry = budget_registry
        self.model_call_run_limit = model_call_run_limit
        self.tool_call_run_limit = tool_call_run_limit

    async def aafter_agent(self, state: Mapping[str, Any], runtime: Runtime[Any]) -> dict[str, Any] | None:
        """Publish loaded skill names, read memory paths, and current token/cost usage."""
        raw_skills = state.get("skills_metadata")
        loaded_skills = [
            str(item["name"]) for item in (raw_skills if isinstance(raw_skills, list) else []) if isinstance(item, dict) and item.get("name")
        ]
        read_paths: list[str] = []
        raw_messages = state.get("messages")
        messages: list[Any] = list(raw_messages) if isinstance(raw_messages, list) else []
        model_calls_used, tool_calls_used = _collect_usage_fields(messages, read_paths)
        context = runtime.context if isinstance(runtime.context, dict) else {}
        thread_id = context.get("thread_id")
        tracker = self.budget_registry.get(str(thread_id)) if self.budget_registry is not None and thread_id else None
        skill_index_bytes = (
            len(json.dumps(raw_skills, ensure_ascii=False, default=str).encode("utf-8")) if isinstance(raw_skills, list) and raw_skills else 0
        )
        data: dict[str, Any] = {
            "loaded_skills": loaded_skills,
            "injected_bytes": skill_index_bytes,
            "read_memory_paths": read_paths,
            "total_tokens": tracker.used_tokens if tracker is not None else 0,
            "cost_usd": round(tracker.cost_usd, 6) if tracker is not None else 0.0,
            "model_calls_used": model_calls_used,
            "tool_calls_used": tool_calls_used,
        }
        if self.model_call_run_limit is not None:
            data["model_call_run_limit"] = self.model_call_run_limit
        if self.tool_call_run_limit is not None:
            data["tool_call_run_limit"] = self.tool_call_run_limit
        if tracker is not None and tracker.token_limit is not None:
            data["max_total_tokens"] = int(tracker.token_limit)
        if tracker is not None and tracker.cost_limit is not None:
            data["max_cost_usd"] = tracker.cost_limit
        ret = runtime.stream_writer({"type": "memory_usage", "data": data})
        if inspect.isawaitable(ret):
            await ret
        return None
