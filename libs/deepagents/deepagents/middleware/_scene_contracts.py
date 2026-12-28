"""Shared contracts, validation, and pure state transitions for scene memory."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import TYPE_CHECKING, Literal, TypedDict, cast

from langchain_core.messages import AIMessage, ToolMessage

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from langchain_core.messages import BaseMessage

SCENE_CASE_SCHEMA_VERSION = 1
DEFAULT_SCENE_ID = "default"
DEFAULT_MEMORY_ROOT = "/memory"
DEFAULT_SUSPECT_FAILURE_THRESHOLD = 2
DEFAULT_STALE_AFTER_RUNS = 20
MAX_SEGMENT_LENGTH = 200
MAX_TOOL_RESULT_CHARS = 4_000
_CONTROL_CODE_MAX = 31
_DELETE_CODE = 127
_JSON_FENCE_OPEN = "```json\n"
_JSON_FENCE_CLOSE = "\n```"

RunOutcome = Literal["success", "failure"]
EntryStatus = Literal["active", "suspect", "stale"]


class RunReceipt(TypedDict):
    """Receipt recorded on a scene memory entry for one run.

    Attributes:
        run_id: Run identifier that produced the receipt.
        outcome: Terminal outcome, either `'success'` or `'failure'`.
        cited: Whether this run cited the owning memory entry.
        evidence_chunk_ids: Evidence chunk identifiers supporting the citation.
    """

    run_id: str
    outcome: RunOutcome
    cited: bool
    evidence_chunk_ids: list[str]


class RunSummary(TypedDict):
    """One entry in a scene's run index."""

    run_id: str
    outcome: RunOutcome
    case_path: str
    sequence: int
    cited: list[str]


class RunCase(TypedDict):
    """Canonical machine-readable payload stored in `cases/<run_id>.md`."""

    schema_version: int
    run_id: str
    scene_id: str
    agent_id: str | None
    outcome: RunOutcome
    cited: list[str]
    evidence: list[str]
    evidence_chunk_ids: list[str]
    todos: list[dict[str, object]]
    tool_calls: list[dict[str, object]]


class RevisionRecord(TypedDict):
    """One prior-content snapshot recorded when an entry is revised."""

    previous_content: str
    reason: str


class SceneMemoryEntry(TypedDict):
    """Scene memory entry persisted in `entries.json`."""

    memory_id: str
    content: str
    status: EntryStatus
    runs: list[RunReceipt]
    consecutive_failures: int
    zero_citation_runs: int
    success_count: int
    pending_review: bool
    suspect_reason: str | None
    revision_history: list[RevisionRecord]
    receipt_offset: int


class IndexFile(TypedDict):
    """On-disk shape of `index.json`."""

    schema_version: int
    scene_id: str
    runs: list[RunSummary]


class EntriesFile(TypedDict):
    """On-disk shape of `entries.json`."""

    schema_version: int
    scene_id: str
    entries: list[SceneMemoryEntry]


def validate_segment(value: str, name: str) -> str:
    """Validate a safe single path segment for `scene_id` or `run_id`."""
    if not isinstance(value, str) or not value or value != value.strip():
        msg = f"{name} must be a non-empty string without leading or trailing whitespace, got {value!r}"
        raise ValueError(msg)
    if len(value) > MAX_SEGMENT_LENGTH or value in {".", ".."} or ".." in value:
        msg = f"{name} is too long or contains '..': {value!r}"
        raise ValueError(msg)
    if "/" in value or "\\" in value or any(ord(char) <= _CONTROL_CODE_MAX or ord(char) == _DELETE_CODE for char in value):
        msg = f"{name} must not contain path separators or control characters: {value!r}"
        raise ValueError(msg)
    return value


def validate_outcome(value: str) -> RunOutcome:
    """Validate and narrow a run outcome string."""
    if value not in {"success", "failure"}:
        msg = f"outcome must be 'success' or 'failure', got {value!r}"
        raise ValueError(msg)
    return value


def normalize_memory_root(memory_root: str) -> str:
    """Validate and normalize an absolute virtual `memory_root` without trailing slash."""
    if not isinstance(memory_root, str) or not memory_root.startswith("/") or "\\" in memory_root:
        msg = f"memory_root must be an absolute virtual path starting with '/', got {memory_root!r}"
        raise ValueError(msg)
    if any(part == ".." for part in memory_root.split("/")) or any(
        ord(char) <= _CONTROL_CODE_MAX or ord(char) == _DELETE_CODE for char in memory_root
    ):
        msg = f"memory_root must not contain '..' or control characters: {memory_root!r}"
        raise ValueError(msg)
    return memory_root.rstrip("/")


def scene_dir(root: str, scene_id: str) -> str:
    """Return the virtual directory for one scene."""
    return f"{root}/scenes/{validate_segment(scene_id, 'scene_id')}"


def case_file_path(root: str, scene_id: str, run_id: str) -> str:
    """Return the virtual Markdown path for a run case."""
    return f"{scene_dir(root, scene_id)}/cases/{validate_segment(run_id, 'run_id')}.md"


def index_file_path(root: str, scene_id: str) -> str:
    """Return the virtual path for a scene run index."""
    return f"{scene_dir(root, scene_id)}/index.json"


def entries_file_path(root: str, scene_id: str) -> str:
    """Return the virtual path for a scene entries ledger."""
    return f"{scene_dir(root, scene_id)}/entries.json"


def json_dicts(items: Sequence[Mapping[str, object]] | None) -> list[dict[str, object]]:
    """Deep-copy mappings into plain JSON-compatible dicts, preserving order."""
    if items is None:
        return []
    encoded = json.dumps([dict(item) for item in items], ensure_ascii=False, default=str)
    return cast("list[dict[str, object]]", json.loads(encoded))


def extract_todos(state: Mapping[str, object]) -> list[dict[str, object]]:
    """Snapshot `todos` from agent state in their existing order."""
    raw = state.get("todos")
    if not isinstance(raw, (list, tuple)):
        return []
    return json_dicts([cast("Mapping[str, object]", item) for item in raw if isinstance(item, dict)])


def _content_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = [str(block.get("text", "")) for block in content if isinstance(block, dict) and block.get("type") == "text"]
        if texts:
            return "\n".join(texts)
    return json.dumps(content, ensure_ascii=False, default=str)


def extract_tool_calls(messages: Sequence[BaseMessage]) -> list[dict[str, object]]:
    """Extract ordered tool calls and matching `ToolMessage` summaries from messages."""
    results = {message.tool_call_id: message for message in messages if isinstance(message, ToolMessage)}
    steps: list[dict[str, object]] = []
    for message in messages:
        if not isinstance(message, AIMessage):
            continue
        for call in message.tool_calls:
            call_id = call.get("id")
            result_message = results.get(call_id) if isinstance(call_id, str) else None
            raw_args = call.get("args", {})
            args = json_dicts([raw_args if isinstance(raw_args, dict) else {"value": raw_args}])[0]
            result_text = _content_text(result_message.content) if result_message is not None else ""
            steps.append(
                {
                    "index": len(steps),
                    "name": str(call.get("name", "")),
                    "args": args,
                    "tool_call_id": call_id if isinstance(call_id, str) else None,
                    "status": result_message.status if result_message is not None else None,
                    "result": result_text[:MAX_TOOL_RESULT_CHARS],
                }
            )
    return steps


def render_case_markdown(case: RunCase) -> str:
    """Render a human-readable run case with an embedded canonical JSON block."""
    lines = [
        f"# Run {case['run_id']}",
        "",
        f"- Scene: `{case['scene_id']}`",
        f"- Agent: `{case['agent_id'] or 'unknown'}`",
        f"- Outcome: `{case['outcome']}`",
        f"- Cited memory IDs: {', '.join(case['cited']) or '(none)'}",
        "",
        "## Todos",
        "",
    ]
    lines.extend(f"{idx}. [{todo.get('status', 'unknown')}] {todo.get('content', '')}" for idx, todo in enumerate(case["todos"], start=1))
    lines.extend(["", "## Tool calls", ""])
    for position, step in enumerate(case["tool_calls"], start=1):
        args_text = json.dumps(step.get("args", {}), ensure_ascii=False, default=str)
        status = step.get("status")
        result = step.get("result", "")
        lines.append(f"{position}. `{step.get('name', '')}` args=`{args_text}` status={status} result={result}")
    lines.extend(
        [
            "",
            "## Machine-readable record",
            "",
            _JSON_FENCE_OPEN.rstrip("\n"),
            json.dumps(case, indent=2, ensure_ascii=False),
            _JSON_FENCE_CLOSE.lstrip("\n"),
            "",
        ]
    )
    return "\n".join(lines)


def parse_case_markdown(text: str) -> RunCase:
    """Parse the canonical JSON block from a case Markdown file."""
    start = text.rfind(_JSON_FENCE_OPEN)
    end = text.rfind(_JSON_FENCE_CLOSE)
    if start == -1 or end <= start:
        msg = "Case Markdown is missing its canonical JSON block"
        raise ValueError(msg)
    payload = json.loads(text[start + len(_JSON_FENCE_OPEN) : end])
    if not isinstance(payload, dict):
        msg = "Case JSON payload must be a JSON object"
        raise TypeError(msg)
    return cast("RunCase", payload)


def new_entry(memory_id: str, content: str) -> SceneMemoryEntry:
    """Build a fresh active scene memory entry."""
    if not isinstance(content, str) or not content.strip():
        msg = "Memory entry content must be a non-empty string"
        raise ValueError(msg)
    if not isinstance(memory_id, str) or not memory_id.strip():
        msg = "memory_id must be a non-empty string"
        raise ValueError(msg)
    return {
        "memory_id": memory_id,
        "content": content,
        "status": "active",
        "runs": [],
        "consecutive_failures": 0,
        "zero_citation_runs": 0,
        "success_count": 0,
        "pending_review": False,
        "suspect_reason": None,
        "revision_history": [],
        "receipt_offset": 0,
    }


def _recompute_counters(entry: SceneMemoryEntry) -> None:
    active_runs = entry["runs"][entry["receipt_offset"] :]
    consecutive = 0
    for receipt in reversed(active_runs):
        if receipt["cited"] and receipt["outcome"] == "failure":
            consecutive += 1
        else:
            break
    zero_citation = 0
    for receipt in reversed(active_runs):
        if not receipt["cited"]:
            zero_citation += 1
        else:
            break
    entry["consecutive_failures"] = consecutive
    entry["zero_citation_runs"] = zero_citation
    entry["success_count"] = sum(1 for receipt in active_runs if receipt["cited"] and receipt["outcome"] == "success")


def _apply_receipt_to_entry(
    entry: SceneMemoryEntry,
    receipt: RunReceipt,
    suspect_failure_threshold: int,
    stale_after_runs: int | None,
) -> None:
    for idx, existing in enumerate(entry["runs"]):
        if existing["run_id"] == receipt["run_id"]:
            entry["runs"][idx] = receipt
            break
    else:
        entry["runs"].append(receipt)
    _recompute_counters(entry)
    if entry["status"] != "active":
        return
    if entry["consecutive_failures"] >= suspect_failure_threshold:
        entry["status"] = "suspect"
        entry["pending_review"] = True
        entry["suspect_reason"] = f"Cited in {entry['consecutive_failures']} consecutive failed runs"
    elif stale_after_runs is not None and entry["zero_citation_runs"] >= stale_after_runs:
        entry["status"] = "stale"


def apply_receipts_to_ledger(
    entries: Sequence[SceneMemoryEntry],
    *,
    run_id: str,
    outcome: RunOutcome,
    cited_ids: Sequence[str],
    evidence_chunk_ids: Sequence[str],
    suspect_failure_threshold: int,
    stale_after_runs: int | None,
) -> list[SceneMemoryEntry]:
    """Apply one run's outcome idempotently to every entry's `runs` ledger."""
    cited_set = set(cited_ids)
    evidence = list(evidence_chunk_ids)
    updated = deepcopy(list(entries))
    for entry in updated:
        cited = entry["memory_id"] in cited_set
        receipt: RunReceipt = {
            "run_id": run_id,
            "outcome": outcome,
            "cited": cited,
            "evidence_chunk_ids": evidence if cited else [],
        }
        _apply_receipt_to_entry(entry, receipt, suspect_failure_threshold, stale_after_runs)
    return updated
