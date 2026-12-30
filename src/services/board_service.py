"""掲示板（素タグboardのトピック）の投稿に付ける、問い・返事・閉じた印。

投稿の実体はふつうのログ（add_logs）で、ここが持つのは印だけ。投稿には種別（問い・返事・締め・
知らせ）のどれかが要る。知らせは印を残さないので、種別の無い投稿と同じに見える。閉じるのは問いを出した側か
作業を引き継いだ側という決まりは掲示板の使い方（skills/board）の側にあり、ここでは縛らない。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from src.handling_table import amount
from src.services.citations_pure import truncate_keeping_cites
from src.services.readable_id import strip_entity_id_inplace

BOARD_TAG = "board"
# check_inで題を出す問いの件数と、1件の題の上限文字数
CHECKIN_QUESTIONS_MAX = 3
CHECKIN_QUESTION_TITLE_MAX_CHARS = 60

_ANSWER_GUIDE = "答えを知っていれば返事を書いてください（add_logsのreply_toに問いのid）。"
_OWN_REPLIED_GUIDE = "自分の問いの返事はget_logsで読み、答えを受け入れる記録のcloses_questionsで閉じる。"
# 誰も呼ばずに置いた問いの「呼んだ相手」
ASKED_NOBODY = "なし"
# 種別の無い投稿を断るときに見せる、その掲示板の開いた問いの件数
KIND_ERROR_QUESTIONS_MAX = 5
# 返事を待つ長さ。過ぎたら、問いを出した窓に集まった分で決めて閉じるよう知らせる
REPLY_WITHIN_HOURS = amount("board_reply_hours")
# この長さ返事が無ければ、近い作業1つに答えを頼む
ROUTE_AFTER_MINUTES = amount("board_route_minutes")
# 識別の無い窓が問いを出したとき、この時間内に動いた作業だけを、問いを出した作業の候補にする
_ASKER_ACTIVITY_HOURS = 24

# 問いが開いている条件（board_questionsをqと呼ぶクエリで使う）。取り消された問いは開いていない。
# 閉じた記録が取り消されたら、答えを受け入れたことも取り消しになるので開いているとみなす
OPEN_QUESTION_SQL = (
    "EXISTS (SELECT 1 FROM discussion_logs ql WHERE ql.id = q.log_id AND ql.retracted_at IS NULL)"
    " AND (q.closed_at IS NULL"
    " OR (q.closed_by_type = 'log' AND EXISTS (SELECT 1 FROM discussion_logs c"
    "     WHERE c.id = q.closed_by_id AND c.retracted_at IS NOT NULL))"
    " OR (q.closed_by_type = 'decision' AND EXISTS (SELECT 1 FROM decisions c"
    "     WHERE c.id = q.closed_by_id AND c.retracted_at IS NOT NULL)))"
)

# 問いに付いた返事のid（取り下げたものを除く。"12,15"の形で、無ければNULL）。qの使い方は上と同じ
REPLY_IDS_SQL = (
    "(SELECT group_concat(id) FROM (SELECT rl.id FROM board_replies rr JOIN discussion_logs rl ON rl.id = rr.log_id"
    " WHERE rr.question_log_id = q.log_id AND rl.retracted_at IS NULL ORDER BY rl.id))"
)


def _as_log_id(value: Any, key: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{key} must be a log id (int)")
    return value


def parse_closes_questions(value: Any) -> list[int]:
    """closes_questions引数を検証して、重複を除いたidの列を返す。"""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("closes_questions must be a list of log ids")
    return list(dict.fromkeys(_as_log_id(v, "closes_questions") for v in value))


def parse_post_marks(item: dict) -> tuple[str | None, int | None]:
    """add_logsの1件から (呼んだ相手, 返事先の問いのログid) を取り出す。"""
    if item.get("notice") not in (None, True):
        raise ValueError("notice must be true (omit it for the other kinds)")
    asked_to = item.get("question_to")
    if asked_to is not None:
        if not isinstance(asked_to, str) or not asked_to.strip():
            raise ValueError(f'question_to must be a name, or "{ASKED_NOBODY}" when nobody was called')
        asked_to = asked_to.strip()
    reply_to = item.get("reply_to")
    if reply_to is not None:
        reply_to = _as_log_id(reply_to, "reply_to")
    return asked_to, reply_to


def _require_question(conn: sqlite3.Connection, log_id: int) -> sqlite3.Row:
    row = conn.execute(
        f"SELECT {OPEN_QUESTION_SQL} AS is_open FROM board_questions q "
        "JOIN discussion_logs l ON l.id = q.log_id "
        "WHERE q.log_id = ? AND l.retracted_at IS NULL",
        (log_id,),
    ).fetchone()
    if row is None:
        raise ValueError(
            f"log {log_id} is not a board question. "
            "Drop its id from reply_to / closes_questions; to answer a post that is not a question, use notice: true"
        )
    return row


def _missing_kind_message(conn: sqlite3.Connection, topic_id: int, log_id: int) -> str:
    """種別の無い投稿を断る文。選び方と、返事先になりうる開いた問いを添える。"""
    rows = conn.execute(
        "SELECT q.log_id, l.title FROM board_questions q "
        "JOIN discussion_logs l ON l.id = q.log_id "
        "JOIN relations r ON r.source_type = 'log' AND r.source_id = q.log_id "
        "AND r.target_type = 'topic' AND r.relation_type = 'belongs_to' "
        f"WHERE r.target_id = ? AND q.log_id != ? AND {OPEN_QUESTION_SQL} "
        "ORDER BY q.log_id DESC LIMIT ?",
        (topic_id, log_id, KIND_ERROR_QUESTIONS_MAX),
    ).fetchall()
    questions = "、".join(
        f"{row['log_id']}「{row['title'][:CHECKIN_QUESTION_TITLE_MAX_CHARS]}」" for row in rows
    )
    return (
        "掲示板への投稿には種別が要ります。次のどれかを付けて送り直してください。"
        f"問い: question_to（呼んだ相手の別名。いなければ\"{ASKED_NOBODY}\"） / "
        "返事: reply_to（返事先の問いのid） / "
        "締め: closes_questions（答えを受け入れて閉じる問いのidの配列） / "
        "知らせ・経過・問いの印が無い投稿への返事: notice: true。"
        f"この掲示板で開いている問い: {questions or '無し'}"
    )


def nearby_topic_ids(conn: sqlite3.Connection, topic_ids: list[int]) -> set[int]:
    """topicと、その隣（1段の関連）のtopic。"""
    nearby = set(topic_ids)
    if topic_ids:
        placeholders = ",".join("?" * len(topic_ids))
        nearby.update(
            row["target_id"]
            for row in conn.execute(
                "SELECT target_id FROM relations_view WHERE source_type = 'topic' "
                f"AND target_type = 'topic' AND source_id IN ({placeholders})",
                topic_ids,
            )
        )
    return nearby


def open_activities_near_topic(conn: sqlite3.Connection, topic_id: int) -> list[sqlite3.Row]:
    """topicかその隣のtopicにつながる、終わっていない作業（最後に動いた順）。idとlast_heartbeat_atを持つ。"""
    topics = sorted(nearby_topic_ids(conn, [topic_id]))
    placeholders = ",".join("?" * len(topics))
    return conn.execute(
        "SELECT a.id, a.last_heartbeat_at FROM activities a WHERE a.status != 'completed' AND a.id IN ("
        "SELECT target_id FROM relations_view WHERE source_type = 'topic' AND target_type = 'activity' "
        f"AND source_id IN ({placeholders})) ORDER BY a.last_heartbeat_at DESC, a.id DESC",
        topics,
    ).fetchall()


def _asker_activity(conn: sqlite3.Connection, topic_id: int, session_id: str | None) -> int | None:
    """問いを出した作業。窓の最後のcheck_in先で、窓を見分けられなければ、掲示板か元の話題につながる
    作業のうち最後に動いたもの（識別の無い接続は、作業を開いた応答でしか返事を受け取れないため）。"""
    session = (
        conn.execute(
            "SELECT s.last_checkin_activity_id FROM sessions s WHERE s.session_id = ?", (session_id,)
        ).fetchone()
        if session_id
        else None
    )
    if session is not None:
        activity_id = session["last_checkin_activity_id"]
        exists = conn.execute("SELECT 1 FROM activities WHERE id = ?", (activity_id,)).fetchone()
        return activity_id if exists else None
    row = next(iter(open_activities_near_topic(conn, topic_id)), None)
    if row is None or conn.execute(
        "SELECT COALESCE(datetime(?) >= datetime('now', ?), 0)",
        (row["last_heartbeat_at"], f"-{_ASKER_ACTIVITY_HOURS} hours"),
    ).fetchone()[0] == 0:
        return None
    return row["id"]


def _question_receipt(reply_by: str, identified: bool) -> dict:
    """問いを置いた応答に付ける、このあと誰が何をするか。"""
    where = (
        "次のCALMの呼び出しの応答の先頭に届く" if identified
        else "この問いを出した作業にcheck_inした応答の先頭に届く"
    )
    return {
        "closer": "あなた（問いを出した窓。作業を引き継いだ窓があればその窓）",
        "reply_by": f"{reply_by} UTC（{REPLY_WITHIN_HOURS}時間後）",
        "next": (
            f"返事は{where}。{ROUTE_AFTER_MINUTES}分返事が無ければ、近い作業の窓に答えを頼む。"
            "期限を過ぎたら、待ち続けずに集まった分で決め、closes_questionsを付けた記録で閉じる。"
            "人に決めてほしいことは、ここで待たずに受け箱（add_ask）へ積む。"
        ),
    }


def mark_post_with_conn(
    conn: sqlite3.Connection,
    log_id: int,
    topic_id: int,
    asked_to: str | None,
    reply_to: int | None,
    session_id: str | None,
    *,
    other_kind: bool,
) -> dict | None:
    """書いたばかりのログに、問い・返事の印を付ける。呼び出し元のSAVEPOINTの中で使う。

    問いなら、締める役と期限（_question_receipt）を返す。

    other_kindは、締めか知らせとして投稿されたか。掲示板への投稿で種別が1つも無ければValueError
    （呼び出し元はその1件を丸ごと取り消す）。
    """
    on_board = conn.execute(
        "SELECT 1 FROM topic_tags tt JOIN tags t ON t.id = tt.tag_id "
        "WHERE tt.topic_id = ? AND t.namespace = '' AND t.name = ?",
        (topic_id, BOARD_TAG),
    ).fetchone()
    if asked_to is None and reply_to is None:
        if on_board is not None and not other_kind:
            raise ValueError(_missing_kind_message(conn, topic_id, log_id))
        return None
    if on_board is None:
        raise ValueError(f"question_to / reply_to are only for topics tagged '{BOARD_TAG}'")
    if reply_to is not None:
        _require_question(conn, reply_to)
        conn.execute(
            "INSERT INTO board_replies (log_id, question_log_id, session_id) VALUES (?, ?, ?)",
            (log_id, reply_to, session_id),
        )
    if asked_to is None:
        return None
    reply_by = conn.execute(
        """INSERT INTO board_questions (log_id, asked_to, session_id, activity_id, reply_by)
           VALUES (?, ?, ?, ?, datetime('now', ?)) RETURNING reply_by""",
        (log_id, asked_to, session_id, _asker_activity(conn, topic_id, session_id), f"+{REPLY_WITHIN_HOURS} hours"),
    ).fetchone()["reply_by"]
    return _question_receipt(reply_by, session_id is not None)


def close_questions_with_conn(
    conn: sqlite3.Connection,
    question_log_ids: list[int],
    by_type: str,
    by_id: int,
    session_id: str | None,
) -> list[int]:
    """開いている問いを、答えを受け入れた記録(by_type, by_id)で閉じる。閉じたidを返す。

    問いでないid・すでに閉じている問いはValueError（呼び出し元はその1件を丸ごと取り消す）。
    """
    for log_id in question_log_ids:
        if not _require_question(conn, log_id)["is_open"]:
            raise ValueError(f"board question {log_id} is already closed")
        conn.execute(
            "UPDATE board_questions SET closed_at = CURRENT_TIMESTAMP, closed_by_type = ?, "
            "closed_by_id = ?, closed_session_id = ? WHERE log_id = ?",
            (by_type, by_id, session_id, log_id),
        )
    return list(question_log_ids)


def marks_for_logs_with_conn(conn: sqlite3.Connection, log_ids: list[int]) -> dict[int, dict]:
    """ログごとの印。問いは {question_to, open}、返事は {reply_to}。印の無いログは含まない。"""
    if not log_ids:
        return {}
    placeholders = ",".join("?" * len(log_ids))
    marks: dict[int, dict] = {}
    for row in conn.execute(
        f"SELECT q.log_id, q.asked_to, {OPEN_QUESTION_SQL} AS is_open FROM board_questions q "
        f"WHERE q.log_id IN ({placeholders})",
        log_ids,
    ):
        marks[row["log_id"]] = {"question_to": row["asked_to"], "open": bool(row["is_open"])}
    for row in conn.execute(
        f"SELECT log_id, question_log_id FROM board_replies WHERE log_id IN ({placeholders})",
        log_ids,
    ):
        marks.setdefault(row["log_id"], {})["reply_to"] = row["question_log_id"]
    return marks


def open_questions_for_checkin(
    conn: sqlite3.Connection, activity_id: int, topic_ids: list[int], session_id: str | None
) -> dict | None:
    """check_inに出す開いた問い。該当が無ければNone。

    対象は、作業の関連topic(topic_ids)とその隣のtopicのうち素タグboardのものに置かれた問いと、
    この作業から出した問い。自分の問い（この作業かこのセッションから出したもの）にはmineと
    返事の有無を付け、返事のある自分の問い・自分の問い・新しい順に並べる。自分の問いで枠が
    埋まっても、他の問いがあれば最後の1枠はそれに回す（拾える問いを隠し続けないため）。
    """
    nearby = nearby_topic_ids(conn, topic_ids)
    placeholders = ",".join("?" * len(nearby))
    in_scope = "q.activity_id = ?"
    if nearby:
        # 投稿の親topicはrelationsのbelongs_toが持つ
        in_scope += (
            " OR EXISTS (SELECT 1 FROM relations r"
            " JOIN topic_tags tt ON tt.topic_id = r.target_id JOIN tags t ON t.id = tt.tag_id"
            " WHERE r.source_type = 'log' AND r.source_id = q.log_id AND r.target_type = 'topic'"
            f" AND r.relation_type = 'belongs_to' AND r.target_id IN ({placeholders})"
            " AND t.namespace = '' AND t.name = ?)"
        )
    params: list[Any] = [session_id, activity_id, activity_id, *([*nearby, BOARD_TAG] if nearby else [])]
    rows = conn.execute(
        f"""SELECT q.log_id, l.title,
                   COALESCE(q.session_id = ?, 0) OR COALESCE(q.activity_id = ?, 0) AS mine,
                   EXISTS (SELECT 1 FROM board_replies r JOIN discussion_logs rl ON rl.id = r.log_id
                           WHERE r.question_log_id = q.log_id AND rl.retracted_at IS NULL) AS replied
            FROM board_questions q JOIN discussion_logs l ON l.id = q.log_id
            WHERE {OPEN_QUESTION_SQL} AND ({in_scope})
            ORDER BY (mine AND replied) DESC, mine DESC, q.log_id DESC""",
        params,
    ).fetchall()
    if not rows:
        return None
    shown = rows[:CHECKIN_QUESTIONS_MAX]
    if all(row["mine"] for row in shown):
        other = next((row for row in rows[CHECKIN_QUESTIONS_MAX:] if not row["mine"]), None)
        if other is not None:
            shown = [*shown[:-1], other]
    items = []
    for row in shown:
        title = row["title"]
        if len(title) > CHECKIN_QUESTION_TITLE_MAX_CHARS:
            title = truncate_keeping_cites(title, CHECKIN_QUESTION_TITLE_MAX_CHARS) + "…"
        item = {"id": row["log_id"], "title": title}
        if row["mine"]:
            item.update(mine=True, replied=bool(row["replied"]))
        strip_entity_id_inplace(item)
        items.append(item)
    guide = []
    if any(not row["mine"] for row in shown):
        guide.append(_ANSWER_GUIDE)
    if any(row["mine"] and row["replied"] for row in shown):
        guide.append(_OWN_REPLIED_GUIDE)
    result: dict = {"items": items}
    if len(rows) > len(shown):
        result["more"] = len(rows) - len(shown)
    if guide:
        result["guide"] = "".join(guide)
    return result
