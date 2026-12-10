from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

SKILLS_EXTENSION_ID = "io.modelcontextprotocol/skills"
SKILL_CACHE_TTL_MS = 3_600_000
DIRECTORY_MIME_TYPE = "inode/directory"
PACKAGED_SKILL_DIR = Path(__file__).resolve().parent / "_skill"
SOURCE_SKILL_DIR = (
    Path(__file__).resolve().parent.parent / ".agents" / "skills" / "trackio"
)
PACKAGED_COMMANDS_DIR = Path(__file__).resolve().parent / "_commands"
SOURCE_COMMANDS_DIR = Path(__file__).resolve().parent.parent / ".agents" / "commands"

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_SKILL_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
_IGNORED_NAMES = {".DS_Store", "__pycache__"}

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SkillFile:
    path: PurePosixPath
    uri: str
    content: bytes
    mime_type: str

    @property
    def digest(self) -> str:
        return f"sha256:{hashlib.sha256(self.content).hexdigest()}"

    @property
    def size(self) -> int:
        return len(self.content)


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    frontmatter: dict[str, Any]
    root_uri: str
    files: tuple[SkillFile, ...]

    @property
    def uri(self) -> str:
        return f"{self.root_uri}/SKILL.md"

    def entry(self) -> dict[str, Any]:
        return {
            "uri": self.uri,
            "frontmatter": self.frontmatter,
            "resources": [
                {"uri": f.uri, "digest": f.digest, "size": f.size} for f in self.files
            ],
        }

    def directories(self) -> dict[str, list[dict[str, str]]]:
        listing: dict[PurePosixPath, dict[str, dict[str, str]]] = {
            PurePosixPath("."): {}
        }
        for f in self.files:
            parent = f.path.parent
            listing.setdefault(parent, {})[f.uri] = {
                "uri": f.uri,
                "name": f.path.name,
                "mimeType": f.mime_type,
            }
            while parent != PurePosixPath("."):
                grandparent = parent.parent
                uri = _uri(self.root_uri, parent)
                listing.setdefault(grandparent, {})[uri] = {
                    "uri": uri,
                    "name": parent.name,
                    "mimeType": DIRECTORY_MIME_TYPE,
                }
                listing.setdefault(parent, {})
                parent = grandparent
        return {
            _uri(self.root_uri, path): sorted(
                children.values(),
                key=lambda c: (c["mimeType"] != DIRECTORY_MIME_TYPE, c["name"]),
            )
            for path, children in listing.items()
        }


def _uri(root_uri: str, path: PurePosixPath) -> str:
    if path == PurePosixPath("."):
        return root_uri
    return root_uri + "/" + "/".join(quote(part, safe="") for part in path.parts)


def _mime_type(path: Path) -> str:
    if path.suffix.lower() == ".md":
        return "text/markdown"
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def _parse_frontmatter(skill_md: Path) -> dict[str, Any]:
    import yaml  # noqa: PLC0415

    match = _FRONTMATTER_RE.match(skill_md.read_text(encoding="utf-8"))
    if not match:
        raise ValueError(f"{skill_md} must start with YAML frontmatter")
    try:
        frontmatter = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as e:
        raise ValueError(f"{skill_md} has invalid YAML frontmatter: {e}") from e
    if not isinstance(frontmatter, dict):
        raise ValueError(f"{skill_md} frontmatter must be a mapping")
    frontmatter = json.loads(json.dumps(frontmatter, default=str))
    name = frontmatter.get("name")
    description = frontmatter.get("description")
    if not isinstance(name, str) or not _SKILL_NAME_RE.fullmatch(name) or "--" in name:
        raise ValueError(f"{skill_md} has an invalid skill name: {name!r}")
    if not isinstance(description, str) or not 1 <= len(description) <= 1024:
        raise ValueError(f"{skill_md} description must contain 1-1024 characters")
    return frontmatter


def skill_files(skill_dir: Path) -> list[Path]:
    """The files that make up a skill, as served over MCP and installed by the CLI."""
    return [
        path
        for path in sorted(skill_dir.rglob("*"))
        if path.is_file()
        and not path.is_symlink()
        and not _IGNORED_NAMES.intersection(path.relative_to(skill_dir).parts)
    ]


def load_skill(skill_dir: Path) -> Skill:
    frontmatter = _parse_frontmatter(skill_dir / "SKILL.md")
    name = frontmatter["name"]
    root_uri = f"skill://{name}"
    files = []
    for path in skill_files(skill_dir):
        relative = PurePosixPath(path.relative_to(skill_dir).as_posix())
        files.append(
            SkillFile(
                path=relative,
                uri=_uri(root_uri, relative),
                content=path.read_bytes(),
                mime_type=_mime_type(path),
            )
        )
    return Skill(
        name=name,
        description=frontmatter["description"],
        frontmatter=frontmatter,
        root_uri=root_uri,
        files=tuple(files),
    )


def find_skill_dir() -> Path | None:
    for candidate in (PACKAGED_SKILL_DIR, SOURCE_SKILL_DIR):
        if (candidate / "SKILL.md").is_file():
            return candidate
    return None


def find_command_file(name: str) -> Path | None:
    for candidate in (PACKAGED_COMMANDS_DIR, SOURCE_COMMANDS_DIR):
        if (candidate / name).is_file():
            return candidate / name
    return None


def load_bundled_skills() -> list[Skill]:
    skill_dir = find_skill_dir()
    if skill_dir is None:
        return []
    try:
        return [load_skill(skill_dir)]
    except (OSError, UnicodeDecodeError, ValueError) as e:
        logger.warning("Not serving the Trackio skill over MCP: %s", e)
        return []


def advertise_extensions_on_initialize(server: Any, extensions: Sequence[Any]) -> None:
    """Also advertise extensions on 2025-11-25 `initialize`, as huggingface.co/mcp does.

    The SDK only puts `capabilities.extensions` on 2026-07-28 `server/discover`
    results, but skills-aware clients on 2025-11-25 look for it on `initialize`.
    The 2025-11-25 schema allows extra fields on ServerCapabilities, so clients
    that don't know the field accept it.
    """
    advertised = {ext.identifier: ext.settings() for ext in extensions}
    if not advertised:
        return

    async def middleware(ctx: Any, call_next: Any) -> Any:
        result = await call_next(ctx)
        if ctx.method == "initialize" and isinstance(result, dict):
            capabilities = result.get("capabilities")
            if isinstance(capabilities, dict) and "extensions" not in capabilities:
                capabilities["extensions"] = dict(advertised)
        return result

    server.middleware.append(middleware)


def create_skills_extension(skills: Sequence[Skill]) -> Any:
    from mcp.server.extension import (  # noqa: PLC0415
        Extension,
        MethodBinding,
        ResourceBinding,
    )
    from mcp.server.mcpserver.resources import (  # noqa: PLC0415
        BinaryResource,
        TextResource,
    )
    from mcp.shared.exceptions import MCPError  # noqa: PLC0415
    from mcp_types import (  # noqa: PLC0415
        INVALID_PARAMS,
        PaginatedRequestParams,
        RequestParams,
    )
    from mcp_types.version import MODERN_PROTOCOL_VERSIONS  # noqa: PLC0415

    class SkillUriParams(RequestParams):
        uri: str

    class DirectoryReadParams(PaginatedRequestParams):
        uri: str

    by_uri = {skill.uri: skill for skill in skills}
    directories = {
        uri: children
        for skill in skills
        for uri, children in skill.directories().items()
    }

    def complete(ctx: Any, result: dict[str, Any]) -> dict[str, Any]:
        if ctx.protocol_version in MODERN_PROTOCOL_VERSIONS:
            return {**result, "ttlMs": SKILL_CACHE_TTL_MS, "cacheScope": "public"}
        return result

    async def list_skills(ctx: Any, params: Any) -> dict[str, Any]:
        return complete(ctx, {"skills": [skill.entry() for skill in skills]})

    async def get_skill(ctx: Any, params: SkillUriParams) -> dict[str, Any]:
        skill = by_uri.get(params.uri)
        if skill is None:
            raise MCPError(INVALID_PARAMS, f"No skill is served at {params.uri}")
        return complete(ctx, {"skill": skill.entry()})

    async def read_directory(ctx: Any, params: DirectoryReadParams) -> dict[str, Any]:
        children = directories.get(params.uri)
        if children is None:
            raise MCPError(INVALID_PARAMS, f"{params.uri} is not a directory resource")
        return complete(ctx, {"resources": children})

    def resource_for(skill: Skill, f: SkillFile) -> Any:
        is_skill_md = f.uri == skill.uri
        kwargs: dict[str, Any] = {
            "uri": f.uri,
            "name": skill.name if is_skill_md else f.path.as_posix(),
            "mime_type": f.mime_type,
        }
        if is_skill_md:
            kwargs["description"] = skill.description
        try:
            return TextResource(text=f.content.decode("utf-8"), **kwargs)
        except UnicodeDecodeError:
            return BinaryResource(data=f.content, **kwargs)

    class SkillsExtension(Extension):
        identifier = SKILLS_EXTENSION_ID

        def settings(self) -> dict[str, Any]:
            return {"directoryRead": True}

        def resources(self) -> Sequence[Any]:
            return [
                ResourceBinding(resource_for(skill, f))
                for skill in skills
                for f in skill.files
            ]

        def methods(self) -> Sequence[Any]:
            return [
                MethodBinding("skills/list", PaginatedRequestParams, list_skills),
                MethodBinding("skills/get", SkillUriParams, get_skill),
                MethodBinding(
                    "resources/directory/read", DirectoryReadParams, read_directory
                ),
            ]

    return SkillsExtension()
