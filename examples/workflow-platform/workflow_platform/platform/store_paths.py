"""Exact namespace and key mapping formulas for platform Store paths."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from langgraph.runtime import Runtime

NS_SKILLS = ("agent_platform", "skills")
NS_SCENES = ("agent_platform", "scene_mem")
ANONYMOUS_USER_ID = "local-anonymous"


def _clean_rel(rel_file: str) -> str:
    cleaned = rel_file.lstrip("/")
    if not cleaned or ".." in cleaned or "\\" in cleaned:
        msg = "相对文件路径不合法: 不能包含 .. 或反斜杠, 且不能为空"
        raise ValueError(msg)
    return cleaned


def skill_store_key(skill_id: str, version: int, frontmatter_name: str, rel_file: str) -> str:
    """Build the direct `store.aput` key after `/skills/` route prefix stripping."""
    return f"/{skill_id}/v{version}/{frontmatter_name}/{_clean_rel(rel_file)}"


def skill_virtual_source(skill_id: str, version: int) -> str:
    """Build the virtual source directory passed to `SkillsMiddleware`."""
    return f"/skills/{skill_id}/v{version}/"


def skill_store_path_in_source(frontmatter_name: str, rel_file: str) -> str:
    """Build a skill file path relative to its virtual source directory."""
    return f"{frontmatter_name}/{_clean_rel(rel_file)}"


def user_mem_namespace(rt: Runtime[Any]) -> tuple[str, ...]:
    """Resolve the per-user memory namespace from `Runtime.context`."""
    context = getattr(rt, "context", None)
    uid: object = None
    if isinstance(context, Mapping):
        uid = context.get("user_id")
    elif context is not None:
        uid = getattr(context, "user_id", None)
    text = str(uid).strip() if uid is not None and str(uid).strip() else ANONYMOUS_USER_ID
    return ("agent_platform", "user_mem", text)
