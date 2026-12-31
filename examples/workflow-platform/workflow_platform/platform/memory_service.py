"""Three-tier memory center service for session, user, and scene memories."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from deepagents.middleware.scene_memory import SceneMemoryMiddleware
from fastapi import HTTPException

from workflow_platform.platform.chat_service import ChatService
from workflow_platform.platform.memory_helpers import (
    DEFAULT_MEMORY_ROOT,
    INBOX_FETCH_LIMIT,
    INDEX_MAX_LINES,
    NS_USER_PARTS,
    OVERVIEW_THREAD_LIMIT,
    USER_MEM_NS_PREFIX,
    USER_SEARCH_LIMIT,
    ConsolidationFailedError,
    DistillConfigError,
    DistillNotConfiguredError,
    budget_bytes,
    collect_scene_ids,
    entry_dict,
    plain_dict,
    plain_list,
    playbook_format_option,
    resolve_heavy_distill_args,
    scene_thread_messages,
    session_summary,
    user_mem_files,
    whitelist_session_state,
)

if TYPE_CHECKING:
    from workflow_platform.platform.bootstrap import AgentPlatformContext

__all__ = [
    "ConsolidationFailedError",
    "DistillConfigError",
    "DistillNotConfiguredError",
    "MemoryService",
    "collect_scene_ids",
]


class MemoryService:
    """Queries and mutates session, user, and scene memories."""

    def __init__(self, ctx: AgentPlatformContext) -> None:
        """Bind the platform context (or None in skeleton contract tests)."""
        self.ctx: AgentPlatformContext | None = ctx

    def _ctx_or_raise(self) -> AgentPlatformContext:
        """Return bound context or raise NotImplementedError when unbound."""
        ctx = self.ctx
        if ctx is None:
            msg = "MemoryService 未绑定平台上下文 (ctx=None)"
            raise NotImplementedError(msg)
        return ctx

    async def overview(self, *, ctx_user_id: str, is_admin: bool = False) -> dict[str, Any]:
        """Return left-tree sessions, user IDs (including caller), and raw scene IDs."""
        ctx = self._ctx_or_raise()
        if ctx.relational is None:
            msg = "平台关系存储未初始化"
            raise RuntimeError(msg)
        rows = await ctx.relational.list_agent_threads(user_id=None if is_admin else ctx_user_id, limit=OVERVIEW_THREAD_LIMIT)
        rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
        root = str(ctx.scene_memory_store.memory_root or DEFAULT_MEMORY_ROOT)
        user_items = await ctx.store.asearch(USER_MEM_NS_PREFIX, limit=USER_SEARCH_LIMIT)
        user_ids = {str(item.namespace[2]) for item in user_items if len(item.namespace) >= NS_USER_PARTS and str(item.namespace[2]).strip()}
        if ctx_user_id.strip():
            user_ids.add(ctx_user_id)
        scene_ids = await collect_scene_ids(ctx.scene_store_backend, root)
        sorted_users = sorted(user_ids)
        return {
            "sessions": [session_summary(row) for row in rows],
            "user_ids": sorted_users,
            "users": sorted_users,
            "scene_ids": scene_ids,
            "scenes": scene_ids,
        }

    async def get_session(self, thread_id: str, *, ctx_user_id: str, is_admin: bool = False) -> dict[str, Any]:
        """Return whitelisted session state, hiding other/ownerless threads with 404."""
        ctx = self._ctx_or_raise()
        if ctx.relational is None:
            msg = "平台关系存储未初始化"
            raise RuntimeError(msg)
        thread = await ctx.relational.get_agent_thread(thread_id)
        if thread is None:
            msg = f"会话不存在: {thread_id}"
            raise HTTPException(status_code=404, detail=msg)
        owner = str(thread.get("user_id") or "")
        if not is_admin and (not owner or owner != ctx_user_id):
            msg = f"会话不存在: {thread_id}"
            raise HTTPException(status_code=404, detail=msg)
        svc = ctx.chat_service if isinstance(ctx.chat_service, ChatService) else ChatService(ctx)
        state = await svc.get_thread_state(thread_id)
        return whitelist_session_state(thread_id, thread, state)

    async def get_user_memory(self, user_id: str, *, ctx_user_id: str, is_admin: bool = False) -> dict[str, Any]:
        """Return `/memories/` files for a user; non-admins may only query themselves."""
        ctx = self._ctx_or_raise()
        if not is_admin and user_id != ctx_user_id:
            msg = "无权查看其他用户的个人记忆"
            raise HTTPException(status_code=403, detail=msg)
        files = await user_mem_files(ctx.store, (*USER_MEM_NS_PREFIX, user_id))
        return {"user_id": user_id, "files": files, "count": len(files)}

    async def get_scene(self, scene_id: str, *, ctx_user_id: str, is_admin: bool = False) -> dict[str, Any]:
        """Fetch scene playbook, entries, runs, inbox, stats, and injection preview concurrently."""
        ctx = self._ctx_or_raise()
        _ = (ctx_user_id, is_admin)
        sm = ctx.scene_memory_store
        budget = budget_bytes(ctx)
        (
            playbook_md,
            playbook,
            index_md,
            entries,
            runs,
            inbox,
            inbox_stats,
            entry_stats,
            pending_review,
            index_match,
        ) = await asyncio.gather(
            sm.aget_playbook_markdown(scene_id),
            sm.aget_playbook(scene_id),
            sm.aget_memory_index_markdown(scene_id),
            sm.alist_entries(scene_id),
            sm.alist_runs(scene_id),
            sm.alist_inbox_entries(scene_id, limit=INBOX_FETCH_LIMIT),
            sm.ainbox_stats(scene_id),
            sm.aentry_stats(scene_id),
            sm.alist_pending_review(scene_id),
            sm.aget_memory_index(scene_id, max_bytes=budget, max_lines=INDEX_MAX_LINES),
        )
        playbook_text = playbook_md if isinstance(playbook_md, str) else ""
        index_text_md = index_md if isinstance(index_md, str) else ""
        match_dict = plain_dict(index_match)
        raw_injected = match_dict.get("content") or match_dict.get("text") or match_dict.get("markdown") or ""
        injected_text = raw_injected if isinstance(raw_injected, str) else str(raw_injected)
        return {
            "scene_id": scene_id,
            "playbook_markdown": playbook_text,
            "playbook": plain_dict(playbook) if playbook is not None else None,
            "memory_index_markdown": index_text_md or injected_text,
            "entries": [entry_dict(e) for e in plain_list(entries)],
            "runs": plain_list(runs),
            "inbox": plain_list(inbox),
            "inbox_stats": plain_dict(inbox_stats),
            "entry_stats": plain_list(entry_stats),
            "pending_review": [entry_dict(e) for e in plain_list(pending_review)],
            "injection": {
                "index_bytes": len((injected_text or index_text_md).encode("utf-8")),
                "playbook_bytes": len(playbook_text.encode("utf-8")),
                "budget_bytes": budget,
            },
        }

    async def revise_entry(
        self, *, scene_id: str, memory_id: str, patch: Mapping[str, Any], ctx_user_id: str, is_admin: bool = False
    ) -> dict[str, Any]:
        """Revise a scene entry with non-empty content and reason, keeping history."""
        ctx = self._ctx_or_raise()
        _ = (ctx_user_id, is_admin)
        raw_content = patch.get("content") if isinstance(patch, Mapping) else None
        raw_reason = patch.get("reason") if isinstance(patch, Mapping) else None
        if not isinstance(raw_content, str) or not raw_content.strip() or not isinstance(raw_reason, str) or not raw_reason.strip():
            msg = "修订内容与修订原因必须是非空字符串"
            raise ValueError(msg)
        entry = await ctx.scene_memory_store.arevise_entry(scene_id, memory_id, raw_content.strip(), reason=raw_reason.strip())
        entry_result = entry_dict(entry)
        return {
            "ok": True,
            "scene_id": scene_id,
            "memory_id": memory_id,
            "status": entry_result.get("status"),
            "revision": len(entry_result.get("revision_history") or []),
            "entry": entry_result,
        }

    async def mark_suspect(self, *, scene_id: str, memory_id: str, reason: str, ctx_user_id: str, is_admin: bool = False) -> dict[str, Any]:
        """Mark a scene entry as suspect with a non-empty reason."""
        ctx = self._ctx_or_raise()
        _ = (ctx_user_id, is_admin)
        if not isinstance(reason, str) or not reason.strip():
            msg = "标为存疑的原因必须是非空字符串"
            raise ValueError(msg)
        entry = await ctx.scene_memory_store.amark_suspect(scene_id, memory_id, reason=reason.strip())
        entry_result = entry_dict(entry)
        return {
            "ok": True,
            "scene_id": scene_id,
            "memory_id": memory_id,
            "status": entry_result.get("status"),
            "entry": entry_result,
        }

    async def consolidate(self, scene_id: str, *, mode: str = "light", ctx_user_id: str, is_admin: bool = False) -> dict[str, Any]:
        """Run light pre-compact capture or heavy model-backed consolidation."""
        ctx = self._ctx_or_raise()
        _ = (ctx_user_id, is_admin)
        if mode not in {"light", "heavy"}:
            msg = "巩固模式 mode 仅支持 light 或 heavy"
            raise ValueError(msg)
        sm = ctx.scene_memory_store
        if mode == "heavy":
            model, distiller = resolve_heavy_distill_args(ctx)
            fmt = playbook_format_option(ctx)
            try:
                playbook_state = await sm.aconsolidate(
                    scene_id,
                    model=cast("Any", model),
                    distiller=cast("Any", distiller),
                    playbook_format=cast("Any", fmt),
                )
            except Exception as exc:
                msg = "重档巩固蒸馏失败, 请检查蒸馏模型配置或稍后重试"
                raise ConsolidationFailedError(msg) from exc
            pb = plain_dict(playbook_state)
            return {
                "ok": True,
                "scene_id": scene_id,
                "mode": mode,
                "status": "ok",
                "result": {"playbook": pb, "playbook_format": fmt},
            }

        messages, threads_used = await scene_thread_messages(ctx, scene_id)
        if not messages:
            inbox_now = await sm.alist_inbox_entries(scene_id, limit=INBOX_FETCH_LIMIT)
            note = "当前场景暂无可收集的新对话素材, 未写入收件箱"
            return {
                "ok": True,
                "scene_id": scene_id,
                "mode": "light",
                "status": "ok",
                "added": 0,
                "inbox_count": len(inbox_now),
                "message_zh": note,
                "result": {"added": 0, "inbox_count": len(inbox_now), "threads_used": 0, "inbox_ids": [], "message_zh": note},
            }
        mw = SceneMemoryMiddleware(
            store=sm,
            backend=ctx.scene_store_backend,
            agent_id=scene_id,
            default_scene_id=scene_id,
            memory_root=str(sm.memory_root or DEFAULT_MEMORY_ROOT),
        )
        written = await mw.alight_distill(messages, scene_id=scene_id, run_id=f"manual-light-{uuid4().hex[:8]}")
        inbox_after = await sm.alist_inbox_entries(scene_id, limit=INBOX_FETCH_LIMIT)
        return {
            "ok": True,
            "scene_id": scene_id,
            "mode": "light",
            "status": "ok",
            "added": len(written),
            "inbox_count": len(inbox_after),
            "result": {
                "added": len(written),
                "inbox_count": len(inbox_after),
                "inbox_ids": [str(item.get("entry_id") or "") for item in written if isinstance(item, dict)],
                "threads_used": threads_used,
            },
        }
