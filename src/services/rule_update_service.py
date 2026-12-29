"""配っている決まり（利用ガイド・常時の振る舞い・タグの注意書き・条件の表）の版と、窓に渡した版の比較。

決まりは窓が開いたとき（タグの注意書きはタグに初めて触れたとき、起こす・渡す・終える条件の表は
get_handling_tableで読んだとき）に一度だけ渡る。書き換わったら、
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

from src import handling_table
from src.services.habit_service import always_habits_text
from src.services.own_rule_writes import HABITS, TAG_NOTES, RuleWrite
from src.services.tag_service import is_notes_pointer, parse_tag

GUIDE = "guide"
# 起こす・渡す・終える条件の表（src/handling_table.py）。読んだ窓にだけ、変わった行を届ける
HANDLING = "handling"
# そのつなぎ方で動かない働きの1行。nameはつなぎ方。一度出したかを見るだけで、書き換わっても届けない
LIMITS = "limits"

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


def _with_own_edits(body: str, edits: Iterable[tuple[str, str]]) -> str:
    """渡した文に、その窓が自分で書いた（前, 後）の違いだけを当てた文。並びは保たない（比較は並びを見ない）。"""
    units = _units(body)
    for before, after in edits:
        old, new = set(_units(before)), set(_units(after))
        units = [u for u in units if u not in old or u in new] + [u for u in _units(after) if u not in old]
    return "\n".join(units)


# ---- 版 ----


def ensure_version(conn: sqlite3.Connection, kind: str, name: str, body: str) -> int:
    """今の文の版を返す。最新の版と文が違えば、版を1つ上げて残す。commitは呼び出し元が行う。"""
    row = conn.execute(
        "SELECT version, body FROM rule_versions WHERE kind = ? AND name = ? ORDER BY version DESC LIMIT 1",
        (kind, name),
    ).fetchone()
    if row is not None and row["body"] == body:
        return row["version"]
    if not conn.in_transaction:
        # 別の呼び出しが同じ版を先に書いていると一意制約で落ちるので、書き込みの鍵を取ってから読み直す
        conn.execute("BEGIN IMMEDIATE")
        return ensure_version(conn, kind, name, body)
    version = row["version"] + 1 if row is not None else 1
    conn.execute(
        "INSERT INTO rule_versions (kind, name, version, body) VALUES (?, ?, ?, ?)", (kind, name, version, body)
    )
    return version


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
    return {(GUIDE, name): text, (HABITS, ""): always_habits_text(conn)}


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
    # つなぎ直しで読み直すのは利用ガイドと常時の振る舞い（とタグの注意書き）。表と1行は、前に渡した印を残す
    conn.execute(
        "DELETE FROM session_rules WHERE session_id = ? AND kind NOT IN (?, ?)", (session_id, HANDLING, LIMITS)
    )
    for key, body in _always_given(conn, session_id, guide_for).items():
        _record(conn, session_id, key, body)


def _now_given(
    conn: sqlite3.Connection, session_id: str, guide_for: GuideFor, given: dict[Key, str], shown: dict[Key, str]
) -> tuple[dict[Key, str], list[Key]]:
    """(この窓に配っている決まりの今の文, もう配らないので忘れる決まり)。"""
    current = _always_given(conn, session_id, guide_for)
    if (HANDLING, "") in given:
        current[(HANDLING, "")] = handling_table.body()
    gone: list[Key] = []
    for key in {k for k in given if k[0] == TAG_NOTES} | shown.keys():
        notes = _tag_notes(conn, key[1])
        if notes is not None:
            current[key] = notes
        elif key in given:
            gone.append(key)
    return current, gone


def take_changes(
    conn: sqlite3.Connection,
    session_id: str,
    guide_for: GuideFor,
    shown_notes: Iterable[dict] = (),
    own_writes: Iterable[RuleWrite] = (),
) -> list[Change]:
    """渡した文と違う決まりの変わった行を返し、今の文を渡したことにする。commitは呼び出し元が行う。

    同時に走る呼び出しが同じ変更を二重に取らないよう、違いがあれば書き込みの鍵を取ってから読み直す。
    違いが無い（ほとんどの）ときは読むだけで終え、鍵を取らない。

    shown_notes: この応答が運ぶtag_notes（[{tag, notes}]）。全文が載っているタグは、その文を今渡したと
    数える。1行の案内に畳まれたものは渡ったことにしない。
    own_writes: この呼び出しが自分で書いた分。返す行から除く。
    """
    shown: dict[Key, str] = {}
    for item in shown_notes:
        tag, text = item.get("tag"), item.get("notes")
        if isinstance(tag, str) and isinstance(text, str) and text and not is_notes_pointer(tag, text):
            shown[(TAG_NOTES, tag)] = text

    given = _given(conn, session_id)
    current, gone = _now_given(conn, session_id, guide_for, given, shown)
    if not gone and all(given.get(key) == body for key, body in current.items()):
        return []
    conn.execute("BEGIN IMMEDIATE")
    given = _given(conn, session_id)
    current, gone = _now_given(conn, session_id, guide_for, given, shown)

    for key in gone:
        conn.execute(
            "DELETE FROM session_rules WHERE session_id = ? AND kind = ? AND name = ?", (session_id, *key)
        )
    edits: dict[Key, list[tuple[str, str]]] = {}
    for write in own_writes:
        edits.setdefault((write.kind, write.name), []).append((write.before, write.after))

    changes = []
    for key, body in current.items():
        if given.get(key) == body:
            continue
        _record(conn, session_id, key, body)
        read = shown.get(key, given.get(key))
        if read is None:
            continue
        added, removed = changed_lines(_with_own_edits(read, edits.get(key, ())), body)
        if added or removed:
            changes.append(Change(*key, added, removed))
    return changes


def read_handling(conn: sqlite3.Connection, session_id: str | None) -> int:
    """条件の表を読んだことを残し、今の版を返す。窓を見分けられなければ版だけを返す。commitは呼び出し元が行う。"""
    if session_id is None:
        return ensure_version(conn, HANDLING, "", handling_table.body())
    return _record(conn, session_id, (HANDLING, ""), handling_table.body())


def limits_shown(conn: sqlite3.Connection, session_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM session_rules WHERE session_id = ? AND kind = ?", (session_id, LIMITS)
    ).fetchone() is not None


def record_limits(conn: sqlite3.Connection, session_id: str, connection: str, line: str) -> None:
    """動かない働きの1行を、この窓に出した印。lineが空なら、出す物が無かった印。commitは呼び出し元が行う。"""
    _record(conn, session_id, (LIMITS, connection), line)


def _record(conn: sqlite3.Connection, session_id: str, key: Key, body: str) -> int:
    version = ensure_version(conn, *key, body)
    conn.execute(
        "INSERT INTO session_rules (session_id, kind, name, version) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(session_id, kind, name) DO UPDATE SET version = excluded.version, given_at = CURRENT_TIMESTAMP",
        (session_id, *key, version),
    )
    return version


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
    return {GUIDE: "利用ガイド", HABITS: "常時の振る舞い", HANDLING: "起こす・渡す・終える条件の表"}.get(kind, f"タグ {name} の注意書き")


def _where_to_read(kind: str) -> str:
    return {
        GUIDE: "つなぎ直すと全文を読める",
        HABITS: "get_habits で全文を読める",
        HANDLING: "get_handling_table で全体を読める",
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
    for kind, name, body in ((GUIDE, guide_name, guide_text), (HABITS, "", always_habits_text(conn))):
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
    # 表は読んだ窓が少ないので、変わった行は載せず版だけを置く（読んだ版と違えば読み直せる）
    parts.append(f"{_title(HANDLING, '')} 第{ensure_version(conn, HANDLING, '', handling_table.body())}版")
    line = "CALMの決まりの今の版: " + "・".join(parts)
    if recent:
        line += "。最近の変更: " + "。".join(recent) + "。開いたときに読んだ文と違えば、こちらに従ってください"
    return line
