"""Static `meta` parsing and whitelist validation for dynamic workflow scripts.

Pure functions only: nothing in this module evaluates JavaScript. The parser
extracts a leading `const meta = { ... }` (or `export const meta = { ... }`)
object literal with a small tokenizer and restricted literal reader, then
checks phase declarations, literal subagent types, and a global whitelist.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Never, TypedDict

if TYPE_CHECKING:
    from collections.abc import Collection

_WORKFLOW_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_MAX_WORKFLOW_NAME_LEN = 64

ALLOWED_GLOBALS: frozenset[str] = frozenset(
    {
        "Array",
        "Boolean",
        "Error",
        "Infinity",
        "JSON",
        "Map",
        "Math",
        "NaN",
        "Number",
        "Object",
        "Promise",
        "RangeError",
        "Set",
        "String",
        "TypeError",
        "console",
        "input",
        "isFinite",
        "isNaN",
        "log",
        "meta",
        "parseFloat",
        "parseInt",
        "phase",
        "task",
        "undefined",
    }
)
"""Global names a workflow script may reference without declaring them."""

FORBIDDEN_GLOBALS: frozenset[str] = frozenset(
    {
        "AsyncFunction",
        "Atomics",
        "Bun",
        "Deno",
        "Function",
        "GeneratorFunction",
        "SharedArrayBuffer",
        "WebAssembly",
        "WebSocket",
        "Worker",
        "XMLHttpRequest",
        "__proto__",
        "constructor",
        "eval",
        "fetch",
        "fs",
        "globalThis",
        "import",
        "importScripts",
        "process",
        "prototype",
        "require",
        "tools",
    }
)
"""Identifiers that are never allowed in workflow code (even if locally bound)."""

_JS_KEYWORDS: frozenset[str] = frozenset(
    {
        "as",
        "async",
        "await",
        "break",
        "case",
        "catch",
        "class",
        "const",
        "continue",
        "debugger",
        "default",
        "delete",
        "do",
        "else",
        "export",
        "extends",
        "false",
        "finally",
        "for",
        "from",
        "function",
        "get",
        "if",
        "in",
        "instanceof",
        "let",
        "new",
        "null",
        "of",
        "return",
        "set",
        "static",
        "super",
        "switch",
        "this",
        "throw",
        "true",
        "try",
        "typeof",
        "var",
        "void",
        "while",
        "yield",
    }
)

_BRANCH_KEYWORDS: frozenset[str] = frozenset(
    {"do", "for", "if", "switch", "try", "while"}
)

_DEC3_PUNCT = ("===", "!==", ">>>", "...", "**=", "&&=", "||=", "??=", "<<=", ">>=")
_DEC2_PUNCT = (
    "=>",
    "==",
    "!=",
    "<=",
    ">=",
    "&&",
    "||",
    "??",
    "?.",
    "++",
    "--",
    "+=",
    "-=",
    "*=",
    "/=",
    "%=",
    "**",
    "<<",
    ">>",
    "&=",
    "|=",
    "^=",
)

_REGEX_PREV_VALUES: frozenset[str] = frozenset(
    {
        "(",
        ",",
        "=",
        ":",
        "[",
        "!",
        "&",
        "|",
        "?",
        "{",
        ";",
        "return",
        "=>",
        "&&",
        "||",
        "??",
    }
)
_META_DECL_TOKENS = 4
_PUNCT_OBJ_PREV = ("(", ",", "=", ":", "[", "?", "&&", "||", "??")


class WorkflowMeta(TypedDict, total=False):
    """Validated metadata header of a dynamic workflow script."""

    name: str
    """Script name; must match the `.js` filename when one is supplied."""

    phases: list[str]
    """Ordered, non-empty unique phase titles declared by the workflow."""

    description: str
    """Optional human-readable summary."""


class WorkflowValidationError(ValueError):
    """Raised when a workflow script fails static validation.

    Attributes:
        rule: Short machine-readable rule identifier for structured feedback.
        line: 1-based line number of the offending token (when known).
        column: 1-based column number of the offending token (when known).
        expected: Optional expected value (e.g. allowed phases or subagents).
    """

    def __init__(
        self,
        message: str,
        *,
        rule: str,
        line: int = 1,
        column: int = 1,
        expected: object = None,
    ) -> None:
        super().__init__(message)
        self.rule = rule
        self.line = line
        self.column = column
        self.expected = expected


@dataclass(frozen=True)
class _Token:
    kind: Literal["ident", "string", "number", "punct", "regex"]
    value: Any
    line: int
    col: int
    pos: int


def _raise_token_error(
    message: str, tok: _Token, *, rule: str, expected: object = None
) -> Never:
    msg = f"{message} (rule={rule}, line={tok.line})"
    raise WorkflowValidationError(
        msg, rule=rule, line=tok.line, column=tok.col, expected=expected
    )


class _Lexer:
    """Small JS lexer that skips comments/strings while keeping `${...}` code."""

    def __init__(self, source: str) -> None:
        self.src = source
        self.n = len(source)
        self.i = 0
        self.line = 1
        self.col = 1
        self.tokens: list[_Token] = []

    def run(self, *, stop_on_brace: bool = False) -> list[_Token]:
        """Tokenize until EOF, or through the matching `}` when `stop_on_brace`."""
        depth = 0
        while self.i < self.n:
            if self._lex_non_punct():
                continue
            prev_last = len(self.tokens)
            tok = self._read_punct()
            if tok.value == "{":
                depth += 1
            elif tok.value == "}":
                if depth == 0 and stop_on_brace:
                    del self.tokens[prev_last:]
                    return self.tokens
                depth = max(0, depth - 1)
        return self.tokens

    def _lex_non_punct(self) -> bool:
        ch = self.src[self.i]
        if ch in " \t\r\n":
            self._advance()
        elif self.src.startswith("//", self.i):
            self._skip_line_comment()
        elif self.src.startswith("/*", self.i):
            self._skip_block_comment()
        elif ch in ("'", '"'):
            self._read_string(ch)
        elif ch == "`":
            self._read_template()
        elif ch == "/" and self._is_regex_position():
            self._read_regex()
        elif ch.isdigit() or (
            ch == "." and self.i + 1 < self.n and self.src[self.i + 1].isdigit()
        ):
            self._read_number()
        elif ch.isalpha() or ch in ("_", "$"):
            self._read_ident()
        else:
            return False
        return True

    def _advance(self, count: int = 1) -> None:
        for _ in range(count):
            if self.i < self.n:
                if self.src[self.i] == "\n":
                    self.line += 1
                    self.col = 1
                else:
                    self.col += 1
                self.i += 1

    def _skip_line_comment(self) -> None:
        while self.i < self.n and self.src[self.i] != "\n":
            self._advance()

    def _skip_block_comment(self) -> None:
        end = self.src.find("*/", self.i + 2)
        target = self.n if end == -1 else end + 2
        self._advance(target - self.i)

    def _read_escape(self) -> str:
        self._advance()  # backslash
        if self.i >= self.n:
            return "\\"
        ch = self.src[self.i]
        mapping = {
            "n": "\n",
            "r": "\r",
            "t": "\t",
            "b": "\b",
            "f": "\f",
            "v": "\v",
            "0": "\0",
        }
        if ch in mapping:
            self._advance()
            return mapping[ch]
        if ch == "u" and self.i + 4 < self.n:
            hex_part = self.src[self.i + 1 : self.i + 5]
            if all(c in "0123456789abcdefABCDEF" for c in hex_part):
                self._advance(5)
                return chr(int(hex_part, 16))
        self._advance()
        return ch

    def _read_string(self, quote: str) -> None:
        line, col, pos = self.line, self.col, self.i
        self._advance()
        buf: list[str] = []
        while self.i < self.n and self.src[self.i] != quote:
            if self.src[self.i] == "\n":
                tok = _Token("string", "", line, col, pos)
                _raise_token_error("Unterminated string literal", tok, rule="syntax")
            if self.src[self.i] == "\\":
                buf.append(self._read_escape())
            else:
                buf.append(self.src[self.i])
                self._advance()
        if self.i >= self.n:
            tok = _Token("string", "", line, col, pos)
            _raise_token_error("Unterminated string literal", tok, rule="syntax")
        self._advance()
        self.tokens.append(_Token("string", "".join(buf), line, col, pos))

    def _read_template(self) -> None:
        line, col, pos = self.line, self.col, self.i
        self._advance()
        literal_parts: list[str] = []
        has_expr = False
        while self.i < self.n:
            ch = self.src[self.i]
            if ch == "`":
                self._advance()
                if not has_expr:
                    self.tokens.append(
                        _Token("string", "".join(literal_parts), line, col, pos)
                    )
                return
            if ch == "\\":
                literal_parts.append(self._read_escape())
                continue
            if ch == "$" and self.i + 1 < self.n and self.src[self.i + 1] == "{":
                has_expr = True
                self._advance(2)
                self.run(stop_on_brace=True)
                continue
            literal_parts.append(ch)
            self._advance()
        tok = _Token("string", "", line, col, pos)
        _raise_token_error("Unterminated template literal", tok, rule="syntax")

    def _is_regex_position(self) -> bool:
        if not self.tokens:
            return True
        prev = self.tokens[-1]
        return (prev.kind == "punct" and prev.value in _REGEX_PREV_VALUES) or (
            prev.kind == "ident" and prev.value in _REGEX_PREV_VALUES
        )

    def _read_regex(self) -> None:
        line, col, pos = self.line, self.col, self.i
        self._advance()
        in_class = False
        while self.i < self.n and self.src[self.i] != "\n":
            ch = self.src[self.i]
            if ch == "\\":
                self._advance(2)
                continue
            if ch == "[":
                in_class = True
            elif ch == "]":
                in_class = False
            elif ch == "/" and not in_class:
                self._advance()
                while self.i < self.n and self.src[self.i].isalpha():
                    self._advance()
                self.tokens.append(_Token("regex", "", line, col, pos))
                return
            self._advance()

    def _read_number(self) -> None:
        line, col, pos = self.line, self.col, self.i
        start = self.i
        self._advance()
        while self.i < self.n:
            ch = self.src[self.i]
            if (
                ch.isalnum()
                or ch in ("_", ".")
                or (ch in ("+", "-") and self.src[self.i - 1] in ("e", "E"))
            ):
                self._advance()
            else:
                break
        self.tokens.append(_Token("number", self.src[start : self.i], line, col, pos))

    def _read_ident(self) -> None:
        line, col, pos = self.line, self.col, self.i
        start = self.i
        while self.i < self.n and (
            self.src[self.i].isalnum() or self.src[self.i] in ("_", "$")
        ):
            self._advance()
        self.tokens.append(_Token("ident", self.src[start : self.i], line, col, pos))

    def _read_punct(self) -> _Token:
        line, col, pos = self.line, self.col, self.i
        for table in (_DEC3_PUNCT, _DEC2_PUNCT):
            for cand in table:
                if self.src.startswith(cand, self.i):
                    self._advance(len(cand))
                    tok = _Token("punct", cand, line, col, pos)
                    self.tokens.append(tok)
                    return tok
        ch = self.src[self.i]
        self._advance()
        tok = _Token("punct", ch, line, col, pos)
        self.tokens.append(tok)
        return tok


class _LiteralParser:
    """Parse JSON5-like literal values from tokens without executing code."""

    def __init__(self, tokens: list[_Token], index: int) -> None:
        self.tokens = tokens
        self.i = index

    def _peek(self) -> _Token:
        if self.i >= len(self.tokens):
            tok = self.tokens[-1] if self.tokens else _Token("punct", "EOF", 1, 1, 0)
            _raise_token_error(
                "Unexpected end of meta literal", tok, rule="meta_literal"
            )
        return self.tokens[self.i]

    def _expect_punct(self, value: str) -> None:
        tok = self._peek()
        if tok.kind != "punct" or tok.value != value:
            _raise_token_error(
                f"Expected '{value}' in meta literal, got {tok.value!r}",
                tok,
                rule="meta_literal",
                expected=value,
            )
        self.i += 1

    def parse_value(self) -> Any:
        tok = self._peek()
        if tok.kind == "string":
            self.i += 1
            return tok.value
        if tok.kind == "number":
            self.i += 1
            return _parse_number_literal(tok)
        if tok.kind == "ident" and tok.value in ("true", "false", "null"):
            self.i += 1
            return {"true": True, "false": False, "null": None}[tok.value]
        if tok.kind == "punct" and tok.value == "{":
            return self._parse_object()
        if tok.kind == "punct" and tok.value == "[":
            return self._parse_array()
        _raise_token_error(
            f"Meta must contain only literal values, found {tok.value!r}",
            tok,
            rule="meta_literal",
        )

    def _parse_object(self) -> dict[str, Any]:
        self._expect_punct("{")
        obj: dict[str, Any] = {}
        while True:
            tok = self._peek()
            if tok.kind == "punct" and tok.value == "}":
                self.i += 1
                return obj
            key = self._parse_key()
            self._expect_punct(":")
            obj[key] = self.parse_value()
            sep = self._peek()
            if sep.kind == "punct" and sep.value == ",":
                self.i += 1
                continue
            if sep.kind == "punct" and sep.value == "}":
                continue
            _raise_token_error(
                f"Expected ',' or '}}' in meta object, got {sep.value!r}",
                sep,
                rule="meta_literal",
            )

    def _parse_key(self) -> str:
        tok = self._peek()
        if tok.kind in ("string", "ident"):
            self.i += 1
            return str(tok.value)
        if tok.kind == "number":
            self.i += 1
            return str(_parse_number_literal(tok))
        _raise_token_error(
            f"Invalid meta object key {tok.value!r}", tok, rule="meta_literal"
        )

    def _parse_array(self) -> list[Any]:
        self._expect_punct("[")
        items: list[Any] = []
        while True:
            tok = self._peek()
            if tok.kind == "punct" and tok.value == "]":
                self.i += 1
                return items
            items.append(self.parse_value())
            sep = self._peek()
            if sep.kind == "punct" and sep.value == ",":
                self.i += 1
                continue
            if sep.kind == "punct" and sep.value == "]":
                continue
            _raise_token_error(
                f"Expected ',' or ']' in meta array, got {sep.value!r}",
                sep,
                rule="meta_literal",
            )


def _parse_number_literal(tok: _Token) -> int | float:
    text = str(tok.value).replace("_", "")
    try:
        if text.lower().startswith(("0x", "0o", "0b")):
            return int(text, 0)
        return int(text)
    except ValueError:
        try:
            return float(text)
        except ValueError:
            _raise_token_error(
                f"Invalid numeric literal {tok.value!r}", tok, rule="meta_literal"
            )


def _find_meta_decl(tokens: list[_Token]) -> tuple[int, int]:
    """Return `(literal_start_index, after_literal_index)` for `const meta = {...}`."""
    i = 0
    if i < len(tokens) and tokens[i].kind == "ident" and tokens[i].value == "export":
        i += 1
    head = tokens[i : i + 4]
    expected_vals = ("const", "meta", "=", "{")
    if len(head) < _META_DECL_TOKENS or tuple(t.value for t in head) != expected_vals:
        first = tokens[0] if tokens else _Token("punct", "EOF", 1, 1, 0)
        _raise_token_error(
            "Workflow script must start with `const meta = { name, phases }`",
            first,
            rule="meta_missing",
            expected="const meta = { name: string, phases: string[] }",
        )
    brace_idx = i + 3
    parser = _LiteralParser(tokens, brace_idx)
    parser.parse_value()
    after = parser.i
    if after < len(tokens) and tokens[after].value == ";":
        after += 1
    return brace_idx, after


def _validate_meta_fields(
    raw: dict[str, Any], expected_name: str | None
) -> WorkflowMeta:
    name = raw.get("name")
    name_tok = _Token("punct", "meta", 1, 1, 0)
    if not isinstance(name, str) or not name.strip():
        msg = "meta.name must be a non-empty string (rule=meta_name, line=1)"
        raise WorkflowValidationError(msg, rule="meta_name")
    if len(name) > _MAX_WORKFLOW_NAME_LEN or not _WORKFLOW_NAME_RE.match(name):
        _raise_token_error(
            f"meta.name must match {_WORKFLOW_NAME_RE.pattern} "
            f"(max {_MAX_WORKFLOW_NAME_LEN} chars)",
            name_tok,
            rule="meta_name",
        )
    if expected_name is not None and name != expected_name:
        _raise_token_error(
            f"meta.name {name!r} does not match expected filename {expected_name!r}",
            name_tok,
            rule="meta_name_mismatch",
            expected=expected_name,
        )
    phases = raw.get("phases")
    if (
        not isinstance(phases, list)
        or not phases
        or not all(isinstance(p, str) and p.strip() for p in phases)
    ):
        _raise_token_error(
            "meta.phases must be a non-empty array of non-empty strings",
            name_tok,
            rule="meta_phases",
        )
    if len(set(phases)) != len(phases):
        _raise_token_error(
            "meta.phases must not contain duplicate phase titles",
            name_tok,
            rule="duplicate_phase",
        )
    desc = raw.get("description")
    if desc is not None and not isinstance(desc, str):
        _raise_token_error(
            "meta.description must be a string when provided",
            name_tok,
            rule="meta_description",
        )
    typed_phases = [str(p) for p in phases]
    meta_out: WorkflowMeta = {"name": name, "phases": typed_phases}
    if isinstance(desc, str):
        meta_out["description"] = desc
    return meta_out


def parse_workflow_meta(
    script: str, *, expected_name: str | None = None
) -> WorkflowMeta:
    """Statically parse and validate the `meta` header of a workflow script.

    Args:
        script: Full JavaScript source starting with `const meta = {...}`.
        expected_name: Expected filename stem; when given, `meta.name` must
            equal it.

    Returns:
        Validated `WorkflowMeta` with `name` and deduplicated-checked `phases`.

    Raises:
        WorkflowValidationError: If `meta` is missing, non-literal, or invalid.
    """
    if not isinstance(script, str) or not script.strip():
        msg = "Workflow script must be a non-empty string (rule=meta_missing, line=1)"
        raise WorkflowValidationError(msg, rule="meta_missing")
    tokens = _Lexer(script).run()
    # _parse_value raises Never on non-literal input
    brace_idx, _ = _find_meta_decl(tokens)
    parser = _LiteralParser(tokens, brace_idx)
    raw = parser.parse_value()
    if not isinstance(raw, dict):
        first = tokens[brace_idx]
        _raise_token_error(
            "meta declaration must be an object literal", first, rule="meta_literal"
        )
    return _validate_meta_fields(raw, expected_name)


def _match_index(tokens: list[_Token], open_idx: int) -> int:
    pairs = {"(": ")", "[": "]", "{": "}"}
    open_ch = tokens[open_idx].value
    close_ch = pairs[open_ch]
    depth = 0
    for j in range(open_idx, len(tokens)):
        v = tokens[j].value
        if v == open_ch and tokens[j].kind == "punct":
            depth += 1
        elif v == close_ch and tokens[j].kind == "punct":
            depth -= 1
            if depth == 0:
                return j
    _raise_token_error(
        f"Unmatched '{open_ch}' in script", tokens[open_idx], rule="syntax"
    )


def _split_top_level(tokens: list[_Token], sep: str = ",") -> list[list[_Token]]:
    parts: list[list[_Token]] = [[]]
    depths = {"(": 0, "[": 0, "{": 0}
    close_map = {")": "(", "]": "[", "}": "{"}
    for t in tokens:
        if t.kind == "punct":
            if t.value in depths:
                depths[t.value] += 1
            elif t.value in close_map:
                depths[close_map[t.value]] = max(0, depths[close_map[t.value]] - 1)
            elif t.value == sep and not any(depths.values()):
                parts.append([])
                continue
        parts[-1].append(t)
    return parts


def _pattern_names(tokens: list[_Token]) -> set[str]:
    """Collect binding identifiers from a JS binding pattern or pattern list."""
    if not tokens:
        return set()
    first = tokens[0]
    if first.kind == "punct" and first.value in ("{", "["):
        close = _match_index(tokens, 0)
        if close == len(tokens) - 1:
            return _pattern_names_list(tokens[1:-1])
    return _pattern_names_list(tokens)


def _pattern_names_list(tokens: list[_Token]) -> set[str]:
    names: set[str] = set()
    for part in _split_top_level(tokens):
        if not part:
            continue
        if part[0].value == "...":
            names |= _pattern_names(part[1:])
            continue
        eq_idx = next(
            (idx for idx, t in enumerate(part) if t.kind == "punct" and t.value == "="),
            len(part),
        )
        lhs = part[:eq_idx]
        colon_idx = next(
            (idx for idx, t in enumerate(lhs) if t.kind == "punct" and t.value == ":"),
            None,
        )
        if colon_idx is not None:
            names |= _pattern_names(lhs[colon_idx + 1 :])
        else:
            names |= (
                _pattern_names(lhs)
                if lhs[0].value in ("{", "[")
                else {t.value for t in lhs if t.kind == "ident"}
            )
    return names


def _scan_declarators(tokens: list[_Token], start: int) -> set[str]:
    names: set[str] = set()
    i = start
    n = len(tokens)
    while i < n:
        # Collect binding pattern up to top-level '=' or ',' or ';'
        j = i
        depth = 0
        while j < n:
            t = tokens[j]
            if t.kind == "punct":
                if t.value in ("(", "[", "{"):
                    depth += 1
                elif t.value in (")", "]", "}"):
                    depth -= 1
                    if depth < 0:
                        break
                elif depth == 0 and t.value in ("=", ",", ";"):
                    break
            j += 1
        names |= _pattern_names(tokens[i:j])
        if j < n and tokens[j].kind == "punct" and tokens[j].value == ",":
            i = j + 1
            continue
        break
    return names


def _param_list_names(tokens: list[_Token], open_idx: int) -> set[str]:
    close = _match_index(tokens, open_idx)
    names: set[str] = set()
    for param in _split_top_level(tokens[open_idx + 1 : close]):
        names |= _pattern_names(param)
    return names


def _function_decl_names(tokens: list[_Token], i: int) -> set[str]:
    n = len(tokens)
    names: set[str] = set()
    j = i + 1
    if j < n and tokens[j].value == "*":
        j += 1
    if j < n and tokens[j].kind == "ident":
        names.add(str(tokens[j].value))
        j += 1
    if j < n and tokens[j].value == "(":
        names |= _param_list_names(tokens, j)
    return names


def _declared_at(tokens: list[_Token], i: int) -> set[str]:
    t = tokens[i]
    n = len(tokens)
    if t.kind == "punct" and t.value == "(":
        close = _match_index(tokens, i)
        if close + 1 < n and tokens[close + 1].value == "=>":
            return _param_list_names(tokens, i)
        return set()
    if t.kind != "ident":
        return set()
    if t.value in ("const", "let", "var"):
        return _scan_declarators(tokens, i + 1)
    if t.value == "function":
        return _function_decl_names(tokens, i)
    if t.value == "catch" and i + 1 < n and tokens[i + 1].value == "(":
        return _param_list_names(tokens, i + 1)
    if i + 1 < n and tokens[i + 1].value == "=>" and t.value not in _JS_KEYWORDS:
        return {str(t.value)}
    return set()


def _collect_declared(tokens: list[_Token]) -> set[str]:
    """Over-approximate locally declared names (never rejects valid locals)."""
    declared = {"meta"}
    for i in range(len(tokens)):
        declared |= _declared_at(tokens, i)
    return declared


@dataclass
class _ContextFrame:
    kind: Literal["object", "block", "paren", "bracket"]
    ternary: int = 0


def _looks_like_object(prev: _Token | None) -> bool:
    if prev is None:
        return False
    if prev.kind == "punct" and prev.value in _PUNCT_OBJ_PREV:
        return True
    return prev.kind == "ident" and prev.value in (
        "return",
        "case",
        "const",
        "let",
        "var",
    )


def _update_stack(stack: list[_ContextFrame], t: _Token, prev: _Token | None) -> None:
    if t.kind != "punct":
        return
    if t.value in ("{", "(", "["):
        kind: Literal["object", "block", "paren", "bracket"]
        if t.value == "{":
            kind = "object" if _looks_like_object(prev) else "block"
        elif t.value == "(":
            kind = "paren"
        else:
            kind = "bracket"
        stack.append(_ContextFrame(kind))
    elif t.value in ("}", ")", "]"):
        if stack:
            stack.pop()
    elif t.value == "?" and stack:
        stack[-1].ternary += 1
    elif t.value == ":" and stack and stack[-1].ternary > 0:
        stack[-1].ternary -= 1


def _is_non_reference(
    t: _Token,
    prev: _Token | None,
    nxt: _Token | None,
    stack: list[_ContextFrame],
) -> bool:
    if t.kind != "ident" or t.value in _JS_KEYWORDS:
        return True
    if prev is not None and prev.kind == "punct" and prev.value in (".", "?."):
        return True
    top_kind = stack[-1].kind if stack else "block"
    top_ternary = stack[-1].ternary if stack else 0
    is_obj_key = (
        top_kind == "object"
        and prev is not None
        and prev.value in ("{", ",")
        and nxt is not None
        and nxt.value in (":", "(")
        and top_ternary == 0
    )
    is_label = (
        nxt is not None
        and nxt.value == ":"
        and prev is not None
        and prev.value in ("{", "}", ";")
        and top_kind == "block"
    )
    return is_obj_key or is_label


def _reference_idents(tokens: list[_Token]) -> list[tuple[int, str]]:
    """Yield `(index, name)` for identifier tokens that reference variables."""
    refs: list[tuple[int, str]] = []
    stack: list[_ContextFrame] = []
    prev: _Token | None = None
    n = len(tokens)
    for i, t in enumerate(tokens):
        nxt = tokens[i + 1] if i + 1 < n else None
        _update_stack(stack, t, prev)
        if not _is_non_reference(t, prev, nxt, stack):
            refs.append((i, str(t.value)))
        prev = t
    return refs


def _check_globals(tokens: list[_Token]) -> None:
    declared = _collect_declared(tokens)
    for i, name in _reference_idents(tokens):
        tok = tokens[i]
        if name.startswith("__") or name in FORBIDDEN_GLOBALS:
            _raise_token_error(
                f"Forbidden identifier '{name}' is not allowed in workflow scripts",
                tok,
                rule="forbidden_global",
                expected=sorted(ALLOWED_GLOBALS),
            )
        if name not in ALLOWED_GLOBALS and name not in declared:
            _raise_token_error(
                f"Identifier '{name}' is neither declared nor in the "
                "workflow global whitelist",
                tok,
                rule="global_whitelist",
                expected=sorted(ALLOWED_GLOBALS),
            )


def _check_meta_immutable(tokens: list[_Token]) -> None:
    for i, t in enumerate(tokens):
        if t.kind != "ident" or t.value != "meta":
            continue
        prev = tokens[i - 1] if i > 0 else None
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if prev is not None and prev.value in (".", "?.") and prev.kind == "punct":
            continue
        if prev is not None and prev.value in ("const", "let", "var"):
            _raise_token_error(
                "meta cannot be redeclared after the header",
                t,
                rule="meta_immutable",
            )
        if nxt is not None and nxt.kind == "punct" and nxt.value == "=":
            _raise_token_error("meta cannot be reassigned", t, rule="meta_immutable")


def _check_phase_calls(tokens: list[_Token], phases: list[str]) -> None:
    phase_indices: list[tuple[int, _Token]] = []
    has_branch = any(t.kind == "ident" and t.value in _BRANCH_KEYWORDS for t in tokens)
    for i, t in enumerate(tokens):
        if t.kind != "ident" or t.value != "phase":
            continue
        prev = tokens[i - 1] if i > 0 else None
        if prev is not None and prev.kind == "punct" and prev.value in (".", "?."):
            continue
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if nxt is None or nxt.value != "(":
            continue
        arg = tokens[i + 2] if i + 2 < len(tokens) else None
        if arg is None or arg.kind != "string":
            continue
        if arg.value not in phases:
            _raise_token_error(
                f"phase({arg.value!r}) is not declared in meta.phases",
                arg,
                rule="phase_undeclared",
                expected=list(phases),
            )
        phase_indices.append((phases.index(arg.value), arg))
    if has_branch:
        return
    highest = -1
    for idx, tok in phase_indices:
        if idx < highest:
            _raise_token_error(
                f"phase({tok.value!r}) goes backward from declared phase "
                f"index {highest} to {idx}",
                tok,
                rule="phase_order",
                expected=list(phases),
            )
        highest = max(highest, idx)


def _subagent_literal_entries(tokens: list[_Token]) -> list[_Token]:
    """Return string literal tokens for unqualified `subagentType:` keys."""
    found: list[_Token] = []
    for i, tok in enumerate(tokens):
        if tok.kind != "ident" or tok.value != "subagentType":
            continue
        prev = tokens[i - 1] if i > 0 else None
        if prev is not None and prev.kind == "punct" and prev.value in (".", "?."):
            continue
        colon = tokens[i + 1] if i + 1 < len(tokens) else None
        val = tokens[i + 2] if i + 2 < len(tokens) else None
        if (
            colon is not None
            and colon.value == ":"
            and val is not None
            and val.kind == "string"
        ):
            found.append(val)
    return found


def _check_subagent_literals(
    tokens: list[_Token], allowed_subagents: Collection[str] | None
) -> None:
    if allowed_subagents is None:
        return
    allowed = set(allowed_subagents)
    for val in _subagent_literal_entries(tokens):
        if val.value not in allowed:
            _raise_token_error(
                f"subagentType {val.value!r} is not in the allowed subagent roster",
                val,
                rule="unregistered_subagent",
                expected=sorted(allowed),
            )


def extract_workflow_subagent_types(script: str) -> list[str]:
    """Extract literal `subagentType` names referenced by a workflow script.

    Uses the static tokenizer only (never executes JavaScript), so strings and
    comments mentioning `subagentType` are ignored. Useful for pre-run approval
    summaries and prompt roster previews.

    Args:
        script: JavaScript source starting with `const meta = {...}`.

    Returns:
        Unique literal subagent type names in first-appearance order.

    Raises:
        WorkflowValidationError: If `meta` itself cannot be parsed.
    """
    tokens = _Lexer(script).run()
    _, after_meta = _find_meta_decl(tokens)
    names: list[str] = []
    for val in _subagent_literal_entries(tokens[after_meta:]):
        if val.value not in names:
            names.append(val.value)
    return names


def validate_workflow_script(
    script: str,
    *,
    expected_name: str | None = None,
    allowed_subagents: Collection[str] | None = None,
) -> WorkflowMeta:
    """Statically validate a workflow script's meta, phases, and global whitelist.

    Args:
        script: JavaScript source starting with `const meta = {...}`.
        expected_name: Expected filename stem; when given, `meta.name` must
            equal it.
        allowed_subagents: Optional roster of allowed `subagentType` names.
            Literal `subagentType` values outside the roster are rejected.

    Returns:
        The validated `WorkflowMeta`.

    Raises:
        WorkflowValidationError: On meta errors, undeclared or out-of-order
            literal `phase()` titles, literal unregistered `subagentType`, or
            forbidden/non-whitelisted globals (`fs`, `tools`, `eval`, etc.).
    """
    meta = parse_workflow_meta(script, expected_name=expected_name)
    tokens = _Lexer(script).run()
    _, after_meta = _find_meta_decl(tokens)
    body_tokens = tokens[after_meta:]
    _check_meta_immutable(body_tokens)
    _check_phase_calls(body_tokens, meta["phases"])
    _check_subagent_literals(body_tokens, allowed_subagents)
    _check_globals(body_tokens)
    return meta
