# ruff: noqa: RUF001 - Chinese gate labels and user-facing messages contain full-width punctuation.
"""Six publish gate validation pure functions for the agent registry."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, NotRequired, TypedDict

from pydantic import ValidationError

from workflow_platform.platform.spec import AGENT_ID_PATTERN, AgentSpec, check_agent_spec

if TYPE_CHECKING:
    from collections.abc import Sequence

DEFAULT_GRAPH_FACTORY_ID = "agent_factory"
VALID_GATE_TARGETS = ("staging", "production")
EVAL_FRESHNESS_WINDOW = timedelta(days=30)
EVAL_CLOCK_SKEW_TOLERANCE = timedelta(minutes=5)
DEFAULT_FIX_ACTION_EVAL = "切换到灰度环境发布（staging）"
OWNER_FIX_ACTION = "补充或修正业务/技术负责人后重试"


class GateResult(TypedDict):
    """One publish gate evaluation result."""

    gate: str
    name_zh: str
    passed: bool
    message_zh: str
    fixable_action: NotRequired[str]


def _result(*, gate: str, name_zh: str, passed: bool, message_zh: str, fixable_action: str = "") -> GateResult:
    out = GateResult(gate=gate, name_zh=name_zh, passed=passed, message_zh=message_zh)
    if fixable_action:
        out["fixable_action"] = fixable_action
    return out


def needs_publish_approval(spec: AgentSpec, target_status: str) -> bool:
    """Return True when a publish must go through a human publish-approval ticket.

    Tickets are required when publishing a medium/high risk agent to production, or when
    `spec.approval_required` is explicitly True. High-risk agents without recent evaluations
    may still publish to staging via this flow once other gates pass.
    """
    return (target_status == "production" and spec.risk_level in ("medium", "high")) or spec.approval_required is True


def should_publish_immediately(spec: AgentSpec, target_status: str) -> bool:
    """Return True when policy allows direct publication without a pending ticket."""
    return not needs_publish_approval(spec, target_status)


def _coerce_spec(spec: AgentSpec) -> tuple[AgentSpec | None, str]:
    parsed: AgentSpec | None = None
    if isinstance(spec, AgentSpec):
        _, issues = check_agent_spec(spec.model_dump(mode="json"))
        if issues:
            detail = "；".join(f"{i['field'] or '配置'}: {i['message_zh']}" for i in issues[:3])
            return None, f"配置结构校验未通过：{detail}"
        parsed = spec
    elif isinstance(spec, Mapping):
        try:
            parsed = AgentSpec.model_validate(dict(spec))
        except ValidationError:
            return None, "配置不是合法的 AgentSpec（字段类型、长度或取值不符合契约）"
    else:
        return None, "配置不是合法的 AgentSpec 对象"
    if not re.fullmatch(AGENT_ID_PATTERN, parsed.agent_id or ""):
        return None, "agent_id 不符合命名规则（小写字母开头，2-64 位小写字母/数字/下划线/连字符）"
    return parsed, ""


def _gate_schema(spec: AgentSpec) -> tuple[GateResult, AgentSpec | None]:
    parsed, error = _coerce_spec(spec)
    if parsed is None:
        return _result(gate="schema", name_zh="配置结构校验", passed=False, message_zh=error), None
    return _result(gate="schema", name_zh="配置结构校验", passed=True, message_zh="配置结构校验通过"), parsed


def _gate_owners(spec: AgentSpec, owner_directory: Sequence[str]) -> GateResult:
    name = "负责人目录核验"
    directory = {str(item).strip() for item in owner_directory if str(item).strip()}
    if not directory:
        return _result(
            gate="owners",
            name_zh=name,
            passed=False,
            message_zh="服务端负责人目录为空，请先通过环境变量 PLATFORM_OWNER_DIRECTORY 配置负责人白名单",
            fixable_action="配置 PLATFORM_OWNER_DIRECTORY 负责人白名单后重试",
        )
    biz = str(spec.business_owner or "").strip()
    tech = str(spec.tech_owner or "").strip()
    missing = [label for label, val in (("业务负责人", biz), ("技术负责人", tech)) if not val]
    if missing:
        return _result(
            gate="owners", name_zh=name, passed=False, message_zh="以下负责人未填写：" + "、".join(missing), fixable_action=OWNER_FIX_ACTION
        )
    outside = [f"{label} {val}" for label, val in (("业务负责人", biz), ("技术负责人", tech)) if val not in directory]
    if outside:
        return _result(
            gate="owners",
            name_zh=name,
            passed=False,
            message_zh=f"负责人不在服务端负责人目录（PLATFORM_OWNER_DIRECTORY 白名单）内：{'、'.join(outside)}",
            fixable_action=OWNER_FIX_ACTION,
        )
    return _result(gate="owners", name_zh=name, passed=True, message_zh="业务负责人与技术负责人均在服务端负责人目录内")


def _parse_eval_time(raw: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(raw.strip())
    except (ValueError, AttributeError):
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _eval_problem(spec: AgentSpec) -> str | None:
    ev = spec.eval_status
    if ev is None:
        return "高风险智能体发布生产环境需要 30 天内的评测通过记录（当前：无评测记录），可改发灰度环境"
    if str(ev.result).strip() != "passed":
        return f"高风险智能体生产发布的评测结果须为 passed（当前结果：{ev.result}）"
    at = _parse_eval_time(str(ev.at or ""))
    now_utc = datetime.now(UTC)
    if at is None:
        return "高风险智能体生产发布的评测时间格式无法解析（需 ISO 8601 时间）"
    if at - now_utc > EVAL_CLOCK_SKEW_TOLERANCE:
        return "评测时间晚于当前时间超出时钟容差范围，请核对评测时间"
    if now_utc - at > EVAL_FRESHNESS_WINDOW:
        return "高风险智能体发布生产环境需要 30 天内的评测通过记录（当前：评测时间已超过 30 天），可改发灰度环境"
    return None


def _gate_eval(spec: AgentSpec, target_status: str) -> GateResult:
    name = "评测时效核验"
    if not (spec.risk_level == "high" and target_status == "production"):
        return _result(gate="eval", name_zh=name, passed=True, message_zh="非高风险生产发布，评测闸门通过（可先发灰度）")
    problem = _eval_problem(spec)
    if problem is not None:
        return _result(gate="eval", name_zh=name, passed=False, message_zh=problem, fixable_action=DEFAULT_FIX_ACTION_EVAL)
    return _result(gate="eval", name_zh=name, passed=True, message_zh="高风险智能体具备 30 天内的评测通过记录")


def _gate_approval_flag(spec: AgentSpec, target_status: str) -> GateResult:
    name = "上线审批声明"
    if target_status != "production":
        return _result(gate="approval_flag", name_zh=name, passed=True, message_zh="灰度环境发布可省略 approval_required 显式声明")
    has_bool = isinstance(spec.approval_required, bool)
    owners_ok = bool(str(spec.business_owner or "").strip()) and bool(str(spec.tech_owner or "").strip())
    if not has_bool or not owners_ok:
        return _result(
            gate="approval_flag",
            name_zh=name,
            passed=False,
            message_zh="发布生产环境必须显式设置 approval_required 布尔值（true/false）且负责人非空",
            fixable_action="在配置中显式设置 approval_required 并补齐负责人",
        )
    return _result(gate="approval_flag", name_zh=name, passed=True, message_zh=f"已显式声明 approval_required={spec.approval_required} 且负责人非空")


def _pin_problems(spec: AgentSpec, known_ref_agent_versions: Sequence[tuple[str, int]] | None) -> list[str]:
    problems: list[str] = []
    for tool in spec.tools:
        ver = tool.tool_version
        if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1:
            problems.append(f"工具 {tool.tool_id} 未 pin 正整数版本")
    for skill in spec.skills:
        ver = skill.skill_version
        if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1:
            problems.append(f"技能 {skill.skill_id} 未 pin 正整数版本")
    known_refs = set(known_ref_agent_versions) if known_ref_agent_versions is not None else None
    for sub in spec.subagents:
        if sub.ref_agent_id:
            ver = sub.ref_agent_version
            if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1:
                problems.append(f"引用成员 {sub.ref_agent_id} 必须 pin 正整数 ref_agent_version")
            elif known_refs is not None and (sub.ref_agent_id, ver) not in known_refs:
                problems.append(f"引用成员 {sub.ref_agent_id} 的版本 v{ver} 不存在或未冻结")
        elif not ((sub.name or "").strip() and (sub.description or "").strip() and (sub.system_prompt or "").strip()):
            problems.append("内联成员子代理的 name/description/system_prompt 均不能为空")
    return problems


def _gate_runtime_pins(
    spec: AgentSpec,
    target_status: str,
    known_graph_ids: Sequence[str] | None,
    known_ref_agent_versions: Sequence[tuple[str, int]] | None = None,
) -> GateResult:
    name = "运行时与版本 pin"
    problems: list[str] = []
    if target_status not in VALID_GATE_TARGETS:
        problems.append(f"目标环境 {target_status} 非法，仅支持 staging 或 production")
    graphs = {DEFAULT_GRAPH_FACTORY_ID} if known_graph_ids is None else set(known_graph_ids)
    if DEFAULT_GRAPH_FACTORY_ID not in graphs:
        problems.append(f"运行时图标识 {DEFAULT_GRAPH_FACTORY_ID} 不在平台图注册表中")
    problems.extend(_pin_problems(spec, known_ref_agent_versions))
    if problems:
        return _result(gate="runtime_pins", name_zh=name, passed=False, message_zh="运行时与版本 pin 校验未通过：" + "；".join(problems))
    return _result(
        gate="runtime_pins", name_zh=name, passed=True, message_zh=f"运行时图 {DEFAULT_GRAPH_FACTORY_ID} 存在且工具、技能、成员版本均已 pin"
    )


def _gate_approval_policy(spec: AgentSpec, target_status: str, comment: str) -> GateResult:
    name = "发布审批策略"
    if target_status not in VALID_GATE_TARGETS:
        return _result(gate="approval_policy", name_zh=name, passed=False, message_zh="目标环境非法，无法确定发布审批策略")
    if needs_publish_approval(spec, target_status):
        return _result(
            gate="approval_policy",
            name_zh=name,
            passed=True,
            message_zh="中/高风险生产发布或显式要求审批的发布，提交后将生成发布审批待办，批准后才生效",
        )
    if not str(comment or "").strip():
        return _result(
            gate="approval_policy",
            name_zh=name,
            passed=False,
            message_zh="请填写审批意见后再提交发布",
            fixable_action="填写审批意见（approver_comment）后重新提交",
        )
    return _result(gate="approval_policy", name_zh=name, passed=True, message_zh="风险与目标环境满足直接发布策略，且已填写审批意见，可直接发布")


def _fallback_spec() -> AgentSpec:
    return AgentSpec(agent_id="fallback_gate_spec", title="fallback", model="offline-demo", system_prompt="fallback")


def run_publish_gates(
    spec: AgentSpec,
    target_status: str,
    *,
    approver_comment: str = "",
    owner_directory: Sequence[str] = (),
    known_graph_ids: Sequence[str] | None = None,
    known_ref_agent_versions: Sequence[tuple[str, int]] | None = None,
) -> list[GateResult]:
    """Evaluate all six publish gates without short-circuiting.

    Gates always run in fixed order (`schema`, `owners`, `eval`, `approval_flag`,
    `runtime_pins`, `approval_policy`) so callers receive complete per-gate results.
    """
    schema_gate, parsed = _gate_schema(spec)
    active = parsed if parsed is not None else _fallback_spec()
    return [
        schema_gate,
        _gate_owners(active, owner_directory),
        _gate_eval(active, target_status),
        _gate_approval_flag(active, target_status),
        _gate_runtime_pins(active, target_status, known_graph_ids, known_ref_agent_versions),
        _gate_approval_policy(active, target_status, approver_comment or ""),
    ]
