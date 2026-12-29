"""配っている決まり（利用ガイド・常時の振る舞い・タグの注意書き）の版と、窓に渡した版の比較。

決まりは窓が開いたとき（タグの注意書きはタグに初めて触れたとき）に一度だけ渡る。書き換わったら、
渡した文と今の文を比べて、変わった行だけを一度届ける。渡した文はDBに残すので、サーバーが替わった
後でも比べられる。

渡した記録がまだ無い窓（この仕組みより前に開いた窓）は、何を読んだか分からないので、今の文を
渡したものとして数え始める。
"""
from __future__ import annotations

import difflib
import re
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from src.services.habit_service import get_active_habit_contents_with_conn
from src.services.tag_service import parse_tag

GUIDE = "guide"
HABITS = "habits"
TAG_NOTES = "tag_notes"

# 台帳のharness（分からなければNone）→ (配り先の種類の名, その窓が受け取る利用ガイド)
GuideFor = Callable[[str | None], tuple[str, str]]

Key = tuple[str, str]

NOTICE_KEY = "rules_changed"
NOTICE_MAX_CHARS = 3000
VERSION_LINE_KEY = "rules_version"
_RECENT_DAYS = 14
_RECENT_MAX_CHARS = 200
_KEEP_DAYS = 30
# これより長い行は文に分けて比べる（段落の1文を直しただけで段落の全部を届けないため）
_LONG_LINE_CHARS = 200


@dataclass
class Change:
    kind: str
    name: str
    added: list[str]
    removed: list[str]


# ---- 比較 ----


def _units(body: str) -> list[str]:
    units: list[str] = []
    for line in body.splitlines():
        parts = re.split(r"(?<=。)", line) if len(line) > _LONG_LINE_CHARS else [line]
        units.extend(p.strip() for p in parts if p.strip())
    return units


def changed_lines(old: str, new: str) -> tuple[list[str], list[str]]:
    """(新しい行, 無くなった行)。書き直された行は新しい行にだけ入れる。並べ替えは変更に数えない。"""
    old_units, new_units = _units(old), _units(new)
    old_set, new_set = set(old_units), set(new_units)
    added = [u for u in new_units if u not in old_set]
    removed = [
        u for u in old_units
        if u not in new_set and not difflib.get_close_matches(u, added, n=1, cutoff=0.5)
    ]
    return added, removed


# ---- 版 ----


def ensure_version(conn: sqlite3.Connection, kind: str, name: str, body: str) -> int:
    """今の文の版を返す。最新の版と文が違えば、版を1つ上げて残す。commitは呼び出し元が行う。"""
    row = conn.execute(
        "SELECT version, body FROM rule_versions WHERE kind = ? AND name = ? ORDER BY version DESC LIMIT 1",
        (kind, name),
    ).fetchone()
    if row is not None and row["body"] == body:
        return row["version"]
    version = row["version"] + 1 if row is not None else 1
    conn.execute(
        "INSERT INTO rule_versions (kind, name, version, body) VALUES (?, ?, ?, ?)", (kind, name, version, body)
    )
    return version


def _habits_body(conn: sqlite3.Connection) -> str:
    return "\n".join(" ".join(c.split()) for c in get_active_habit_contents_with_conn(conn))


def _tag_notes(conn: sqlite3.Connection, tag: str) -> str | None:
    """今配っている注意書き。タグが無い・しまわれている（もう配らない）ときはNone。"""
    row = conn.execute(
        "SELECT notes FROM tags WHERE namespace = ? AND name = ? AND archived_at IS NULL", parse_tag(tag)
    ).fetchone()
    return (row["notes"] or "") if row is not None else None


def _always_given(conn: sqlite3.Connection, session_id: str, guide_for: GuideFor) -> dict[Key, str]:
    """どの窓にも開いたときに渡る決まりの、今の文。"""
    row = conn.execute("SELECT harness FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    name, text = guide_for(row["harness"] if row is not None else None)
    return {(GUIDE, name): text, (HABITS, ""): _habits_body(conn)}


def _given(conn: sqlite3.Connection, session_id: str) -> dict[Key, str]:
    rows = conn.execute(
        "SELECT s.kind, s.name, v.body FROM session_rules s "
        "JOIN rule_versions v ON v.kind = s.kind AND v.name = s.name AND v.version = s.version "
        "WHERE s.session_id = ?",
        (session_id,),
    ).fetchall()
    return {(r["kind"], r["name"]): r["body"] for r in rows}


# ---- 窓に渡した版 ----


def record_opened(conn: sqlite3.Connection, session_id: str, guide_for: GuideFor) -> None:
    """窓が接続し、利用ガイドと常時の振る舞いを読んだことを残す。"""
    conn.execute("DELETE FROM session_rules WHERE session_id = ?", (session_id,))
    for key, body in _always_given(conn, session_id, guide_for).items():
        _record(conn, session_id, key, body)


def take_changes(
    conn: sqlite3.Connection, session_id: str, guide_for: GuideFor, shown_notes: Iterable[dict] = ()
) -> list[Change]:
    """渡した文と違う決まりの変わった行を返し、今の文を渡したことにする。commitは呼び出し元が行う。

    shown_notes: この応答が運ぶtag_notes（[{tag, notes}]）。全文が載っているタグは今渡ったと数え、
    変わった行を重ねて出さない。1行の案内に畳まれたものは渡ったことにしない。
    """
    given = _given(conn, session_id)
    current = _always_given(conn, session_id, guide_for)
    for kind, name in given:
        if kind != TAG_NOTES:
            continue
        notes = _tag_notes(conn, name)
        if notes is None:
            conn.execute(
                "DELETE FROM session_rules WHERE session_id = ? AND kind = ? AND name = ?",
                (session_id, kind, name),
            )
        else:
            current[(kind, name)] = notes
    shown: set[Key] = set()
    for item in shown_notes:
        tag, text = item.get("tag"), item.get("notes")
        if isinstance(tag, str) and text and _tag_notes(conn, tag) == text:
            shown.add((TAG_NOTES, tag))
            current[(TAG_NOTES, tag)] = text

    changes = []
    for key, body in current.items():
        if given.get(key) == body:
            continue
        _record(conn, session_id, key, body)
        if key not in given or key in shown:
            continue
        added, removed = changed_lines(given[key], body)
        if added or removed:
            changes.append(Change(*key, added, removed))
    return changes


def _record(conn: sqlite3.Connection, session_id: str, key: Key, body: str) -> None:
    version = ensure_version(conn, *key, body)
    conn.execute(
        "INSERT INTO session_rules (session_id, kind, name, version) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(session_id, kind, name) DO UPDATE SET version = excluded.version, given_at = CURRENT_TIMESTAMP",
        (session_id, *key, version),
    )


def prune(conn: sqlite3.Connection) -> None:
    """終わって30日たった窓の行と、もう比べる相手のいない古い版を消す。最新と1つ前の版は残す。"""
    limit = f"-{_KEEP_DAYS} days"
    conn.execute(
        "DELETE FROM session_rules WHERE given_at < datetime('now', ?) AND NOT EXISTS ("
        "SELECT 1 FROM sessions s WHERE s.session_id = session_rules.session_id "
        "AND (s.ended_at IS NULL OR s.ended_at >= datetime('now', ?)))",
        (limit, limit),
    )
    conn.execute(
        "DELETE FROM rule_versions WHERE version < ("
        "SELECT MAX(l.version) - 1 FROM rule_versions l WHERE l.kind = rule_versions.kind AND l.name = rule_versions.name) "
        "AND NOT EXISTS (SELECT 1 FROM session_rules s WHERE s.kind = rule_versions.kind "
        "AND s.name = rule_versions.name AND s.version = rule_versions.version)"
    )


# ---- 文面 ----


def _title(kind: str, name: str) -> str:
    return {GUIDE: "利用ガイド", HABITS: "常時の振る舞い"}.get(kind, f"タグ {name} の注意書き")


def _where_to_read(kind: str) -> str:
    return {
        GUIDE: "つなぎ直すと全文を読める",
        HABITS: "get_habits で全文を読める",
    }.get(kind, "search_tags(include_notes=True) で全文を読める")


def render(changes: list[Change]) -> str:
    """窓に見せる文。長いときは、決まりごとに入る行までで切って、残りの数と読み方を書く。"""
    lines = [
        "📌 CALMの決まりが、この窓が読んだ後に書き換わりました。つなぎ直さなくても、次の手から下の行に従ってください"
        "（＋は新しい行か書き直した行、－は無くなった行。ほかは前に読んだまま）。"
    ]
    if any(c.kind == GUIDE for c in changes):
        lines.append("ツールの説明文も変わっているかもしれません。そちらはつなぎ直すまで届きません。")
    room = NOTICE_MAX_CHARS - sum(len(line) + 1 for line in lines)
    for change in changes:
        lines.append(f"■ {_title(change.kind, change.name)}")
        body = [f"＋ {t}" for t in change.added] + [f"－ {t}" for t in change.removed]
        for i, line in enumerate(body):
            if len(line) + 1 > room:
                lines.append(f"…ほか{len(body) - i}行（{_where_to_read(change.kind)}）")
                break
            lines.append(line)
            room -= len(line) + 1
    return "\n".join(lines)


def version_line(conn: sqlite3.Connection, guide_name: str, guide_text: str) -> str:
    """窓を見分けられない接続のcheck_inに置く1行。今の版と、最近の変更。commitは呼び出し元が行う。"""
    parts, recent = [], []
    for kind, name, body in ((GUIDE, guide_name, guide_text), (HABITS, "", _habits_body(conn))):
        version = ensure_version(conn, kind, name, body)
        parts.append(f"{_title(kind, name)} 第{version}版")
        row = conn.execute(
            "SELECT strftime('%Y-%m-%d', n.changed_at) AS day, o.body AS old FROM rule_versions n "
            "JOIN rule_versions o ON o.kind = n.kind AND o.name = n.name AND o.version = n.version - 1 "
            "WHERE n.kind = ? AND n.name = ? AND n.version = ? AND n.changed_at >= datetime('now', ?)",
            (kind, name, version, f"-{_RECENT_DAYS} days"),
        ).fetchone()
        if row is None:
            continue
        added, removed = changed_lines(row["old"], body)
        text = " ／ ".join([f"＋{t}" for t in added] + [f"－{t}" for t in removed])
        if text:
            clipped = text[:_RECENT_MAX_CHARS] + ("…" if len(text) > _RECENT_MAX_CHARS else "")
            recent.append(f"{_title(kind, name)}（{row['day']}）{clipped}")
    line = "CALMの決まりの今の版: " + "・".join(parts)
    if recent:
        line += "。最近の変更: " + "。".join(recent) + "。開いたときに読んだ文と違えば、こちらに従ってください"
    return line
