"""`skills/` の一部をMCPのSkills拡張で配る。

配るのは、MCPサーバーのツールだけで手順が閉じるskillに限る。手元のファイル・
スクリプト・他セッションへの送信・settingsに頼るskill、またはそれらへ振り分ける
skillは、サーバーに直接つないだクライアントでは実行できない。
"""
import logging
from pathlib import Path

from fastmcp import Skill
from fastmcp.skills.provider import SkillCatalogProvider

logger = logging.getLogger(__name__)

SKILLS_ROOT = Path(__file__).resolve().parents[1] / "skills"

SERVED_SKILLS = (
    "activity-finish",
    "activity-start",
    "ask-answer",
    "ask-compose",
    "ask-distill",
    "check-in",
    "decision-record",
    "digest",
    "overview",
    "postmortem",
    "recording",
    "rule-placement",
    "tag-cleanup",
)


def build_skill_provider(
    root: Path = SKILLS_ROOT, names: tuple[str, ...] = SERVED_SKILLS
) -> SkillCatalogProvider:
    """読み込めたskillだけを持つproviderを返す。壊れたskillはログに出して外す。"""
    skills = []
    for name in names:
        try:
            skills.append(Skill.from_directory(root / name))
        except Exception:
            logger.exception("Skill %r is not served: failed to load", name)
    return SkillCatalogProvider(skills)
