"""人の発話で始まったターンで、窓が別の生きた窓の入っている作業を止めたら、人の言葉をその窓へ届ける。

拾った指示は、人の言葉そのままを人の決定（ask.decided_by=human）として残し、その決定に宛先の
作業の返事の欄（warnings の role='partner'、human_voice=1、human_words に人の言葉）を置く。
届けるのは食い違いの警告と同じ道（CALMの呼び出しの応答の先頭）と、書き換えの道具の前の
PreToolUse hook と Stop hook（hooks/stop_notice_hook.py）。意味の近さは使わず、宛先は
止められた作業そのものに限る。

人が止めた時点で止めたい仕事の窓がまだ作業を作っていないと、作業には宛てられない。そこで、
窓が人の声の決定を書き、人の言葉が止める語に当たれば、同じ cwd で生きていてまだ作業の無い窓に
宛てて stop_notices に置く（capture_unaddressed）。当たるかは受けた窓が確かめる。
"""
from __future__ import annotations

import contextlib
import os
import sqlite3

from hooks.breach_cue import STOP_WORDS
from hooks.hook_db_path import resolve_db_path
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
            "AND delivered_at IS NULL AND replied_at IS NULL",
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
            "ask": {"decided_by": "human", "question": f"作業「{activity_title}」をこのまま続けるか", "chosen": words},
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
        # 同じ言葉を宛先の決まらない形でも置いていたら、作業に宛てた行に1本化する（2通届けない）
        conn.execute(
            "DELETE FROM stop_notices WHERE delivered_at IS NULL AND human_words = ? AND to_session_id IN "
            "(SELECT session_id FROM sessions WHERE last_checkin_activity_id = ?)",
            (words, activity_id),
        )
        conn.commit()
    return {"decision_id": decision_id, "activity_title": activity_title}


_NOTICE_TOPIC = "人の止める指示（宛先の作業が決まらないもの）"


def _targets(conn, session_id: str | None, cwd: str | None, cli: str | None, decision_ids: list[int]) -> list[str]:
    """同じ cwd で生きている、指示を出した窓以外の窓のうち、まだ作業の無い窓と、作業が決定の相手（warnings の
    partner 行）に挙がった窓。意味の近さで新しく探すことはしない。"""
    marks = ",".join("?" * len(decision_ids)) or "NULL"
    # session_id が None（窓の行がまだ無い）でも、指示を出した会話は cli_session_id で外れる
    return [
        r[0]
        for r in conn.execute(
            f"""
            SELECT s.session_id FROM sessions s
            WHERE s.cwd = ? AND s.ended_at IS NULL AND s.session_id IS NOT ?
              AND (s.cli_session_id IS NULL OR s.cli_session_id IS NOT ?)
              AND (s.last_checkin_activity_id IS NULL OR s.last_checkin_activity_id IN (
                   SELECT w.activity_id FROM warnings w
                   WHERE w.role = 'partner' AND w.decision_id IN ({marks}) AND w.replied_at IS NULL))
            """,
            (cwd, session_id, cli, *decision_ids),
        )
    ]


def _place(conn, decision_id: int, session_id: str | None, words: str, targets: list[str]) -> int:
    made = 0
    for to in targets:
        # 同じ人の言葉を同じ窓へ2度置かない（発話の時点と決定の時点の両方で拾った、決定を2件書いた等）
        if conn.execute(
            "SELECT 1 FROM stop_notices WHERE to_session_id = ? AND human_words = ? AND delivered_at IS NULL", (to, words)
        ).fetchone():
            continue
        # 窓の作業に宛てた止める指示が同じ言葉で既にあれば、そちらで届く
        if conn.execute(
            "SELECT 1 FROM warnings w JOIN sessions s ON s.last_checkin_activity_id = w.activity_id "
            "WHERE s.session_id = ? AND w.human_words = ? AND w.delivered_at IS NULL AND w.replied_at IS NULL",
            (to, words),
        ).fetchone():
            continue
        conn.execute(
            "INSERT INTO stop_notices (decision_id, from_session_id, to_session_id, human_words) VALUES (?, ?, ?, ?)",
            (decision_id, session_id, to, words),
        )
        made += 1
    return made


def capture_unaddressed(session_id: str | None, decision_ids: list[int]) -> int:
    """add_decisions の後に呼ぶ。人の発話のターンで、人の言葉が止める語に当たり、窓が人の声の決定を
    書いたら、同じ cwd の生きた窓のうち、まだ作業の無い窓と、作業がその決定の相手に挙がった窓へ、
    宛先の作業が決まらない止める指示を置く（相手の作業を止めたかは、窓が update_activity を呼ぶまで
    分からないので、当たるかは受けた窓が確かめる）。

    decision_ids は今回書いた人の声の決定。置いた行の数を返す。
    """
    if session_id is None or delivery_key(session_id) != session_id or not decision_ids:
        return 0
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        row = conn.execute(
            "SELECT last_human_prompt, cwd, cli_session_id FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None or not row[0] or not row[1] or not any(w in row[0] for w in STOP_WORDS):
            return 0
        words, cwd, cli = row
        made = _place(conn, decision_ids[0], session_id, words, _targets(conn, session_id, cwd, cli, decision_ids))
        conn.commit()
    return made


def capture_from_prompt(cli_session_id: str | None, prompt: str | None, cwd: str | None = None) -> int:
    """UserPromptSubmit から呼ぶ。人の発話が止める語に当たり、同じ cwd に生きていてまだ作業の無い別の窓が
    あれば、人の言葉そのままを人の声の決定として残し、その窓へ宛先の作業が決まらない止める指示を置く。

    窓が止める作業を見つけられず決定を書かないまま終わっても、人の言葉が消えないようにする。
    cwd は hook が受けた作業場所。会話の最初の発話ではまだ窓の行が無いので、そのときはこれを使う。
    置いた行の数を返す（宛先が無ければ何も書かない）。
    """
    if not cli_session_id or not prompt or not any(w in prompt for w in STOP_WORDS):
        return 0
    if not os.path.exists(resolve_db_path()):
        return 0
    words = prompt[:2000]
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        try:
            me = conn.execute(
                "SELECT session_id, cwd, last_checkin_activity_id FROM sessions WHERE cli_session_id = ? "
                "AND ended_at IS NULL AND cwd IS NOT NULL AND cwd != '' ORDER BY rowid DESC LIMIT 1",
                (cli_session_id,),
            ).fetchone()
        except sqlite3.OperationalError:  # 入れたばかりで表がまだ無い
            return 0
        if me is None and not cwd:
            return 0
        session_id, cwd, my_activity = me if me is not None else (None, cwd, None)
        targets = [t for t in _targets(conn, session_id, cwd, cli_session_id, []) if not conn.execute(
            "SELECT 1 FROM stop_notices WHERE to_session_id = ? AND human_words = ?", (t, words)
        ).fetchone()]
        if not targets:
            return 0
        topic = None
        if my_activity is not None:
            topic = conn.execute(
                "SELECT target_id FROM relations_view WHERE source_type = 'activity' AND source_id = ? "
                "AND target_type = 'topic' ORDER BY relation_type != 'belongs_to', target_id LIMIT 1",
                (my_activity,),
            ).fetchone()
        if topic is None:
            topic = conn.execute(
                "SELECT id FROM discussion_topics WHERE title = ? ORDER BY id LIMIT 1", (_NOTICE_TOPIC,)
            ).fetchone()
    if topic is not None:
        topic_id = topic[0]
    else:
        from src.services.topic_service import add_topic

        new_topic = add_topic(
            title=_NOTICE_TOPIC,
            description="人が止めた時点で、止めたい仕事の窓がまだ作業を作っていなかった指示を残す",
            tags=["domain:default"],
        )
        if "topic_id" not in new_topic:
            return 0
        topic_id = new_topic["topic_id"]

    from src.services import decision_service

    result = decision_service.add_decisions(
        [{
            "topic_id": topic_id,
            "title": "人の止める指示（宛先の作業は未定）",
            "decision": f"人が止める指示を出した。人の言葉: 「{words}」",
            "reason": "人の発話が止める語に当たり、同じ場所でまだ作業の無い別の窓が動いていたので、人の言葉をそのまま残し、その窓に届ける",
            "ask": {"decided_by": "human", "question": "動いている仕事をこのまま続けるか", "chosen": words},
        }],
        caller_session_id=session_id,
        open_warnings=False,
    )
    if not result.get("created"):
        return 0
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        made = _place(conn, result["created"][0]["decision_id"], session_id, words, targets)
        conn.commit()
    return made
