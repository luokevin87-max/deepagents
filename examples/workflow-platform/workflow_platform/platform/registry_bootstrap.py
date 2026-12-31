"""Registry startup bootstrap entrypoint and registry configuration loading."""

from __future__ import annotations

import os
import re
import secrets
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

from workflow_platform.platform.registry_git import LocalGitRegistry

if TYPE_CHECKING:
    from collections.abc import Mapping
    from contextlib import AsyncExitStack

    from workflow_platform.platform.bootstrap import AgentPlatformContext

DEFAULT_REGISTRY_DIR = "/data/registry"
DEFAULT_REGISTRY_MODE = "local_git"
LOCAL_FALLBACK_DIRNAME = "deepagents_registry_local"


class RegistryConfig(TypedDict):
    """Resolved registry configuration."""

    registry_dir: str
    registry_mode: str
    owner_directory: tuple[str, ...]
    internal_eval_token: str


def _env_first(env: Mapping[str, str], keys: tuple[str, ...], default: str = "") -> str:
    for key in keys:
        value = env.get(key)
        if value is not None and value.strip():
            return value.strip()
    return default


def _parse_owners(raw: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(item.strip() for item in re.split(r"[,\n]+", raw) if item.strip()))


def _load_registry_config(env: Mapping[str, str] | None = None) -> RegistryConfig:
    """Load registry configuration from environment variables.

    Deployment default directory is `/data/registry` (`PLATFORM_REGISTRY_DIR` or `REGISTRY_DIR`).
    When not explicitly set, a stable per-machine system temporary directory
    `deepagents_registry_local` (outside any repository) is used. Git initialization is lazy on
    first commit so startup never spawns git subprocesses or creates temporary directories.
    """
    source = os.environ if env is None else env
    explicit_dir = _env_first(source, ("PLATFORM_REGISTRY_DIR", "REGISTRY_DIR"))
    default_local = Path(tempfile.gettempdir()).resolve() / LOCAL_FALLBACK_DIRNAME
    registry_dir = str(Path(explicit_dir).expanduser().resolve()) if explicit_dir else str(default_local)
    mode = _env_first(source, ("PLATFORM_REGISTRY_MODE", "REGISTRY_MODE"), DEFAULT_REGISTRY_MODE)
    owners = _parse_owners(_env_first(source, ("PLATFORM_OWNER_DIRECTORY", "AGENT_OWNER_DIRECTORY")))
    token = _env_first(source, ("PLATFORM_INTERNAL_EVAL_TOKEN",))
    return {
        "registry_dir": registry_dir,
        "registry_mode": mode,
        "owner_directory": owners,
        "internal_eval_token": token,
    }


def resolve_owner_directory(ctx: AgentPlatformContext) -> tuple[str, ...]:
    """Resolve owner directory dynamically (env overrides extras, then extras)."""
    env_raw = os.environ.get("PLATFORM_OWNER_DIRECTORY") or os.environ.get("AGENT_OWNER_DIRECTORY")
    if env_raw is not None and env_raw.strip():
        return _parse_owners(env_raw)
    cached = ctx.extras.get("owner_directory")
    if isinstance(cached, (tuple, list)):
        return tuple(str(item) for item in cached if str(item).strip())
    return ()


def resolve_internal_eval_token(ctx: AgentPlatformContext) -> str:
    """Resolve internal evaluation token: explicit extras > env var > startup random token.

    Startup without env or explicit extras generates a cryptographically random token kept only
    in memory (`ctx.extras`); no hardcoded public token exists.
    """
    extra_token = ctx.extras.get("internal_eval_token")
    ephemeral = bool(ctx.extras.get("internal_eval_token_ephemeral"))
    if isinstance(extra_token, str) and extra_token and not ephemeral:
        return extra_token
    env_token = os.environ.get("PLATFORM_INTERNAL_EVAL_TOKEN")
    if env_token and env_token.strip():
        return env_token.strip()
    if isinstance(extra_token, str) and extra_token:
        return extra_token
    fresh = secrets.token_urlsafe(32)
    ctx.extras["internal_eval_token"] = fresh
    ctx.extras["internal_eval_token_ephemeral"] = True
    return fresh


async def init_registry_bootstrap(ctx: AgentPlatformContext, stack: AsyncExitStack) -> None:
    """Initialize lazy `LocalGitRegistry` config and random internal token without git subprocesses.

    Git repository initialization and baseline commit run lazily inside the first
    `commit_agent_version` call under process and file locks. Pure-PG mode (`pg_only`) disables
    the Git carrier (`git_carrier_enabled=False`) and publishes with empty `yaml_commit_sha`.
    """
    _ = stack
    cfg = _load_registry_config()
    git_registry = LocalGitRegistry(cfg["registry_dir"], mode=cfg["registry_mode"])
    ctx.extras["git_registry"] = git_registry
    ctx.extras["registry_mode"] = cfg["registry_mode"]
    ctx.extras["git_carrier_enabled"] = cfg["registry_mode"] == "local_git"
    ctx.extras["git_registry_error"] = ""
    ctx.extras["owner_directory"] = cfg["owner_directory"]

    existing_token = ctx.extras.get("internal_eval_token")
    if isinstance(existing_token, str) and existing_token and not ctx.extras.get("internal_eval_token_ephemeral"):
        return
    if cfg["internal_eval_token"]:
        ctx.extras["internal_eval_token"] = cfg["internal_eval_token"]
        ctx.extras["internal_eval_token_ephemeral"] = False
    else:
        ctx.extras["internal_eval_token"] = secrets.token_urlsafe(32)
        ctx.extras["internal_eval_token_ephemeral"] = True
