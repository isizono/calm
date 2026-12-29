"""1回のツール呼び出しが自分で書き換えた決まり（常時の振る舞い・タグの注意書き）の控え。

書いた本人に自分の行を送り返さず、同じ呼び出しの間にほかの窓が書いた行は届けるために、書く側が
書く前と後の文をここに残し、呼び出しの後で比べる側（rule_update_service）が使う。書く側はcommitが
済んでから残す（取り消した書き込みを、書いたことにしないため）。集めている呼び出しが無ければ何もしない。
"""
from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass

HABITS = "habits"
TAG_NOTES = "tag_notes"


@dataclass(frozen=True)
class RuleWrite:
    kind: str
    name: str
    before: str
    after: str


# ツールは別スレッドで動くことがあるが、文脈は写されて同じリストを指す
_collected: ContextVar[list[RuleWrite] | None] = ContextVar("calm_own_rule_writes", default=None)


@contextlib.contextmanager
def collect() -> Iterator[list[RuleWrite]]:
    writes: list[RuleWrite] = []
    token = _collected.set(writes)
    try:
        yield writes
    finally:
        _collected.reset(token)


def note(*writes: RuleWrite) -> None:
    collected = _collected.get()
    if collected is not None:
        collected.extend(writes)


def tag_notes_write(namespace: str, name: str, before: str | None, after: str) -> RuleWrite:
    return RuleWrite(TAG_NOTES, f"{namespace}:{name}" if namespace else name, before or "", after)
