"""Pre-registered agent templates and business tools for the platform."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel
    from langchain_core.tools import BaseTool

RunnerFn = Callable[[Mapping[str, Any]], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]


def runner_accepts_playbook(runner: Callable[..., object]) -> bool:
    """Return True when `runner` explicitly declares a `playbook_context` parameter."""
    try:
        params = inspect.signature(runner).parameters
    except (TypeError, ValueError):
        return False
    param = params.get("playbook_context")
    return param is not None and param.kind in (param.KEYWORD_ONLY, param.POSITIONAL_OR_KEYWORD)


async def _call_runner(runner: RunnerFn, inputs: Mapping[str, Any], *, playbook_context: str | None = None) -> object:
    """Run async runners inline and sync runners off-loop, passing playbook only if supported."""
    extra: dict[str, str] = {}
    if playbook_context is not None and runner_accepts_playbook(runner):
        extra["playbook_context"] = playbook_context
    runner_call = cast("Callable[..., object]", runner)
    if inspect.iscoroutinefunction(runner):
        return runner_call(dict(inputs), **extra)
    return await asyncio.to_thread(runner_call, dict(inputs), **extra)


@dataclass(frozen=True)
class AgentTemplate:
    """Pre-reviewed agent template selectable by `agent` nodes via `agent_ref`."""

    agent_ref: str
    title: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    runner: RunnerFn
    timeout_seconds: float = 120.0
    model: BaseChatModel | None = None
    tools: tuple[BaseTool, ...] = ()

    async def run(self, inputs: Mapping[str, Any], *, playbook_context: str | None = None) -> dict[str, Any]:
        """Execute template runner off-loop for sync functions, passing `playbook_context` if supported.

        `playbook_context` is forwarded only when `runner` explicitly declares
        that parameter; ordinary fixture runners are called with `inputs` alone.
        """
        result = await _call_runner(self.runner, inputs, playbook_context=playbook_context)
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, Mapping):
            msg = f"AI 助手「{self.title}」返回格式不是对象(dict),无法写入输出变量"
            raise TypeError(msg)
        return dict(result)


@dataclass(frozen=True)
class ToolDefinition:
    """Whitelist-registered business tool definition."""

    tool_id: str
    title: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    runner: RunnerFn
    version: str = "1.0.0"
    side_effect: str = "read"
    timeout_seconds: float = 30.0
    extra: dict[str, Any] = field(default_factory=dict)

    async def run(self, inputs: Mapping[str, Any]) -> dict[str, Any]:
        """Execute registered tool handler off-loop for sync functions and require a dict result."""
        result = await _call_runner(self.runner, inputs)
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, Mapping):
            msg = f"工具「{self.title}」返回格式不是对象(dict)"
            raise TypeError(msg)
        return dict(result)

    @classmethod
    def from_base_tool(
        cls,
        tool: BaseTool,
        *,
        title: str,
        input_schema: dict[str, Any],
        output_schema: dict[str, Any],
        side_effect: str = "read",
        version: str = "1.0.0",
        timeout_seconds: float = 30.0,
    ) -> ToolDefinition:
        """Wrap a LangChain `BaseTool` into a whitelisted tool definition."""

        async def _invoke(args: Mapping[str, Any]) -> Mapping[str, Any]:
            raw = await tool.ainvoke(dict(args))
            return raw if isinstance(raw, Mapping) else {"result": raw}

        return cls(
            tool_id=tool.name,
            title=title,
            input_schema=input_schema,
            output_schema=output_schema,
            runner=_invoke,
            version=version,
            side_effect=side_effect,
            timeout_seconds=timeout_seconds,
        )


class AgentRegistry:
    """In-process registry of approved agent templates."""

    def __init__(self, templates: list[AgentTemplate] | None = None) -> None:
        """Index templates by `agent_ref`."""
        self._items: dict[str, AgentTemplate] = {t.agent_ref: t for t in (templates or [])}

    def register(self, template: AgentTemplate) -> None:
        """Add or replace one agent template."""
        self._items[template.agent_ref] = template

    def get(self, agent_ref: str) -> AgentTemplate | None:
        """Look up a template by `agent_ref`."""
        return self._items.get(agent_ref)

    def names(self) -> set[str]:
        """Return registered `agent_ref` identifiers."""
        return set(self._items)

    def catalog(self) -> list[dict[str, Any]]:
        """Return JSON-safe catalog for frontend dropdowns."""
        return [
            {
                "agent_ref": t.agent_ref,
                "title": t.title,
                "input_schema": t.input_schema,
                "output_schema": t.output_schema,
                "timeout_seconds": t.timeout_seconds,
                "model_driven": t.model is not None,
            }
            for t in self._items.values()
        ]


class ToolRegistry:
    """In-process whitelist registry of approved business tools."""

    def __init__(self, tools: list[ToolDefinition] | None = None) -> None:
        """Index tool definitions by `tool_id`."""
        self._items: dict[str, ToolDefinition] = {t.tool_id: t for t in (tools or [])}

    def register(self, definition: ToolDefinition) -> None:
        """Add or replace one tool definition."""
        self._items[definition.tool_id] = definition

    def get(self, tool_id: str) -> ToolDefinition | None:
        """Look up a tool definition by `tool_id`."""
        return self._items.get(tool_id)

    def names(self) -> set[str]:
        """Return registered `tool_id` identifiers."""
        return set(self._items)

    def catalog(self) -> list[dict[str, Any]]:
        """Return JSON-safe catalog for frontend forms."""
        return [
            {
                "tool_id": t.tool_id,
                "version": t.version,
                "title": t.title,
                "input_schema": t.input_schema,
                "output_schema": t.output_schema,
                "side_effect": t.side_effect,
                "timeout_seconds": t.timeout_seconds,
            }
            for t in self._items.values()
        ]


def _run_invoice_extractor(inputs: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministic offline fixture for the invoice extraction template."""
    raw_amount = inputs.get("amount", 0)
    amount = float(raw_amount) if isinstance(raw_amount, (int, float, str)) else 0.0
    if amount.is_integer():
        amount_value: int | float = int(amount)
    else:
        amount_value = amount
    invoice_no = str(inputs.get("invoice_no") or "INV-DEMO-001")
    seller = str(inputs.get("seller") or "示例供应商")
    return {
        "invoice_no": invoice_no,
        "amount": amount_value,
        "seller": seller,
        "category": "办公费用",
    }


_HIGH_RISK_AMOUNT_THRESHOLD = 50000


def _run_invoice_verify(inputs: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministic offline fixture for the invoice verification tool."""
    invoice_no = str(inputs.get("invoice_no") or "")
    amount = inputs.get("amount", 0)
    numeric_amount = float(amount) if isinstance(amount, (int, float)) else 0.0
    verified = bool(invoice_no) and not invoice_no.startswith("INVALID")
    return {
        "invoice_no": invoice_no,
        "verified": verified,
        "risk_level": "low" if verified and numeric_amount < _HIGH_RISK_AMOUNT_THRESHOLD else "high",
    }


_CONTRACT_HIGH, _EXPENSE_HIGH = 100000.0, 10000.0


def _obj_schema(props: dict[str, str], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": {k: {"type": t} for k, t in props.items()}, "required": required}


def _run_contract_extractor(inputs: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministic offline fixture for contract clause extraction."""
    no = str(inputs.get("contract_no") or "HT-DEMO-001")
    return {
        "contract_no": no,
        "amount": inputs.get("amount", 0),
        "seller": str(inputs.get("seller") or "示例相对方"),
        "clause_summary": f"合同 {no} 条款要素摘要(离线确定性提取)",
    }


def _run_contract_check(inputs: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministic offline fixture for contract risk screening."""
    no, amount = str(inputs.get("contract_no") or ""), float(inputs.get("amount") or 0)
    compliant = bool(no) and not no.startswith("RISK")
    return {"contract_no": no, "compliant": compliant, "risk_level": "low" if compliant and amount < _CONTRACT_HIGH else "high"}


def _run_expense_extractor(inputs: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministic offline fixture for expense reimbursement extraction."""
    no = str(inputs.get("expense_no") or "BX-DEMO-001")
    return {
        "expense_no": no,
        "amount": inputs.get("amount", 0),
        "applicant": str(inputs.get("applicant") or "示例员工"),
        "category": "差旅及办公费用",
    }


def _run_expense_check(inputs: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministic offline fixture for expense policy check."""
    no, amount = str(inputs.get("expense_no") or ""), float(inputs.get("amount") or 0)
    verified = bool(no) and not no.startswith("INVALID")
    return {"expense_no": no, "verified": verified, "policy_result": "pass" if verified and amount < _EXPENSE_HIGH else "review"}


def default_agent_registry() -> AgentRegistry:
    """Build the default pre-registered agent templates (offline-friendly)."""
    return AgentRegistry(
        [
            AgentTemplate(
                agent_ref="invoice_extractor",
                title="发票要素提取员",
                input_schema={
                    "type": "object",
                    "properties": {
                        "invoice_no": {"type": "string", "title": "发票号码"},
                        "amount": {"type": "number", "title": "发票金额"},
                        "seller": {"type": "string", "title": "销售方"},
                    },
                    "required": ["invoice_no", "amount"],
                },
                output_schema={
                    "type": "object",
                    "properties": {
                        "invoice_no": {"type": "string", "title": "发票号码"},
                        "amount": {"type": "number", "title": "发票金额"},
                        "seller": {"type": "string", "title": "销售方"},
                        "category": {"type": "string", "title": "费用类别"},
                    },
                },
                runner=_run_invoice_extractor,
            ),
            AgentTemplate(
                agent_ref="contract_clause_extractor",
                title="合同条款要素提取员",
                input_schema=_obj_schema(
                    {"contract_no": "string", "amount": "number", "seller": "string"},
                    ["contract_no", "amount"],
                ),
                output_schema=_obj_schema(
                    {
                        "contract_no": "string",
                        "amount": "number",
                        "seller": "string",
                        "clause_summary": "string",
                    },
                    [],
                ),
                runner=_run_contract_extractor,
            ),
            AgentTemplate(
                agent_ref="expense_extractor",
                title="报销单要素提取员",
                input_schema=_obj_schema(
                    {"expense_no": "string", "amount": "number", "applicant": "string"},
                    ["expense_no", "amount"],
                ),
                output_schema=_obj_schema(
                    {
                        "expense_no": "string",
                        "amount": "number",
                        "applicant": "string",
                        "category": "string",
                    },
                    [],
                ),
                runner=_run_expense_extractor,
            ),
        ]
    )


class ApproverRoleRegistry:
    """In-process registry mapping `approver_role` codes to eligible approvers."""

    def __init__(self, roles: Mapping[str, list[str]] | None = None) -> None:
        """Index role codes to their non-empty approver user id lists."""
        self._roles: dict[str, list[str]] = {code: list(users) for code, users in (roles or {}).items()}

    def approvers_for(self, role: str) -> list[str]:
        """Return eligible approver ids for a role (empty when unknown)."""
        return list(self._roles.get(role, []))

    def roles(self) -> set[str]:
        """Return configured role codes."""
        return set(self._roles)

    def catalog(self) -> list[dict[str, Any]]:
        """Return JSON-safe role catalog for dropdowns and registries API."""
        labels = {"finance_lead": "财务主管", "dept_manager": "部门经理", "general_manager": "总经理"}
        return [{"approver_role": code, "label": labels.get(code, code), "approvers": list(users)} for code, users in sorted(self._roles.items())]


def default_approver_registry() -> ApproverRoleRegistry:
    """Build default approver role registry with pre-assigned business users."""
    return ApproverRoleRegistry(
        {
            "finance_lead": ["user_finance_zhang", "user_finance_wang"],
            "dept_manager": ["user_dept_li"],
            "general_manager": ["user_gm_chen"],
        }
    )


def default_tool_registry() -> ToolRegistry:
    """Build the default whitelist tool registry (offline-friendly)."""
    return ToolRegistry(
        [
            ToolDefinition(
                tool_id="invoice_verify",
                title="发票真伪查验",
                input_schema={
                    "type": "object",
                    "properties": {
                        "invoice_no": {"type": "string", "title": "发票号码"},
                        "amount": {"type": "number", "title": "发票金额"},
                    },
                    "required": ["invoice_no"],
                },
                output_schema={
                    "type": "object",
                    "properties": {
                        "invoice_no": {"type": "string"},
                        "verified": {"type": "boolean", "title": "查验通过"},
                        "risk_level": {"type": "string", "title": "风险等级"},
                    },
                },
                runner=_run_invoice_verify,
            ),
            ToolDefinition(
                tool_id="contract_risk_check",
                title="合同条款风险筛查",
                input_schema=_obj_schema(
                    {"contract_no": "string", "amount": "number"},
                    ["contract_no", "amount"],
                ),
                output_schema=_obj_schema(
                    {"contract_no": "string", "compliant": "boolean", "risk_level": "string"},
                    [],
                ),
                runner=_run_contract_check,
            ),
            ToolDefinition(
                tool_id="expense_policy_check",
                title="报销制度合规校验",
                input_schema=_obj_schema(
                    {"expense_no": "string", "amount": "number"},
                    ["expense_no", "amount"],
                ),
                output_schema=_obj_schema(
                    {"expense_no": "string", "verified": "boolean", "policy_result": "string"},
                    [],
                ),
                runner=_run_expense_check,
            ),
        ]
    )
