"""登録済みの別名で、検索と照合の語を広げる。

別名の出どころは2つ。対象（機械・repo など）の別名（set_subject の aliases。聞き違いや書き間違いも
ここに登録する）と、同じ意味に寄せたタグ（update_tag の canonical）。どちらも人かClaudeが
登録したものだけで、似た語を推し量って足すことはしない。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

from src.services.subject_service import _fold_case, _mentions, mention_starts

# 1語につき足す言い方の上限（別名の多い対象でFTSの式が膨らまないように）
_MAX_FORMS = 8


@dataclass(frozen=True)
class AliasWords:
    """別名の組の一覧。1つの組は、同じものを指す言い方の並び。"""

    groups: list[tuple[str, ...]] = field(default_factory=list)

    @classmethod
    def load(cls, conn: sqlite3.Connection) -> AliasWords:
        names: dict[tuple[str, int], list[str]] = {}
        for row in conn.execute(
            "SELECT s.id, s.handle, s.name, a.alias FROM subject_aliases a "
            "JOIN subjects s ON s.id = a.subject_id ORDER BY s.id, a.rowid"
        ):
            names.setdefault(("subject", row[0]), [row[1], row[2]]).append(row[3])
        for row in conn.execute(
            "SELECT c.id, c.name, t.name FROM tags t JOIN tags c ON c.id = t.canonical_id "
            "WHERE t.namespace IN ('', 'domain') AND c.namespace IN ('', 'domain') ORDER BY c.id, t.id"
        ):
            names.setdefault(("tag", row[0]), [row[1]]).append(row[2])
        merged: list[dict[str, str]] = []
        for forms in names.values():
            group: dict[str, str] = {}
            for form in (f.strip() for f in forms):
                if len(form) >= 2:
                    group.setdefault(_fold_case(form), form)
            # 対象とタグが同じ名前を持つときは、1つの組として扱う
            for other in [g for g in merged if g.keys() & group.keys()]:
                merged.remove(other)
                group = {**other, **group}
            merged.append(group)
        return cls([tuple(g.values()) for g in merged if len(g) > 1])

    def mentioned(self, text: str) -> list[tuple[str, tuple[str, ...]]]:
        """文に出てくる別名と、同じものを指すほかの言い方。長い言い方を先に取り、重なる短い方は数えない。"""
        return [(text[start:end], tuple(f for f in group if _fold_case(f) != _fold_case(text[start:end])))
                for start, end, group in self._spans(text)]

    def other_forms(self, keyword: str) -> tuple[str, ...]:
        """検索の語1つを、別名の部分だけほかの言い方に置き換えた語。別名を含まなければ空。"""
        found: dict[str, None] = {}
        for start, end, group in self._spans(keyword):
            for form in group:
                found.setdefault(keyword[:start] + form + keyword[end:], None)
        found.pop(keyword, None)
        return tuple(found)[:_MAX_FORMS]

    def unify(self, text: str) -> str:
        """別名を、組ごとに決まった1つの語へ書き換える。言い方の違う2つの文を語で比べる前に両方へ当てる。"""
        out, last = [], 0
        for start, end, group in self._spans(text):
            out += [text[last:start], " ", _group_word(self.groups.index(group)), " "]
            last = end
        return "".join([*out, text[last:]])

    def _spans(self, text: str) -> list[tuple[int, int, tuple[str, ...]]]:
        low = _fold_case(text)
        found = [
            (pos, pos + len(form), group)
            for group in self.groups
            for form in group
            for pos in mention_starts(low, _fold_case(form))
        ]
        taken: list[tuple[int, int, tuple[str, ...]]] = []
        for span in sorted(found, key=lambda s: (s[0] - s[1], s[0])):
            if all(span[1] <= t[0] or t[1] <= span[0] for t in taken):
                taken.append(span)
        return sorted(taken, key=lambda s: s[0])


def _group_word(n: int) -> str:
    """組を表す英字だけの語。数字を入れると、問いの番号の比べ方に混ざる。"""
    letters = ""
    while True:
        letters = chr(ord("a") + n % 26) + letters
        n = n // 26 - 1
        if n < 0:
            return "alias_" + letters


def mentions_any(text: str, forms: tuple[str, ...]) -> bool:
    low = _fold_case(text)
    return any(_mentions(low, _fold_case(f)) for f in forms)
