"""Delegation member shape checks, static topology validator, and reference preloader."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, TypeGuard

from workflow_platform.platform.spec import AGENT_ID_PATTERN, AgentSpec, SpecIssue, SubAgentSpec, validate_agent_spec

if TYPE_CHECKING:
    from workflow_platform.platform.bootstrap import AgentPlatformContext

GENERAL_PURPOSE_NAME = "general-purpose"
DEFAULT_MAX_DEPTH = 2
DEFAULT_MAX_MEMBERS = 16
MEMBER_NAME_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
_RESERVED_GENERAL_PURPOSE_MSG = "general-purpose 为平台受控通用子代理保留名称, 用户成员名称或别名不得使用"
_INACTIVE_STATUSES = ("offline", "deprecated")
_MEMBER_NAME_RE = re.compile(MEMBER_NAME_PATTERN)
_AGENT_ID_RE = re.compile(AGENT_ID_PATTERN)


def _issue(field: str, message_zh: str, code: str) -> SpecIssue:
    return SpecIssue(field=field, message_zh=message_zh, code=code)


def _is_pos_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _is_blank_text(value: object) -> bool:
    return not isinstance(value, str) or not value.strip()


def member_display_name(member: SubAgentSpec) -> str:
    """Return team display name (`alias_name` -> `name` -> `ref_agent_id`)."""
    for candidate in (member.alias_name, member.name, member.ref_agent_id):
        if isinstance(candidate, str) and candidate.strip():
            return candidate
    return "subagent"


def _alias_issues(member: SubAgentSpec, field: str) -> list[SpecIssue]:
    alias = member.alias_name
    if alias is None:
        return []
    if _is_blank_text(alias) or not _MEMBER_NAME_RE.fullmatch(str(alias)):
        return [
            _issue(
                f"{field}.alias_name", "alias_name 须非纯空白且格式合法(小写字母开头, 仅含小写字母、数字、下划线或连字符)", "subagent_alias_invalid"
            )
        ]
    return []


def _reference_shape_issues(member: SubAgentSpec, field: str) -> list[SpecIssue]:
    issues: list[SpecIssue] = []
    ref_id = member.ref_agent_id
    if _is_blank_text(ref_id) or not _AGENT_ID_RE.fullmatch(str(ref_id)) or not _is_pos_int(member.ref_agent_version):
        issues.append(_issue(f"{field}.ref_agent_id", "引用成员 ref_agent_id 格式不合法且必须指定正整数 ref_agent_version", "subagent_shape_invalid"))
    inline_values = (
        member.name,
        member.description,
        member.system_prompt,
        member.tools,
        member.skills,
        member.model,
        member.interrupt_on,
        member.model_call_run_limit,
        member.tool_call_run_limit,
        member.no_progress_threshold,
    )
    if any(value is not None for value in inline_values):
        issues.append(
            _issue(
                field,
                "引用成员不可混用内联字段(name/description/system_prompt/tools/skills/model/interrupt_on 或限额字段)",
                "subagent_shape_conflict",
            )
        )
    return issues


def _inline_shape_issues(member: SubAgentSpec, field: str) -> list[SpecIssue]:
    issues: list[SpecIssue] = []
    if member.ref_agent_version is not None:
        issues.append(_issue(f"{field}.ref_agent_version", "内联成员不可填写 ref_agent_version", "subagent_shape_conflict"))
    name = member.name
    if _is_blank_text(name) or not _MEMBER_NAME_RE.fullmatch(str(name)):
        issues.append(_issue(f"{field}.name", "内联成员 name 必填且须符合标识格式(小写字母开头, 长度 1-64)", "subagent_name_invalid"))
    if _is_blank_text(member.description):
        issues.append(_issue(f"{field}.description", "内联成员 description 职责描述不能为空", "subagent_shape_invalid"))
    if _is_blank_text(member.system_prompt):
        issues.append(_issue(f"{field}.system_prompt", "内联成员 system_prompt 不能为空", "subagent_shape_invalid"))
    return issues


def check_member_shape_issues(subagents: Sequence[SubAgentSpec]) -> list[SpecIssue]:
    """Defensively re-check inline/reference exclusivity, identifiers, and reserved names."""
    issues: list[SpecIssue] = []
    for idx, member in enumerate(subagents):
        field = f"subagents.{idx}"
        if member.ref_agent_id is not None:
            issues.extend(_reference_shape_issues(member, field))
        else:
            issues.extend(_inline_shape_issues(member, field))
        issues.extend(_alias_issues(member, field))
        if GENERAL_PURPOSE_NAME in {member.name, member.alias_name}:
            issues.append(_issue(field, _RESERVED_GENERAL_PURPOSE_MSG, "subagent_reserved_name"))
        if getattr(member, "mode", "isolated") != "isolated":
            issues.append(_issue(f"{field}.mode", "成员运行模式固定为 mode='isolated', 不支持其它模式", "subagent_mode_invalid"))
    return issues


class _TopologyWalker:
    """Recursive pure state for one topology validation pass (per path stack)."""

    def __init__(self, ref_specs: Mapping[tuple[str, int], AgentSpec], max_depth: int, max_members: int) -> None:
        self.ref_specs = ref_specs
        self.max_depth = max_depth
        self.max_members = max_members
        self.issues: list[SpecIssue] = []
        self.total_count = 0
        self.total_reported = False

    def walk_scope(
        self,
        members: Sequence[SubAgentSpec],
        *,
        depth: int,
        stack_refs: list[str],
        path: list[str],
        field_prefix: str,
    ) -> None:
        seen: set[str] = set()
        for idx, member in enumerate(members):
            label = member_display_name(member)
            if label in seen:
                self.issues.append(
                    _issue(f"{field_prefix}.{idx}", f"成员名称重复: {label} (同一主管下成员名称与别名须唯一)", "subagent_duplicate_name")
                )
            seen.add(label)
            self._visit_member(idx, member, depth=depth, stack_refs=stack_refs, path=path, field_prefix=field_prefix)

    def _visit_member(
        self,
        idx: int,
        member: SubAgentSpec,
        *,
        depth: int,
        stack_refs: list[str],
        path: list[str],
        field_prefix: str,
    ) -> None:
        label = member_display_name(member)
        node_path = [*path, label]
        self._count_one(field_prefix)
        ref_id = member.ref_agent_id
        ver = member.ref_agent_version
        if isinstance(ref_id, str) and ref_id.strip() and ref_id in stack_refs:
            pos = stack_refs.index(ref_id)
            cycle_str = " → ".join([*stack_refs[pos:], ref_id])
            self.issues.append(_issue("subagents", f"检测到循环引用: {cycle_str}", "subagent_cycle"))
            return
        if depth > self.max_depth:
            joined = " → ".join(node_path)
            self.issues.append(
                _issue(f"{field_prefix}.{idx}", f"委派嵌套深度超过上限 {self.max_depth}, 成员路径: {joined}", "subagent_depth_exceeded")
            )
            return
        if not isinstance(ref_id, str) or not ref_id.strip() or not _is_pos_int(ver):
            return
        target = self.ref_specs.get((ref_id, ver))
        if target is None:
            self.issues.append(
                _issue(
                    f"{field_prefix}.{idx}.ref_agent_id",
                    f"引用成员智能体 {ref_id} 的版本 v{member.ref_agent_version} 不存在或不可用",
                    "subagent_ref_missing",
                )
            )
            return
        if target.subagents:
            self.walk_scope(
                list(target.subagents),
                depth=depth + 1,
                stack_refs=[*stack_refs, ref_id],
                path=node_path,
                field_prefix=f"{field_prefix}.{idx}.subagents",
            )

    def _count_one(self, field_prefix: str) -> None:
        _ = field_prefix
        self.total_count += 1
        if self.total_count > self.max_members and not self.total_reported:
            self.total_reported = True
            self.issues.append(
                _issue(
                    "subagents",
                    f"成员总数超过上限 {self.max_members}（当前 {self.total_count}）",  # noqa: RUF001 - exact contract text
                    "subagent_count_exceeded",
                )
            )


def validate_delegation_topology(
    spec: AgentSpec,
    ref_specs: Mapping[tuple[str, int], AgentSpec],
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_members: int = DEFAULT_MAX_MEMBERS,
) -> list[SpecIssue]:
    """Pure zero-IO topology validation over inline and pinned reference members.

    Depth convention: the supervisor root is depth 0, its direct members are depth 1,
    and internal `subagents` of a referenced agent expand at depth 2 (and so on).
    Members at depth <= `max_depth` (default 2) pass; a member at depth 3 is rejected.
    Total member count sums every member node in the expanded tree (excluding the
    depth-0 supervisor root; a reference member itself counts 1 plus its expanded
    internal children); a total of 16 passes and 17 fails by default. Cycles are
    detected on the active reference path (`A → B → A` style message) without
    rejecting legal DAG / diamond reuse across independent branches.
    """
    walker = _TopologyWalker(ref_specs, max_depth, max_members)
    shape_issues = check_member_shape_issues(spec.subagents)
    if spec.subagents:
        walker.walk_scope(
            list(spec.subagents),
            depth=1,
            stack_refs=[spec.agent_id],
            path=[spec.agent_id],
            field_prefix="subagents",
        )
    return [*shape_issues, *walker.issues]


async def _load_ref_agent(
    ctx: AgentPlatformContext,
    ref_id: str,
    version: int,
    *,
    include_inactive: bool = False,
) -> AgentSpec | None:
    relational = ctx.relational
    if relational is None:
        return None
    row: Mapping[str, Any] | None = await relational.get_agent_version(ref_id, version)
    if row is None:
        return None
    if not include_inactive and (row.get("deprecated") or str(row.get("status") or "") in _INACTIVE_STATUSES):
        return None
    raw_spec = row.get("spec")
    if not isinstance(raw_spec, Mapping):
        return None
    try:
        return validate_agent_spec(dict(raw_spec))
    except (ValueError, TypeError, KeyError):
        return None


async def check_subagent_topology(
    ctx: AgentPlatformContext,
    spec: AgentSpec,
    *,
    include_inactive: bool = False,
) -> list[SpecIssue]:
    """Preload pinned referenced versions and validate topology.

    `include_inactive=False` (draft save / validate / publish gates) rejects offline or
    deprecated reference versions. `include_inactive=True` (runtime `get_graph`) resolves
    already-pinned immutable snapshots even if that version later went offline.
    """
    if not spec.subagents:
        return []
    ref_specs: dict[tuple[str, int], AgentSpec] = {}
    visited_keys: set[tuple[str, int]] = set()
    queue: deque[Sequence[SubAgentSpec]] = deque([list(spec.subagents)])
    while queue:
        members = queue.popleft()
        for member in members:
            ref_id = member.ref_agent_id
            ver = member.ref_agent_version
            if not isinstance(ref_id, str) or not ref_id.strip() or not _is_pos_int(ver):
                continue
            key = (ref_id, ver)
            if key in visited_keys:
                continue
            visited_keys.add(key)
            target = await _load_ref_agent(ctx, key[0], key[1], include_inactive=include_inactive)
            if target is not None:
                ref_specs[key] = target
                if target.subagents:
                    queue.append(list(target.subagents))
    return validate_delegation_topology(spec, ref_specs)
