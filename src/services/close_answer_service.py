"""作業を閉じるときに、人の答えを記録に残させる。

hookの無い接続には、答えを残すよう促す知らせも、終わりに記録を拾う仕組みも届かない。人が
チャットで答えても、記録しないまま作業が閉じられると、次のセッションが同じことを聞く。
閉じる道具は必ず通るので、そこに人の答えの欄を置き、空なら閉じずに、答えが出ていそうな問いを返す。

答えは人の決定として作業の話題に残す（話題が無ければ作業の説明に足す）。どちらも検索で引ける。
欄の中身が本当かは確かめられない。代わりに使われ方を数え、働いていない兆しを1度だけ知らせる。
"""
from __future__ import annotations

import contextlib
import logging
import sqlite3
from datetime import datetime

from src.db import get_connection
from src.services.ask_constants import strip_auto_head
from src.services.breach_service import FROM_REMOTE_SQL
from src.services.title_validation import TITLE_MAX_LEN

logger = logging.getLogger(__name__)

NONE_WORDS = frozenset({"無し", "なし"})
NOTICE_KEY = "close_answer_notice"
NOTICE_AT = 20
NONE_SHARE_LIMIT = 0.8

_REPEAT_KIND = "precedent_miss"
_QUESTIONS_LIMIT = 5
_QUESTION_CHARS = 200
_CHOSEN_CHARS = 500


class CloseAnswer:
    """閉じる呼び出し1回分。サービスの書き込みの直前にcheck、終わった後にfinishを呼ぶ。"""

    def __init__(self, human_answer: str | None, *, required: bool, session_id: str | None):
        self.text = (human_answer or "").strip()
        self.is_none = self.text.rstrip("。") in NONE_WORDS
        self.required = required
        self.session_id = session_id
        self.target: int | None = None
        self.refused = False

    def check(self, conn: sqlite3.Connection, activity_ids: list[int]) -> dict | None:
        """これから閉じる作業を受け取る。閉じてはいけなければエラーを返す（呼び出し側は何も書かずに返す）。"""
        if not activity_ids:
            return None
        self.target = next((a for a in activity_ids if _topic_of(conn, a) is not None), activity_ids[0])
        if self.text or not self.required:
            return None
        self.refused = True
        questions, more = _open_questions(conn, self.session_id, activity_ids)
        error: dict = {
            "code": "HUMAN_ANSWER_REQUIRED",
            "message": (
                "作業はまだ閉じていません。human_answerに、この作業で人が答えたこと・決めたことを書いて、"
                "もう一度閉じてください（次のセッションが同じことを聞かないよう、人の決定として残します）。"
                "人が何も答えていなければ「無し」と書きます"
            ),
        }
        if questions:
            error["message"] += "。open_questionsは答えが記録されていない問いです。答えが出ていれば、それも書きます"
            error["open_questions"] = questions
            if more:
                error["open_questions_more"] = more
        return {"error": error}

    def finish(self, result: dict) -> dict:
        """答えを残し、使われ方を数えて応答に足す。閉じた後なので、失敗しても閉じたことは変えない。"""
        if self.refused:
            self._count("refused")
            return result
        if "error" in result:
            return result
        if self.text and not self.is_none:
            result["human_answer_saved"] = self._save()
        if self.target is None or not self.required:
            return result
        stats = self._count("none" if self.is_none else "answered")
        if stats is None:
            return result
        result["close_answers"] = stats
        if stats["closes"] == NOTICE_AT:
            stats["rework_reasons"] = _rework_reasons(stats)
            return {NOTICE_KEY: _notice(stats), **result}
        return result

    def _save(self) -> dict:
        if self.target is None:
            return {"error": "この呼び出しで閉じた作業が無いので残していない。add_decisionsで残す"}
        try:
            return _save_answer(self.target, self.text, self.session_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("failed to save the human answer", exc_info=True)
            return {"error": f"作業は閉じたが答えを残せなかった。add_decisionsで残す（{e}）"}

    def _count(self, outcome: str) -> dict | None:
        try:
            with contextlib.closing(get_connection(load_vec=False)) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO close_answers (activity_id, session_id, outcome) VALUES (?, ?, ?)",
                    (self.target, self.session_id, outcome),
                )
                stats = stats_with_conn(conn)
                conn.commit()
            return stats
        except sqlite3.Error:
            logger.warning("failed to count the close", exc_info=True)
            return None


def _topic_of(conn: sqlite3.Connection, activity_id: int) -> int | None:
    row = conn.execute(
        "SELECT target_id FROM relations_view WHERE source_type = 'activity' AND source_id = ? "
        "AND target_type = 'topic' ORDER BY relation_type != 'belongs_to', target_id LIMIT 1",
        (activity_id,),
    ).fetchone()
    return row[0] if row else None


def _open_questions(
    conn: sqlite3.Connection, session_id: str | None, activity_ids: list[int]
) -> tuple[list[dict], int]:
    """このセッションが積んだ問いと、閉じる作業を止めている問いのうち、まだ答えの無いもの。

    接続によってはセッションを特定できない・途中で識別子が変わるので、作業の側からも引く。
    """
    marks = ",".join("?" * len(activity_ids))
    rows = conn.execute(
        f"""
        SELECT id, question FROM asks
        WHERE status = 'open'
          AND (id IN (SELECT ask_id FROM ask_requesters WHERE requester_session_id = ?)
               OR id IN (SELECT ask_id FROM ask_blocks WHERE activity_id IN ({marks})))
        ORDER BY id DESC
        """,
        (session_id, *activity_ids),
    ).fetchall()
    shown = [{"id_raw": r[0], "question": strip_auto_head(r[1])[:_QUESTION_CHARS]} for r in rows[:_QUESTIONS_LIMIT]]
    return shown, len(rows) - len(shown)


def _save_answer(activity_id: int, text: str, session_id: str | None) -> dict:
    from src.services import activity_service, decision_service

    with contextlib.closing(get_connection(load_vec=False)) as conn:
        title, description = conn.execute(
            "SELECT title, description FROM activities WHERE id = ?", (activity_id,)
        ).fetchone()
        topic_id = _topic_of(conn, activity_id)
    if topic_id is None:
        updated = activity_service.update_activity(
            activity_id, description=f"{(description or '').rstrip()}\n\n閉じるときに残した人の答え: {text}".lstrip()
        )
        if "error" in updated:
            raise RuntimeError(updated["error"]["message"])
        return {"type": "activity", "id": activity_id}

    head = "人の答え: " + " ".join(text.split())
    # 閉じ終わる窓に返事を求めても返らないので、食い違いの返事の欄は置かない
    written = decision_service.add_decisions(
        [{
            "topic_id": topic_id,
            "title": head if len(head) <= TITLE_MAX_LEN else head[: TITLE_MAX_LEN - 1] + "…",
            "decision": f"作業「{title}」で人が答えたこと: {text}",
            "reason": "作業を閉じるときに、セッションが人の答えとして書いた",
            "ask": {
                "decided_by": "human",
                "question": f"作業「{title}」で、人は何を答えたか",
                "chosen": text[:_CHOSEN_CHARS],
            },
        }],
        caller_session_id=session_id,
        open_warnings=False,
    )
    if not written.get("created"):
        raise RuntimeError(str(written.get("errors") or written.get("error")))
    return {"type": "decision", "id": written["created"][0]["decision_id"]}


def stats_with_conn(conn: sqlite3.Connection) -> dict:
    """欄を使い始めてからの使われ方と、その前後の同じ長さの期間の二度聞きの記録の数。

    数え始めは最初の1行の時刻。left_openは、欄が空で断られた後、いまも閉じていない作業の数。
    """
    closes, none, days = conn.execute(
        """
        SELECT COALESCE(SUM(outcome != 'refused'), 0), COALESCE(SUM(outcome = 'none'), 0),
               julianday('now') - julianday(MIN(created_at))
        FROM close_answers
        """
    ).fetchone()
    left_open = conn.execute(
        """
        SELECT COUNT(DISTINCT c.activity_id) FROM close_answers c JOIN activities a ON a.id = c.activity_id
        WHERE c.outcome = 'refused' AND a.status != 'completed'
        """
    ).fetchone()[0]
    repeats = {
        r["remote"]: {"before": r["before"], "after": r["after"]}
        for r in conn.execute(
            f"""
            WITH s AS (SELECT julianday(MIN(created_at)) AS start FROM close_answers)
            SELECT {FROM_REMOTE_SQL} AS remote, SUM(julianday(first_seen_at) < start) AS before,
                   SUM(julianday(first_seen_at) >= start) AS after
            FROM signal_events, s
            WHERE kind = ? AND julianday(first_seen_at) >= start - (julianday('now') - start)
            GROUP BY 1
            """,
            (_REPEAT_KIND,),
        )
    }
    none_yet = {"before": 0, "after": 0}
    return {
        "closes": closes,
        "none": none,
        "none_share": round(none / closes, 2) if closes else None,
        "left_open_after_refusal": left_open,
        "slowed": _slowed(conn),
        "repeat_questions": {
            **repeats.get(0, none_yet), "remote_at_least": repeats.get(1, none_yet), "days": round(days or 0, 1),
        },
    }


def _slowed(conn: sqlite3.Connection) -> bool:
    """閉じる数が減ったか。最初の知らせまでの前半10件と後半10件の、それぞれ最初から最後までの時間を比べる。

    後半が前半の2倍を超えていればTrue。どちらも同じ件数の間隔で測り、10件目と11件目の間は
    どちらにも数えない。欄を置く前の、hookの無い接続だけの閉じた数は残っていないので、
    置いた後の中で比べる。
    """
    times = [
        datetime.fromisoformat(r[0]) for r in conn.execute(
            "SELECT created_at FROM close_answers WHERE outcome != 'refused' ORDER BY id LIMIT ?", (NOTICE_AT,)
        )
    ]
    if len(times) < NOTICE_AT:
        return False
    first, second = times[: NOTICE_AT // 2], times[NOTICE_AT // 2 :]
    return (second[-1] - second[0]) > 2 * (first[-1] - first[0])


def _rework_reasons(stats: dict) -> list[str]:
    """欄の作り直しが要ると見る理由。statsの、目安に当たったキーの名。"""
    reasons = []
    if stats["none_share"] > NONE_SHARE_LIMIT:
        reasons.append("none_share")
    if stats["slowed"]:
        reasons.append("slowed")
    return reasons


_REASON_TEXT = {
    "none_share": f"「無し」が{NONE_SHARE_LIMIT:.0%}を超えた",
    "slowed": "閉じる数が減った",
}


def _notice(stats: dict) -> str:
    repeats = stats["repeat_questions"]
    reasons = [_REASON_TEXT[r] for r in stats["rework_reasons"]]
    verdict = (
        f"{'・'.join(reasons)}ので、この欄は作り直しが要る" if reasons
        else "「無し」の割合も閉じる数も、作り直しの目安には当たっていない"
    )
    return (
        f"hookの無い接続で、人の答えの欄を付けて閉じた作業が{stats['closes']}件になった。"
        f"「無し」{stats['none']}件（{stats['none_share']:.0%}）、"
        f"断られたまま閉じていない作業{stats['left_open_after_refusal']}件、"
        f"二度聞きの記録は欄を置く前の{repeats['days']}日で{repeats['before']}件、置いた後の{repeats['days']}日で"
        f"{repeats['after']}件（ほかに、hookの無い窓が申し出た分が少なくとも{repeats['remote_at_least']['before']}件と"
        f"{repeats['remote_at_least']['after']}件）。{verdict}。この知らせは1度だけ出る。ユーザーに1行で伝える"
    )
