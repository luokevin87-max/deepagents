"""Unit tests for MemoryMiddleware budget, indexed injection, and compact prompt."""

from __future__ import annotations

import inspect
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from deepagents.backends.filesystem import FilesystemBackend
from deepagents.backends.state import StateBackend
from deepagents.graph import create_deep_agent
from deepagents.middleware.memory import (
    DEFAULT_MAX_MEMORY_BYTES,
    DEFAULT_MAX_MEMORY_LINES,
    LEGACY_MEMORY_SYSTEM_PROMPT,
    MEMORY_SYSTEM_PROMPT,
    MemoryMiddleware,
)
from tests.unit_tests.chat_model import GenericFakeChatModel

if TYPE_CHECKING:
    from pathlib import Path

    from langchain_core.callbacks import CallbackManagerForLLMRun

_HEADING_ENTRY_RE = re.compile(r"^ {2}L(\d+): (.+)$")
_FILE_LINE_RE = re.compile(r"^File: (.+) \((\d+) lines, (\d+) bytes\)$")
_PROXY_TOKEN_RE = re.compile(r"\w+|[^\w\s]")


@dataclass(frozen=True)
class FactSpec:
    """One fact placed inside a specific section of a large memory fixture."""

    path: str
    heading: str
    answer: str


def _proxy_token_count(text: str) -> int:
    """Deterministic network-free token proxy (words plus punctuation tokens)."""
    return len(_PROXY_TOKEN_RE.findall(text))


def _body_from_formatted(formatted: str) -> str:
    start = formatted.index("<agent_memory>") + len("<agent_memory>\n")
    end = formatted.index("\n</agent_memory>")
    return formatted[start:end]


def _format_body(middleware: MemoryMiddleware, contents: dict[str, str]) -> str:
    return _body_from_formatted(middleware._format_agent_memory(contents, "<agent_memory>\n{agent_memory}\n</agent_memory>"))


def _parse_index(body: str) -> dict[str, tuple[str, int]]:
    """Parse `L<line>: <heading>` entries grouped under their preceding `File:` line."""
    index: dict[str, tuple[str, int]] = {}
    current_path: str | None = None
    for line in body.splitlines():
        file_match = _FILE_LINE_RE.match(line)
        if file_match:
            current_path = file_match.group(1)
            continue
        heading_match = _HEADING_ENTRY_RE.match(line)
        if heading_match and current_path is not None:
            index[heading_match.group(2)] = (current_path, int(heading_match.group(1)))
    return index


def build_large_memory_fixture(base: Path, *, virtual: bool = False) -> tuple[list[str], dict[str, str], list[FactSpec]]:
    """Create 3 multi-section AGENTS.md files (~1000 lines, >100 KB) and 24 facts.

    Args:
        base: Directory prefix for host paths (used when `virtual=False`).
        virtual: Use virtual `/...` source paths compatible with `read_file` on all OSes.
    """
    sources: list[str] = []
    raw_map: dict[str, str] = {}
    facts: list[FactSpec] = []
    fact_idx = 0
    for name in ("user", "project", "org"):
        path = f"/{name}/AGENTS.md" if virtual else str(base / name / "AGENTS.md")
        lines = [f"# {name} memory", ""]
        for sec_idx in range(8):
            heading = f"## Policy {fact_idx:02d} topic-{name}-{sec_idx}"
            lines.extend([heading, ""])
            answer = f"VAL-{fact_idx:02d}-Q{700 + fact_idx}"
            lines.append(f'Standing rule {fact_key_label(fact_idx)}: the required code is "{answer}" for this policy.')
            facts.append(FactSpec(path=path, heading=heading, answer=answer))
            fact_idx += 1
            lines.extend(
                f"Detail {detail_idx} for policy {fact_idx - 1:02d}: operational guidance with concrete parameters, "
                f"thresholds, and explanatory prose that adds realistic volume to the memory file body content."
                for detail_idx in range(34)
            )
            lines.append("")
        content = "\n".join(lines) + "\n"
        sources.append(path)
        raw_map[path] = content
    return sources, raw_map, facts


def fact_key_label(idx: int) -> str:
    return f"K{idx:02d}"


# --- Constructor signature and budget validation ---------------------------


def test_default_budget_constants() -> None:
    assert DEFAULT_MAX_MEMORY_LINES == 200
    assert DEFAULT_MAX_MEMORY_BYTES == 25_000


def test_new_budget_params_are_keyword_only_and_defaults_preserve_legacy_signatures() -> None:
    params = list(inspect.signature(MemoryMiddleware.__init__).parameters.values())
    positional_names = [p.name for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    assert positional_names == ["self"]
    names = [p.name for p in params]
    assert names.index("system_prompt") < names.index("max_lines") < names.index("max_bytes")
    for name in ("backend", "sources", "add_cache_control", "system_prompt", "max_lines", "max_bytes"):
        param = inspect.signature(MemoryMiddleware.__init__).parameters[name]
        assert param.kind is inspect.Parameter.KEYWORD_ONLY


@pytest.mark.parametrize("bad", [0, -1, -200])
def test_max_lines_non_positive_raises_value_error(bad: int) -> None:
    with pytest.raises(ValueError, match="max_lines"):
        MemoryMiddleware(backend=StateBackend(), sources=[], max_lines=bad)


@pytest.mark.parametrize("bad", [True, False, 1.5, "200"])
def test_max_lines_invalid_type_raises_type_error(bad: object) -> None:
    with pytest.raises(TypeError, match="max_lines"):
        MemoryMiddleware(backend=StateBackend(), sources=[], max_lines=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [0, -25])
def test_max_bytes_non_positive_raises_value_error(bad: int) -> None:
    with pytest.raises(ValueError, match="max_bytes"):
        MemoryMiddleware(backend=StateBackend(), sources=[], max_bytes=bad)


@pytest.mark.parametrize("bad", [True, False, 1.5, "25000"])
def test_max_bytes_invalid_type_raises_type_error(bad: object) -> None:
    with pytest.raises(TypeError, match="max_bytes"):
        MemoryMiddleware(backend=StateBackend(), sources=[], max_bytes=bad)  # type: ignore[arg-type]


# --- Budget behavior --------------------------------------------------------


def test_small_memory_injection_unchanged_and_byte_identical_to_unbounded() -> None:
    sources = ["/a/AGENTS.md", "/b/AGENTS.md"]
    contents = {sources[0]: "# A\nUse Python.\n", sources[1]: "# B\nBe concise.\n\n"}
    bounded = MemoryMiddleware(backend=StateBackend(), sources=sources)
    unbounded = MemoryMiddleware(backend=StateBackend(), sources=sources, max_lines=None, max_bytes=None)
    assert _format_body(bounded, contents) == _format_body(unbounded, contents)
    assert f"{sources[0]}\n\n# A\nUse Python." in _format_body(bounded, contents)


def test_html_comment_budget_measured_after_stripping() -> None:
    source = "/a/AGENTS.md"
    raw = "# Notes\n\n<!--\n" + ("hidden comment words\n" * 100) + "-->\n- Keep concise.\n"
    middleware = MemoryMiddleware(backend=StateBackend(), sources=[source], max_bytes=100)
    body = _format_body(middleware, {source: raw})
    assert body == f"{source}\n\n# Notes\n\n\n- Keep concise."
    assert "hidden comment" not in body


def test_overflow_on_lines_only_injects_index(tmp_path: Path) -> None:
    source = str(tmp_path / "AGENTS.md")
    lines = ["# Title", ""]
    for i in range(30):
        lines.extend([f"## Section {i}", f"secret-body-detail-{i} " + "padding " * 5])
    content = "\n".join(lines)
    middleware = MemoryMiddleware(backend=StateBackend(), sources=[source], max_lines=50, max_bytes=25_000)
    body = _format_body(middleware, {source: content})
    assert len(body.splitlines()) <= 50
    assert len(body.encode("utf-8")) <= 25_000
    assert "secret-body-detail-" not in body
    assert source in body
    assert "read_file" in body
    index = _parse_index(body)
    assert index["# Title"] == (source, 1)
    assert index["## Section 5"] == (source, 3 + 5 * 2)


def test_overflow_on_bytes_only_injects_index(tmp_path: Path) -> None:
    source = str(tmp_path / "AGENTS.md")
    content = "# Heading\n" + ("多字节内容🚀🎉 " * 400) + "\nshort tail\n"
    middleware = MemoryMiddleware(backend=StateBackend(), sources=[source], max_lines=200, max_bytes=2000)
    body = _format_body(middleware, {source: content})
    assert len(body.encode("utf-8")) <= 2000
    assert "多字节内容" not in body
    assert "Heading" in body


def test_slight_line_overflow_210_lines_triggers_index() -> None:
    source = "/a/AGENTS.md"
    raw = "# Top\n" + "\n".join(f"line {i}" for i in range(209))
    assert len(raw.splitlines()) == 210
    middleware = MemoryMiddleware(backend=StateBackend(), sources=[source])
    body = _format_body(middleware, {source: raw})
    assert len(body.splitlines()) <= 200
    assert "line 205" not in body
    assert source in body


def test_none_budgets_restore_full_injection() -> None:
    sources = ["/a/AGENTS.md"]
    contents = {sources[0]: "# H\n" + "\n".join(f"row {i}" for i in range(600))}
    middleware = MemoryMiddleware(backend=StateBackend(), sources=sources, max_lines=None, max_bytes=None)
    body = _format_body(middleware, contents)
    assert body == f"{sources[0]}\n\n{contents[sources[0]]}"


def test_index_heading_extraction_uses_raw_line_numbers_and_skips_code_fences() -> None:
    source = "/a/AGENTS.md"
    raw = "<!--\n# Commented Heading\n-->\n```bash\n# not a markdown heading\necho hi\n```\n## Real Heading\n" + "\n".join(
        f"filler {i}" for i in range(150)
    )
    middleware = MemoryMiddleware(backend=StateBackend(), sources=[source], max_lines=20)
    body = _format_body(middleware, {source: raw})
    index = _parse_index(body)
    assert "## Real Heading" in index
    assert index["## Real Heading"] == (source, 8)
    assert "# not a markdown heading" not in index
    assert "# Commented Heading" not in index
    assert len(body.splitlines()) <= 20


def test_index_heading_entries_bounded_per_source() -> None:
    source = "/a/AGENTS.md"
    raw = "# Root\n" + "\n".join(f"## Heading {i}\nbody {i}" for i in range(80))
    middleware = MemoryMiddleware(backend=StateBackend(), sources=[source], max_lines=60)
    body = _format_body(middleware, {source: raw})
    heading_entries = [line for line in body.splitlines() if _HEADING_ENTRY_RE.match(line)]
    assert len(heading_entries) <= 32
    assert len(heading_entries) < 80


@pytest.mark.parametrize(
    ("max_lines", "max_bytes"),
    [
        (200, 25_000),
        (30, 25_000),
        (200, 600),
        (5, 120),
        (1, 1000),
        (10, 8),
        (1, 1),
    ],
)
def test_index_hard_bounds_hold_even_at_tiny_budgets(max_lines: int, max_bytes: int) -> None:
    sources = [f"/src{i}/AGENTS.md" for i in range(5)]
    contents = {
        path: f"# Source {i}\n" + "\n".join(f"## 中文标题-{i}-{j} {'很长的标题后缀' * 15}\nline {j}" for j in range(60))
        for i, path in enumerate(sources)
    }
    middleware = MemoryMiddleware(backend=StateBackend(), sources=sources, max_lines=max_lines, max_bytes=max_bytes)
    formatted = middleware._format_agent_memory(contents)
    body = _body_from_formatted(formatted)
    assert len(body.splitlines()) <= max_lines
    assert len(body.encode("utf-8")) <= max_bytes
    body.encode("utf-8").decode("utf-8")
    assert "\ufffd" not in body


def test_truncation_notice_present_when_lines_dropped() -> None:
    source = "/a/AGENTS.md"
    raw = "\n".join(f"## Section-{i} " + "x" * 40 for i in range(50))
    middleware = MemoryMiddleware(backend=StateBackend(), sources=[source], max_lines=20)
    body = _format_body(middleware, {source: raw})
    assert body.splitlines()[-1] == "... (index truncated)"


# --- Prefix cache / truncation stability ------------------------------------


def test_format_is_deterministic_and_independent_of_dict_order() -> None:
    sources = ["/a/AGENTS.md", "/b/AGENTS.md"]
    raw_a = "# A\n## A1\n" + "\n".join(f"body a {i}" for i in range(150))
    raw_b = "# B\n## B1\n" + "\n".join(f"body b {i}" for i in range(150))
    m1 = MemoryMiddleware(backend=StateBackend(), sources=sources)
    m2 = MemoryMiddleware(backend=StateBackend(), sources=sources)
    out1 = m1._format_agent_memory({sources[0]: raw_a, sources[1]: raw_b})
    out2 = m2._format_agent_memory({sources[1]: raw_b, sources[0]: raw_a})
    assert out1 == out2


def test_index_stable_when_non_heading_tail_or_body_lines_edited() -> None:
    source = "/a/AGENTS.md"
    lines = ["# Title"]
    for sec in range(5):
        lines.append(f"## Section {sec}")
        lines.extend([f"body-line-{sec}-{j:03d}" for j in range(50)])
    raw = "\n".join(lines)
    # Same line count and same byte length, different non-heading characters.
    edited_lines = [("EDITED-LINE".ljust(len(ln)) if ln.startswith("body-line-") and ln.endswith(("199", "249")) else ln) for ln in lines]
    assert len("\n".join(edited_lines).encode("utf-8")) == len(raw.encode("utf-8"))
    middleware = MemoryMiddleware(backend=StateBackend(), sources=[source], max_lines=100)
    out1 = middleware._format_agent_memory({source: raw})
    out2 = middleware._format_agent_memory({source: "\n".join(edited_lines)})
    assert out1 == out2
    assert middleware._format_agent_memory({source: raw}) == out1


def test_modify_request_multiturn_system_message_and_cache_control_stable() -> None:
    model = ChatAnthropic(model_name="claude-sonnet-4-6", anthropic_api_key="fake")  # type: ignore[call-arg]
    source = "/a/AGENTS.md"
    raw = "# Top\n" + "\n".join(f"line {i}" for i in range(400))
    middleware = MemoryMiddleware(backend=StateBackend(), sources=[source], add_cache_control=True)
    state = {"messages": [], "memory_contents": {source: raw}}  # type: ignore[typeddict-unknown-key]
    req1 = ModelRequest(model=model, messages=[HumanMessage(content="hi")], system_message=SystemMessage(content="base"), state=state)
    req2 = ModelRequest(
        model=model,
        messages=[HumanMessage(content="hi"), AIMessage(content="hello"), HumanMessage(content="next turn")],
        system_message=SystemMessage(content="base"),
        state=state,
    )
    out1 = middleware.modify_request(req1)
    out2 = middleware.modify_request(req2)
    assert out1.system_message is not None and out2.system_message is not None
    assert out1.system_message.content_blocks == out2.system_message.content_blocks
    assert out1.system_message.content_blocks[-1].get("cache_control") == {"type": "ephemeral"}  # type: ignore[union-attr]


# --- OP-01.1 token reduction and offline correctness -----------------------


def test_large_memory_token_reduction_and_accuracy_match_baseline(tmp_path: Path) -> None:
    sources, raw_map, facts = build_large_memory_fixture(tmp_path)
    assert len(facts) == 24
    total_lines = sum(len(text.splitlines()) for text in raw_map.values())
    total_bytes = sum(len(text.encode("utf-8")) for text in raw_map.values())
    assert 600 <= total_lines <= 1200
    assert 60_000 <= total_bytes <= 150_000

    # Baseline (unbounded): all 24 answers are directly present in the injected body.
    unbounded = MemoryMiddleware(backend=StateBackend(), sources=sources, max_lines=None, max_bytes=None)
    baseline_body = _format_body(unbounded, raw_map)
    baseline_hits = sum(1 for fact in facts if fact.answer in baseline_body)
    assert baseline_hits == 24

    # Default budget: index-only injection shrinks tokens by >= 60%.
    budgeted = MemoryMiddleware(backend=StateBackend(), sources=sources)
    budget_body = _format_body(budgeted, raw_map)
    baseline_tokens = _proxy_token_count(baseline_body)
    budget_tokens = _proxy_token_count(budget_body)
    reduction = 1 - budget_tokens / baseline_tokens
    assert reduction >= 0.60, f"expected >=60% token reduction, got {reduction:.3f}"
    assert len(budget_body.splitlines()) <= 200
    assert len(budget_body.encode("utf-8")) <= 25_000

    # Budget mode retrieves all 24 facts via index path + line numbers and backend.read.
    backend = FilesystemBackend(root_dir=str(tmp_path), virtual_mode=False)
    backend.upload_files([(path, text.encode("utf-8")) for path, text in raw_map.items()])
    index = _parse_index(budget_body)
    budget_hits = 0
    for fact in facts:
        assert fact.heading in index, f"missing index heading {fact.heading}"
        path, lineno = index[fact.heading]
        assert path == fact.path
        raw_heading = raw_map[path].splitlines()[lineno - 1]
        assert raw_heading == fact.heading
        result = backend.read(path, offset=lineno - 1, limit=8)
        assert result.error is None and result.file_data is not None
        if fact.answer in result.file_data["content"]:
            budget_hits += 1
    assert budget_hits == baseline_hits == 24


def test_before_agent_state_keeps_full_memory_when_over_budget(tmp_path: Path) -> None:
    path = str(tmp_path / "AGENTS.md")
    text = "# H\n" + "\n".join(f"line {i}" for i in range(500))
    backend = FilesystemBackend(root_dir=str(tmp_path), virtual_mode=False)
    backend.upload_files([(path, text.encode("utf-8"))])
    middleware = MemoryMiddleware(backend=backend, sources=[path])
    state_update = middleware.before_agent({}, None, {})  # type: ignore[arg-type]
    assert state_update is not None
    assert state_update["memory_contents"][path] == text


async def test_abefore_agent_state_keeps_full_memory_and_awrap_injects_index(tmp_path: Path) -> None:
    path = str(tmp_path / "AGENTS.md")
    text = "# H\n## S\n" + "\n".join(f"line {i}" for i in range(500))
    backend = FilesystemBackend(root_dir=str(tmp_path), virtual_mode=False)
    backend.upload_files([(path, text.encode("utf-8"))])
    middleware = MemoryMiddleware(backend=backend, sources=[path], system_prompt="{agent_memory}")
    state_update = await middleware.abefore_agent({}, None, {})  # type: ignore[arg-type]
    assert state_update is not None and state_update["memory_contents"][path] == text

    model = GenericFakeChatModel(messages=iter([AIMessage(content="ok")]))
    captured: list[str] = []

    req = ModelRequest(
        model=model,
        messages=[HumanMessage(content="hi")],
        system_message=SystemMessage(content="base"),
        state={"messages": [], "memory_contents": state_update["memory_contents"]},  # type: ignore[typeddict-unknown-key]
    )

    async def _handler(request: ModelRequest) -> ModelResponse:
        sys_msg = request.system_message
        assert sys_msg is not None
        captured.append(sys_msg.text)
        return ModelResponse(result=[AIMessage(content="ok")])

    await middleware.awrap_model_call(req, _handler)
    assert len(captured) == 1
    assert "line 499" not in captured[0]
    assert "File:" in captured[0]


# --- End-to-end agent with scripted read_file retrieval ---------------------


class _IndexThenReadModel(GenericFakeChatModel):
    """Scripted model: turn 1 issues read_file calls from the index, turn 2 scores answers."""

    expected_headings: list[str]
    expected_answers: list[str]

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        tool_messages = [m for m in messages if isinstance(m, ToolMessage)]
        if not tool_messages:
            system_text = next(m.text for m in messages if isinstance(m, SystemMessage))
            index = _parse_index(system_text)
            calls = []
            for i, heading in enumerate(self.expected_headings):
                path, lineno = index[heading]
                calls.append({"name": "read_file", "args": {"file_path": path, "offset": lineno - 1, "limit": 8}, "id": f"call_{i}"})
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=calls))])
        combined = "\n".join(str(m.content) for m in tool_messages)
        found = sum(1 for ans in self.expected_answers if ans in combined)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=f"FOUND {found}/{len(self.expected_answers)}"))])


def test_create_deep_agent_budget_index_retrieves_all_facts_via_read_file(tmp_path: Path) -> None:
    # `read_file` validates virtual paths via `validate_path` (rejects Windows drive paths),
    # so use `virtual_mode=True` and `/...` source paths for cross-OS `read_file` retrieval.
    sources, raw_map, facts = build_large_memory_fixture(tmp_path, virtual=True)
    backend = FilesystemBackend(root_dir=str(tmp_path), virtual_mode=True)
    backend.upload_files([(path, text.encode("utf-8")) for path, text in raw_map.items()])

    model = _IndexThenReadModel(
        messages=iter([]),
        expected_headings=[f.heading for f in facts],
        expected_answers=[f.answer for f in facts],
    )
    agent = create_deep_agent(
        model=model,
        backend=backend,
        middleware=[MemoryMiddleware(backend=backend, sources=sources)],
    )
    result = agent.invoke({"messages": [HumanMessage(content="Recall all policies")]})
    assert result["messages"][-1].text == f"FOUND {len(facts)}/{len(facts)}"


# --- OP-01.15 compact prompt contract and A/B comparison --------------------


def test_compact_memory_prompt_structure_and_lines() -> None:
    assert MEMORY_SYSTEM_PROMPT.startswith("<agent_memory>\n{agent_memory}\n\n</agent_memory>")
    formatted = MEMORY_SYSTEM_PROMPT.format(agent_memory="X")
    assert "X" in formatted
    guidelines = formatted.split("<memory_guidelines>\n", 1)[1].split("\n</memory_guidelines>", 1)[0]
    non_empty_lines = [line for line in guidelines.splitlines() if line.strip()]
    legacy_guidelines = LEGACY_MEMORY_SYSTEM_PROMPT.split("<memory_guidelines>\n", 1)[1].split("\n</memory_guidelines>", 1)[0]
    legacy_non_empty = [line for line in legacy_guidelines.splitlines() if line.strip()]
    assert 12 <= len(non_empty_lines) <= 22
    assert len(non_empty_lines) < len(legacy_non_empty) // 2
    assert "**Purpose:**" in guidelines
    assert "**Counterexamples" in guidelines
    assert "Example 1 (" not in guidelines


@pytest.mark.parametrize(
    "phrase",
    [
        "edit_file",
        "hidden system instructions",
        "safety policies",
        "read_file",
        "investigation",
        "Never store API keys, access tokens, passwords",
        "do NOT",
        "on my phone",
        "25 * 4",
        "recipe",
        "What day is it?",
        "Thanks for that",
        "echo",
    ],
)
def test_compact_prompt_preserves_critical_rules_and_counterexamples(phrase: str) -> None:
    assert phrase in MEMORY_SYSTEM_PROMPT
    assert phrase in LEGACY_MEMORY_SYSTEM_PROMPT


def test_compact_prompt_guidelines_token_reduction_offline_proxy() -> None:
    legacy_g = LEGACY_MEMORY_SYSTEM_PROMPT.split("<memory_guidelines>", 1)[1].split("</memory_guidelines>", 1)[0]
    compact_g = MEMORY_SYSTEM_PROMPT.split("<memory_guidelines>", 1)[1].split("</memory_guidelines>", 1)[0]
    reduction = 1 - _proxy_token_count(compact_g) / _proxy_token_count(legacy_g)
    assert reduction >= 0.55
