"""Machine-managed file ownership guard for `SceneMemoryMiddleware`.

Mirrors `ManagedMemoryGuardMiddleware` ownership semantics for whole-file
machine-rendered scene artifacts (`playbook.md`, `playbook.json`, `entries.json`,
`index.json`, `notes.json`, `MEMORY.md`, `revision.json`, `notes/`, `cases/`,
`archive/`). `write_file`/`edit_file` calls execute first and have the full file
restored to its prior bytes when content changed, returning an error
`ToolMessage`; `delete` calls on machine-managed files or scene directories are
rejected before the tool runs. Inbox paths, user `AGENTS.md`, and other non-
machine paths pass through untouched.
"""

from __future__ import annotations

import logging
import posixpath
from collections.abc import Mapping
from typing import TYPE_CHECKING

from langchain_core.messages import ToolMessage

from deepagents.backends.filesystem import FilesystemBackend

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware.types import ToolCallRequest
    from langgraph.types import Command

    from deepagents.backends.protocol import BackendProtocol

logger = logging.getLogger(__name__)

GUARDED_TOOLS: frozenset[str] = frozenset({"write_file", "edit_file", "delete"})
MACHINE_FILENAMES: frozenset[str] = frozenset(
    {
        "playbook.md",
        "playbook.json",
        "entries.json",
        "index.json",
        "notes.json",
        "MEMORY.md",
        "revision.json",
        "redo.journal",
    }
)
MACHINE_SUBDIRS: frozenset[str] = frozenset({"notes", "cases", "archive"})
_MIN_FILE_TAIL_PARTS = 2

_EDIT_RESTORED_MSG = (
    "{path} is machine-managed scene memory (owned by SceneMemoryStore consolidation/receipts) and must not be edited directly. "
    "Your modification was reverted and the previous file content was restored. Do not write or edit this path; append details to inbox "
    "or use SceneMemoryStore APIs such as revise_entry or mark_suspect instead."
)
_EDIT_RESTORE_FAILED_MSG = (
    "{path} is machine-managed scene memory and must not be edited directly. Your edit changed this file and the previous content "
    "could NOT be restored (restore failed). Do not rely on this edit having succeeded or on the file being intact."
)
_DELETE_REJECTED_MSG = (
    "Cannot delete {path}: it is a machine-managed scene memory file or scene directory owned by SceneMemoryStore. "
    "Do not delete machine-managed scene files or directories."
)
_INSPECT_FAILED_MSG = (
    "Cannot edit {path}: it is machine-managed scene memory and its current state could not be read safely, so the operation was blocked."
)


def _candidate_paths(backend: BackendProtocol, file_path: str) -> list[str]:
    norm = posixpath.normpath(file_path.replace("\\", "/"))
    raw = [norm, norm if norm.startswith("/") else f"/{norm}"]
    candidates = list(raw)
    if isinstance(backend, FilesystemBackend):
        cwd = posixpath.normpath(str(backend.cwd).replace("\\", "/"))
        for item in raw:
            if item == cwd:
                candidates.append("/")
            elif item.startswith(f"{cwd}/"):
                candidates.append(item[len(cwd) :])
    return list(dict.fromkeys(posixpath.normpath(c) for c in candidates))


def _match_scene_relative(vpath: str, memory_root: str, *, for_delete: bool) -> str | None:
    scenes_root = f"{memory_root}/scenes"
    if for_delete and vpath == scenes_root:
        return vpath
    prefix = f"{scenes_root}/"
    if not vpath.startswith(prefix):
        return None
    rest = vpath[len(prefix) :]
    parts = rest.split("/")
    scene_id, tail = parts[0], parts[1:]
    if not scene_id or scene_id in {".", ".."} or not tail:
        return vpath if (for_delete and not tail and scene_id) else None
    head = tail[0]
    if len(tail) == 1 and head in MACHINE_FILENAMES:
        return f"{scenes_root}/{scene_id}/{head}"
    if head in MACHINE_SUBDIRS and (for_delete or len(tail) >= _MIN_FILE_TAIL_PARTS):
        return f"{scenes_root}/{scene_id}/{'/'.join(tail)}"
    return None


def canonical_machine_target(memory_root: str, backend: BackendProtocol, file_path: str, *, for_delete: bool) -> str | None:
    """Map a filesystem tool `file_path` to a store machine-managed path, if any."""
    for candidate in _candidate_paths(backend, file_path):
        matched = _match_scene_relative(candidate, memory_root, for_delete=for_delete)
        if matched is not None:
            return matched
    return None


def machine_path_for_request(memory_root: str, backend: BackendProtocol, tool_call: Mapping[str, object] | None) -> tuple[str, str] | None:
    """Return `(tool_name, machine_path)` for a guarded tool call, or `None`."""
    if not isinstance(tool_call, Mapping):
        return None
    tool_name = str(tool_call.get("name") or "")
    if tool_name not in GUARDED_TOOLS:
        return None
    args = tool_call.get("args")
    if not isinstance(args, Mapping):
        return None
    file_path = args.get("file_path")
    if not isinstance(file_path, str) or not file_path:
        return None
    matched = canonical_machine_target(memory_root, backend, file_path, for_delete=tool_name == "delete")
    return (tool_name, matched) if matched is not None else None


def _error_message(request: ToolCallRequest, template: str, path: str) -> ToolMessage:
    return ToolMessage(
        content=template.format(path=path),
        name=request.tool_call["name"],
        tool_call_id=request.tool_call["id"],
        status="error",
    )


def _before_bytes_sync(backend: BackendProtocol, path: str) -> tuple[bool, bytes | None]:
    response = backend.download_files([path])[0]
    if response.error == "file_not_found":
        return True, None
    if response.error is not None or response.content is None:
        return False, None
    return True, response.content


async def _before_bytes_async(backend: BackendProtocol, path: str) -> tuple[bool, bytes | None]:
    response = (await backend.adownload_files([path]))[0]
    if response.error == "file_not_found":
        return True, None
    if response.error is not None or response.content is None:
        return False, None
    return True, response.content


def _is_unchanged_sync(backend: BackendProtocol, path: str, before: bytes | None) -> bool:
    response = backend.download_files([path])[0]
    if before is None:
        return response.error == "file_not_found" or response.content is None
    return response.error is None and response.content == before


async def _is_unchanged_async(backend: BackendProtocol, path: str, before: bytes | None) -> bool:
    response = (await backend.adownload_files([path]))[0]
    if before is None:
        return response.error == "file_not_found" or response.content is None
    return response.error is None and response.content == before


def _restore_sync(backend: BackendProtocol, path: str, before: bytes | None) -> bool:
    try:
        if before is not None:
            for response in backend.upload_files([(path, before)]):
                if response.error is not None:
                    return False
        else:
            try:
                backend.delete(path)
            except NotImplementedError:
                return False
        return _is_unchanged_sync(backend, path, before)
    except (OSError, RuntimeError, ValueError):
        logger.warning("Failed to restore machine-managed scene file %s", path, exc_info=True)
        return False


async def _restore_async(backend: BackendProtocol, path: str, before: bytes | None) -> bool:
    try:
        if before is not None:
            for response in await backend.aupload_files([(path, before)]):
                if response.error is not None:
                    return False
        else:
            try:
                await backend.adelete(path)
            except NotImplementedError:
                return False
        return await _is_unchanged_async(backend, path, before)
    except (OSError, RuntimeError, ValueError):
        logger.warning("Failed to restore machine-managed scene file %s", path, exc_info=True)
        return False


def _request_tool_call(request: ToolCallRequest) -> Mapping[str, object] | None:
    tool_call = getattr(request, "tool_call", None)
    return tool_call if isinstance(tool_call, Mapping) else None


def guard_machine_sync(
    backend: BackendProtocol,
    memory_root: str,
    request: ToolCallRequest,
    handler: Callable[[ToolCallRequest], ToolMessage | Command],
) -> ToolMessage | Command | None:
    """Guard a sync tool call; return `None` when outside machine ownership."""
    matched = machine_path_for_request(memory_root, backend, _request_tool_call(request))
    if matched is None:
        return None
    _, path = matched
    if _is_delete_call(request):
        return _error_message(request, _DELETE_REJECTED_MSG, path)
    readable, before = _before_bytes_sync(backend, path)
    if not readable:
        return _error_message(request, _INSPECT_FAILED_MSG, path)
    result = handler(request)
    if _is_unchanged_sync(backend, path, before):
        return result
    restored = _restore_sync(backend, path, before)
    return _error_message(request, _EDIT_RESTORED_MSG if restored else _EDIT_RESTORE_FAILED_MSG, path)


def _is_delete_call(request: ToolCallRequest) -> bool:
    """Return whether the tool call targets `delete`."""
    return request.tool_call.get("name") == "delete"


async def guard_machine_async(
    backend: BackendProtocol,
    memory_root: str,
    request: ToolCallRequest,
    handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
) -> ToolMessage | Command | None:
    """Async counterpart of `guard_machine_sync` (`None` when not guarded)."""
    matched = machine_path_for_request(memory_root, backend, _request_tool_call(request))
    if matched is None:
        return None
    _, path = matched
    if _is_delete_call(request):
        return _error_message(request, _DELETE_REJECTED_MSG, path)
    readable, before = await _before_bytes_async(backend, path)
    if not readable:
        return _error_message(request, _INSPECT_FAILED_MSG, path)
    result = await handler(request)
    if await _is_unchanged_async(backend, path, before):
        return result
    restored = await _restore_async(backend, path, before)
    return _error_message(request, _EDIT_RESTORED_MSG if restored else _EDIT_RESTORE_FAILED_MSG, path)
