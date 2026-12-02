"""人に聞く項目（人担当のgoal条件・ask）に、待ち始めより後の別の記録を突き合わせる。

人に聞いた項目が、別の作業の記録では既に済んでいることがある（2026-12-02、Linux機の
サスペンド復帰の確認を聞いたが、同じ日にLinux機を一日使いsystemdまで組んだ記録が
別の話題に残っていた）。待ち項目と後の作業記録はrelationsでつながっていないため、
項目の文に出てくる語で後の記録を引き、聞く前と定期の点検で示す。

判定は決定論的で、埋め込み（意味検索）は使わない。手順:
1. 項目の文と、その文脈（goalの一文・活動の題名）から、3字以上の語を取り出す。
   検索索引がtrigramなので、3字未満の語は引けない
2. 記録全体の5%を超える記録に出る語は、ありふれた語として捨てる
3. 待ち始めから6時間より後に作られ、同じスレッドに属さない記録のうち、2語以上が合い、
   そのうち1語以上が項目の文そのものから来たものを返す

同じスレッドは、項目の活動と、goalの条件でその活動を束ねている親の活動（orchなど）から、
relationsで2段以内にある記録。待ち項目を作ったときの報告や手順書は項目と同じ語を最も多く
含むが、解消の証拠ではないので除く。待ち始めから6時間以内の記録も、同じ作業の流れで
書かれた報告とみなして除く（2026-12-02の実例では、待ちを作った直後の完了報告が、
親の話題に「残りは人の条件」と書いていた）。
"""
from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

MAX_RECORDS = 3

# 応答に1回だけ添える読み方。ツールのdocstringに書くと全ツール定義の字数が増えるため、
# 実際に後の記録が見つかったときだけ応答で伝える。
HINT = (
    "later_recordsは、待ち始めより後に作られた別の記録のうち、この項目と同じ語を含むもの。"
    "人に聞く前に読み、もう済んでいないか確かめる（済んでいれば聞かずに条件やaskを更新する）"
)
_MIN_MATCHED = 2
_COMMON_RATIO = 0.05
# 記録が少ないうちは5%がすぐ数件になり、ほとんどの語が「ありふれた語」になってしまうため下限を置く
_COMMON_MIN = 20
_MAX_KEYWORDS = 12
_THREAD_DEPTH = 2
_SAME_SESSION = timedelta(hours=6)
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_TITLE_MAX_CHARS = 60

# カタカナの連なり、漢字の連なり、英数字の語。いずれも3字以上（trigramで引ける長さ）。
_TOKEN = re.compile(r"[゠-ヿー]{3,}|[一-鿿々]{3,}|[A-Za-z][A-Za-z0-9_.+-]{2,}")

_ENTITY_TABLES = {
    "log": ("discussion_logs", True),
    "decision": ("decisions", True),
    "material": ("materials", True),
    "activity": ("activities", False),
    "topic": ("discussion_topics", False),
}


@dataclass(frozen=True)
class WaitItem:
    """突き合わせる待ち項目1件。

    text は項目そのものの文（askの問い・条件の文）、context は語を補う文脈（goalの一文・
    活動の題名）。since は待ち始めの時刻（askは初出、条件は最終更新）。thread_activity_ids は
    項目が属する活動で、そこから2段以内の記録を同じスレッドとして除く。
    """

    key: tuple[str, int]
    text: str
    context: str
    since: str
    thread_activity_ids: tuple[int, ...]


def _keywords(text: str) -> list[str]:
    seen: dict[str, None] = {}
    for token in _TOKEN.findall(text):
        seen.setdefault(token.rstrip(".-_+"), None)
    return [k for k in seen if len(k) >= 3]


def _fts_phrase(keyword: str) -> str:
    return '"' + keyword.replace('"', '""') + '"'


class _Index:
    """1回の呼び出しの中で、語ごとの検索結果を使い回す。"""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.total = conn.execute("SELECT COUNT(*) FROM search_index").fetchone()[0]
        self._hits: dict[str, dict[tuple[str, int], str]] = {}

    def hits(self, keyword: str) -> dict[tuple[str, int], str]:
        """語を含む記録 -> 作成日時。"""
        if keyword not in self._hits:
            try:
                rows = self.conn.execute(
                    """
                    SELECT si.source_type, si.source_id, si.created_at
                    FROM search_index_fts
                    JOIN search_index si ON si.id = search_index_fts.rowid
                    WHERE search_index_fts MATCH ?
                    """,
                    (_fts_phrase(keyword),),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
            self._hits[keyword] = {(r[0], r[1]): r[2] for r in rows}
        return self._hits[keyword]

    def is_common(self, keyword: str) -> bool:
        return len(self.hits(keyword)) > max(self.total * _COMMON_RATIO, _COMMON_MIN)


def _parent_activities(conn: sqlite3.Connection, activity_ids: list[int]) -> set[int]:
    """goalの条件でこれらの活動を束ねているgoalに紐づく活動（orchなどの親）。"""
    if not activity_ids:
        return set()
    placeholders = ",".join("?" * len(activity_ids))
    return {
        r[0] for r in conn.execute(
            f"""
            SELECT ga.activity_id FROM goal_conditions gc
            JOIN goal_activities ga ON ga.goal_id = gc.goal_id
            WHERE gc.bound_type = 'activity' AND gc.bound_id IN ({placeholders})
            """,
            activity_ids,
        )
    }


def _thread(conn: sqlite3.Connection, activity_ids: Iterable[int]) -> set[tuple[str, int]]:
    """項目の活動と親の活動からrelationsで2段以内にある記録と、その中のtopicに属するlog・decision。"""
    own = list(activity_ids)
    seen = {("activity", a) for a in [*own, *_parent_activities(conn, own)]}
    frontier = set(seen)
    for _ in range(_THREAD_DEPTH):
        nxt: set[tuple[str, int]] = set()
        for type_, id_ in frontier:
            for row in conn.execute(
                """
                SELECT target_type, target_id FROM relations WHERE source_type = ? AND source_id = ?
                UNION
                SELECT source_type, source_id FROM relations WHERE target_type = ? AND target_id = ?
                """,
                (type_, id_, type_, id_),
            ):
                node = (row[0], row[1])
                if node not in seen:
                    nxt.add(node)
        seen |= nxt
        frontier = nxt
    topics = [id_ for type_, id_ in seen if type_ == "topic"]
    if topics:
        placeholders = ",".join("?" * len(topics))
        for row in conn.execute(
            f"""
            SELECT source_type, source_id FROM relations
            WHERE relation_type = 'belongs_to' AND target_type = 'topic' AND target_id IN ({placeholders})
            """,
            topics,
        ):
            seen.add((row[0], row[1]))
    return seen


def _live(conn: sqlite3.Connection, keys: Iterable[tuple[str, int]]) -> dict[tuple[str, int], str]:
    """取り消されていない記録の題名。取り消し済み・消えた記録は含めない。"""
    titles: dict[tuple[str, int], str] = {}
    by_type: dict[str, list[int]] = {}
    for type_, id_ in keys:
        by_type.setdefault(type_, []).append(id_)
    for type_, ids in by_type.items():
        if type_ not in _ENTITY_TABLES:
            continue
        table, retractable = _ENTITY_TABLES[type_]
        title_expr = "COALESCE(title, decision)" if type_ == "decision" else "title"
        placeholders = ",".join("?" * len(ids))
        where = " AND retracted_at IS NULL" if retractable else ""
        for row in conn.execute(
            f"SELECT id, {title_expr} AS title FROM {table} WHERE id IN ({placeholders}){where}", ids
        ):
            titles[(type_, row["id"])] = row["title"] or ""
    return titles


def _short(text: str) -> str:
    line = " ".join(text.split())
    return line if len(line) <= _TITLE_MAX_CHARS else line[: _TITLE_MAX_CHARS - 1] + "…"


def find_later_records(conn: sqlite3.Connection, items: list[WaitItem]) -> dict[tuple[str, int], list[dict]]:
    """待ち項目ごとに、待ち始めより後の別の記録を最大3件返す（手順はモジュールのdocstring）。
    見つからない項目はキーごと含めない。

    各記録は {type, id_raw, title, created_at, matched}。matched は合った語で、項目の文から
    来た語を先に並べる。並びは、項目の文から来た語の数・合った語の数・新しさの順。
    """
    if not items:
        return {}
    index = _Index(conn)
    if index.total == 0:
        return {}

    result: dict[tuple[str, int], list[dict]] = {}
    for item in items:
        own = [k for k in _keywords(item.text) if not index.is_common(k)]
        extra = [k for k in _keywords(item.context) if k not in own and not index.is_common(k)]
        # 珍しい語を優先して、引く語の数を抑える
        keywords = sorted(own + extra, key=lambda k: len(index.hits(k)))[:_MAX_KEYWORDS]
        own_set = set(own)

        after = (datetime.strptime(item.since, _TIME_FORMAT) + _SAME_SESSION).strftime(_TIME_FORMAT)
        matched: dict[tuple[str, int], list[str]] = {}
        created: dict[tuple[str, int], str] = {}
        for keyword in keywords:
            for record, created_at in index.hits(keyword).items():
                if created_at > after:
                    matched.setdefault(record, []).append(keyword)
                    created[record] = created_at
        candidates = {
            r: kws for r, kws in matched.items()
            if len(kws) >= _MIN_MATCHED and own_set.intersection(kws)
        }
        if not candidates:
            continue
        thread = _thread(conn, item.thread_activity_ids)
        titles = _live(conn, (r for r in candidates if r not in thread))
        # 新しい順に並べてから、合った語の多い順に安定ソートする（同点は新しい記録が先）
        ranked = sorted(titles, key=lambda r: (created[r], r), reverse=True)
        ranked.sort(key=lambda r: (-len(own_set.intersection(candidates[r])), -len(candidates[r])))
        records = []
        for r in ranked[:MAX_RECORDS]:
            kws = candidates[r]
            records.append({
                "type": r[0],
                "id_raw": r[1],
                "title": _short(titles[r]),
                "created_at": created[r],
                "matched": [k for k in kws if k in own_set] + [k for k in kws if k not in own_set],
            })
        if records:
            result[item.key] = records
    return result


# ========================================
# 待ち項目の組み立て
# ========================================


def condition_items(conn: sqlite3.Connection, condition_ids: list[int]) -> list[WaitItem]:
    """goal条件のidから待ち項目を作る。文脈はgoalの一文と、goalに紐づく活動の題名。"""
    if not condition_ids:
        return []
    placeholders = ",".join("?" * len(condition_ids))
    rows = conn.execute(
        f"""
        SELECT gc.id, gc.statement, gc.updated_at, g.id AS goal_id, g.statement AS goal_statement
        FROM goal_conditions gc JOIN goals g ON g.id = gc.goal_id
        WHERE gc.id IN ({placeholders})
        """,
        condition_ids,
    ).fetchall()
    items = []
    for row in rows:
        activities = conn.execute(
            """
            SELECT a.id, a.title FROM activities a JOIN goal_activities ga ON ga.activity_id = a.id
            WHERE ga.goal_id = ? ORDER BY a.id
            """,
            (row["goal_id"],),
        ).fetchall()
        items.append(WaitItem(
            key=("goal_condition", row["id"]),
            text=row["statement"],
            context="\n".join([row["goal_statement"], *(a["title"] for a in activities)]),
            since=row["updated_at"],
            thread_activity_ids=tuple(a["id"] for a in activities),
        ))
    return items


def ask_items(conn: sqlite3.Connection, ask_ids: list[int]) -> list[WaitItem]:
    """askのidから待ち項目を作る。文脈はaskが止めている活動の題名。

    askの文脈欄（context）は経緯の説明が長く語が多すぎるため、語の元にしない。
    """
    if not ask_ids:
        return []
    placeholders = ",".join("?" * len(ask_ids))
    rows = conn.execute(
        f"SELECT id, question, first_seen_at FROM asks WHERE id IN ({placeholders})", ask_ids
    ).fetchall()
    items = []
    for row in rows:
        activities = conn.execute(
            """
            SELECT a.id, a.title FROM activities a JOIN ask_blocks ab ON ab.activity_id = a.id
            WHERE ab.ask_id = ? ORDER BY a.id
            """,
            (row["id"],),
        ).fetchall()
        items.append(WaitItem(
            key=("ask", row["id"]),
            text=row["question"],
            context="\n".join(a["title"] for a in activities),
            since=row["first_seen_at"],
            thread_activity_ids=tuple(a["id"] for a in activities),
        ))
    return items


def later_records_for_conditions(conn: sqlite3.Connection, condition_ids: list[int]) -> dict[int, list[dict]]:
    found = find_later_records(conn, condition_items(conn, condition_ids))
    return {key[1]: records for key, records in found.items()}


def later_records_for_asks(conn: sqlite3.Connection, ask_ids: list[int]) -> dict[int, list[dict]]:
    found = find_later_records(conn, ask_items(conn, ask_ids))
    return {key[1]: records for key, records in found.items()}


# ========================================
# 定期の突き合わせ
# ========================================


def scan_open_waits(conn: sqlite3.Connection) -> list[dict]:
    """openのaskと、未判定goalの人担当のopen条件を全部突き合わせ、後の記録がある項目を返す。

    定期の点検（audit_workflowの検出器など）から呼ぶ。待ち始めの古い順に
    {type, id_raw, title, since, later_records} を返す。
    """
    ask_ids = [r[0] for r in conn.execute("SELECT id FROM asks WHERE status = 'open'")]
    condition_ids = [
        r[0] for r in conn.execute(
            """
            SELECT gc.id FROM goal_conditions gc JOIN goals g ON g.id = gc.goal_id
            WHERE gc.actor = 'human' AND gc.state = 'open' AND g.closed = 0
            """
        )
    ]
    items = ask_items(conn, ask_ids) + condition_items(conn, condition_ids)
    found = find_later_records(conn, items)
    waits = [
        {
            "type": item.key[0],
            "id_raw": item.key[1],
            "title": _short(_first_line(item.text)),
            "since": item.since,
            "later_records": found[item.key],
        }
        for item in items
        if item.key in found
    ]
    return sorted(waits, key=lambda w: (w["since"], w["type"], w["id_raw"]))


def _first_line(text: str) -> str:
    for raw in text.splitlines():
        line = raw.strip()
        if line and not re.match(r"#{1,6}(?:\s+|$)", line):
            return line.removeprefix("- ")
    return text.strip()
