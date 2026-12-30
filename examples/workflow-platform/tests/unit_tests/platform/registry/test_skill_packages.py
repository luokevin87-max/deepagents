"""Offline tests for skill package validation, versioning, and Store roundtrip."""

from __future__ import annotations

from typing import Any, cast

import pytest
from deepagents.backends import CompositeBackend, StoreBackend
from deepagents.middleware.skills import SkillsMiddleware
from fastapi.testclient import TestClient

from workflow_platform.platform.skill_store import (
    MAX_SKILL_FILE_BYTES,
    MAX_SKILL_FILES,
    SkillPackageError,
    validate_skill_files,
)
from workflow_platform.platform.store_paths import NS_SKILLS, skill_store_key, skill_virtual_source
from workflow_platform.server.app import create_app


def _files(name: str = "my-skill", desc: str = "示例技能描述", extra: str = "参考正文") -> dict[str, str]:
    return {
        "SKILL.md": f"---\nname: {name}\ndescription: {desc}\n---\n\n# 技能正文\n{extra}\n",
        "ref.md": f"参考资料: {extra}\n",
    }


def test_skill_validation_all_branches_and_multi_issues() -> None:
    validate_skill_files(_files(name="my-skill"))
    for bad_name in ("Bad", "-a", "a-", "a--b", "", "a" * 65):
        with pytest.raises(SkillPackageError) as exc_info:
            validate_skill_files(_files(name=bad_name))
        assert any(i["field"] == "frontmatter.name" for i in exc_info.value.issues)

    cases: list[tuple[dict[str, Any], str]] = [
        ({"ref.md": "x"}, "files"),
        ({"SKILL.md": "no frontmatter"}, "frontmatter"),
        ({"SKILL.md": "---\n[unclosed\n---\n"}, "frontmatter"),
        ({"SKILL.md": "---\n- list\n---\n"}, "frontmatter"),
        (_files(desc=""), "frontmatter.description"),
        (_files(desc="a" * 1025), "frontmatter.description"),
        ({**_files(), "../x.md": "bad"}, "files.../x.md"),
        ({**_files(), "/abs.md": "bad"}, "files./abs.md"),
        ({**_files(), "a\\b.md": "bad"}, "files.a\\b.md"),
        ({**_files(), "a\x01.md": "bad"}, "files.a\x01.md"),
        ({**_files(), ("a" * 126) + ".md": "bad"}, f"files.{('a' * 126) + '.md'}"),
        ({**_files(), "run.sh": "echo 1"}, "files.run.sh"),
        ({**_files(), "bin.exe": "x"}, "files.bin.exe"),
        ({**_files(), "big.txt": "x" * (MAX_SKILL_FILE_BYTES + 1)}, "files.big.txt"),
        ({**_files(), **{f"f{i}.txt": "x" for i in range(MAX_SKILL_FILES)}}, "files"),
        ({}, "files"),
    ]
    for payload, expected_field in cases:
        with pytest.raises(SkillPackageError) as exc_info:
            validate_skill_files(cast("dict[str, Any]", payload))
        issues = exc_info.value.issues
        assert any(i["field"] == expected_field and i["message_zh"] for i in issues), (expected_field, issues)


def test_skill_multiple_issues_reported_together_via_api() -> None:
    with TestClient(create_app()) as client:
        bad_files = {
            "ref.md": "x",
            "a/bad.sh": "bad",
            "../evil.md": "bad",
        }
        resp = client.post("/api/v1/agent-skills", json={"skill_id": "multi_bad", "files": bad_files})
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail["message_zh"] == "技能包校验失败"
        fields = {i["field"] for i in detail["issues"]}
        assert {"files", "files.a/bad.sh", "files.../evil.md"} <= fields
        assert all(i["message_zh"] for i in detail["issues"])


def test_skill_immutable_versions_sha_idempotency_and_middleware_roundtrip() -> None:
    with TestClient(create_app()) as client:
        files = _files()
        s1 = client.post("/api/v1/agent-skills", json={"skill_id": "round_skill", "files": files})
        assert s1.status_code == 200 and s1.json()["version"] == 1
        sha1 = s1.json()["sha256"]
        assert len(sha1) == 64

        reordered = {"ref.md": files["ref.md"], "SKILL.md": files["SKILL.md"]}
        s1_dup = client.post("/api/v1/agent-skills", json={"skill_id": "round_skill", "files": reordered})
        assert s1_dup.status_code == 200 and s1_dup.json()["version"] == 1
        listed = client.get("/api/v1/agent-skills").json()["skills"]
        mine = next(s for s in listed if s["skill_id"] == "round_skill")
        assert mine["version"] == 1 and mine["available_versions"] == [1]

        s2 = client.post("/api/v1/agent-skills", json={"skill_id": "round_skill", "files": _files(extra="第二版更新")})
        assert s2.json()["version"] == 2 and s2.json()["sha256"] != sha1
        old = client.get("/api/v1/agent-skills/round_skill?version=1").json()
        assert old["files"] == files and old["sha256"] == sha1
        latest = client.get("/api/v1/agent-skills/round_skill").json()
        assert latest["version"] == 2
        top_list = next(s for s in client.get("/api/v1/agent-skills").json()["skills"] if s["skill_id"] == "round_skill")
        assert top_list["version"] == 2 and top_list["available_versions"] == [2, 1]
        versions = client.get("/api/v1/agent-skills/round_skill/versions").json()["versions"]
        assert [v["version"] for v in versions] == [2, 1]

        assert client.get("/api/v1/agent-skills/round_skill?version=99").status_code == 404
        assert client.get("/api/v1/agent-skills/never_exist").status_code == 404
        assert client.get("/api/v1/agent-skills/never_exist/versions").status_code == 404

        ctx = client.app.state.agent_platform
        key = skill_store_key("round_skill", 2, "my-skill", "SKILL.md")

        async def _verify_store() -> None:
            item = await ctx.store.aget(NS_SKILLS, key)
            assert item is not None and "第二版更新" in item.value["content"]
            skill_backend = StoreBackend(store=ctx.store, namespace=lambda _rt: NS_SKILLS)
            composite = CompositeBackend(default=skill_backend, routes={"/skills/": skill_backend})
            read = await composite.aread("/skills/round_skill/v2/my-skill/SKILL.md")
            assert read.error is None and read.file_data is not None
            assert "第二版更新" in read.file_data["content"]
            ls = await composite.als("/skills/round_skill/v2/")
            assert "/skills/round_skill/v2/my-skill/" in [entry["path"] for entry in ls.entries]

            mw = SkillsMiddleware(backend=composite, sources=[skill_virtual_source("round_skill", 2)])
            update = await mw.abefore_agent({"messages": []}, cast("Any", None), {})  # type: ignore[arg-type]
            assert update is not None
            assert not update.get("skills_load_errors")
            meta = update["skills_metadata"]
            assert any(m["name"] == "my-skill" and m["description"] == "示例技能描述" for m in meta)

            # Old v1 directory remains immutable for pinned sessions.
            mw_v1 = SkillsMiddleware(backend=composite, sources=[skill_virtual_source("round_skill", 1)])
            upd_v1 = await mw_v1.abefore_agent({"messages": []}, cast("Any", None), {})  # type: ignore[arg-type]
            assert upd_v1 is not None
            assert all(m["description"] == "示例技能描述" for m in upd_v1["skills_metadata"])
            old_read = await composite.aread("/skills/round_skill/v1/my-skill/SKILL.md")
            assert old_read.file_data is not None and "第二版更新" not in old_read.file_data["content"]

        client.portal.call(_verify_store)
