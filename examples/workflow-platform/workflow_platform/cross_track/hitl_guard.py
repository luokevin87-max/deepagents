"""Two-layer serial `task()` guard for scripts using `interrupt_on` HITL subagents.

Day-0 ticket 03 section 6 fallback: concurrent `task()` dispatches that interrupt
inside a nested subagent do not interleave HITL resumes safely.

Layer 1 (UX filter at registration/launch and tool envelope entry):
`concurrent_hitl_issue` statically rejects obvious concurrent/non-direct task
patterns so callers get an early 400 with `concurrent_hitl_task_unsupported` and
three fallback options. It uses a small JS lexical state machine (`_blank_js_noncode`)
that blanks string/regex/comment text, preserves `${...}` template interpolation
code recursively, and ignores `.task` / `function task` tokens.

Layer 2 (hard runtime safety boundary): `runner_graph._execute_envelope` forces
`max_subagent_concurrency=1` whenever the run's effective allowed roster
intersects `hitl_subagent_types`. Combined with the QuickJS kernel's sticky
`_wf_fatal` on `GraphBubbleUp` (subsequent queued dispatches re-raise the fatal
interrupt before entering any subagent) and subgraph checkpoint replay on
resume, subagents never dispatch concurrently regardless of JS syntax.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

from langchain_quickjs import extract_workflow_subagent_types

_TASK_IDENT_RE = re.compile(r"\btask\b")
_TASK_CALL_RE = re.compile(r"\btask\s*\(")
_PROMISE_CONC_RE = re.compile(r"\bPromise\s*\.\s*(?:all|race|allSettled)\s*\(")
_MAP_CALL_RE = re.compile(r"\.\s*map\s*\(")
_SUBAGENT_TYPE_KEY_RE = re.compile(r"\bsubagentType\s*:\s*")
_AWAIT_PREFIX_RE = re.compile(r"\bawait\s*$")
_FUNC_PREFIX_RE = re.compile(r"\bfunction\s*$")
_WORD_TAIL_RE = re.compile(r"([A-Za-z_$][\w$]*)$")
_CONC_NAME = "concurrent_hitl_task_unsupported"
_REGEX_PRECEDING_CHARS = frozenset("=(,:![&|?{;")


def _blank_spaces(out: list[str], text: str) -> None:
    out.extend("\n" if ch == "\n" else " " for ch in text)


def _skip_quoted(script: str, start: int, quote: str, out: list[str]) -> int:
    """Blank a `'...'` or `"..."` literal, keeping delimiters and newline sanity."""
    n = len(script)
    out.append(quote)
    i = start + 1
    while i < n:
        ch = script[i]
        if ch == "\\":
            if i + 1 < n:
                if script[i + 1] == "\n":
                    out.extend(" \n")
                else:
                    out.extend("  ")
                i += 2
            else:
                out.append(" ")
                i += 1
            continue
        if ch == quote:
            out.append(ch)
            return i + 1
        if ch == "\n":
            # Unterminated single/double string cannot span raw newlines; do not swallow following code.
            out.append("\n")
            return i + 1
        out.append(" ")
        i += 1
    return i


def _regex_context_ok(out: list[str]) -> bool:
    """Return True when a `/` at the end of `out` starts a regex literal."""
    i = len(out) - 1
    while i >= 0 and out[i].isspace():
        i -= 1
    if i < 0:
        return True
    token = out[i]
    if token in _REGEX_PRECEDING_CHARS:
        return True
    tail = "".join(out[max(0, i - 12) : i + 1])
    match = _WORD_TAIL_RE.search(tail)
    return bool(match and match.group(1) == "return")


def _skip_regex_literal(script: str, start: int, out: list[str]) -> int:
    """Blank a `/.../flags` regex literal including character classes."""
    n = len(script)
    i = start + 1
    in_class = False
    out.append(" ")
    while i < n:
        ch = script[i]
        if ch == "\\" and i + 1 < n:
            _blank_spaces(out, script[i : i + 2])
            i += 2
            continue
        if ch == "[":
            in_class = True
        elif ch == "]":
            in_class = False
        elif ch == "/" and not in_class:
            out.append(" ")
            i += 1
            while i < n and script[i].isalpha():
                out.append(" ")
                i += 1
            return i
        elif ch == "\n":
            # Unterminated regex cannot cross newline; bail out without eating later code.
            out.append("\n")
            return i + 1
        out.append(" ")
        i += 1
    return i


def _skip_template(script: str, start: int, out: list[str]) -> int:
    """Blank template text while preserving `${...}` interpolation JS code."""
    n = len(script)
    out.append("`")
    i = start + 1
    while i < n:
        ch = script[i]
        if ch == "\\" and i + 1 < n:
            _blank_spaces(out, script[i : i + 2])
            i += 2
            continue
        if ch == "`":
            out.append("`")
            return i + 1
        if ch == "$" and i + 1 < n and script[i + 1] == "{":
            out.append("${")
            i = _scan_code(script, i + 2, out, stop_at_brace=True)
            continue
        out.append("\n" if ch == "\n" else " ")
        i += 1
    return i


def _skip_block_comment(script: str, start: int, out: list[str]) -> int:
    """Blank a `/* ... */` block comment preserving newlines."""
    n = len(script)
    i = start + 2
    out.extend("  ")
    while i < n and not (script[i] == "*" and i + 1 < n and script[i + 1] == "/"):
        out.append("\n" if script[i] == "\n" else " ")
        i += 1
    if i < n:
        out.extend("  ")
        i += 2
    return i


def _skip_line_comment(script: str, start: int, out: list[str]) -> int:
    """Blank a `// ...` line comment up to (not including) its newline."""
    n = len(script)
    i = start
    while i < n and script[i] != "\n":
        out.append(" ")
        i += 1
    return i


def _scan_code(script: str, start: int, out: list[str], *, stop_at_brace: bool) -> int:
    """Lex JS code into `out`; when `stop_at_brace` stop after matching `}`."""
    n = len(script)
    i = start
    depth = 0
    while i < n:
        ch = script[i]
        nxt = script[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            i = _skip_line_comment(script, i, out)
        elif ch == "/" and nxt == "*":
            i = _skip_block_comment(script, i, out)
        elif ch in ("'", '"'):
            i = _skip_quoted(script, i, ch, out)
        elif ch == "`":
            i = _skip_template(script, i, out)
        elif ch == "/" and _regex_context_ok(out):
            i = _skip_regex_literal(script, i, out)
        elif ch == "{":
            depth += 1
            out.append(ch)
            i += 1
        elif ch == "}" and depth == 0 and stop_at_brace:
            out.append("}")
            return i + 1
        else:
            if ch == "}":
                depth = max(0, depth - 1)
            out.append(ch)
            i += 1
    return i


def _blank_js_noncode(script: str) -> str:
    """Return `script` with strings/regexes/comments blanked and `${}` code kept."""
    out: list[str] = []
    _scan_code(script, 0, out, stop_at_brace=False)
    return "".join(out)


def _call_inner(cleaned: str, open_paren_idx: int) -> str:
    """Extract balanced parenthesized arguments from stripped JS source."""
    depth = 0
    for pos in range(open_paren_idx, len(cleaned)):
        ch = cleaned[pos]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return cleaned[open_paren_idx + 1 : pos]
    return cleaned[open_paren_idx + 1 :]


def _is_real_task_ident(cleaned: str, start: int, end: int) -> bool:
    """Exclude `.task` property access, `function task` declarations, object keys."""
    before = cleaned[:start].rstrip()
    if before.endswith(".") or _FUNC_PREFIX_RE.search(before):
        return False
    after = cleaned[end:].lstrip()
    return not after.startswith(":")


def _has_dynamic_subagent_type(cleaned: str) -> bool:
    """Return True when any `subagentType:` value is not a quoted string literal."""
    for match in _SUBAGENT_TYPE_KEY_RE.finditer(cleaned):
        rest = cleaned[match.end() :].lstrip()
        if not rest or rest[0] not in ("'", '"'):
            return True
    return False


def _concurrency_container_issue(cleaned: str) -> str | None:
    """Detect `task` references inside Promise.all/race/allSettled or `.map(...)`."""
    for pattern, label in (
        (_PROMISE_CONC_RE, "Promise.all/Promise.race/Promise.allSettled 中包含 task() 并发子代理派发"),
        (_MAP_CALL_RE, ".map() 回调中包含 task() 子代理派发 (map 会并发发起 Promise)"),
    ):
        for match in pattern.finditer(cleaned):
            open_idx = cleaned.index("(", match.start(), match.end())
            if _TASK_IDENT_RE.search(_call_inner(cleaned, open_idx)):
                return label
    return None


def concurrent_hitl_issue(script: str, hitl_subagent_types: Sequence[str]) -> str | None:
    """Return a human-readable concurrency issue for HITL scripts, or None when serial.

    Exempts scripts whose literal `subagentType` set is non-empty and disjoint
    from `hitl_subagent_types` AND that have no dynamic/non-literal `subagentType`
    values. All other scripts with `task` references must use direct serial
    `await task(...)` outside `Promise.all/race/allSettled` and `.map(...)`.
    """
    if not script or not hitl_subagent_types:
        return None
    cleaned = _blank_js_noncode(script)
    idents = [m for m in _TASK_IDENT_RE.finditer(cleaned) if _is_real_task_ident(cleaned, m.start(), m.end())]
    if not idents:
        return None
    try:
        literals = set(extract_workflow_subagent_types(script))
    except Exception:  # noqa: BLE001 - static meta validation reports its own error separately
        literals = set()
    if literals and not (literals & set(hitl_subagent_types)) and not _has_dynamic_subagent_type(cleaned):
        return None

    container_issue = _concurrency_container_issue(cleaned)
    if container_issue:
        return container_issue
    for match in idents:
        after = cleaned[match.end() :].lstrip()
        before = cleaned[: match.start()].rstrip()
        if not (after.startswith("(") and _AWAIT_PREFIX_RE.search(before)):
            return "存在裸 `task` 标识符引用或非直接 `await task(...)` 调用 (别名/可选调用/插值/未 await 派发均不支持)"
    return None


def serial_hitl_error_message(detail: str) -> str:
    """Build the fail-closed rejection message including code and fallback guidance."""
    return (
        f"{_CONC_NAME}: HITL (interrupt_on) 子代理脚本不支持并发 task() 冒泡: {detail}. "
        "回退方案: 1) 改为串行直接 `await task(...)` 顺序派发; "
        "2) 使用启动前 phases 与子代理名册一次批准 (运行期零中断); "
        "3) 将敏感写操作放到固定流程审批节点, 子代理只保留只读/幂等工具."
    )


__all__ = ["concurrent_hitl_issue", "serial_hitl_error_message"]
