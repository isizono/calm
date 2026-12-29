"""人の発話で始まったターンで、窓が別の生きた窓の入っている作業を止めたら、人の言葉をその窓へ届ける。

拾った指示は、人の言葉そのままを人の決定（ask.decided_by=human）として残し、その決定に宛先の
作業の返事の欄（warnings の role='partner'、human_voice=1、human_words に人の言葉）を置く。
届けるのは食い違いの警告と同じ道（CALMの呼び出しの応答の先頭）と、書き換えの道具と読む道具の前の
PreToolUse hook と Stop hook（hooks/stop_notice_hook.py）。意味の近さは使わず、宛先は
止められた作業そのものに限る。

止められた作業に入っている窓がいなければ何も置かない。人が止めた時点でまだ作業を作っていない窓には
届かない（同じ場所の窓へ広く配ると、止める語を含むだけの人の言葉まで人の決定として残ってしまうため）。
"""
from __future__ import annotations

import contextlib

from hooks.breach_cue import STOP_WORDS
from src.db import get_connection
from src.infra.session_identity import delivery_key

STOP_STATUSES = frozenset({"pending", "snoozed", "shelved", "completed"})

_TITLE_LIMIT = 35


def _decision_title(activity_title: str, stopped: bool) -> str:
    tail = "」を止める（人の指示）" if stopped else "」への人の指示"
    room = _TITLE_LIMIT - len("作業「") - len(tail)
    name = activity_title if len(activity_title) <= room else activity_title[: room - 1] + "…"
    return f"作業「{name}{tail}"


def _withdraw_undelivered(session_id: str, activity_id: int) -> None:
    """人の発話のターンで、止めた窓が作業を止める状態から戻したら、その窓が置いてまだ届いていない
    人の言葉の行を消す。人が止める指示を取り消したのに、古い「止めて」で相手の書き換えを拒否しないため。
    届いた後の行は、相手がもう読んでいるので残す。"""
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        row = conn.execute("SELECT last_human_prompt FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if not row or not row[0]:
            return
        conn.execute(
            "DELETE FROM warnings WHERE activity_id = ? AND session_id = ? AND role = 'partner' "
            "AND human_words IS NOT NULL AND delivered_at IS NULL AND replied_at IS NULL",
            (activity_id, session_id),
        )
        conn.commit()


def capture(session_id: str | None, activity_id: int, *, status: str | None, description: str | None) -> dict | None:
    """update_activity の成功後に呼ぶ。拾ったら {decision_id, activity_title} を返し、拾わなければ None。"""
    stopped = status in STOP_STATUSES
    if session_id is None or delivery_key(session_id) != session_id:
        return None
    if status is not None and not stopped:
        _withdraw_undelivered(session_id, activity_id)
    if not (stopped or description is not None):
        return None
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        row = conn.execute("SELECT last_human_prompt FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        words = row[0] if row else None
        if not words:
            return None
        # 状態を変えずに説明だけ書き換えたときは、人の言葉が止める語に当たるときだけ届ける
        if not stopped and not any(w in words for w in STOP_WORDS):
            return None
        if not conn.execute(
            "SELECT 1 FROM sessions WHERE last_checkin_activity_id = ? AND ended_at IS NULL AND session_id != ?",
            (activity_id, session_id),
        ).fetchone():
            return None
        # 同じターンで同じ作業を2度書き換えても（状態と説明を分けて呼ぶ等）、届ける行は1つにする。
        # 届いた後に人が同じ言葉をもう一度言ったら、新しい指示として届ける
        if conn.execute(
            "SELECT 1 FROM warnings WHERE activity_id = ? AND session_id = ? AND human_words = ? "
            "AND delivered_at IS NULL AND replied_at IS NULL AND obsolete_at IS NULL",
            (activity_id, session_id, words),
        ).fetchone():
            return None
        topic = conn.execute(
            "SELECT target_id FROM relations_view WHERE source_type = 'activity' AND source_id = ? "
            "AND target_type = 'topic' ORDER BY relation_type != 'belongs_to', target_id LIMIT 1",
            (activity_id,),
        ).fetchone()
        title_row = conn.execute("SELECT title FROM activities WHERE id = ?", (activity_id,)).fetchone()
        domains = [
            f"domain:{r[0]}"
            for r in conn.execute(
                "SELECT t.name FROM activity_tags at JOIN tags t ON t.id = at.tag_id "
                "WHERE at.activity_id = ? AND t.namespace = 'domain' ORDER BY t.id",
                (activity_id,),
            )
        ]
    if title_row is None:
        return None
    activity_title = title_row[0]
    if topic is not None:
        topic_id = topic[0]
    else:
        # トピックに結ばれていない作業でも決定の置き場を作る（作業に結んだトピックを1つ立てる）
        from src.services.topic_service import add_topic

        made = add_topic(
            title=_decision_title(activity_title, stopped=False),
            description=f"作業「{activity_title}」に別の窓から届いた人の指示を残す",
            tags=domains or ["domain:default"],
            related=[{"type": "activity", "ids": [activity_id]}],
        )
        if "topic_id" not in made:
            return None
        topic_id = made["topic_id"]

    from src.services import decision_service

    did_what = f"「{status}」にした" if stopped else "の説明を書き換えた"
    result = decision_service.add_decisions(
        [{
            "topic_id": topic_id,
            "title": _decision_title(activity_title, stopped),
            "decision": f"人の指示で、作業「{activity_title}」を{'止める' if stopped else '人の言葉に合わせる'}。人の言葉: 「{words}」",
            "reason": (
                f"人の発話で始まったターンで、窓がこの作業{did_what}。この作業には別の窓が入っていたので、"
                "人の言葉をそのまま残し、その窓に届ける"
            ),
            "ask": {
                "decided_by": "human", "question": f"作業「{activity_title}」をこのまま続けるか", "chosen": words,
                "scope": f"activity:{activity_id}",
            },
        }],
        caller_session_id=session_id,
        open_warnings=False,
    )
    if not result.get("created"):
        return None
    decision_id = result["created"][0]["decision_id"]
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        conn.execute(
            "INSERT INTO warnings (decision_id, role, activity_id, session_id, human_voice, human_words) "
            "VALUES (?, 'partner', ?, ?, 1, ?)",
            (decision_id, activity_id, session_id, words),
        )
        conn.commit()
    return {"decision_id": decision_id, "activity_title": activity_title}
