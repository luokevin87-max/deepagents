"""Offline tests for LocalGitRegistry on isolated tmp_path repositories only."""

from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from pathlib import Path

from workflow_platform.platform.registry_git import LocalGitRegistry

GIT_BIN = shutil.which("git") or "git"
EXPECTED_AUTHOR = "DeepAgents Registry <registry@deepagents.local>"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(  # noqa: S603 - local test git argv on pytest tmp_path repo
        [GIT_BIN, "-C", str(cwd), *args],
        timeout=15,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _commit_files(repo: Path, sha: str) -> set[str]:
    out = _git(repo, "show", "--name-only", "--format=", sha)
    return {line.strip() for line in out.splitlines() if line.strip()}


async def test_ensure_ready_is_idempotent_with_baseline_commit(tmp_path: Path) -> None:
    root = tmp_path / "registry"
    reg = LocalGitRegistry(root, mode="local_git")
    assert reg.root_dir.is_absolute() and reg.root_dir == root.resolve()
    await reg.ensure_ready()
    await reg.ensure_ready()
    assert (root / ".git").is_dir()
    assert _git(root, "rev-list", "--count", "HEAD") == "1"
    assert _git(root, "log", "-1", "--format=%s") == "chore(registry): initial baseline"
    assert _git(root, "log", "-1", "--format=%an <%ae>") == EXPECTED_AUTHOR


async def test_commit_paths_idempotent_reuse_and_path_traversal_guard(tmp_path: Path) -> None:
    root = tmp_path / "reg"
    reg = LocalGitRegistry(root)
    await reg.ensure_ready()
    sha1 = await reg.commit_agent_version("agent_alpha", 1, agent_yaml="agent: alpha\nv: 1\n", config_yaml="prompt: one\n")
    assert re.fullmatch(r"[0-9a-f]{40}", sha1)
    assert (root / "agents/agent_alpha.yaml").read_text(encoding="utf-8") == "agent: alpha\nv: 1\n"
    assert (root / "configs/agent_alpha/v1.yaml").read_text(encoding="utf-8") == "prompt: one\n"
    assert _commit_files(root, sha1) == {"agents/agent_alpha.yaml", "configs/agent_alpha/v1.yaml"}

    repeat_sha = await reg.commit_agent_version("agent_alpha", 1, agent_yaml="agent: alpha\nv: 1\n", config_yaml="prompt: one\n")
    assert repeat_sha == sha1
    assert _git(root, "rev-list", "--count", "HEAD") == "2"  # baseline + one feature commit

    sha_v2 = await reg.commit_agent_version("agent_alpha", 2, agent_yaml="agent: alpha\nv: 2\n", config_yaml="prompt: two\n")
    assert sha_v2 != sha1 and len(sha_v2) == 40
    assert (root / "configs/agent_alpha/v1.yaml").read_text(encoding="utf-8") == "prompt: one\n"

    for bad_id in ("../evil", "/abs/path", "AUpper", "x"):
        with pytest.raises(ValueError, match="非法"):
            await reg.commit_agent_version(bad_id, 1, agent_yaml="a", config_yaml="c")
    for bad_ver in (0, -1, True, "1"):  # type: ignore[list-item]
        with pytest.raises(ValueError, match="正整数"):
            await reg.commit_agent_version("agent_ok", bad_ver, agent_yaml="a", config_yaml="c")


async def test_commit_never_sweeps_unrelated_files(tmp_path: Path) -> None:
    root = tmp_path / "reg_unrel"
    reg = LocalGitRegistry(root)
    await reg.ensure_ready()
    unrelated = root / "unrelated.txt"
    unrelated.write_text("keep me untracked", encoding="utf-8")
    sha = await reg.commit_agent_version("agent_clean", 1, agent_yaml="a: 1\n", config_yaml="b: 1\n")
    assert _commit_files(root, sha) == {"agents/agent_clean.yaml", "configs/agent_clean/v1.yaml"}
    status = _git(root, "status", "--porcelain", "--", "unrelated.txt")
    assert status.startswith("??") and unrelated.read_text(encoding="utf-8") == "keep me untracked"


async def test_ten_concurrent_commits_and_duplicate_tasks_no_lock_errors(tmp_path: Path) -> None:
    root = tmp_path / "reg_concurrent"
    reg = LocalGitRegistry(root)
    await reg.ensure_ready()

    async def one(idx: int) -> tuple[int, str]:
        aid = f"agent_c{idx:02d}"
        sha = await reg.commit_agent_version(
            aid,
            idx + 1,
            agent_yaml=f"agent: {aid}\nversion: {idx + 1}\n",
            config_yaml=f"prompt: unique-{idx}\n",
        )
        return idx, sha

    async def dup(_n: int) -> str:
        return await reg.commit_agent_version("agent_dup", 99, agent_yaml="dup: true\n", config_yaml="same: content\n")

    results: list[Any] = await asyncio.gather(*(one(i) for i in range(10)), *(dup(i) for i in range(5)))
    distinct_results = results[:10]
    dup_results = results[10:]
    distinct_shas = [sha for _, sha in distinct_results]
    assert len(set(distinct_shas)) == 10
    assert len(set(dup_results)) == 1

    for idx, sha in distinct_results:
        aid = f"agent_c{idx:02d}"
        files = _commit_files(root, sha)
        assert files == {f"agents/{aid}.yaml", f"configs/{aid}/v{idx + 1}.yaml"}, files

    for dsha in set(dup_results):
        assert _commit_files(root, dsha) == {"agents/agent_dup.yaml", "configs/agent_dup/v99.yaml"}

    dup_content_sha = _git(root, "log", "--format=%H", "--", "configs/agent_dup/v99.yaml")
    assert dup_content_sha == next(iter(set(dup_results)))
    assert not list(root.glob("*.lock"))
    assert _git(root, "log", "-1", "--format=%an <%ae>") == EXPECTED_AUTHOR


async def test_pg_only_mode_and_missing_git_error(tmp_path: Path) -> None:
    pg_root = tmp_path / "pg_only_reg"
    pg_reg = LocalGitRegistry(pg_root, mode="pg_only")
    await pg_reg.ensure_ready()
    assert not (pg_root / ".git").exists()
    assert await pg_reg.commit_agent_version("agent_pg", 1, agent_yaml="a", config_yaml="b") == ""
    assert not (pg_root / "agents/agent_pg.yaml").exists()

    missing_git_reg = LocalGitRegistry(tmp_path / "no_git", mode="local_git")
    missing_git_reg._git_bin = None
    with pytest.raises(RuntimeError, match="git"):
        await missing_git_reg.ensure_ready()
