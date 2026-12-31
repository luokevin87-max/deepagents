"""Bridge workflow canvas `agent` nodes to pinned immutable agent versions."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Protocol, cast
from uuid import uuid4

from pydantic import ValidationError

from workflow_platform.ir.schema import IRNode, ValidationIssue, ValidationReport, WorkflowIR
from workflow_platform.platform.budget_tracker import clear_run_budget, prepare_run_budget
from workflow_platform.platform.spec import spec_sha256, validate_agent_spec

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from workflow_platform.platform.bootstrap import AgentPlatformContext
    from workflow_platform.platform.spec import AgentSpec
    from workflow_platform.platform.store_base import PlatformStore

INACTIVE_VERSION_STATUSES = frozenset({"offline", "deprecated", "disabled", "retired"})
PIN_SHAPE_CODE = "agent_pin_invalid"
PIN_OUTPUT_PROPERTIES = {"text": {"type": "string"}, "response": {"type": "string"}}


def pin_output_schema() -> dict[str, object]:
    """Return the canonical JSON Schema for pin node outputs (`text` and `response`)."""
    return {"type": "object", "properties": {k: dict(v) for k, v in PIN_OUTPUT_PROPERTIES.items()}}


_SUPPORTED_BINDING_TYPES = frozenset({"constant", "ref", "template"})
_TEXT_INPUT_KEYS = ("text", "input", "query")
logger = logging.getLogger(__name__)


class _PinGraph(Protocol):
    """Minimal compiled agent graph contract used by the pin bridge."""

    def ainvoke(
        self,
        payload: Mapping[str, object],
        config: Mapping[str, object],
        *,
        context: Mapping[str, object],
    ) -> Awaitable[Mapping[str, object]]: ...


class _PinGraphFactory(Protocol):
    """Minimal graph factory contract for cached version graph lookup."""

    def get_graph(self, spec: object, *, cache_key: str | None = None) -> Awaitable[_PinGraph]: ...


def _config_of(node_or_config: Mapping[str, object] | IRNode) -> Mapping[str, object]:
    if isinstance(node_or_config, IRNode):
        return node_or_config.config
    nested = node_or_config.get("config")
    if not isinstance(node_or_config.get("agent_source"), str) and isinstance(nested, Mapping):
        merged = dict(node_or_config)
        merged.update(nested)
        return merged
    return node_or_config


def is_agent_pin_node(node_or_config: Mapping[str, object] | IRNode) -> bool:
    """Return True when a node or config mapping selects `agent_source == "agent_pin"`."""
    return _config_of(node_or_config).get("agent_source") == "agent_pin"


def extract_agent_pin(node_or_config: Mapping[str, object] | IRNode) -> tuple[str, int] | None:
    """Extract `(agent_id, agent_version)` for valid pin configs, else None."""
    cfg = _config_of(node_or_config)
    raw_id = cfg.get("agent_id")
    raw_ver = cfg.get("agent_version")
    if not isinstance(raw_id, str) or not raw_id.strip():
        return None
    if isinstance(raw_ver, bool) or not isinstance(raw_ver, int) or raw_ver < 1:
        return None
    return raw_id.strip(), raw_ver


def agent_pin_shape_issues(node: IRNode) -> list[dict[str, str]]:
    """Return local static shape issues for one pin node without touching the database."""
    issues: list[dict[str, str]] = []
    title = node.display_name()
    if extract_agent_pin(node) is None:
        raw_id = node.config.get("agent_id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            issues.append(
                {
                    "code": PIN_SHAPE_CODE,
                    "message_zh": f"AI 助手节点「{title}」绑定的智能体 ID 为空或格式不正确",
                    "field_path": "config.agent_id",
                }
            )
        raw_ver = node.config.get("agent_version")
        if isinstance(raw_ver, bool) or not isinstance(raw_ver, int) or raw_ver < 1:
            issues.append(
                {
                    "code": PIN_SHAPE_CODE,
                    "message_zh": f"AI 助手节点「{title}」绑定的智能体版本号必须是正整数",
                    "field_path": "config.agent_version",
                }
            )
    inputs = node.config.get("inputs")
    if inputs is None:
        return issues
    if not isinstance(inputs, Mapping):
        issues.append(
            {
                "code": "inputs_invalid",
                "message_zh": f"AI 助手节点「{title}」的输入映射 inputs 格式不正确",
                "field_path": "config.inputs",
            }
        )
        return issues
    for key, spec in inputs.items():
        if not isinstance(spec, Mapping) or spec.get("type") not in _SUPPORTED_BINDING_TYPES:
            issues.append(
                {
                    "code": "invalid_value",
                    "message_zh": f"AI 助手节点「{title}」字段 inputs.{key} 的绑定格式不正确(仅支持 constant/ref/template)",
                    "field_path": f"config.inputs.{key}",
                }
            )
    return issues


def _is_inactive_version(row: Mapping[str, object]) -> bool:
    return row.get("deprecated") is True or str(row.get("status") or "") in INACTIVE_VERSION_STATUSES


def _has_tool_interrupt(value: object) -> bool:
    if not isinstance(value, Mapping):
        return False
    interrupt_on = value.get("interrupt_on")
    if isinstance(interrupt_on, Mapping) and any(bool(v) for v in interrupt_on.values()):
        return True
    subagents = value.get("subagents")
    return isinstance(subagents, list) and any(_has_tool_interrupt(sub) for sub in subagents)


def _pin_issue(code: str, node: IRNode, message_zh: str, field_path: str, suggestion_zh: str) -> ValidationIssue:
    return ValidationIssue(
        code=code,
        severity="error",
        node_id=node.id,
        field_path=field_path,
        message_zh=message_zh,
        suggestion_zh=suggestion_zh,
    )


def _version_pin_issue(agent_id: str, version: int, node: IRNode, row: Mapping[str, object] | None) -> ValidationIssue | None:
    title = node.display_name()
    if row is None or not isinstance(row.get("spec"), dict):
        return _pin_issue(
            "agent_pin_not_found",
            node,
            f"AI 助手节点「{title}」绑定的智能体 {agent_id} 的版本 v{version} 不存在, 请检查流程后改选可用版本",
            "config.agent_version",
            "在右侧助手来源面板改选其它已发布版本",
        )
    if _is_inactive_version(row):
        return _pin_issue(
            "agent_pin_inactive",
            node,
            f"AI 助手节点「{title}」绑定的智能体 {agent_id} 的版本 v{version} 已下线或废弃, 不允许用于新运行, 请改选其它可用版本",
            "config.agent_version",
            "在右侧助手来源面板改选其它可用版本",
        )
    spec_data = row["spec"]
    if isinstance(spec_data, dict) and _has_tool_interrupt(spec_data):
        return _pin_issue(
            "agent_pin_interrupt_conflict",
            node,
            (
                f"AI 助手节点「{title}」绑定的智能体 v{version} 或其子代理配置了工具内人工审批中断 (interrupt_on), "
                "画布固定节点内不支持交互审批中断; 请改用流程内显式「人工审批」节点编排审批, 或改用「委派编排」运行"
            ),
            "config.agent_id",
            "移除该版本的工具审批配置后重新发布, 或改用显式审批节点",
        )
    return None


def _pin_nodes_of(ir: Mapping[str, object] | WorkflowIR) -> list[IRNode]:
    if isinstance(ir, WorkflowIR):
        return [n for n in ir.nodes if n.type == "agent" and is_agent_pin_node(n)]
    try:
        parsed = WorkflowIR.model_validate(dict(ir))
    except (ValidationError, TypeError, ValueError):
        return []
    return [n for n in parsed.nodes if n.type == "agent" and is_agent_pin_node(n)]


async def collect_agent_pin_issues(
    ir: Mapping[str, object] | WorkflowIR,
    relational: PlatformStore | None,
) -> list[ValidationIssue]:
    """Validate pin existence, lifecycle status, and interrupt policy against immutable versions."""
    pin_nodes = _pin_nodes_of(ir)
    if not pin_nodes:
        return []
    if relational is None:
        return [
            _pin_issue(
                "agent_pin_store_unavailable",
                n,
                f"AI 助手节点「{n.display_name()}」配置了智能体版本 pin, 但平台存储尚未初始化, 无法校验绑定版本",
                "config.agent_id",
                "确认智能体平台存储已启动后重试",
            )
            for n in pin_nodes
        ]
    issues: list[ValidationIssue] = []
    for node in pin_nodes:
        pin = extract_agent_pin(node)
        if pin is None:
            continue
        agent_id, version = pin
        row = await relational.get_agent_version(agent_id, version)
        found = _version_pin_issue(agent_id, version, node, row)
        if found is not None:
            issues.append(found)
    return issues


def merge_pin_issues(report: ValidationReport, pin_issues: list[ValidationIssue]) -> ValidationReport:
    """Return a new `ValidationReport` combining static report issues with pin issues."""
    if not pin_issues:
        return report
    return ValidationReport(valid=report.valid and not pin_issues, issues=[*report.issues, *pin_issues])


def _content_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping) and isinstance(block.get("text"), str):
                parts.append(str(block["text"]))
        return "".join(parts)
    return ""


def _last_ai_text(result: Mapping[str, object]) -> str:
    messages = result.get("messages")
    if not isinstance(messages, list):
        return ""
    for msg in reversed(messages):
        role = getattr(msg, "type", None)
        if role == "ai" or (isinstance(msg, Mapping) and msg.get("role") == "assistant"):
            content = msg.content if not isinstance(msg, Mapping) else msg.get("content")
            text = _content_text(content).strip()
            if text:
                return text
    return ""


def _prompt_text(resolved_inputs: Mapping[str, object], state: Mapping[str, object], config: Mapping[str, object]) -> str:
    if resolved_inputs:
        if len(resolved_inputs) == 1:
            only_val = next(iter(resolved_inputs.values()))
            text = only_val if isinstance(only_val, str) else json.dumps(only_val, ensure_ascii=False, default=str)
        else:
            text = json.dumps(dict(resolved_inputs), ensure_ascii=False, default=str)
    else:
        state_inputs = state.get("inputs")
        if isinstance(state_inputs, Mapping) and state_inputs:
            preferred = next((state_inputs[k] for k in _TEXT_INPUT_KEYS if isinstance(state_inputs.get(k), str)), None)
            text = str(preferred) if preferred is not None else json.dumps(dict(state_inputs), ensure_ascii=False, default=str)
        else:
            text = "{}"
    instructions = config.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        return f"{instructions.strip()}\n\n输入:\n{text}"
    return text


async def _pinned_spec(relational: PlatformStore, agent_id: str, version: int, title: str) -> AgentSpec:
    row = await relational.get_agent_version(agent_id, version)
    if row is None or not isinstance(row.get("spec"), dict) or _is_inactive_version(row):
        msg = f"画布节点「{title}」绑定的智能体 {agent_id} 版本 v{version} 不存在或已下线"
        raise ValueError(msg)
    spec_data = row["spec"]
    if isinstance(spec_data, dict) and _has_tool_interrupt(spec_data):
        msg = f"画布节点「{title}」绑定的智能体 v{version} 含工具审批中断, 请改用显式人工审批节点"
        raise ValueError(msg)
    return validate_agent_spec(spec_data)


def _map_pin_output(text: str) -> dict[str, object]:
    return {"text": text, "response": text}


async def _cleanup_pin_checkpoint(ctx: AgentPlatformContext, thread_id: str) -> None:
    try:
        checkpointer = getattr(ctx, "checkpointer", None)
        delete_thread = getattr(checkpointer, "adelete_thread", None)
        if callable(delete_thread):
            await delete_thread(thread_id)
    except Exception:  # noqa: BLE001 - checkpoint cleanup must never mask node outcome
        logger.debug("canvas pin checkpoint cleanup skipped for thread %s", thread_id, exc_info=True)


def _pin_user_id(state: Mapping[str, object], user_id: str | None, fallback_run_id: str) -> str:
    meta = state.get("meta")
    meta_user = (meta.get("user_id") or meta.get("created_by")) if isinstance(meta, Mapping) else None
    resolved = (user_id or (str(meta_user) if meta_user is not None else "")).strip()
    return resolved or f"workflow-run:{fallback_run_id}"


async def _execute_pin_node(
    ctx: AgentPlatformContext,
    node: IRNode,
    resolved_inputs: Mapping[str, object],
    state: Mapping[str, object],
    run_id: str | None,
    user_id: str | None = None,
) -> dict[str, object]:
    pin = extract_agent_pin(node)
    if pin is None:
        msg = f"画布节点「{node.display_name()}」的智能体版本 pin 配置无效, 请填写智能体 ID 与正整数版本号"
        raise ValueError(msg)
    agent_id, version = pin
    relational = ctx.relational
    if relational is None or ctx.graph_factory is None:
        msg = f"画布节点「{node.display_name()}」无法执行 pin: 智能体平台存储或图工厂未初始化"
        raise RuntimeError(msg)
    spec = await _pinned_spec(relational, agent_id, version, node.display_name())
    meta = state.get("meta")
    state_run_id = meta.get("run_id") if isinstance(meta, Mapping) else None
    wf_run_id = str(run_id or state_run_id or node.id)
    budget_key = f"canvas-pin:{wf_run_id}:{node.id}:{uuid4().hex[:6]}"
    budget = spec.budget_ceiling.non_empty_budget() if spec.budget_ceiling is not None else {}
    prompt = _prompt_text(resolved_inputs, state, node.config)
    try:
        prepare_run_budget(
            ctx.budget_registry,
            thread_id=budget_key,
            run_id=wf_run_id,
            workflow_name=spec.agent_id,
            budget_ceiling=budget,
        )
        graph = await cast("_PinGraphFactory", ctx.graph_factory).get_graph(
            spec,
            cache_key=f"canvas_pin:{agent_id}:v{version}:{spec_sha256(spec)}",
        )
        effective_user = _pin_user_id(state, user_id, wf_run_id)
        context: dict[str, object] = {"user_id": effective_user, "thread_id": budget_key}
        graph_config: dict[str, object] = {"configurable": {"thread_id": budget_key, "user_id": effective_user}}
        payload: dict[str, object] = {"messages": [{"role": "user", "content": prompt}]}
        if spec.scene_memory.enabled:
            payload["scene_id"] = str(node.config.get("scene_id") or spec.agent_id)
        result = await graph.ainvoke(payload, graph_config, context=context)
        if result.get("__interrupt__"):
            msg = f"画布节点「{node.display_name()}」的智能体触发了工具内审批中断, 请改用流程内显式「人工审批」节点"
            raise ValueError(msg)
        text = _last_ai_text(result)
        if not text:
            msg = f"画布节点「{node.display_name()}」绑定的智能体未返回文本结果"
            raise ValueError(msg)
    finally:
        clear_run_budget(ctx.budget_registry, budget_key)
        await _cleanup_pin_checkpoint(ctx, budget_key)
    return _map_pin_output(text)


def build_canvas_agent_pin_runner(
    ctx: AgentPlatformContext,
) -> Callable[..., Awaitable[dict[str, object]]]:
    """Build the node executor callback running immutable pinned agent versions on canvas."""

    async def run_pinned_agent_node(
        *,
        node: IRNode,
        resolved_inputs: Mapping[str, object],
        state: Mapping[str, object],
        run_id: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, object]:
        return await _execute_pin_node(ctx, node, resolved_inputs, state, run_id, user_id)

    return run_pinned_agent_node


__all__ = [
    "INACTIVE_VERSION_STATUSES",
    "PIN_OUTPUT_PROPERTIES",
    "agent_pin_shape_issues",
    "build_canvas_agent_pin_runner",
    "collect_agent_pin_issues",
    "extract_agent_pin",
    "is_agent_pin_node",
    "merge_pin_issues",
    "pin_output_schema",
]
