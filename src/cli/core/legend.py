"""ヘルプの中身: 画面に出る記号の意味と、タブごとの主なキー（画面に依存しない）。

記号は glyphs の定義から引き、様式の名前は描画側（TUIの palette）が色に置き換える。
--ascii での置き換えも描画側が行う（条件の印だけは check_mark が直接 [x] 等を返す）。
"""
from __future__ import annotations

from dataclasses import dataclass

from src.cli.core import glyphs
from src.cli.core.model import BAD, CLAUDE, DONE, EXTERNAL, GOAL, QUIET, RUN, YOU
from src.cli.core.text import DIM, Line
from src.cli.core.work import STALE_DAYS

K = glyphs.KIND_GLYPHS


@dataclass(frozen=True)
class Entry:
    """1行: 左に記号（またはキー）、右に意味。"""

    mark: Line
    meaning: str


@dataclass(frozen=True)
class Section:
    title: str
    entries: list[Entry]


def _mark(text: str, style: str) -> Line:
    return [(text, style)]


def mark_sections() -> list[Section]:
    """記号の意味。止まり方・ゴールの条件（左の列）と、形・セッションと記録（右の列）。"""
    check = glyphs.check_mark
    return [
        Section(
            "Where work stands",
            [
                Entry(_mark(K["ask"], YOU), "Your turn: an ask to answer or a task to do"),
                Entry(_mark(K["live"], RUN), "Running: a session is on it now"),
                Entry(_mark(K["stalled"], BAD), "Stalled: not moving, no one is on it"),
                Entry(_mark(K["halted"], BAD), "Session ended: the session holding it stopped"),
                Entry(_mark(K["external"], EXTERNAL), "Waiting on someone outside"),
                Entry(_mark(K["dep"], CLAUDE), "Blocked by other work or its children"),
                Entry(_mark(K["close"], CLAUDE), "Ready to close, or waiting to be judged"),
                Entry(_mark(K["unstarted"], QUIET), "Not picked up yet, or idle"),
                Entry(_mark(K["resting"], QUIET), "Resting: snoozed or shelved"),
                Entry(_mark(K["done"], DONE), "Done"),
            ],
        ),
        Section(
            "Goal conditions",
            [
                Entry(_mark(check(glyphs.CHECK_MET), DIM), "Met"),
                Entry(_mark(check(glyphs.CHECK_OPEN), YOU), "Not met yet (colored by who holds it)"),
                Entry(_mark(check(glyphs.CHECK_WAIVED), DIM), "No longer needed"),
            ],
        ),
        Section(
            "Shapes",
            [
                Entry(_mark(glyphs.ORCH, "orch"), "Orchestration: hands work to others"),
                Entry(_mark(glyphs.NESTED, "orch"), "Orchestration inside another (done/all)"),
                Entry(_mark(glyphs.GOAL, GOAL), "Goal the work aims at"),
                Entry(_mark(glyphs.BOARD, "accent"), "Work by state, outside orchestrations"),
                Entry(_mark("▸", "faint"), f"Folded: untouched for {STALE_DAYS}+ days"),
                Entry(_mark("◀", YOU), "Where an ask sits in its flow (here)"),
                Entry(_mark(glyphs.STAR, "accent"), "Recommended choice"),
            ],
        ),
        Section(
            "Sessions and records",
            [
                Entry([("●", RUN), (" ○", DIM)], "A session that is live / ended"),
                Entry([(" Claude ", "claude_badge")], "Claude Code"),
                Entry([(" Codex ", "codex")], "Codex"),
                Entry([("▁▃·█", RUN)], "Logs per day, last 7 days (· none)"),
                Entry(_mark("⎇", DIM), "A branch from the records"),
                Entry(_mark("▣", DIM), "Where it ran (machine and folder)"),
            ],
        ),
    ]


# タブごとの主なキー。(タブ, [(キー, 意味)])。どのタブでも効くキーを先に
KEY_GROUPS: list[tuple[str, list[tuple[str, str]]]] = [
    (
        "Everywhere",
        [
            ("1-4", "tabs"),
            ("a", "answer"),
            ("] [", "next / previous ask"),
            ("g", "show in graph"),
            ("R", "rename"),
            ("m", "message its session"),
            ("/", "search"),
            ("O", "old work (in Your tasks: old tasks)"),
            ("r", "reload"),
            ("h ?", "this help"),
            ("q", "quit"),
        ],
    ),
    ("Dashboard", [("↑↓", "move"), ("Tab", "next panel"), ("Enter", "open in Asks or List")]),
    ("Graph", [("←→↑↓", "move"), ("Enter", "node actions"), ("v", "activities / goals"), ("Esc", "close actions")]),
    ("Asks", [("←→", "open / triage / recent"), ("w", "withdraw"), ("d", "dismiss"), ("e", "write in your editor")]),
    (
        "List",
        [
            ("↑↓ ←→", "move / view"),
            ("Enter", "answer or graph"),
            ("f", "filter"),
            ("Esc", "clear filter"),
            ("o u", "root cause / parent"),
            ("c", "done"),
            ("s S p", "snooze / shelve / pend"),
            ("U", "undo"),
            ("y n", "condition met / not needed"),
            ("z x", "resting / done work"),
            ("P", "PR states"),
        ],
    ),
]

HELP_TITLE = "Help"
HELP_CLOSE = "Esc, q, h or ? to close"
