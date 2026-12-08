import asyncio
import hashlib
import json
from types import SimpleNamespace
from typing import Literal

import huggingface_hub
import pytest

import trackio
from trackio import deploy, mcp_skills


def _write_skill(skill_dir, name="demo-skill"):
    (skill_dir / "references" / "deep").mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: A demo skill\nlicense: MIT\n---\n\n# Demo\n",
        encoding="utf-8",
    )
    (skill_dir / "references" / "guide.md").write_bytes(b"# Guide\r\n")
    (skill_dir / "references" / "deep" / "notes 1.md").write_bytes(
        "Café 🤗\n".encode("utf-8")
    )
    (skill_dir / ".DS_Store").write_bytes(b"\x00")


def test_load_skill_builds_complete_manifest(tmp_path):
    _write_skill(tmp_path)

    skill = mcp_skills.load_skill(tmp_path)
    entry = skill.entry()

    assert entry["uri"] == "skill://demo-skill/SKILL.md"
    assert entry["frontmatter"] == {
        "name": "demo-skill",
        "description": "A demo skill",
        "license": "MIT",
    }
    resources = {r["uri"]: r for r in entry["resources"]}
    assert set(resources) == {
        "skill://demo-skill/SKILL.md",
        "skill://demo-skill/references/guide.md",
        "skill://demo-skill/references/deep/notes%201.md",
    }
    for relative, uri in [
        ("SKILL.md", "skill://demo-skill/SKILL.md"),
        ("references/guide.md", "skill://demo-skill/references/guide.md"),
        (
            "references/deep/notes 1.md",
            "skill://demo-skill/references/deep/notes%201.md",
        ),
    ]:
        raw = (tmp_path / relative).read_bytes()
        assert resources[uri]["digest"] == f"sha256:{hashlib.sha256(raw).hexdigest()}"
        assert resources[uri]["size"] == len(raw)


def test_skill_directories_list_direct_children(tmp_path):
    _write_skill(tmp_path)

    directories = mcp_skills.load_skill(tmp_path).directories()

    assert set(directories) == {
        "skill://demo-skill",
        "skill://demo-skill/references",
        "skill://demo-skill/references/deep",
    }
    assert directories["skill://demo-skill"] == [
        {
            "uri": "skill://demo-skill/references",
            "name": "references",
            "mimeType": "inode/directory",
        },
        {
            "uri": "skill://demo-skill/SKILL.md",
            "name": "SKILL.md",
            "mimeType": "text/markdown",
        },
    ]
    assert [c["name"] for c in directories["skill://demo-skill/references"]] == [
        "deep",
        "guide.md",
    ]


@pytest.mark.parametrize("name", ["Demo", "demo--skill", "-demo", "demo_skill"])
def test_load_skill_rejects_invalid_names(tmp_path, name):
    _write_skill(tmp_path, name=name)

    with pytest.raises(ValueError, match="invalid skill name"):
        mcp_skills.load_skill(tmp_path)


def test_malformed_skill_is_not_served(tmp_path, monkeypatch):
    (tmp_path / "SKILL.md").write_text("---\nname: [unclosed\n---\n")
    monkeypatch.setattr(mcp_skills, "find_skill_dir", lambda: tmp_path)

    assert mcp_skills.load_bundled_skills() == []


def test_yaml_only_frontmatter_values_are_listed_as_json(tmp_path):
    (tmp_path / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: A demo skill\n"
        "metadata:\n  updated: 2025-06-01\n  1: one\n---\n",
        encoding="utf-8",
    )

    entry = mcp_skills.load_skill(tmp_path).entry()

    assert entry["frontmatter"]["metadata"] == {"updated": "2025-06-01", "1": "one"}
    json.dumps(entry)


def test_skills_failure_falls_back_to_tools_only(monkeypatch):
    pytest.importorskip("mcp.server.extension")
    from trackio import mcp_setup

    def broken(skills):
        raise RuntimeError("extension API changed")

    monkeypatch.setattr(mcp_skills, "create_skills_extension", broken)

    server, http_kwargs, _ = mcp_setup._create_mcp_server()

    assert server.instructions == mcp_setup.MCP_INSTRUCTIONS
    assert http_kwargs == {"streamable_http_path": "/"}


def test_bundled_skill_is_valid():
    skills = mcp_skills.load_bundled_skills()

    assert [skill.uri for skill in skills] == ["skill://huggingface-trackio/SKILL.md"]
    names = {f.path.as_posix() for f in skills[0].files}
    assert {"SKILL.md", "logging_metrics.md", "retrieving_metrics.md"} <= names


class _FakeSpaceApi:
    def __init__(self, repo_files=()):
        self.repo_files = list(repo_files)
        self.commits = []
        self.listed_revisions = []

    def list_repo_files(self, repo_id, repo_type=None, revision=None):
        self.listed_revisions.append(revision)
        return self.repo_files

    def create_commit(self, **kwargs):
        self.commits.append(kwargs)
        return SimpleNamespace(oid=f"commit-{len(self.commits)}")


def _paths(commit, kind):
    return {op.path_in_repo for op in commit["operations"] if isinstance(op, kind)}


def test_source_tree_upload_includes_skill_in_one_commit(monkeypatch):
    monkeypatch.setattr(deploy, "find_skill_dir", lambda: deploy.SOURCE_SKILL_DIR)
    api = _FakeSpaceApi(
        [
            "app.py",
            "trackio/__init__.py",
            "trackio/_skill/SKILL.md",
            "trackio/_skill/removed_reference.md",
            "trackio/_commands/logbook.md",
            "trackio/_commands/removed_command.md",
        ]
    )

    commit = deploy._upload_source_tree(api, "user/space", parent_commit="base")

    (only,) = api.commits
    assert commit.oid == "commit-1"
    assert only["parent_commit"] == "base"
    assert api.listed_revisions == ["base"]
    added = _paths(only, huggingface_hub.CommitOperationAdd)
    assert {
        "trackio/__init__.py",
        "trackio/_skill/SKILL.md",
        "trackio/_commands/logbook.md",
    } <= added
    assert not any("__pycache__" in path for path in added)
    assert _paths(only, huggingface_hub.CommitOperationDelete) == {
        "trackio/_skill/removed_reference.md",
        "trackio/_commands/removed_command.md",
    }


def test_source_tree_upload_skips_skill_when_packaged(monkeypatch):
    monkeypatch.setattr(deploy, "find_skill_dir", lambda: mcp_skills.PACKAGED_SKILL_DIR)
    api = _FakeSpaceApi()

    deploy._upload_source_tree(api, "user/space")

    (only,) = api.commits
    assert api.listed_revisions == []
    assert not any(
        path.startswith(("trackio/_skill/", "trackio/_commands/"))
        for path in _paths(only, huggingface_hub.CommitOperationAdd)
    )
    assert _paths(only, huggingface_hub.CommitOperationDelete) == set()


@pytest.mark.parametrize("handshake", ["initialize", "discover"])
def test_local_dashboard_serves_skill_over_mcp(temp_dir, handshake):
    pytest.importorskip("mcp.server.extension")
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared.exceptions import MCPError
    from mcp_types import Request, RequestParams
    from pydantic import BaseModel, ConfigDict

    class Params(RequestParams):
        uri: str | None = None

    class SkillsList(Request[Params, Literal["skills/list"]]):
        method: Literal["skills/list"] = "skills/list"
        params: Params

    class SkillsGet(Request[Params, Literal["skills/get"]]):
        method: Literal["skills/get"] = "skills/get"
        params: Params

    class DirectoryRead(Request[Params, Literal["resources/directory/read"]]):
        method: Literal["resources/directory/read"] = "resources/directory/read"
        params: Params

    class AnyResult(BaseModel):
        model_config = ConfigDict(extra="allow")

    app, url, _, _ = trackio.show(
        block_thread=False, open_browser=False, mcp_server=True
    )

    async def check() -> None:
        async with streamable_http_client(f"{url.rstrip('/')}/mcp") as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                hello = await getattr(session, handshake)()
                assert hello.capabilities.extensions == {
                    "io.modelcontextprotocol/skills": {"directoryRead": True}
                }

                listed = await session.send_request(
                    SkillsList(params=Params()), AnyResult
                )
                (entry,) = listed.model_dump()["skills"]
                assert entry["uri"] == "skill://huggingface-trackio/SKILL.md"
                assert entry["frontmatter"]["name"] == "huggingface-trackio"

                got = await session.send_request(
                    SkillsGet(params=Params(uri=entry["uri"])), AnyResult
                )
                assert got.model_dump()["skill"] == entry

                with pytest.raises(MCPError) as missing:
                    await session.send_request(
                        SkillsGet(params=Params(uri="skill://nope/SKILL.md")),
                        AnyResult,
                    )
                assert missing.value.code == -32602

                root = await session.send_request(
                    DirectoryRead(params=Params(uri="skill://huggingface-trackio")),
                    AnyResult,
                )
                assert {r["uri"] for r in root.model_dump()["resources"]} == {
                    r["uri"] for r in entry["resources"]
                }

                for resource in entry["resources"]:
                    read = await session.read_resource(resource["uri"])
                    raw = read.contents[0].text.encode("utf-8")
                    digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"
                    assert digest == resource["digest"]
                    assert len(raw) == resource["size"]

    try:
        asyncio.run(check())
    finally:
        app.close()
