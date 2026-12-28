"""Model-drafted workflow generation gate for `/workflow draft` (M4).

The draft loop treats model output as untrusted code. Each candidate must pass
`langchain_quickjs.validate_workflow_script` (meta, phases, whitelist, roster)
and then `arun_workflow(..., dry_run=True)` (stub `task()`, zero subagent
dispatches, zero dry-run model cost). Failures are fed back as structured
issues (`line`, `rule`, `expected`, `message`) for at most `max_rewrites`
rewrites. This module never writes workflow files; persistence happens only
in the caller after explicit user approval.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, TypedDict

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel
    from langchain_core.messages import BaseMessage
    from langchain_quickjs import WorkflowMeta

from langchain_core.messages import HumanMessage, SystemMessage

MAX_DRAFT_REWRITES = 3
"""Default maximum rewrite rounds after the initial model draft."""

MAX_GOAL_CHARS = 8_000
"""Maximum user goal length accepted by `/workflow draft`."""

WORKFLOW_NAME_RULE = "^[a-z0-9][a-z0-9_-]*$ (at most 64 characters)"

_DRAFT_BUDGET = {"max_wall_clock": 30, "vm_timeout": 10, "max_tasks": 200}
_FENCE_RE = re.compile(
    r"```(?:javascript|js|typescript|ts)?\s*\n(.*?)```", re.IGNORECASE | re.DOTALL
)
_LINE_RE = re.compile(r"\bline\s+(\d+)\b", re.IGNORECASE)
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_MAX_NAME_LENGTH = 64

PRIMITIVE_SIGNATURES: tuple[str, ...] = (
    "const meta = { name: '<workflow-name>', phases: ['<阶段1>', '<阶段2>'] };",
    "await task({ description: '<指令>', subagentType: '<名册>' }) -> Promise",
    "phase('<meta.phases 中的阶段标题>') -> void",
    "log('<进度消息>') -> void  // 或 console.log(message)",
    "input -> 只读冻结输入 (默认 null)",
)
"""Primitive signatures disclosed to the drafting model."""

_DRAFT_SYSTEM_PROMPT = """You are a workflow draft generator for deepagents.
Return ONLY JavaScript source code (raw or inside one ```javascript fence),
with no prose outside it.

Hard script contract:
1. Start with:
   `const meta = { name: '<name>', description: '<short>', phases: ['p1', ...] };`.
   `meta.phases` must be a non-empty array of unique strings. `name` must match
   ^[a-z0-9][a-z0-9_-]*$ and be at most 64 chars.
2. Call `phase('<title>')` sequentially once per declared phase in declared order
   at the top level (not inside loops, branches, or try/catch). Never call an
   undeclared phase and never go backward.
3. Only call subagents with:
   `await task({ description: '...', subagentType: '<name>' })`.
   `subagentType` must be one of the registered subagent names listed by the user.
   Never invent subagent names.
4. Allowed globals: task, phase, log, console, input, JSON, Math, Promise, Array,
   Object, String, Number, Boolean, Set, Map, Error, parseInt, parseFloat, isNaN,
   isFinite. Never use fs, tools, eval, Function, fetch, process, require, import,
   globalThis, or identifiers starting with `__`.
5. Finish with `return <json-serializable summary>;`. Aggregate results inside JS
   instead of returning huge raw arrays.

Dry-run semantics (identical executor, stubbed task):
- During the generation gate, `task()` is stubbed to return `{ "ok": true }` with
  zero subagent dispatches and zero subagent model cost, and `input` defaults to null.
- Write control flow and aggregation that work for BOTH that stub and real task
  results: use defensive checks such as `Array.isArray(x)`,
  `(x && Array.isArray(x.items))`, or `x && typeof x === 'object' ? x : {}` before
  reading arrays/properties. Do not let a `{ok: true}` stub cause a TypeError
  (e.g. `.map` on a non-array).
"""


class DraftIssue(TypedDict):
    """One structured static-validation or dry-run error fed back to the model."""

    rule: str
    message: str
    line: int
    expected: object
    source: Literal["static", "dry_run", "response"]


class DraftDryRunSummary(TypedDict):
    """Non-cost summary of a passed dry run shown to the approving user."""

    phases: list[str]
    task_count: int
    duration_ms: int


class WorkflowDraftResult(TypedDict):
    """Outcome of the model draft + static validation + dry-run + rewrite loop."""

    ok: bool
    workflow_name: str | None
    script: str
    phases: list[str]
    attempts: int
    rewrites: int
    errors: list[DraftIssue]
    dry_run: DraftDryRunSummary | None


class _DraftCheck(NamedTuple):
    meta: WorkflowMeta | None
    envelope: dict[str, Any] | None
    issues: list[DraftIssue]


def _valid_store_name(name: object) -> bool:
    return (
        isinstance(name, str)
        and len(name) <= _MAX_NAME_LENGTH
        and _NAME_RE.fullmatch(name) is not None
    )


def extract_workflow_script(text: str) -> str:
    """Extract JavaScript source from a raw, fenced, or JSON model response.

    Args:
        text: Raw text returned by the drafting chat model.

    Returns:
        Stripped JavaScript source (possibly empty if the response had none).
    """
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, Mapping) and isinstance(parsed.get("script"), str):
            return str(parsed["script"]).strip()
    match = _FENCE_RE.search(text)
    if match:
        return match.group(1).strip()
    return stripped


def _format_roster(roster: Sequence[Mapping[str, str]]) -> str:
    lines = []
    for item in roster:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        desc = " ".join(str(item.get("description") or "").split())[:200]
        lines.append(f"  - {name}: {desc}" if desc else f"  - {name}")
    return "\n".join(lines) or "  (no subagents registered; do not call task())"


def _format_error_feedback(errors: Sequence[DraftIssue]) -> str:
    payload = [
        {
            "line": issue["line"],
            "rule": issue["rule"],
            "expected": issue["expected"],
            "source": issue["source"],
            "message": issue["message"],
        }
        for issue in errors
    ]
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str)


def build_workflow_draft_prompt(
    goal: str,
    roster: Sequence[Mapping[str, str]],
    *,
    workflow_name: str | None = None,
    script: str | None = None,
    errors: Sequence[DraftIssue] = (),
) -> tuple[str, str]:
    """Build `(system_prompt, user_prompt)` for initial or rewrite generation.

    Injects the registered subagent roster and primitive signatures. On a
    rewrite round, includes the rejected script and structured errors with
    line number, rule, and expected value.

    Args:
        goal: User's natural-language workflow goal.
        roster: Registered subagent roster (`name` and optional `description`).
        workflow_name: Required workflow file stem when explicitly requested.
        script: Previous rejected script on rewrite rounds.
        errors: Structured issues from the previous static/dry-run gate.

    Returns:
        Pair of system instructions and per-round user prompt.
    """
    primitives = "\n".join(f"  - {sig}" for sig in PRIMITIVE_SIGNATURES)
    allowed_names = sorted({item["name"] for item in roster if item.get("name")})
    system = (
        f"{_DRAFT_SYSTEM_PROMPT}\n"
        f"Primitive signatures:\n{primitives}\n\n"
        f"Registered subagent roster (ONLY these subagentType values are allowed: "
        f"{json.dumps(allowed_names, ensure_ascii=False)}):\n{_format_roster(roster)}"
    )
    name_rule = (
        f"`meta.name` MUST equal `{workflow_name}`."
        if workflow_name
        else "`meta.name` must be a short lowercase kebab/snake-case name matching "
        "`^[a-z0-9][a-z0-9_-]*$` derived from the goal."
    )
    user = f"{name_rule}\n\n<user_goal>\n{goal}\n</user_goal>"
    if script is not None or errors:
        user += (
            f"\n\nThe previous draft FAILED the generation gate. Rewrite the full "
            f"script fixing every listed issue while preserving the goal.\n"
            f"Structured errors (line/rule/expected):\n{_format_error_feedback(errors)}"
        )
        if script is not None:
            user += f"\n\nRejected script:\n```javascript\n{script}\n```"
    return system, user


def _static_issue(exc: Exception, rule: str) -> DraftIssue:
    line = getattr(exc, "line", 1)
    return {
        "rule": str(getattr(exc, "rule", rule)),
        "message": str(exc),
        "line": line if isinstance(line, int) and line > 0 else 1,
        "expected": getattr(exc, "expected", None),
        "source": "static",
    }


def _dry_run_issue(envelope: Mapping[str, Any]) -> DraftIssue:
    raw = envelope.get("error")
    error: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    message = str(error.get("message") or "Workflow dry-run failed.")
    raw_line = error.get("line")
    match = _LINE_RE.search(message)
    if isinstance(raw_line, int) and raw_line > 0:
        line = raw_line
    elif match:
        line = int(match.group(1))
    else:
        line = 1
    rule = error.get("rule") or error.get("type") or "dry_run_error"
    return {
        "rule": str(rule),
        "message": message,
        "line": max(1, line),
        "expected": error.get("expected"),
        "source": "dry_run",
    }


async def validate_and_dry_run_draft(
    script: str,
    *,
    expected_name: str | None,
    allowed_subagents: Sequence[str],
) -> _DraftCheck:
    """Run the static validator and then the dry-run kernel gate on one script.

    No real subagent is dispatched and no model is called by the dry run.

    Args:
        script: Candidate JavaScript source.
        expected_name: Explicit workflow name constraint, if supplied by user.
        allowed_subagents: Registered roster names (an empty list forbids all
            `subagentType` values).

    Returns:
        Named tuple `(meta, envelope, issues)`; `issues` is empty on success.
    """
    from langchain_quickjs import (
        WorkflowValidationError,
        arun_workflow,
        validate_workflow_script,
    )

    try:
        meta = validate_workflow_script(
            script,
            expected_name=expected_name,
            allowed_subagents=list(allowed_subagents),
        )
    except WorkflowValidationError as exc:
        return _DraftCheck(None, None, [_static_issue(exc, "static_validation")])

    if not _valid_store_name(meta["name"]):
        issue: DraftIssue = {
            "rule": "workflow_name_invalid",
            "message": f"meta.name {meta['name']!r} is not a valid .js file stem",
            "line": 1,
            "expected": WORKFLOW_NAME_RULE,
            "source": "static",
        }
        return _DraftCheck(meta, None, [issue])

    envelope = await arun_workflow(
        script,
        None,
        _DRAFT_BUDGET,
        expected_name=expected_name,
        allowed_subagents=list(allowed_subagents),
        dry_run=True,
    )
    if envelope.get("outcome") != "success":
        return _DraftCheck(meta, dict(envelope), [_dry_run_issue(envelope)])
    if envelope.get("task_count") != 0:
        issue: DraftIssue = {
            "rule": "dry_run_dispatched_tasks",
            "message": "dry_run reported non-zero subagent dispatches",
            "line": 1,
            "expected": 0,
            "source": "dry_run",
        }
        return _DraftCheck(meta, dict(envelope), [issue])
    return _DraftCheck(meta, dict(envelope), [])


def _response_text(response: object) -> str:
    content = getattr(response, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence):
        parts = [
            str(block.get("text"))
            for block in content
            if isinstance(block, Mapping) and isinstance(block.get("text"), str)
        ]
        return "".join(parts)
    return str(content)


async def _ainvoke_draft_model(
    model: BaseChatModel,
    system_prompt: str,
    user_prompt: str,
    *,
    settings: Mapping[str, object] | None,
    timeout_seconds: float,
) -> str:
    messages: list[BaseMessage] = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=user_prompt),
    ]
    runnable = model.bind(**dict(settings)) if settings else model
    response = await asyncio.wait_for(
        runnable.ainvoke(messages), timeout=timeout_seconds
    )
    return _response_text(response)


def _dry_run_summary(envelope: Mapping[str, Any]) -> DraftDryRunSummary:
    phases = envelope.get("phases")
    return {
        "phases": [p for p in phases if isinstance(p, str)]
        if isinstance(phases, list)
        else [],
        "task_count": int(envelope.get("task_count") or 0),
        "duration_ms": int(envelope.get("duration_ms") or 0),
    }


async def draft_workflow(
    model: BaseChatModel,
    goal: str,
    *,
    roster: Sequence[Mapping[str, str]],
    workflow_name: str | None = None,
    max_rewrites: int = MAX_DRAFT_REWRITES,
    model_settings: Mapping[str, object] | None = None,
    model_timeout: float = 120.0,
) -> WorkflowDraftResult:
    """Generate a workflow script and run static + dry-run gates with feedback.

    Runs at most `1 + max_rewrites` model generations (initial draft plus up to
    `max_rewrites` rewrite rounds). Returns only `ok=True` when a candidate
    passes static validation and `dry_run=True` execution. Never touches disk.

    Args:
        model: Tool-free chat model used for script generation.
        goal: User's natural-language goal (1..8000 characters).
        roster: Registered subagent roster (`name`/`description`).
        workflow_name: Optional explicit workflow name (`meta.name` must match).
        max_rewrites: Maximum rewrite rounds after the first draft (default 3).
        model_settings: Optional tool-free model settings to bind per call.
        model_timeout: Per-model-call timeout in seconds.

    Returns:
        `WorkflowDraftResult` with final candidate, errors, and attempt counts.

    Raises:
        ValueError: If `goal` or `workflow_name` is invalid or `max_rewrites < 0`.
    """
    clean_goal = goal.strip()
    if not clean_goal or len(clean_goal) > MAX_GOAL_CHARS:
        msg = f"goal must be 1 to {MAX_GOAL_CHARS} characters"
        raise ValueError(msg)
    if workflow_name is not None and not _valid_store_name(workflow_name):
        msg = f"invalid workflow name {workflow_name!r}: expected {WORKFLOW_NAME_RULE}"
        raise ValueError(msg)
    if max_rewrites < 0:
        msg = "max_rewrites must be >= 0"
        raise ValueError(msg)

    allowed = sorted({item["name"] for item in roster if item.get("name")})
    last_script = ""
    last_errors: list[DraftIssue] = []
    last_meta: WorkflowMeta | None = None
    last_envelope: dict[str, Any] | None = None
    total_rounds = max_rewrites + 1
    for round_index in range(total_rounds):
        system_prompt, user_prompt = build_workflow_draft_prompt(
            clean_goal,
            roster,
            workflow_name=workflow_name,
            script=last_script if round_index else None,
            errors=last_errors,
        )
        raw = await _ainvoke_draft_model(
            model,
            system_prompt,
            user_prompt,
            settings=model_settings,
            timeout_seconds=model_timeout,
        )
        last_script = extract_workflow_script(raw)
        if not last_script:
            last_errors = [
                {
                    "rule": "empty_script",
                    "message": "Model response contained no JavaScript script.",
                    "line": 1,
                    "expected": "const meta = { name, phases: [...] }; ... return ...;",
                    "source": "response",
                }
            ]
            continue
        check = await validate_and_dry_run_draft(
            last_script,
            expected_name=workflow_name,
            allowed_subagents=allowed,
        )
        last_meta, last_envelope, last_errors = check
        if not check.issues and check.meta is not None and check.envelope is not None:
            return {
                "ok": True,
                "workflow_name": check.meta["name"],
                "script": last_script,
                "phases": list(check.meta["phases"]),
                "attempts": round_index + 1,
                "rewrites": round_index,
                "errors": [],
                "dry_run": _dry_run_summary(check.envelope),
            }

    fallback_name = workflow_name or (
        last_meta["name"] if last_meta is not None else None
    )
    return {
        "ok": False,
        "workflow_name": fallback_name,
        "script": last_script,
        "phases": list(last_meta["phases"]) if last_meta is not None else [],
        "attempts": total_rounds,
        "rewrites": max_rewrites,
        "errors": last_errors,
        "dry_run": _dry_run_summary(last_envelope) if last_envelope else None,
    }


def format_workflow_draft_summary(result: Mapping[str, object]) -> str:
    """Render a human-readable draft gate report (plain text, no markup).

    Args:
        result: JSON-like dict from `draft_workflow` or the draft HTTP route.

    Returns:
        Multi-line summary suitable for `AppMessage` with markdown disabled.
    """
    name = str(result.get("workflow_name") or "(unnamed)")
    attempts = result.get("attempts")
    attempt_text = str(attempts) if isinstance(attempts, int) else "?"
    if result.get("ok") is True:
        phases = result.get("phases")
        phase_list = (
            ", ".join(str(p) for p in phases) if isinstance(phases, list) else ""
        )
        return "\n".join(
            [
                (
                    f"Draft '{name}' passed static validation and dry-run "
                    f"(0 subagent dispatches, 0 dry-run model cost) in "
                    f"{attempt_text} model attempt(s)."
                ),
                f"Phases: {phase_list}",
                (
                    "Review the script and approve below to save it to "
                    ".deepagents/workflows/; nothing is written before approval."
                ),
            ]
        )
    lines = [
        (
            f"Draft '{name}' did NOT pass the generation gate after "
            f"{attempt_text} model attempt(s). Nothing was written to disk."
        )
    ]
    errors = result.get("errors")
    if isinstance(errors, list):
        lines.extend(
            (
                f"  - line {item.get('line')} rule={item.get('rule')} "
                f"expected={item.get('expected')}: {item.get('message')}"
            )
            for item in errors[:10]
            if isinstance(item, Mapping)
        )
    return "\n".join(lines)
