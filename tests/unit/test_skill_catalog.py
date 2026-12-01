"""MCPのSkills拡張で配るskillの検証。"""
import asyncio
import base64
import hashlib
import logging
from urllib.parse import unquote

import pytest
import yaml
from fastmcp import Client, FastMCP
from fastmcp.skills import SkillsClientExtension

from src.main import mcp
from src.skill_catalog import SERVED_SKILLS, SKILLS_ROOT, build_skill_provider

# サーバーに直接つないだクライアントでは実行できないskill（手元のファイル・スクリプト・
# 他セッションへの送信・settingsに頼る、またはそれらへ振り分ける）。
NOT_SERVED_SKILLS = (
    "ask-watch",
    "audit",
    "board",
    "coding-project-setup",
    "db-recovery",
    "env-config",
    "forget",
    "initial-setup",
    "man",
    "memory-export",
    "memory-import",
    "orch",
    "peer-nudge",
    "project-setup",
    "recompose-context",
    "remember",
    "restart",
    "scribe",
    "setup",
    "sync-memory",
)

# Claude Codeがローカルでだけ解釈する記法
_LOCAL_ONLY_MARKERS = (
    "CLAUDE_PLUGIN_ROOT",
    "CLAUDE_PROJECT_DIR",
    "CLAUDE_SESSION_ID",
    "!`",
)
_LOCAL_ONLY_FRONTMATTER = ("allowed-tools", "hooks")


def _local_only_usages(skill_dir) -> list[str]:
    found = []
    for path in sorted(p for p in skill_dir.rglob("*") if p.is_file()):
        text = path.read_text(encoding="utf-8")
        found += [f"{path.name}: {m}" for m in _LOCAL_ONLY_MARKERS if m in text]
        if path.name == "SKILL.md":
            frontmatter = yaml.safe_load(text.split("---", 2)[1])
            found += [
                f"{path.name}: frontmatter {key}"
                for key in _LOCAL_ONLY_FRONTMATTER
                if key in frontmatter
            ]
    return found


def _write_skill(root, name: str, text: str | None = None) -> None:
    (root / name).mkdir()
    (root / name / "SKILL.md").write_text(
        text or f"---\nname: {name}\ndescription: d\n---\nbody\n", encoding="utf-8"
    )


async def _fetch_skills(server) -> dict[str, dict[str, tuple[str, int, bytes]]]:
    """{skill名: {相対パス: (digest, size, 読み出したバイト列)}} を返す。"""
    async with Client(server, extensions=[SkillsClientExtension()]) as client:
        result = {}
        for entry in await client.list_skills():
            got = await client.get_skill(entry.uri)
            assert got.resources == entry.resources
            files = {}
            for resource in got.resources:
                (content,) = await client.read_resource(str(resource.uri))
                data = (
                    content.text.encode("utf-8")
                    if hasattr(content, "text")
                    else base64.b64decode(content.blob)
                )
                prefix = f"skill://{got.frontmatter.name}/"
                path = unquote(str(resource.uri).removeprefix(prefix))
                files[path] = (resource.digest, resource.size, data)
            result[got.frontmatter.name] = files
        return result


def _assert_matches_disk(skills) -> None:
    assert sorted(skills) == sorted(SERVED_SKILLS)
    for name, files in skills.items():
        on_disk = {
            p.relative_to(SKILLS_ROOT / name).as_posix(): p.read_bytes()
            for p in (SKILLS_ROOT / name).rglob("*")
            if p.is_file()
        }
        assert sorted(files) == sorted(on_disk), name
        for path, (digest, size, data) in files.items():
            assert data == on_disk[path], f"{name}/{path}"
            assert digest == f"sha256:{hashlib.sha256(data).hexdigest()}"
            assert size == len(data)


def test_every_skill_directory_is_classified_exactly_once():
    """skillを足したら、配るか配らないかを決めないと落ちる。"""
    directories = sorted(p.name for p in SKILLS_ROOT.iterdir() if p.is_dir())
    assert sorted(SERVED_SKILLS + NOT_SERVED_SKILLS) == directories


@pytest.mark.parametrize("name", SERVED_SKILLS)
def test_served_skill_has_no_local_only_usage(name):
    assert _local_only_usages(SKILLS_ROOT / name) == []


def test_local_only_usage_is_detected(tmp_path):
    _write_skill(
        tmp_path,
        "bad",
        "---\nname: bad\ndescription: d\nallowed-tools: Bash\nhooks: {}\n---\n!`ls`\n",
    )
    (tmp_path / "bad" / "ref.md").write_text(
        "$CLAUDE_PLUGIN_ROOT $CLAUDE_PROJECT_DIR ${CLAUDE_SESSION_ID}", encoding="utf-8"
    )
    assert _local_only_usages(tmp_path / "bad") == [
        "SKILL.md: !`",
        "SKILL.md: frontmatter allowed-tools",
        "SKILL.md: frontmatter hooks",
        "ref.md: CLAUDE_PLUGIN_ROOT",
        "ref.md: CLAUDE_PROJECT_DIR",
        "ref.md: CLAUDE_SESSION_ID",
    ]


def test_broken_skill_is_dropped_and_logged(tmp_path, caplog):
    _write_skill(tmp_path, "good")
    _write_skill(tmp_path, "broken", "no frontmatter\n")

    with caplog.at_level(logging.ERROR, logger="src.skill_catalog"):
        provider = build_skill_provider(tmp_path, ("good", "broken", "missing"))
    server = FastMCP("t", providers=[provider])

    assert list(asyncio.run(_fetch_skills(server))) == ["good"]
    assert "broken" in caplog.text
    assert "missing" in caplog.text


def test_server_serves_the_files_in_skills_unchanged(temp_db):
    _assert_matches_disk(asyncio.run(_fetch_skills(mcp)))


def test_mounted_server_serves_the_same_skills(temp_db):
    outer = FastMCP("outer")
    outer.mount(mcp)

    skills = asyncio.run(_fetch_skills(outer))

    _assert_matches_disk(skills)
    assert skills == asyncio.run(_fetch_skills(mcp))


def _advertised_capabilities(server) -> dict:
    async def run():
        async with Client(server) as client:
            assert client.protocol_version == "2026-07-28"
            return client.server_capabilities.model_dump(by_alias=True, exclude_none=True)

    return asyncio.run(run())


def test_subscriptions_listen_is_not_served(temp_db):
    """開いたままのlistenストリームは処理中リクエストに数えられ、陳腐化時の自動再起動を止める。"""
    outer = FastMCP("outer")
    outer.mount(mcp)

    for server in (mcp, outer):
        capabilities = _advertised_capabilities(server)
        assert capabilities["tools"]["listChanged"] is False
        assert capabilities["resources"]["subscribe"] is False
