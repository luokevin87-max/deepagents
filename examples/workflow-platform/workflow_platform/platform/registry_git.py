# ruff: noqa: RUF001 - Chinese error messages use full-width punctuation.
"""Local git registry writer for immutable agent version YAML files."""

from __future__ import annotations

import asyncio
import fcntl
import re
import shutil
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from workflow_platform.platform.spec import AGENT_ID_PATTERN

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

_GIT_TIMEOUT_SECONDS = 15
_STDERR_LIMIT = 500
_GIT_USER_NAME = "DeepAgents Registry"
_GIT_USER_EMAIL = "registry@deepagents.local"
_MIN_VERSION = 1

_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.RLock] = {}


def _lock_for_path(root_dir: Path) -> threading.RLock:
    key = str(root_dir)
    with _LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


class LocalGitRegistry:
    """Maintains the local YAML registry repository in an external directory."""

    def __init__(self, root_dir: Path | str, *, mode: str = "local_git") -> None:
        """Store absolute root path, storage mode, and process-wide shared directory lock."""
        self.root_dir = Path(root_dir).expanduser().resolve()
        self.mode = mode
        self._lock = _lock_for_path(self.root_dir)
        self._git_bin = shutil.which("git")

    def _run_git(self, args: Sequence[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
        if self._git_bin is None:
            msg = "系统未找到 git 命令，请先安装 git，或将 registry_mode 配置为纯 PG 模式（pg_only）"
            raise RuntimeError(msg)
        cmd = [
            self._git_bin,
            "-c",
            f"user.name={_GIT_USER_NAME}",
            "-c",
            f"user.email={_GIT_USER_EMAIL}",
            *args,
        ]
        try:
            proc = subprocess.run(  # noqa: S603 - fixed git binary invoked with argv list and shell=False
                cmd,
                cwd=str(self.root_dir),
                timeout=_GIT_TIMEOUT_SECONDS,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
                shell=False,
            )
        except subprocess.TimeoutExpired as exc:
            msg = f"git 子命令执行超时（>{_GIT_TIMEOUT_SECONDS} 秒）: {args[0] if args else ''}"
            raise RuntimeError(msg) from exc
        if check and proc.returncode != 0:
            stderr = (proc.stderr or "")[:_STDERR_LIMIT].strip()
            msg = f"git {args[0] if args else ''} 执行失败（退出码 {proc.returncode}）: {stderr}"
            raise RuntimeError(msg)
        return proc

    @contextmanager
    def _flock(self) -> Generator[None, None, None]:
        lock_path = self.root_dir / ".git" / "registry-write.lock"
        with lock_path.open("a", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _has_head_sync(self) -> bool:
        return self._run_git(["rev-parse", "--verify", "HEAD"], check=False).returncode == 0

    def _init_git_dir_locked(self) -> None:
        if not (self.root_dir / ".git").is_dir():
            self.root_dir.mkdir(parents=True, exist_ok=True)
            self._run_git(["init"])

    def _ensure_baseline_in_flock(self) -> None:
        if not self._has_head_sync():
            self._run_git(["commit", "--allow-empty", "-m", "chore(registry): initial baseline"])

    def _ensure_ready_sync(self) -> None:
        with self._lock:
            self._init_git_dir_locked()
            with self._flock():
                self._ensure_baseline_in_flock()

    async def ensure_ready(self) -> None:
        """Initialize repository with a fixed-identity baseline commit if missing (idempotent)."""
        if self.mode != "local_git":
            return
        if self._git_bin is None:
            msg = "系统未找到 git 命令，无法初始化本地 Git 载体；请安装 git，或将 registry_mode 配置为纯 PG 模式（pg_only）"
            raise RuntimeError(msg)
        await asyncio.to_thread(self._ensure_ready_sync)

    @staticmethod
    def _norm(text: str) -> str:
        return text.replace("\r\n", "\n")

    def _commit_in_flock(self, agent_id: str, version: int, agent_yaml: str, config_yaml: str) -> str:
        rel_agent = f"agents/{agent_id}.yaml"
        rel_config = f"configs/{agent_id}/v{version}.yaml"

        # Immutable version check BEFORE touching any working tree files.
        exists = self._run_git(["cat-file", "-e", f"HEAD:{rel_config}"], check=False).returncode == 0
        if exists:
            committed = self._run_git(["show", f"HEAD:{rel_config}"]).stdout
            if self._norm(committed) != self._norm(config_yaml):
                msg = f"不可变版本配置文件 {rel_config} 已存在且内容不同，拒绝覆盖"
                raise ValueError(msg)
            return self._run_git(["log", "-1", "--format=%H", "--", rel_config]).stdout.strip()

        agent_path = self.root_dir / rel_agent
        config_path = self.root_dir / rel_config
        agent_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.parent.mkdir(parents=True, exist_ok=True)
        agent_path.write_text(agent_yaml, encoding="utf-8")
        config_path.write_text(config_yaml, encoding="utf-8")

        self._run_git(["add", "--", rel_agent, rel_config])
        cached_diff = self._run_git(["diff", "--cached", "--quiet", "--", rel_agent, rel_config], check=False)
        if cached_diff.returncode != 0:
            self._run_git(["commit", "-m", f"feat(registry): publish {agent_id} v{version}"])
        return self._run_git(["log", "-1", "--format=%H", "--", rel_config]).stdout.strip()

    def _commit_sync(self, agent_id: str, version: int, agent_yaml: str, config_yaml: str) -> str:
        with self._lock:
            self._init_git_dir_locked()
            with self._flock():
                self._ensure_baseline_in_flock()
                return self._commit_in_flock(agent_id, version, agent_yaml, config_yaml)

    async def commit_agent_version(self, agent_id: str, version: int, *, agent_yaml: str, config_yaml: str) -> str:
        """Commit only the two YAML paths for one immutable version and return its commit SHA.

        Uses a shared per-directory `threading.RLock` plus `.git/registry-write.lock` flock inside
        one worker thread so multiple instances, event loops, threads, and processes are safe.
        Re-committing an already committed identical `v<version>.yaml` returns the original
        commit SHA without writing files or creating commits; different content is rejected.
        """
        if not isinstance(agent_id, str) or not re.fullmatch(AGENT_ID_PATTERN, agent_id):
            msg = f"非法的 agent_id，不能用于 Git 文件路径: {agent_id!r}"
            raise ValueError(msg)
        if isinstance(version, bool) or not isinstance(version, int) or version < _MIN_VERSION:
            msg = f"版本号必须是 >= {_MIN_VERSION} 的正整数: {version!r}"
            raise ValueError(msg)
        if self.mode != "local_git":
            return ""
        return await asyncio.to_thread(self._commit_sync, agent_id, version, agent_yaml, config_yaml)
