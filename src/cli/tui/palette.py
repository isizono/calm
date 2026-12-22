"""様式の名前（core が付けるもの）を色に置き換える。--ascii のときは記号も置き換える。

色は落ち着いた暗い地に、誰の番かだけを差し色で出す（金: あなたの番、空色: 動いている、
赤: 異常、紫: 外部、緑: ゴール）。Textualのテーマ（THEME）も同じ色から作る。
"""
from __future__ import annotations

from rich.style import Style
from rich.text import Text
from textual.theme import Theme

from src.cli.core.glyphs import to_ascii

# --ascii で起動したらTrue（記号を1桁の英数記号にする）
ASCII = False

BG = "#16181d"
SURFACE = "#1c1f26"
PANEL = "#232733"
BORDER = "#343a4a"
FG = "#c8cfe8"
MUTED = "#7f87a6"
KEY_BG = "#3b4261"
DIM = "#5a6182"
PRIMARY = "#7aa2f7"
GOLD = "#e0af68"
SKY = "#7dcfff"
SKY_DIM = "#3d6f86"
RED = "#f7768e"
PURPLE = "#bb9af7"
GREEN = "#9ece6a"
ORANGE = "#ff9e64"

THEME = Theme(
    name="calm",
    primary=PRIMARY,
    secondary=PURPLE,
    accent=GOLD,
    warning=GOLD,
    error=RED,
    success=GREEN,
    foreground=FG,
    background=BG,
    surface=SURFACE,
    panel=PANEL,
    dark=True,
    variables={
        "border": BORDER,
        "border-blurred": BORDER,
        "block-cursor-background": PANEL,
        "footer-key-foreground": GOLD,
        "input-selection-background": "#2e3c64",
    },
)

_STYLES: dict[str, Style] = {
    "": Style(),
    "normal": Style(color=FG),
    "heading": Style(color=FG, bold=True),
    "bold": Style(color=FG, bold=True),
    "code": Style(color="#e5c07b"),
    "dim": Style(color=MUTED),
    "faint": Style(color=DIM),
    "accent": Style(color=PRIMARY),
    # 誰の番か・止まり方
    "you": Style(color=GOLD, bold=True),
    "run": Style(color=SKY),
    "run_dim": Style(color=SKY_DIM),
    "bad": Style(color=RED),
    "external": Style(color=PURPLE),
    "claude": Style(color="#a9b1d6"),
    "quiet": Style(color=DIM),
    "done": Style(color=DIM),
    "orch": Style(color=PURPLE, bold=True),
    "goal": Style(color=GREEN, bold=True),
    # グラフ
    "line": Style(color="#4c5372"),
    "label": Style(color=FG),
    "stop": Style(color=MUTED),
    "badge": Style(color=MUTED),
    "pill_you": Style(color=BG, bgcolor=GOLD, bold=True),
    "pill_run": Style(color=BG, bgcolor=SKY),
    "pill_bad": Style(color=BG, bgcolor=RED, bold=True),
    "pill_dim": Style(color=FG, bgcolor=PANEL),
    "pill_accent": Style(color=BG, bgcolor=PRIMARY, bold=True),
    # グラフの点を囲む枠（枠の見た目のとき）。止まり方の色を薄めにのせる
    "card_you": Style(color=GOLD),
    "card_run": Style(color=SKY),
    "card_bad": Style(color=RED),
    "card_external": Style(color=PURPLE),
    "card_orch": Style(color=PURPLE),
    "card_goal": Style(color=GREEN),
    "card_claude": Style(color="#4c5372"),
    "card_quiet": Style(color="#3a4058"),
    "card_done": Style(color="#2f3447"),
    # セッションの担い手
    "codex": Style(color=BG, bgcolor=GREEN, bold=True),
    "claude_badge": Style(color=BG, bgcolor=ORANGE, bold=True),
    # 一覧（workview の様式）
    "holder_human": Style(color=GOLD, bold=True),
    "holder_external": Style(color=PURPLE),
    "holder_claude": Style(color="#a9b1d6"),
    "holder_none": Style(color=DIM),
    "live": Style(color=SKY),
    "stalled": Style(color=RED),
    "focus": Style(color=BG, bgcolor=PRIMARY, bold=True),
    # 下の帯のキー
    "key": Style(color=BG, bgcolor=KEY_BG, bold=True),
    "keydesc": Style(color=MUTED),
    # メッセージ
    "info": Style(color=FG),
    "warn": Style(color=GOLD),
    "error": Style(color=RED, bold=True),
}
SELECTED_BG = Style(bgcolor="#283048")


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


def pill(label: str, name: str = "pill_dim") -> tuple[str, str]:
    """塗った札（前後に1桁の余白）。"""
    return (f" {label} ", name)
