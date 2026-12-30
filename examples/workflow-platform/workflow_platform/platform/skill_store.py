# ruff: noqa: RUF001
"""Skill package validation, immutable persistence, and Store materialization."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
import yaml
from deepagents.backends.utils import create_file_data
from psycopg.types.json import Jsonb

from workflow_platform.platform.spec import SpecIssue, is_valid_skill_name
from workflow_platform.platform.store_paths import NS_SKILLS, skill_store_key

if TYPE_CHECKING:
    from langgraph.store.base import BaseStore

    from workflow_platform.platform.bootstrap import AgentPlatformContext

MAX_SKILL_FILES = 20
MAX_SKILL_FILE_BYTES = 100 * 1024
MAX_SKILL_NAME_LEN = 64
MAX_SKILL_DESC_LEN = 1024
MAX_REL_PATH_LEN = 128
ALLOWED_SKILL_SUFFIXES = frozenset({".md", ".py", ".json", ".yaml", ".yml", ".txt"})

SKILL_COLUMNS = ("skill_id", "version", "name", "description", "files", "sha256", "created_by", "created_at")
_COL_SQL = ", ".join(SKILL_COLUMNS)
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---(?:\n|$)", re.DOTALL)
_SKILL_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_MEMORY_KEY = "platform_skill_rows"
_LOCK_KEY = "platform_skill_lock"
SKILL_STORE_CACHE_KEY = "skill_store_service"
_CTRL_MIN, _DEL_CODE = 32, 127
_COLS = "skill_id, version, name, description, files, sha256, created_by, created_at"
_SQL_SELECT_SHA = (
    "SELECT skill_id, version, name, description, files, sha256, created_by, created_at FROM skill_packages WHERE skill_id = %s AND sha256 = %s"
)
_SQL_INSERT = (
    "INSERT INTO skill_packages (skill_id, version, name, description, files, sha256, created_by, created_at) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s, now()) "
    "RETURNING skill_id, version, name, description, files, sha256, created_by, created_at"
)
_SQL_LIST_ALL = (
    "SELECT skill_id, version, name, description, files, sha256, created_by, created_at FROM skill_packages ORDER BY skill_id ASC, version DESC"
)


class SkillPackageError(ValueError):
    """Aggregates every structured skill package validation issue."""

    def __init__(self, issues: list[SpecIssue]) -> None:
        """Store all `SpecIssue` items and build a Chinese summary message."""
        self.issues = issues
        summary = "; ".join(f"{item['field']}: {item['message_zh']}" for item in issues[:5]) or "技能包校验失败"
        super().__init__(summary)


def _issue(field: str, message_zh: str, code: str = "skill_package") -> SpecIssue:
    return SpecIssue(field=field, message_zh=message_zh, code=code)


def _check_rel_file(rel: str, content: object) -> list[SpecIssue]:
    field = f"files.{rel}"
    issues: list[SpecIssue] = []
    if not rel or len(rel) > MAX_REL_PATH_LEN:
        issues.append(_issue(field, f"文件路径长度须在 1–{MAX_REL_PATH_LEN} 字符之间: {rel}"))
    if rel.startswith("/"):
        issues.append(_issue(field, f"文件路径不能以 / 开头: {rel}"))
    if "\\" in rel:
        issues.append(_issue(field, f"文件路径不能包含反斜杠 \\: {rel}"))
    if ".." in rel:
        issues.append(_issue(field, f"文件路径不能包含 .. 目录穿越: {rel}"))
    if any(ord(c) < _CTRL_MIN or ord(c) == _DEL_CODE for c in rel):
        issues.append(_issue(field, f"文件路径不能包含控制字符: {rel!r}"))
    if Path(rel).suffix not in ALLOWED_SKILL_SUFFIXES:
        allowed = "/".join(sorted(ALLOWED_SKILL_SUFFIXES))
        issues.append(_issue(field, f"文件 {rel} 扩展名不在允许范围内（仅允许 {allowed}）"))
    if not isinstance(content, str):
        issues.append(_issue(field, f"文件 {rel} 内容必须为文本字符串"))
    elif len(content.encode("utf-8")) > MAX_SKILL_FILE_BYTES:
        issues.append(_issue(field, f"文件 {rel} 大小超过单文件 100KB 上限"))
    return issues


def _parse_frontmatter(text: str, issues: list[SpecIssue]) -> tuple[str, str]:
    clean = text.lstrip("\ufeff")
    match = _FRONTMATTER_RE.match(clean)
    if match is None:
        issues.append(_issue("frontmatter", "SKILL.md 必须以 --- 分隔的 YAML frontmatter 开头"))
        return "", ""
    try:
        meta = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        issues.append(_issue("frontmatter", "SKILL.md frontmatter 不是合法的 YAML 格式"))
        return "", ""
    if not isinstance(meta, dict):
        issues.append(_issue("frontmatter", "SKILL.md frontmatter 内容必须是键值映射对象"))
        return "", ""
    raw_name = meta.get("name")
    name = raw_name if isinstance(raw_name, str) else ""
    if not (1 <= len(name) <= MAX_SKILL_NAME_LEN and is_valid_skill_name(name)):
        issues.append(
            _issue(
                "frontmatter.name",
                "技能 name 须为 1–64 位小写字母或数字组成的名称（可含单个连字符，禁首尾或连续连字符，且与目录名一致）",
            )
        )
    raw_desc = meta.get("description")
    desc = raw_desc if isinstance(raw_desc, str) else ""
    if not desc.strip() or len(desc) > MAX_SKILL_DESC_LEN:
        issues.append(_issue("frontmatter.description", f"技能 description 不能为空且长度不能超过 {MAX_SKILL_DESC_LEN} 字符"))
    return name, desc


def validate_skill_files(files: Mapping[str, Any]) -> tuple[str, str]:
    """Validate all files in a skill package and return `(name, description)` from frontmatter."""
    if not isinstance(files, Mapping) or not files:
        raise SkillPackageError([_issue("files", "技能包文件映射必须是非空的相对路径 -> 文本映射")])
    issues: list[SpecIssue] = []
    if len(files) > MAX_SKILL_FILES:
        issues.append(_issue("files", f"单个技能包最多包含 {MAX_SKILL_FILES} 个文件（当前 {len(files)} 个）"))
    if "SKILL.md" not in files:
        issues.append(_issue("files", "技能包根目录必须包含 SKILL.md"))
    for rel, content in files.items():
        issues.extend(_check_rel_file(str(rel), content))
    name, desc = "", ""
    if isinstance(files.get("SKILL.md"), str):
        name, desc = _parse_frontmatter(files["SKILL.md"], issues)
    if issues:
        raise SkillPackageError(issues)
    return name, desc


def compute_skill_sha256(name: str, description: str, files: Mapping[str, str]) -> str:
    """Compute canonical sha256 of normalized name, description, and sorted files."""
    canonical = json.dumps(
        {"name": name, "description": description, "files": dict(sorted(files.items()))},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _row_dict(row: Sequence[object]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in zip(SKILL_COLUMNS, row, strict=True):
        if isinstance(value, datetime):
            out[key] = value.isoformat()
        elif key == "files":
            out[key] = json.loads(value) if isinstance(value, str) else value
        else:
            out[key] = value
    return out


def _pg_fetch_by_sha(dsn: str, skill_id: str, sha256: str) -> dict[str, Any] | None:
    with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute(_SQL_SELECT_SHA, (skill_id, sha256))
        row = cur.fetchone()
        return _row_dict(row) if row is not None else None


def _pg_insert_package(dsn: str, row_base: Mapping[str, Any]) -> dict[str, Any]:
    with psycopg.connect(dsn, connect_timeout=5) as conn, conn.transaction(), conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (row_base["skill_id"],))
        cur.execute(
            _SQL_SELECT_SHA,
            (row_base["skill_id"], row_base["sha256"]),
        )
        existing = cur.fetchone()
        if existing is not None:
            return _row_dict(existing)
        cur.execute("SELECT COALESCE(MAX(version), 0) + 1 FROM skill_packages WHERE skill_id = %s", (row_base["skill_id"],))
        fetched = cur.fetchone()
        version = int(fetched[0]) if fetched is not None else 1
        cur.execute(
            _SQL_INSERT,
            (
                row_base["skill_id"],
                version,
                row_base["name"],
                row_base["description"],
                Jsonb(dict(row_base["files"])),
                row_base["sha256"],
                row_base["created_by"],
            ),
        )
        row = cur.fetchone()
        if row is None:
            msg = "技能包版本写入 Postgres 后未返回数据行"
            raise ValueError(msg)
        return _row_dict(row)


def _pg_list_all(dsn: str) -> list[dict[str, Any]]:
    with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
        cur.execute(_SQL_LIST_ALL)
        return [_row_dict(r) for r in cur.fetchall()]


def _memory_rows(ctx: AgentPlatformContext) -> dict[tuple[str, int], dict[str, Any]]:
    existing = ctx.extras.get(_MEMORY_KEY)
    if isinstance(existing, dict):
        return existing
    created: dict[tuple[str, int], dict[str, Any]] = {}
    ctx.extras[_MEMORY_KEY] = created
    return created


def _memory_lock(ctx: AgentPlatformContext) -> asyncio.Lock:
    lock = ctx.extras.get(_LOCK_KEY)
    if isinstance(lock, asyncio.Lock):
        return lock
    created = asyncio.Lock()
    ctx.extras[_LOCK_KEY] = created
    return created


async def _all_rows(ctx: AgentPlatformContext) -> list[dict[str, Any]]:
    if ctx.pg_dsn:
        return await asyncio.to_thread(_pg_list_all, ctx.pg_dsn)
    return list(_memory_rows(ctx).values())


async def list_skill_version_rows(ctx: AgentPlatformContext, skill_id: str) -> list[dict[str, Any]]:
    """List all immutable versions of one skill in `version` DESC order."""
    rows = [row for row in await _all_rows(ctx) if row["skill_id"] == skill_id]
    rows.sort(key=lambda r: int(r["version"]), reverse=True)
    return rows


def get_skill_store(ctx: AgentPlatformContext) -> SkillStore:
    """Return the context-cached `SkillStore` singleton."""
    cached = ctx.extras.get(SKILL_STORE_CACHE_KEY)
    if isinstance(cached, SkillStore):
        return cached
    service = SkillStore(ctx)
    ctx.extras[SKILL_STORE_CACHE_KEY] = service
    return service


async def _materialize(store: BaseStore, skill_id: str, version: int, name: str, files: Mapping[str, str]) -> list[str]:
    keys: list[str] = []
    for rel, content in sorted(files.items()):
        key = skill_store_key(skill_id, version, name, rel)
        await store.aput(NS_SKILLS, key, create_file_data(content))
        keys.append(key)
    return keys


class SkillStore:
    """Manages immutable skill packages and Store key materialization."""

    def __init__(self, ctx: AgentPlatformContext) -> None:
        """Bind the platform context."""
        self.ctx = ctx

    async def save_package(self, *, skill_id: str, package_spec: Mapping[str, Any], created_by: str = "") -> dict[str, Any]:
        """Validate a package and save an immutable version, idempotent on `(skill_id, sha256)`."""
        if self.ctx is None:
            msg = "SkillStore.save_package 尚未绑定平台上下文"
            raise NotImplementedError(msg)
        raw_files = package_spec.get("files") if isinstance(package_spec, Mapping) else None
        name, description = validate_skill_files(raw_files or {})
        clean_files = {str(k): str(v) for k, v in (raw_files or {}).items()}
        given_id = (skill_id or "").strip()
        if given_id and not _SKILL_ID_RE.fullmatch(given_id):
            raise SkillPackageError([_issue("skill_id", "skill_id 格式不合法：须以小写字母开头，仅含小写字母、数字、下划线或连字符，长度 1–64 位")])
        resolved_id = given_id or name
        sha256 = compute_skill_sha256(name, description, clean_files)
        row: dict[str, Any]
        if self.ctx.pg_dsn:
            existing = await asyncio.to_thread(_pg_fetch_by_sha, self.ctx.pg_dsn, resolved_id, sha256)
            row = existing or await asyncio.to_thread(
                _pg_insert_package,
                self.ctx.pg_dsn,
                {
                    "skill_id": resolved_id,
                    "name": name,
                    "description": description,
                    "files": clean_files,
                    "sha256": sha256,
                    "created_by": str(created_by or ""),
                },
            )
        else:
            async with _memory_lock(self.ctx):
                store = _memory_rows(self.ctx)
                existing_row = next((r for (sid, _), r in store.items() if sid == resolved_id and r["sha256"] == sha256), None)
                if existing_row is None:
                    version = max((v for (sid, v) in store if sid == resolved_id), default=0) + 1
                    row = {
                        "skill_id": resolved_id,
                        "version": version,
                        "name": name,
                        "description": description,
                        "files": dict(clean_files),
                        "sha256": sha256,
                        "created_by": str(created_by or ""),
                        "created_at": datetime.now(UTC).isoformat(),
                    }
                    store[(resolved_id, version)] = copy.deepcopy(row)
                else:
                    row = copy.deepcopy(existing_row)
        await _materialize(self.ctx.store, resolved_id, int(row["version"]), name, clean_files)
        return row

    async def list_packages(self) -> list[dict[str, Any]]:
        """List only the latest version of each skill package with `available_versions` DESC."""
        if self.ctx is None:
            msg = "SkillStore.list_packages 尚未绑定平台上下文"
            raise NotImplementedError(msg)
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in await _all_rows(self.ctx):
            grouped.setdefault(str(row["skill_id"]), []).append(row)
        out: list[dict[str, Any]] = []
        for group in grouped.values():
            group.sort(key=lambda r: int(r["version"]), reverse=True)
            head = copy.deepcopy(group[0])
            head["available_versions"] = [int(r["version"]) for r in group]
            out.append(head)
        return sorted(out, key=lambda r: str(r["skill_id"]))

    async def get_version(self, skill_id: str, version: int | None = None) -> dict[str, Any] | None:
        """Fetch a specific immutable skill version or the latest version when `None`."""
        if self.ctx is None:
            msg = "SkillStore.get_version 尚未绑定平台上下文"
            raise NotImplementedError(msg)
        rows = await list_skill_version_rows(self.ctx, skill_id)
        if not rows:
            return None
        if version is None:
            return copy.deepcopy(rows[0])
        found = next((r for r in rows if int(r["version"]) == int(version)), None)
        return copy.deepcopy(found) if found is not None else None

    async def write_skill_to_store(self, *, skill_id: str, version: int) -> list[str]:
        """Re-materialize an immutable skill version's files into the platform Store."""
        if self.ctx is None:
            msg = "SkillStore.write_skill_to_store 尚未绑定平台上下文"
            raise NotImplementedError(msg)
        row = await self.get_version(skill_id, version)
        if row is None:
            msg = f"技能包版本不存在 (skill_id={skill_id}, version={version})"
            raise ValueError(msg)
        return await _materialize(self.ctx.store, skill_id, version, str(row["name"]), dict(row["files"]))
