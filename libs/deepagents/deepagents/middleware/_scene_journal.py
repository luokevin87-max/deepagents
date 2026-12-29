"""Backend-backed redo journal and revision deduplication for scene memory batches.

Modeled on a redo-journal transaction log: before a multi-file batch is applied,
the complete target byte payloads and next monotonic `revision` are persisted to
one bounded journal file. Target files (with `revision.json` written last) are
then uploaded and the journal is deleted only after every write succeeds. If the
process crashes or a backend upload fails partway, the next store entry point
replays the remaining journal under the store lock before reading or writing,
converging all files to the exact post-commit bytes. Replaying is idempotent
because every write carries full replacement bytes and an absolute revision.
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import TYPE_CHECKING, cast

from deepagents.middleware._scene_contracts import redo_journal_file_path, revision_file_path

if TYPE_CHECKING:
    from deepagents.backends.protocol import BackendProtocol

_JOURNAL_SCHEMA_VERSION = 1
_MAX_APPLIED_OP_IDS = 128
_MAX_JOURNAL_PAYLOAD_BYTES = 64 * 1024 * 1024
_TOMBSTONE_BYTES = b'{"schema_version": 1, "cleared": true}\n'


def _encode_json(payload: object) -> bytes:
    return (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _read_text_sync(backend: BackendProtocol, path: str) -> str | None:
    response = backend.download_files([path])[0]
    if response.error == "file_not_found":
        return None
    if response.error is not None or response.content is None:
        msg = f"Failed to read {path}: {response.error}"
        raise RuntimeError(msg)
    return response.content.decode("utf-8")


async def _aread_text_async(backend: BackendProtocol, path: str) -> str | None:
    response = (await backend.adownload_files([path]))[0]
    if response.error == "file_not_found":
        return None
    if response.error is not None or response.content is None:
        msg = f"Failed to read {path}: {response.error}"
        raise RuntimeError(msg)
    return response.content.decode("utf-8")


def _write_files_sync(backend: BackendProtocol, files: list[tuple[str, bytes]]) -> None:
    if not files:
        return
    for response in backend.upload_files(files):
        if response.error is not None:
            msg = f"Failed to write {response.path}: {response.error}"
            raise RuntimeError(msg)


async def _awrite_files_async(backend: BackendProtocol, files: list[tuple[str, bytes]]) -> None:
    if not files:
        return
    for response in await backend.aupload_files(files):
        if response.error is not None:
            msg = f"Failed to write {response.path}: {response.error}"
            raise RuntimeError(msg)


def _clear_journal_sync(backend: BackendProtocol, journal_path: str) -> None:
    deleted = False
    try:
        deleted = backend.delete(journal_path).error is None
    except NotImplementedError:
        deleted = False
    if not deleted:
        _write_files_sync(backend, [(journal_path, _TOMBSTONE_BYTES)])


async def _aclear_journal_async(backend: BackendProtocol, journal_path: str) -> None:
    deleted = False
    try:
        deleted = (await backend.adelete(journal_path)).error is None
    except NotImplementedError:
        deleted = False
    if not deleted:
        await _awrite_files_async(backend, [(journal_path, _TOMBSTONE_BYTES)])


def _parse_journal_writes(text: str) -> list[tuple[str, bytes]]:
    obj = cast("object", json.loads(text))
    if not isinstance(obj, dict) or obj.get("schema_version") != _JOURNAL_SCHEMA_VERSION:
        msg = "Invalid scene memory redo journal header"
        raise RuntimeError(msg)
    if obj.get("cleared"):
        return []
    raw_writes = obj.get("writes")
    if not isinstance(raw_writes, list):
        msg = "Scene memory redo journal is missing its writes list"
        raise TypeError(msg)
    writes: list[tuple[str, bytes]] = []
    for item in raw_writes:
        if not isinstance(item, dict):
            msg = "Malformed write entry in scene memory redo journal"
            raise TypeError(msg)
        path = item.get("path")
        encoded = item.get("content_b64")
        if not isinstance(path, str) or not path or not isinstance(encoded, str):
            msg = "Malformed path or payload in scene memory redo journal"
            raise RuntimeError(msg)
        writes.append((path, base64.b64decode(encoded.encode("ascii"), validate=True)))
    return writes


def recover_sync(backend: BackendProtocol, root: str, scene_id: str) -> bool:
    """Replay an unfinished journal batch for `scene_id` and clear it on success.

    Args:
        backend: Backend holding scene memory files.
        root: Normalized virtual memory root.
        scene_id: Scene identifier owning the journal.

    Returns:
        `True` if a journal file was present and recovered, `False` if none.
    """
    journal_path = redo_journal_file_path(root, scene_id)
    text = _read_text_sync(backend, journal_path)
    if text is None:
        return False
    writes = _parse_journal_writes(text)
    _write_files_sync(backend, writes)
    _clear_journal_sync(backend, journal_path)
    return True


async def recover_async(backend: BackendProtocol, root: str, scene_id: str) -> bool:
    """Async counterpart of `recover_sync` using async backend APIs."""
    journal_path = redo_journal_file_path(root, scene_id)
    text = await _aread_text_async(backend, journal_path)
    if text is None:
        return False
    writes = _parse_journal_writes(text)
    await _awrite_files_async(backend, writes)
    await _aclear_journal_async(backend, journal_path)
    return True


def _parse_revision(text: str | None, scene_id: str) -> tuple[int, list[str]]:
    if text is None:
        return 0, []
    obj = cast("object", json.loads(text))
    if not isinstance(obj, dict) or obj.get("scene_id") != scene_id:
        return 0, []
    rev = obj.get("revision")
    if isinstance(rev, bool) or not isinstance(rev, int) or rev < 0:
        return 0, []
    raw_ops = obj.get("applied_op_ids")
    ops = [item for item in raw_ops if isinstance(item, str)] if isinstance(raw_ops, list) else []
    return rev, list(dict.fromkeys(ops))[-_MAX_APPLIED_OP_IDS:]


def compute_op_id(scene_id: str, changed: list[tuple[str, bytes]]) -> str:
    """Compute a deterministic content-addressed `op_id` for a write batch."""
    entries = sorted((path, hashlib.sha256(content).hexdigest()) for path, content in changed)
    payload = json.dumps([scene_id, entries], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _changed_files(existing: dict[str, bytes | None], files: list[tuple[str, bytes]], root: str, scene_id: str) -> list[tuple[str, bytes]]:
    internal = {revision_file_path(root, scene_id), redo_journal_file_path(root, scene_id)}
    deduped = {path: content for path, content in files if path not in internal}
    return [(path, content) for path, content in deduped.items() if existing.get(path) != content]


def _prepare_batch(
    root: str,
    scene_id: str,
    changed: list[tuple[str, bytes]],
    current_rev: int,
    applied: list[str],
    op_id: str | None,
) -> tuple[list[tuple[str, bytes]], bytes]:
    revision = current_rev + 1
    resolved_op = op_id or compute_op_id(scene_id, changed)
    next_applied = list(dict.fromkeys([*applied, resolved_op]))[-_MAX_APPLIED_OP_IDS:]
    revision_bytes = _encode_json(
        {
            "schema_version": _JOURNAL_SCHEMA_VERSION,
            "scene_id": scene_id,
            "revision": revision,
            "last_op_id": resolved_op,
            "applied_op_ids": next_applied,
        }
    )
    writes = [*changed, (revision_file_path(root, scene_id), revision_bytes)]
    total_bytes = sum(len(content) for _, content in writes)
    if total_bytes > _MAX_JOURNAL_PAYLOAD_BYTES:
        msg = f"Scene memory write batch of {total_bytes} bytes exceeds redo journal limit"
        raise ValueError(msg)
    envelope = _encode_json(
        {
            "schema_version": _JOURNAL_SCHEMA_VERSION,
            "scene_id": scene_id,
            "op_id": resolved_op,
            "base_revision": current_rev,
            "revision": revision,
            "writes": [{"path": path, "content_b64": base64.b64encode(content).decode("ascii")} for path, content in writes],
        }
    )
    return writes, envelope


def _existing_map_sync(backend: BackendProtocol, paths: list[str]) -> dict[str, bytes | None]:
    result: dict[str, bytes | None] = {}
    if not paths:
        return result
    for path, response in zip(paths, backend.download_files(paths), strict=True):
        if response.error == "file_not_found":
            result[path] = None
        elif response.error is not None or response.content is None:
            msg = f"Failed to read {path}: {response.error}"
            raise RuntimeError(msg)
        else:
            result[path] = response.content
    return result


async def _existing_map_async(backend: BackendProtocol, paths: list[str]) -> dict[str, bytes | None]:
    result: dict[str, bytes | None] = {}
    if not paths:
        return result
    for path, response in zip(paths, await backend.adownload_files(paths), strict=True):
        if response.error == "file_not_found":
            result[path] = None
        elif response.error is not None or response.content is None:
            msg = f"Failed to read {path}: {response.error}"
            raise RuntimeError(msg)
        else:
            result[path] = response.content
    return result


def commit_files_sync(
    backend: BackendProtocol,
    root: str,
    scene_id: str,
    files: list[tuple[str, bytes]],
    *,
    op_id: str | None = None,
) -> int:
    """Durably commit a batch via the redo journal; return scene `revision`.

    Only files whose bytes differ from storage are included in the batch, so a
    no-op retry writes nothing and leaves the monotonic `revision` unchanged.
    The caller is responsible for serializing calls per store.

    Args:
        backend: Backend holding scene memory files.
        root: Normalized virtual memory root.
        scene_id: Scene identifier owning the files.
        files: Target `(virtual_path, content_bytes)` writes for the batch.
        op_id: Optional explicit operation identifier; defaults to a hash of
            the changed paths and contents.

    Returns:
        Current (or newly advanced) scene revision integer.
    """
    rev_path = revision_file_path(root, scene_id)
    if not files:
        return _parse_revision(_read_text_sync(backend, rev_path), scene_id)[0]
    unique_paths = list(dict.fromkeys(path for path, _ in files))
    existing = _existing_map_sync(backend, unique_paths)
    changed = _changed_files(existing, files, root, scene_id)
    current_rev, applied = _parse_revision(_read_text_sync(backend, rev_path), scene_id)
    if not changed:
        return current_rev
    writes, envelope = _prepare_batch(root, scene_id, changed, current_rev, applied, op_id)
    _write_files_sync(backend, [(redo_journal_file_path(root, scene_id), envelope)])
    _write_files_sync(backend, writes)
    _clear_journal_sync(backend, redo_journal_file_path(root, scene_id))
    return current_rev + 1


async def commit_files_async(
    backend: BackendProtocol,
    root: str,
    scene_id: str,
    files: list[tuple[str, bytes]],
    *,
    op_id: str | None = None,
) -> int:
    """Async counterpart of `commit_files_sync` using async backend APIs."""
    rev_path = revision_file_path(root, scene_id)
    if not files:
        return _parse_revision(await _aread_text_async(backend, rev_path), scene_id)[0]
    unique_paths = list(dict.fromkeys(path for path, _ in files))
    existing = await _existing_map_async(backend, unique_paths)
    changed = _changed_files(existing, files, root, scene_id)
    current_rev, applied = _parse_revision(await _aread_text_async(backend, rev_path), scene_id)
    if not changed:
        return current_rev
    writes, envelope = _prepare_batch(root, scene_id, changed, current_rev, applied, op_id)
    await _awrite_files_async(backend, [(redo_journal_file_path(root, scene_id), envelope)])
    await _awrite_files_async(backend, writes)
    await _aclear_journal_async(backend, redo_journal_file_path(root, scene_id))
    return current_rev + 1
