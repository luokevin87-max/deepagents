"""Model-drafted dynamic script pipeline: roster prompt, static gate, dry-run, rewrite.

Implemented locally for the platform (no dependency on `deepagents_code`).
Drafts are untrusted model output; this module never persists assets or runs
real `task()` dispatches.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any, TypedDict, cast

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_quickjs import WorkflowValidationError, arun_workflow, validate_workflow_script

MAX_GOAL_CHARS = 8000
DEFAULT_MAX_ROUNDS = 3
_MIN_TWO_ARG_POSITIONAL = 2
DRAFT_BUDGET: dict[str, Any] = {"max_wall_clock": 30.0, "vm_timeout": 5.0, "max_tasks": 200}

_FENCE_RE = re.compile(r"```(?:javascript|js|typescript|ts)?\s*\n?(.*?)```", re.IGNORECASE | re.DOTALL)
_LINE_RE = re.compile(r"\bline\s+(\d+)\b", re.IGNORECASE)

PRIMITIVE_SIGNATURES: tuple[str, ...] = (
    "const meta = { name: '<snake_case>', phases: ['阶段1', '阶段2'] };",
    "await task({ description: '<子代理指令>', subagentType: '<名册名>' }) -> Promise",
    "phase('<meta.phases 中声明的阶段标题>') -> void",
    "log('<进度日志>') -> void  // 或 console.log(message)",
    "input -> 只读冻结输入 JSON 值 (默认 null)",
)

_DRAFT_SYSTEM_PROMPT = """You are a dynamic workflow script drafter for the deepagents platform.
Return ONLY JavaScript source code (raw or inside one ```javascript code fence), no prose.

Hard contract:
1. Start with `const meta = { name: '<name>', description: '<short>', phases: ['p1', ...] };`.
   `meta.name` must match `^[a-z0-9][a-z0-9_-]*$` (max 64 chars); `meta.phases` is a non-empty array of unique strings.
2. Call `phase('<title>')` sequentially at top level in declared order only. Never call undeclared phases or go backward.
3. Dispatch subagents only via `await task({ description: '...', subagentType: '<name>' })` using names from the registered roster.
   Never invent subagentType values.
4. Allowed globals: task, phase, log, console, input, meta, JSON, Math, Promise, Array, Object, String, Number, Boolean, Set, Map,
   Error, TypeError, RangeError, parseInt, parseFloat, isNaN, isFinite, undefined, Infinity, NaN.
   Never use fs, tools, eval, Function, fetch, process, require, import, globalThis, or identifiers starting with `__`.
5. Finish with `return <json-serializable result>;`.

Dry-run gate rules:
- During dry-run, `task()` returns `{ ok: true }` (stub result, zero subagent dispatches) and `input` is `null`.
- Handle both `{ok: true}` stubs and real task results defensively (e.g. `typeof r === 'object' ? r : { value: r }`,
  guard array `.map` with `Array.isArray(x) ? x : []`).
"""


class DraftIssue(TypedDict):
    """Structured validation error fed back to the drafting model."""

    line: int
    rule: str
    message: str
    expected: Any


class DraftResult(TypedDict):
    """Outcome of the model draft and validation loop (never persisted here)."""

    ok: bool
    script: str
    meta: dict[str, Any] | None
    sha256: str | None
    roster: list[str]
    dry_run_summary: dict[str, Any] | None
    attempts: int
    approved: bool
    issues: list[DraftIssue]


def extract_workflow_script(text: str) -> str:
    """Strip markdown code fences and slice from `const meta` when present."""
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("script"), str):
            stripped = str(parsed["script"]).strip()
    match = _FENCE_RE.search(stripped)
    if match:
        stripped = match.group(1).strip()
    idx = stripped.find("const meta")
    return stripped[idx:].strip() if idx >= 0 else stripped


def build_workflow_draft_prompt(
    goal: str,
    roster: Sequence[Mapping[str, str]],
    *,
    script: str | None = None,
    issues: Sequence[DraftIssue] = (),
) -> tuple[str, str]:
    """Build `(system_prompt, user_prompt)` with roster, primitives, and feedback."""
    primitives = "\n".join(f"  - {sig}" for sig in PRIMITIVE_SIGNATURES)
    names = sorted({item["name"] for item in roster if item.get("name")})
    roster_lines = [f"  - {item['name']}: {' '.join(str(item.get('description') or '').split())[:200]}" for item in roster if item.get("name")]
    system = (
        f"{_DRAFT_SYSTEM_PROMPT}\nPrimitive signatures:\n{primitives}\n\n"
        f"Registered subagent roster JSON: {json.dumps(roster, ensure_ascii=False)}\n"
        f"Allowed subagentType names: {json.dumps(names, ensure_ascii=False)}\n"
        + ("\n".join(roster_lines) if roster_lines else "  (no subagents registered; do not call task())")
    )
    user = f"Please draft a workflow for this goal:\n<user_goal>\n{goal}\n</user_goal>"
    if script is not None or issues:
        user += (
            "\n\nThe previous script FAILED validation/dry-run. Rewrite the full corrected script.\n"
            f"Structured errors: {json.dumps(list(issues), ensure_ascii=False, default=str)}\n"
            f"Rejected script:\n```javascript\n{script or ''}\n```"
        )
    return system, user


def _static_issue(exc: Exception, fallback_rule: str) -> DraftIssue:
    raw_line = getattr(exc, "line", 1)
    line = raw_line if isinstance(raw_line, int) and raw_line > 0 else 1
    return {
        "line": line,
        "rule": str(getattr(exc, "rule", None) or fallback_rule),
        "message": str(exc),
        "expected": getattr(exc, "expected", None),
    }


def _dry_run_issue(envelope: Mapping[str, Any]) -> DraftIssue:
    raw = envelope.get("error")
    err: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    message = str(err.get("message") or "Workflow dry-run failed.")
    raw_line = err.get("line")
    match = _LINE_RE.search(message)
    line = raw_line if isinstance(raw_line, int) and raw_line > 0 else (int(match.group(1)) if match else 1)
    return {
        "line": max(1, line),
        "rule": str(err.get("rule") or err.get("type") or "dry_run_error"),
        "message": message,
        "expected": err.get("expected"),
    }


async def validate_and_dry_run_draft(
    script: str,
    *,
    expected_name: str | None = None,
    allowed_subagents: Sequence[str],
    budget: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, list[DraftIssue]]:
    """Run static validation then `dry_run=True` execution with stubbed `task()`."""
    try:
        meta = validate_workflow_script(script, expected_name=expected_name, allowed_subagents=list(allowed_subagents))
    except WorkflowValidationError as exc:
        return None, None, [_static_issue(exc, "static_validation")]
    envelope: dict[str, Any] = dict(
        await arun_workflow(
            script,
            None,
            {**DRAFT_BUDGET, **dict(budget or {})},
            expected_name=expected_name or meta["name"],
            allowed_subagents=list(allowed_subagents),
            dry_run=True,
        )
    )
    if envelope.get("outcome") != "success":
        return dict(meta), envelope, [_dry_run_issue(envelope)]
    if envelope.get("task_count") != 0:
        issue: DraftIssue = {
            "line": 1,
            "rule": "dry_run_dispatched_tasks",
            "message": "Dry-run must not dispatch real subagents.",
            "expected": 0,
        }
        return dict(meta), envelope, [issue]
    return dict(meta), envelope, []


def _response_text(response: object) -> str:
    if isinstance(response, str):
        return response
    content = getattr(response, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
        parts = [str(block["text"]) for block in content if isinstance(block, Mapping) and "text" in block]
        return "".join(parts) if parts else str(content)
    return str(response or "")


async def _invoke_draft_model(model: object, system_prompt: str, user_prompt: str) -> str:
    messages: list[Any] = [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)]
    if hasattr(model, "ainvoke"):
        model_with_invoke = cast("Any", model)
        response = await model_with_invoke.ainvoke(messages)
    elif callable(model):
        params = list(inspect.signature(model).parameters.values())
        positional = [p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
        fn = cast("Callable[..., Any]", model)
        out = fn(system_prompt, user_prompt) if len(positional) >= _MIN_TWO_ARG_POSITIONAL else fn(messages)
        response = await out if inspect.isawaitable(out) else out
    else:
        msg = "draft_model 必须提供 ainvoke(messages) 方法或为可调用对象"
        raise TypeError(msg)
    return _response_text(response)


async def draft_workflow(
    model: object,
    goal: str,
    *,
    roster: Sequence[Mapping[str, str]],
    max_rounds: int = DEFAULT_MAX_ROUNDS,
    expected_name: str | None = None,
) -> DraftResult:
    """Generate, validate, dry-run, and rewrite up to `max_rounds` attempts.

    Never persists to the asset store. `approved` is always `False` because
    human approval happens separately before registration.
    """
    clean_goal = goal.strip()
    if not clean_goal or len(clean_goal) > MAX_GOAL_CHARS:
        msg = f"goal 长度必须为 1 到 {MAX_GOAL_CHARS} 个字符"
        raise ValueError(msg)
    if max_rounds < 1:
        msg = "max_rounds 必须 >= 1"
        raise ValueError(msg)
    allowed = sorted({item["name"] for item in roster if item.get("name")})
    last_script = ""
    last_meta: dict[str, Any] | None = None
    last_envelope: dict[str, Any] | None = None
    issues: list[DraftIssue] = []
    for attempt in range(1, max_rounds + 1):
        system_prompt, user_prompt = build_workflow_draft_prompt(
            clean_goal,
            roster,
            script=last_script if attempt > 1 else None,
            issues=issues,
        )
        last_script = extract_workflow_script(await _invoke_draft_model(model, system_prompt, user_prompt))
        if not last_script:
            issues = [{"line": 1, "rule": "empty_script", "message": "模型返回为空或未包含脚本", "expected": "const meta = ..."}]
            continue
        meta, envelope, issues = await validate_and_dry_run_draft(
            last_script,
            expected_name=expected_name,
            allowed_subagents=allowed,
        )
        if meta is not None:
            last_meta = dict(meta)
        last_envelope = envelope or last_envelope
        if not issues and meta is not None and envelope is not None:
            return {
                "ok": True,
                "script": last_script,
                "meta": dict(meta),
                "sha256": hashlib.sha256(last_script.encode("utf-8")).hexdigest(),
                "roster": allowed,
                "dry_run_summary": {
                    "phases": list(envelope.get("phases") or []),
                    "duration_ms": int(envelope.get("duration_ms") or 0),
                    "task_count": int(envelope.get("task_count") or 0),
                },
                "attempts": attempt,
                "approved": False,
                "issues": [],
            }
    return {
        "ok": False,
        "script": last_script,
        "meta": last_meta,
        "sha256": hashlib.sha256(last_script.encode("utf-8")).hexdigest() if last_script else None,
        "roster": allowed,
        "dry_run_summary": (
            {
                "phases": list(last_envelope.get("phases") or []),
                "duration_ms": int(last_envelope.get("duration_ms") or 0),
                "task_count": int(last_envelope.get("task_count") or 0),
            }
            if last_envelope
            else None
        ),
        "attempts": max_rounds,
        "approved": False,
        "issues": issues,
    }
