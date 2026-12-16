"""様式の名前（core が付けるもの）を色に置き換える。--ascii のときは記号も置き換える。"""
from __future__ import annotations

from rich.style import Style
from rich.text import Text

from src.cli.core.glyphs import to_ascii

# --ascii で起動したらTrue（記号を1桁の英数記号にする）
ASCII = False

GOLD = "#e5b93c"
SKY = "#5fb8e6"
SKY_DIM = "#2f6e8f"
RED = "#e06c6c"
PURPLE = "#b48ead"
GREEN = "#a3be8c"

_STYLES: dict[str, Style] = {
    "": Style(),
    "normal": Style(),
    "heading": Style(bold=True),
    "bold": Style(bold=True),
    "code": Style(color="#d7af87"),
    "dim": Style(color="grey58"),
    "accent": Style(color="#87afd7"),
    # 誰の番か・止まり方
    "you": Style(color=GOLD, bold=True),
    "run": Style(color=SKY),
    "run_dim": Style(color=SKY_DIM),
    "bad": Style(color=RED),
    "external": Style(color=PURPLE),
    "claude": Style(color="grey78"),
    "quiet": Style(color="grey50"),
    "done": Style(color="grey42"),
    "orch": Style(color="#d7a6ff", bold=True),
    "goal": Style(color=GREEN, bold=True),
    # グラフ
    "line": Style(color="grey62"),
    "label": Style(),
    "stop": Style(color="grey58"),
    # 一覧（workview の様式）
    "holder_human": Style(color=GOLD, bold=True),
    "holder_external": Style(color=PURPLE),
    "holder_claude": Style(color="grey78"),
    "holder_none": Style(color="grey50"),
    "live": Style(color=SKY),
    "stalled": Style(color=RED),
    "focus": Style(reverse=True),
    # メッセージ
    "info": Style(color="grey78"),
    "warn": Style(color=GOLD),
    "error": Style(color=RED, bold=True),
}
SELECTED_BG = Style(bgcolor="#2c3442")


def style(name: str | None) -> Style:
    return _STYLES.get(name or "", Style())


def glyph(text: str) -> str:
    return to_ascii(text) if ASCII else text


def text(segments: list[tuple[str, str]] | tuple[tuple[str, str], ...], *, base: Style | None = None) -> Text:
    """(文, 様式の名前) の並びを Rich の Text にする。"""
    out = Text(no_wrap=True, overflow="ellipsis")
    for chunk, name in segments:
        out.append(glyph(chunk), style=(base + style(name)) if base else style(name))
    return out


def lines(rows: list[list[tuple[str, str]]]) -> Text:
    """複数行を1つの Text に（Static に渡す）。"""
    out = Text()
    for n, row in enumerate(rows):
        if n:
            out.append("\n")
        for chunk, name in row:
            out.append(glyph(chunk), style=style(name))
    return out
