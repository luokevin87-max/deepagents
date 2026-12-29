"""Backend-agnostic `read_scene_note` tool mounted by `SceneMemoryMiddleware`."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, cast

from langchain.tools import (
    ToolRuntime,  # noqa: TC002  # runtime import: StructuredTool resolves tool annotations at schema-inference time
)
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool, StructuredTool
from langgraph.errors import GraphBubbleUp
from langgraph.types import Command

from deepagents.middleware._scene_notes import resolve_scene_note_id

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from deepagents.middleware._scene_notes import SceneNote
    from deepagents.middleware._scene_store import SceneMemoryStore

logger = logging.getLogger(__name__)

READ_SCENE_NOTE_TOOL_NAME = "read_scene_note"
READ_SCENE_NOTE_DESCRIPTION = (
    "Read the full Markdown content of a scene memory note listed in the scene memory index. "
    "`path` accepts the relative path shown in the index (for example `notes/nt-0123456789ab.md`), "
    "a bare note ID (`nt-0123456789ab`), or a filename (`nt-0123456789ab.md`) for the CURRENT scene only. "
    "Use it on demand to pull details for relevant index lines; notes are prior experience to verify against the task."
)


def _merge_cited_ids(existing: object, note_id: str) -> list[str]:
    base = [item for item in existing if isinstance(item, str)] if isinstance(existing, (list, tuple)) else []
    return list(dict.fromkeys([*base, note_id]))


def _error_command(msg: str, tool_call_id: str) -> Command:
    return Command(
        update={
            "messages": [
                ToolMessage(
                    content=msg,
                    tool_call_id=tool_call_id,
                    name=READ_SCENE_NOTE_TOOL_NAME,
                    status="error",
                )
            ]
        }
    )


def _success_command(note: SceneNote, tool_call_id: str, runtime: ToolRuntime, max_read_chars: int) -> Command:
    content = note.content
    if len(content) > max_read_chars:
        content = content[:max_read_chars].rstrip() + f"\n\n[Note content capped at {max_read_chars} characters]"
    state = cast("Mapping[str, object]", runtime.state)
    cited = _merge_cited_ids(state.get("cited_memory_ids"), note.id)
    return Command(
        update={
            "messages": [
                ToolMessage(
                    content=content,
                    tool_call_id=tool_call_id,
                    name=READ_SCENE_NOTE_TOOL_NAME,
                )
            ],
            "cited_memory_ids": cited,
        }
    )


def _resolve_target(path: str, runtime: ToolRuntime, resolve_scene_id: Callable[[Mapping[str, object]], str], memory_root: str) -> tuple[str, str]:
    state = cast("Mapping[str, object]", runtime.state)
    scene_id = resolve_scene_id(state)
    note_id = resolve_scene_note_id(path, scene_id=scene_id, memory_root=memory_root)
    return scene_id, note_id


def _invalid_path_error(path: str, exc: Exception) -> str:
    return f"read_scene_note rejected path {path!r}: {exc}"


def _handle_sync(
    store: SceneMemoryStore,
    path: str,
    runtime: ToolRuntime,
    resolve_scene_id: Callable[[Mapping[str, object]], str],
    memory_root: str,
    max_read_chars: int,
) -> Command:
    tool_call_id = runtime.tool_call_id or READ_SCENE_NOTE_TOOL_NAME
    try:
        scene_id, note_id = _resolve_target(path, runtime, resolve_scene_id, memory_root)
        note = store.get_note(scene_id, note_id)
        if note is None:
            msg = f"Note {note_id!r} was not found in scene {scene_id!r} (check the index path and scene)."
            return _error_command(msg, tool_call_id)
        return _success_command(note, tool_call_id, runtime, max_read_chars)
    except GraphBubbleUp:
        raise
    except (ValueError, TypeError) as exc:
        return _error_command(_invalid_path_error(path, exc), tool_call_id)
    except Exception as exc:  # noqa: BLE001  # Tool errors surface as ToolMessage without crashing the run.
        logger.warning("read_scene_note failed for path %r", path, exc_info=True)
        msg = f"read_scene_note failed to read note ({type(exc).__name__}); try another index path."
        return _error_command(msg, tool_call_id)


async def _handle_async(
    store: SceneMemoryStore,
    path: str,
    runtime: ToolRuntime,
    resolve_scene_id: Callable[[Mapping[str, object]], str],
    memory_root: str,
    max_read_chars: int,
) -> Command:
    tool_call_id = runtime.tool_call_id or READ_SCENE_NOTE_TOOL_NAME
    try:
        scene_id, note_id = _resolve_target(path, runtime, resolve_scene_id, memory_root)
        note = await store.aget_note(scene_id, note_id)
        if note is None:
            msg = f"Note {note_id!r} was not found in scene {scene_id!r} (check the index path and scene)."
            return _error_command(msg, tool_call_id)
        return _success_command(note, tool_call_id, runtime, max_read_chars)
    except GraphBubbleUp:
        raise
    except (ValueError, TypeError) as exc:
        return _error_command(_invalid_path_error(path, exc), tool_call_id)
    except Exception as exc:  # noqa: BLE001  # Tool errors surface as ToolMessage without crashing the run.
        logger.warning("read_scene_note async failed for path %r", path, exc_info=True)
        msg = f"read_scene_note failed to read note ({type(exc).__name__}); try another index path."
        return _error_command(msg, tool_call_id)


def build_read_scene_note_tool(
    *,
    store: SceneMemoryStore,
    memory_root: str,
    resolve_scene_id: Callable[[Mapping[str, object]], str],
    max_read_chars: int,
) -> BaseTool:
    """Build the `read_scene_note` `StructuredTool` with sync and async implementations.

    The tool reads through `SceneMemoryStore` (its own backend), never the agent's
    filesystem backend, and only resolves notes inside the current run's scene.

    Returns:
        A `BaseTool` named `read_scene_note` returning `Command` updates.
    """

    def run_sync(path: str, runtime: ToolRuntime) -> Command:
        return _handle_sync(store, path, runtime, resolve_scene_id, memory_root, max_read_chars)

    async def run_async(path: str, runtime: ToolRuntime) -> Command:
        return await _handle_async(store, path, runtime, resolve_scene_id, memory_root, max_read_chars)

    return StructuredTool.from_function(
        func=run_sync,
        coroutine=run_async,
        name=READ_SCENE_NOTE_TOOL_NAME,
        description=READ_SCENE_NOTE_DESCRIPTION,
    )
