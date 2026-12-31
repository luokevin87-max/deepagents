# ruff: noqa: RUF001 - Chinese publish and approval messages contain full-width punctuation.
"""Agent registry draft and summary persistence service."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from fastapi import HTTPException

from workflow_platform.platform.publish_runtime import publish_now as publish_now
from workflow_platform.platform.registry_bootstrap import resolve_owner_directory
from workflow_platform.platform.registry_helpers import (
    DEFAULT_TARGET_STATUS,
    EVAL_STATUS_FORBIDDEN_DETAIL,
    INACTIVE_STATUSES,
    check_asset_references,
    collect_summaries,
    conflict_message,
    insert_publish_approval_row,
    validate_spec_or_422,
)
from workflow_platform.platform.registry_validate import (
    DEFAULT_GRAPH_FACTORY_ID,
    GateResult,
    needs_publish_approval,
    run_publish_gates,
)
from workflow_platform.platform.spec import AgentSpec, spec_sha256, validate_agent_spec
from workflow_platform.platform.store_base import AgentDraftConflictError, AgentStoreNotFoundError

if TYPE_CHECKING:
    from workflow_platform.platform.bootstrap import AgentPlatformContext
    from workflow_platform.platform.store_base import PlatformStore

REGISTRY_STORE_CACHE_KEY = "agent_registry_store"


class AgentRegistryStore:
    """Coordinates agent draft persistence and draft/published summary merging."""

    def __init__(self, ctx: AgentPlatformContext) -> None:
        """Bind the platform context."""
        self.ctx = ctx

    def _relational(self) -> PlatformStore:
        store = getattr(self.ctx, "relational", None) if self.ctx is not None else None
        if store is None:
            msg = "AgentRegistryStore 尚未绑定关系存储"
            raise NotImplementedError(msg)
        return store

    async def create_draft(self, *, agent_id: str, spec: Mapping[str, Any], updated_by: str = "") -> dict[str, Any]:
        """Create a revision-1 draft or raise `AgentDraftConflictError` with Chinese detail."""
        store = self._relational()
        try:
            row = await store.create_draft(agent_id=agent_id, spec=dict(spec), updated_by=updated_by)
        except AgentDraftConflictError as exc:
            msg = f"智能体草稿已存在 (agent_id={agent_id}), 请更换 ID 或直接编辑已有草稿"
            raise AgentDraftConflictError(msg) from exc
        return {**row, "status": "draft"}

    async def save_draft(self, *, agent_id: str, spec: Mapping[str, Any], expected_revision: int, updated_by: str = "") -> dict[str, Any]:
        """Atomically save a draft when `expected_revision` matches, else raise conflict."""
        store = self._relational()
        existing = await store.get_draft(agent_id)
        if existing is None:
            raise AgentStoreNotFoundError
        merged_spec = dict(spec)
        existing_spec = existing.get("spec")
        existing_eval = existing_spec.get("eval_status") if isinstance(existing_spec, Mapping) else None
        if existing_eval is not None:
            merged_spec["eval_status"] = existing_eval
        else:
            merged_spec.pop("eval_status", None)
        try:
            row = await store.save_draft(
                agent_id=agent_id,
                spec=merged_spec,
                expected_revision=expected_revision,
                updated_by=updated_by,
            )
        except AgentDraftConflictError as exc:
            current = await store.get_draft(agent_id)
            cur_rev = int(current["revision"]) if current is not None and current.get("revision") is not None else None
            msg = conflict_message(expected_revision, cur_rev)
            raise AgentDraftConflictError(msg) from exc
        return {**row, "status": "draft"}

    async def get_draft(self, agent_id: str) -> dict[str, Any] | None:
        """Fetch a draft row by `agent_id` (with `status: draft` tag) or `None`."""
        row = await self._relational().get_draft(agent_id)
        return {**row, "status": "draft"} if row is not None else None

    async def list_summaries(self, *, limit: int = 200) -> list[dict[str, Any]]:
        """List merged draft and published summaries sorted by `agent_id`."""
        return await collect_summaries(self._relational(), limit=limit, pg_dsn=self.ctx.pg_dsn)

    async def insert_published_version(self, *, agent_id: str, version: int, spec: Mapping[str, Any]) -> dict[str, Any]:
        """Insert an immutable staging version row (extended by publish flow tickets)."""
        store = self._relational()
        return await store.insert_agent_version(agent_id=agent_id, version=version, spec=dict(spec))


def get_agent_registry_store(ctx: AgentPlatformContext) -> AgentRegistryStore:
    """Return the context-cached `AgentRegistryStore` singleton."""
    cached = ctx.extras.get(REGISTRY_STORE_CACHE_KEY)
    if isinstance(cached, AgentRegistryStore):
        return cached
    service = AgentRegistryStore(ctx)
    ctx.extras[REGISTRY_STORE_CACHE_KEY] = service
    return service


_MIN_PUBLISH_VERSION = 1


def _spec_dict(value: object) -> dict[str, Any]:
    return {str(k): v for k, v in value.items()} if isinstance(value, Mapping) else {}


def _require_store(ctx: AgentPlatformContext) -> PlatformStore:
    store = getattr(ctx, "relational", None)
    if store is None:
        msg = "智能体平台关系存储尚未初始化"
        raise HTTPException(status_code=503, detail=msg)
    return store


def _merge_runtime_issues(gates: list[GateResult], extra_messages: list[str]) -> list[GateResult]:
    if not extra_messages:
        return gates
    out: list[GateResult] = []
    for gate in gates:
        if gate["gate"] == "runtime_pins":
            merged = GateResult(
                gate=gate["gate"],
                name_zh=gate["name_zh"],
                passed=False,
                message_zh=f"{gate['message_zh']}；资产/引用校验问题：" + "；".join(extra_messages),
                fixable_action="修正不存在的工具/技能版本或已下线成员引用后重试",
            )
            out.append(merged)
        else:
            out.append(gate)
    return out


async def _collect_ref_issues(ctx: AgentPlatformContext, spec: AgentSpec) -> tuple[list[tuple[str, int]], list[str]]:
    store = _require_store(ctx)
    asset_issues = await check_asset_references(ctx, spec)
    messages: list[str] = [item["message_zh"] for item in asset_issues]
    known_refs: list[tuple[str, int]] = []
    for sub in spec.subagents:
        if not sub.ref_agent_id:
            continue
        ver = sub.ref_agent_version
        if isinstance(ver, bool) or not isinstance(ver, int) or ver < _MIN_PUBLISH_VERSION:
            continue
        mrow = await store.get_agent_version(sub.ref_agent_id, ver)
        if mrow is None or mrow.get("deprecated") or mrow.get("status") in INACTIVE_STATUSES:
            messages.append(f"引用的成员智能体 {sub.ref_agent_id} v{ver} 不存在或已下线")
            continue
        try:
            validate_agent_spec(_spec_dict(mrow.get("spec")))
        except ValueError:
            messages.append(f"引用成员 {sub.ref_agent_id} v{ver} 的冻结配置快照校验未通过")
            continue
        known_refs.append((sub.ref_agent_id, ver))
    return known_refs, messages


async def evaluate_and_publish(
    ctx: AgentPlatformContext,
    *,
    agent_id: str,
    body: Mapping[str, Any],
    user_id: str,
) -> dict[str, Any]:
    """Evaluate six publish gates on the stored draft and either publish, queue approval, or report gate failures."""
    store = _require_store(ctx)
    draft = await store.get_draft(agent_id)
    if draft is None or not _spec_dict(draft.get("spec")):
        msg = f"请先保存草稿再发布（未找到草稿 agent_id={agent_id}）"
        raise HTTPException(status_code=404, detail=msg)
    draft_spec = _spec_dict(draft.get("spec"))
    expected = body.get("expected_revision")
    if expected is not None:
        if isinstance(expected, bool) or not isinstance(expected, int):
            msg = "expected_revision 必须是整数"
            raise HTTPException(status_code=400, detail=msg)
        cur_rev = int(draft.get("revision") or 0)
        if expected != cur_rev:
            msg = f"草稿 revision 已变化（当前 {cur_rev}，期望 {expected}），请刷新后再发布"
            raise HTTPException(status_code=409, detail=msg)
    raw_body_spec = _spec_dict(body.get("spec"))
    if body.get("eval_status") is not None or raw_body_spec.get("eval_status") is not None:
        msg = EVAL_STATUS_FORBIDDEN_DETAIL
        raise HTTPException(status_code=400, detail=msg)

    spec = validate_spec_or_422(draft_spec)
    raw_target = body.get("target_status", DEFAULT_TARGET_STATUS)
    target_status = raw_target if isinstance(raw_target, str) and raw_target else DEFAULT_TARGET_STATUS
    change_note = str(body.get("change_note") or "")
    raw_comment = body.get("approver_comment") if body.get("approver_comment") is not None else body.get("comment")
    approver_comment = str(raw_comment or "")
    raw_graphs = ctx.extras.get("known_graph_ids")
    known_graphs = tuple(str(g) for g in raw_graphs) if isinstance(raw_graphs, (list, tuple)) else (DEFAULT_GRAPH_FACTORY_ID,)

    known_refs, ref_messages = await _collect_ref_issues(ctx, spec)
    gates = run_publish_gates(
        spec,
        target_status,
        approver_comment=approver_comment,
        owner_directory=resolve_owner_directory(ctx),
        known_graph_ids=known_graphs,
        known_ref_agent_versions=known_refs if any(s.ref_agent_id for s in spec.subagents) else None,
    )
    gates = _merge_runtime_issues(gates, ref_messages)
    if any(not g["passed"] for g in gates):
        detail = {
            "message_zh": "上线闸门未全部通过",
            "gates": gates,
            "all_passed": False,
            "agent_id": agent_id,
            "target_status": target_status,
        }
        raise HTTPException(status_code=422, detail=detail)

    if needs_publish_approval(spec, target_status):
        pa_id = f"pa_{uuid4().hex}"
        await insert_publish_approval_row(
            ctx,
            {
                "publish_approval_id": pa_id,
                "agent_id": agent_id,
                "base_revision": int(draft.get("revision") or 1),
                "target_status": target_status,
                "spec": spec.model_dump(mode="json"),
                "spec_sha256": spec_sha256(spec),
                "change_note": change_note,
                "approver_comment": approver_comment,
                "status": "pending",
                "request_id": None,
                "lease_until": None,
                "version": None,
                "requested_by": user_id,
                "resolved_by": "",
                "resolved_at": None,
            },
        )
        return {
            "published": False,
            "all_passed": True,
            "pending_approval": True,
            "publish_approval_id": pa_id,
            "agent_id": agent_id,
            "status": "pending",
            "target_status": target_status,
            "change_note": change_note,
            "gates": gates,
        }

    return await publish_now(
        ctx,
        spec=spec,
        target_status=target_status,
        change_note=change_note,
        published_by=user_id,
    )
