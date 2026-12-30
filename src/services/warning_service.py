"""食い違いの警告と返事の欄。

決定Xが書かれたら、Xと食い違うかもしれない作業（相手）を探す。相手がいれば、書いた窓に
返事の欄（role='writer'）を置く。Xに人の声の印があれば、相手の作業ごとにも返事の欄
（role='partner'）を置き、相手の窓の次の呼び出しで届ける。食い違うかの判定と決着は
窓に任せ、ここは相手を探す・届ける・返事を受ける・返らなかった警告を数えるだけを持つ。
止まっている相手の窓は、待機中の hook（hooks/ask_waiter_hook.py）が take_for_wake で警告を
受け取って起きる。起こせる窓の無い相手は unreachable_reason に理由を残し、書いた窓に確かめてもらう。

返らなかった分は、直す先が決まるように結末を分ける（_OUTCOME_SQL）。本当に返さなかった分（missed）と、
窓を見分けられず分からない分（unknown）・元の決定が消えて用が済んだ分（obsolete）・関係ない作業に
当たった分（off_target）・届いた直後に窓が落ちた分（unread）は別に数える。

書いた窓の欄のうち near_decision_id のあるものは、作業ではなく近い決定1件との関係を返してもらう欄で、
置く・文にする・返事の効き目は near_decision_service が持つ。
"""
from __future__ import annotations

import contextlib
import logging
import re
import sqlite3
import time
from collections.abc import Collection

from src import config
from src.handling_table import amount
from src.services import instruction_scope_service, premise_service, signal_service
from src.services.ask_handover_service import get_line_activity_ids, live_session_rows
from src.services.breach_service import activity_for_session

logger = logging.getLogger(__name__)

VERDICTS = ("conflict", "compatible", "unverifiable", "supersede")
# 返事ではなく「人との会話で答えた」の印。verdict の列には入れず、answered_in_conversation_at に持つ
IN_CONVERSATION = "in_conversation"
# 警告が関係ない作業に当たっていた、という返事。verdict の列には compatible を入れ、off_target の印で分ける
OFF_TARGET = "off_target"
_ACCEPTED = (*VERDICTS, OFF_TARGET, IN_CONVERSATION)
# 人が話しかけてからこの間は、その窓を警告で起こさない（次の発話か次の呼び出しで届く）
HUMAN_RECENT_SECONDS = amount("human_recent_seconds")
# これより古い警告では起こさない
WAKE_DAYS = amount("pickup_days")
# 待機していない窓がこれだけ使われていなければ、ターンの途中ではなく中断などで止まったとみなす
# （道具1回の実行はふつうこれより短い）
QUIET_SECONDS = 600
OUTSIDE_LINE_LIMIT = 3
READER_LIMIT = 3
# 記録の近さだけで見つけた相手の外れが多いとき、いちばん近い相手だけに絞る
NARROWED_LIMIT = 1
NARROW_MIN_JUDGED = 10
NARROW_RATE = 0.5
# 集計と、外れの率を見る期間
STATS_DAYS = 30
# 台帳に無い窓は閉じたことが分からない。最後に見せてからこの時間返事が無ければ、返事不明とする
UNLISTED_HOURS = 24
# サーバーの起動時に閉じた窓は、心拍が届けば戻る。この時間戻らなければ、閉じた窓として数える
CLOSED_GRACE_HOURS = 1
# 見せた時刻を書く間隔の下限（秒）
_SHOWN_INTERVAL_SECONDS = 60
UNANSWERED_KIND = "custom:unanswered_warning"
_ASKED_TEXT_LIMIT = 2000

_CAUSE_LABEL = {
    "received_no_reply": "受けたのに返さなかった",
    "ended_before_delivery": "届く前にターンを終えた",
    "writer_no_reply": "書いた窓が返さなかった",
    "window_closed": "返さないまま窓が閉じた",
    "asked_unrelated": "人に問うたが警告と関係ない頼み",
    "no_read_mark": "届いた後に窓が動いた印の無いまま閉じた",
}

# 返事が来なかったのか、来ようが無かったのかを見分けられない原因（返事不明）。見逃しには数えず、台帳にも積まない
UNKNOWN_CAUSES = ("unknown_no_identity", "unknown_unlisted", "unknown_codex_closed")
_UNKNOWN_SQL = ", ".join(f"'{c}'" for c in UNKNOWN_CAUSES)

# 警告1行の結末。後の返事や用済みは、先に数えた見逃しより優先する
_OUTCOME_SQL = f"""
CASE WHEN w.replied_at IS NOT NULL AND w.off_target = 1 THEN 'off_target'
     WHEN w.replied_at IS NOT NULL THEN 'replied'
     WHEN w.answered_in_conversation_at IS NOT NULL THEN 'in_conversation'
     WHEN w.obsolete_at IS NOT NULL THEN 'obsolete'
     WHEN w.missed_cause IN ({_UNKNOWN_SQL}) THEN 'unknown'
     WHEN w.missed_cause = 'no_read_mark' THEN 'unread'
     WHEN w.missed_cause = 'no_live_window' OR (w.missed_at IS NOT NULL AND w.delivered_at IS NULL
          AND w.role = 'partner') THEN 'undelivered'
     WHEN w.missed_at IS NOT NULL THEN 'missed'
     WHEN w.asked_human_at IS NOT NULL THEN 'asked_human'
     ELSE 'open' END
"""

# 決定を書いた時点で、相手の作業に起こせる窓が無かった理由
UNREACHABLE_LABEL = {
    "no_window": "入った窓が無い",
    "window_closed": "入っていた窓は閉じた",
    "headless": "人のいない裏の窓で、止まったら起こせない",
    "no_hook": "起こす仕組みの無いつなぎ方の窓",
    "waiter_expired": "止まってから長く、待機の期限が切れた窓",
    "not_waiting": "待機していない窓で、中断で止まったか、長い処理の途中",
}

# 届いたのに返事の道具を使わずターンを終えたと数えた原因
_ENDED_AFTER_DELIVERY = ("received_no_reply", "writer_no_reply", "asked_unrelated")

_VERDICT_LABEL = {
    "conflict": "食い違う",
    "compatible": "両立する",
    "unverifiable": "確かめられない",
    "supersede": "置き換える",
    OFF_TARGET: "当たっていない",
}

_HOW_TO_SETTLE = (
    "決め方: conflict（両方が同時には成り立たない）と supersede には、against に相手の決定の番号を付ける"
    "（決定に残っていなければ0）。両方とも人が決めたことなら、CALMが人の受け箱に問いを1件だけ積み、"
    "後の返事はその問いに事情として足す。会話では人に聞かない。片方がClaudeの判断だけなら、"
    "Claudeの側を直して合わせ、人には聞かない。両方ともClaudeの判断なら後から書いた側が直し、"
    "進む方向や本人の望みに関わる話だけ add_ask で1つ聞く。だれが決めたかの印が無い決定は、人が決めたものかもしれないので"
    "Claudeの判断とみなさず、理由を読んでも分からなければ add_ask で人に1つ聞く。人が前の決定をやめると言っているなら、書いた窓は "
    "supersede と返し（置き換えの印も付く）、人には聞かない。compatible（関わる話だが両立する）か off_target（関係ない作業に当たっている）なら人に何も聞かずに続ける。"
    "unverifiable なら足りない物を reason に書く"
)


def _open_activities(conn: sqlite3.Connection, ids: list[int]) -> list[int]:
    if not ids:
        return []
    rows = conn.execute(
        f"SELECT id FROM activities WHERE id IN ({','.join('?' * len(ids))}) AND status IN ('pending', 'in_progress')",
        ids,
    ).fetchall()
    found = {int(r[0]) for r in rows}
    return [i for i in ids if i in found]


def _activities_of_decisions(conn: sqlite3.Connection, decision_ids: list[int]) -> list[int]:
    """決定の属するトピックに結ばれた作業（決定の順に並べ、重複なし）。"""
    out: list[int] = []
    for did in decision_ids:
        rows = conn.execute(
            """
            SELECT rv.source_id FROM relations r
            JOIN relations_view rv ON rv.source_type = 'activity' AND rv.target_type = 'topic'
                                  AND rv.target_id = r.target_id
            WHERE r.source_type = 'decision' AND r.source_id = ?
              AND r.target_type = 'topic' AND r.relation_type = 'belongs_to'
            ORDER BY rv.source_id DESC
            """,
            (did,),
        ).fetchall()
        out.extend(int(r[0]) for r in rows if int(r[0]) not in out)
    return out


def find_partners(
    conn: sqlite3.Connection,
    decision_id: int,
    writer_activity_id: int | None,
    embedding: list[float] | None,
    supersedes: list[int] | None = None,
    known: Collection[int] = (),
    report: dict | None = None,
    *,
    readers: bool = False,
) -> dict[int, str | None]:
    """Xと食い違うかもしれない、終わっていない作業（書いた窓の作業は除く）と、見つけた条件（match_kind）。

    同じ線の作業 ∪ Xが置き換える決定の作業 ∪ 線の外で記録がXに近い作業（near_limit 件まで）
    ∪ readers なら、Xに近い決定を読んだ生きている窓の作業（3件まで。match_kind は残さず、外れの率に数えない）。
    Xの効く範囲の外の作業は、置き換える決定の作業を除いて相手にしない。
    known の作業は相手にしない（照らし直すとき、もう欄のある作業を除く）。report を渡すと、記録の近さで探せなかった
    （unsearched）か、上限で切って見ていない作業の数（cut。外れが多くて絞ったときは数えない）を入れる。
    """
    exclude = {writer_activity_id, *known} - {None}
    report = {} if report is None else report
    scope = instruction_scope_service.rows_of(conn, [decision_id]).get(decision_id)
    # 1つの作業に限った指示は、ほかの線の外の作業とは食い違わないので、記録の近さでは探さない
    one_work = scope is not None and scope["scope"] == "activity"
    report.update(unsearched=embedding is None and not one_work, cut=0)
    partners: dict[int, str | None] = {}

    def take(kind: str | None, ids: list[int], limit: int | None = None) -> None:
        n = 0
        for aid in _open_activities(conn, [i for i in ids if i not in exclude and i not in partners]):
            if limit is not None and n >= limit:
                return
            partners[aid] = kind
            n += 1

    if writer_activity_id:
        line = get_line_activity_ids(conn, writer_activity_id)
        elsewhere = instruction_scope_service.in_other_repo(conn, scope, line)
        take("line", [i for i in line if i not in elsewhere])
    take("superseded", _activities_of_decisions(conn, supersedes or []))
    if scope and one_work and scope["activity_id"]:
        # ほかの作業を名指しした指示は、線の外でもその作業に知らせる
        take("near", [scope["activity_id"]])
    if embedding is not None and not one_work:
        from src.services.search_service import find_related_records

        near = [
            r for r in find_related_records(embedding, ["activity", "decision"], {("decision", decision_id)}, limit=10)
            if 1.0 - r["distance"] >= config.RELATED_RECORDS_SIMILARITY_THRESHOLD
        ]
        ordered: list[int] = []
        for r in near:
            ids = [r["id"]] if r["type"] == "activity" else _activities_of_decisions(conn, [r["id"]])
            ordered.extend(i for i in ids if i not in ordered)
        elsewhere = instruction_scope_service.in_other_repo(conn, scope, ordered)
        ordered = [i for i in ordered if i not in elsewhere]
        limit = near_limit(conn)
        take("near", ordered, limit)
        if readers:
            who = premise_service.readers_of(r["id"] for r in near if r["type"] == "decision")
            read_by = [r[1] for r in live_session_rows(conn) if r[0] in who and r[1] is not None]
            elsewhere = instruction_scope_service.in_other_repo(conn, scope, read_by)
            take(None, [i for i in read_by if i not in elsewhere], READER_LIMIT)
        if limit == OUTSIDE_LINE_LIMIT:
            report["cut"] = len(_open_activities(conn, [i for i in ordered if i not in exclude and i not in partners]))
    return partners


def _off_target_counts(conn: sqlite3.Connection) -> dict[str, tuple[int, int]]:
    """相手を見つけた条件ごとの (外れ, 判定の付いた数)。相手の返事が無ければ、書いた窓の返事で見る。"""
    rows = conn.execute(
        f"""
        SELECT p.match_kind, SUM(CASE WHEN p.replied_at IS NOT NULL THEN p.off_target ELSE w.off_target END), COUNT(*)
        FROM warnings p JOIN warnings w ON w.id = (
            SELECT MAX(id) FROM warnings
            WHERE decision_id = p.decision_id AND role = 'writer' AND near_decision_id IS NULL)
        WHERE p.role = 'partner' AND p.match_kind IS NOT NULL AND p.created_at >= datetime('now', '-{STATS_DAYS} days')
          AND (p.replied_at IS NOT NULL OR (w.replied_at IS NOT NULL AND w.verdict != 'supersede'))
        GROUP BY p.match_kind
        """
    ).fetchall()
    return {r[0]: (int(r[1]), int(r[2])) for r in rows}


def near_limit(conn: sqlite3.Connection) -> int:
    """記録の近さだけで見つける相手の上限。直近の警告の外れが多ければ絞り、減れば戻る。

    線と置き換えで見つけた相手は、作業のつながりがあるので絞らない。
    """
    off, judged = _off_target_counts(conn).get("near", (0, 0))
    return NARROWED_LIMIT if judged >= NARROW_MIN_JUDGED and off / judged >= NARROW_RATE else OUTSIDE_LINE_LIMIT


def window_kind(conn: sqlite3.Connection, session_id: str | None) -> str:
    """窓の種類。claude_code・headless・codex・remote（リモートサーバーに起動器でつないだ窓）・
    unlisted（台帳に無い窓）・unidentified（窓の識別が無い）・other。"""
    from src.infra.session_identity import HARNESS_CLAUDE_CODE, HARNESS_CODEX
    from src.middleware import warning_middleware

    if not session_id:
        return "unidentified"
    row = conn.execute("SELECT harness, mode FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if row is None:
        return "unlisted"
    if not warning_middleware.HOOKS_CARRY_STOPS:
        return "remote"
    if row[0] == HARNESS_CODEX:
        return "codex"
    if row[1] == "headless":
        return "headless"
    return "claude_code" if row[0] == HARNESS_CLAUDE_CODE else "other"


def _seconds_since_use(conn: sqlite3.Connection, session_id: str, cli_session_id: str | None) -> float | None:
    """窓が最後に使われてからの秒数。分からなければ None。

    人の発話・CALMの呼び出し・check_in・会話の記録への書き込みのうち新しいもの。会話の記録は、
    CALMを呼ばずに長く作業しているターンを、止まった窓と取り違えないために見る。
    """
    from src.services.recorder_launcher_service import (
        RecorderLaunchError,
        resolve_main_transcript,
    )

    row = conn.execute(
        """
        SELECT CAST(strftime('%s', 'now') AS INTEGER) - MAX(
            COALESCE(CAST(strftime('%s', last_human_prompt_at) AS INTEGER), 0),
            COALESCE(CAST(strftime('%s', last_tool_call_at) AS INTEGER), 0),
            COALESCE(CAST(strftime('%s', last_checkin_at) AS INTEGER), 0)),
            COALESCE(last_human_prompt_at, last_tool_call_at, last_checkin_at)
        FROM sessions WHERE session_id = ?
        """,
        (session_id,),
    ).fetchone()
    if row is None or row[1] is None:
        return None
    idle = float(row[0])
    if cli_session_id:
        with contextlib.suppress(OSError, RecorderLaunchError):
            idle = min(idle, time.time() - resolve_main_transcript(cli_session_id, None).stat().st_mtime)
    return idle


def _is_waiting(conn: sqlite3.Connection, activity_id: int, cli_session_id: str | None) -> bool:
    """この窓の待機が、警告で起きられる状態か。

    待機を張った後に人が話しかけていれば、待機は次の Stop まで残るが窓は起きない（human_is_here）。
    そのターンが中断されると次の Stop は来ないので、待機しているとは数えない。
    """
    from hooks import ask_wake

    return any(
        w.get("session_id") == cli_session_id and not _spoke_after(conn, cli_session_id, float(w.get("stopped_at", 0)))
        for w in ask_wake.live_waiters([activity_id], time.time())
    )


def _why_unreachable(conn: sqlite3.Connection, activity_id: int, live_ids: list[str], writer_session_id: str | None) -> str | None:
    """この作業に、止まっていても起こせる窓が無い理由。起こせる窓があるか、分からなければ None。"""
    from hooks import ask_wake
    from src.infra.session_identity import HARNESS_CODEX
    from src.middleware import warning_middleware

    if not live_ids:
        last = conn.execute(
            "SELECT mode FROM sessions WHERE last_checkin_activity_id = ? AND session_id IS NOT ? "
            "ORDER BY last_checkin_at DESC LIMIT 1",
            (activity_id, writer_session_id),
        ).fetchone()
        if last is None:
            return "no_window"
        return "headless" if last[0] == "headless" else "window_closed"
    reasons = []
    for sid in live_ids:
        id_kind, harness, mode, cli = conn.execute(
            "SELECT id_kind, harness, mode, cli_session_id FROM sessions WHERE session_id = ?", (sid,)
        ).fetchone()
        if id_kind != "bridge" or harness == HARNESS_CODEX or not warning_middleware.HOOKS_CARRY_STOPS:
            reasons.append("no_hook")
        elif mode == "headless":
            reasons.append("headless")
        else:
            # 待機が無いだけなら、ターンの途中かもしれない（その窓には次の道具か Stop で届く）
            if _is_waiting(conn, activity_id, cli):
                return None
            idle = _seconds_since_use(conn, sid, cli)
            if idle is None or idle < QUIET_SECONDS:
                return None
            reasons.append("waiter_expired" if idle >= ask_wake.WAIT_LIMIT_SECONDS else "not_waiting")
    return reasons[0]


def open_for_decision(
    conn: sqlite3.Connection,
    decision_id: int,
    *,
    embedding: list[float] | None,
    human_voice: bool,
    writer_session_id: str | None,
    supersedes: list[int] | None = None,
    report: dict | None = None,
) -> list[str]:
    """Xの相手を探して返事の欄を置く。相手の作業の題を返す（相手がいなければ空で、何も置かない）。report は find_partners と同じ。"""
    settle_silent(conn)
    writer_activity = activity_for_session(conn, writer_session_id)
    writer_window = window_kind(conn, writer_session_id)
    partners = find_partners(
        conn, decision_id, writer_activity, embedding, supersedes, report=report, readers=human_voice
    )
    if not partners:
        return []
    if human_voice and supersedes:
        # 人が前の決定を置き換えると書いた窓自身が言っている。書いた窓の返事は「置き換える」
        conn.execute(
            "INSERT INTO warnings (decision_id, role, activity_id, session_id, human_voice, verdict, reason, "
            "replied_at, replied_session_id, window_kind) VALUES (?, 'writer', ?, ?, 1, 'supersede', ?, CURRENT_TIMESTAMP, ?, ?)",
            (decision_id, writer_activity, writer_session_id, "人が前の決定を置き換えた", writer_session_id, writer_window),
        )
    else:
        # 識別の無い窓には次の呼び出しで届けられず、返さなかったのかも分からない。この応答で1回だけ見せ
        # （unidentified_ask）、返事不明から始める。返事が来ればそれが結末になる
        unknown = None if writer_session_id else "unknown_no_identity"
        conn.execute(
            """
            INSERT INTO warnings (decision_id, role, activity_id, session_id, human_voice, window_kind,
                                  missed_cause, missed_at, delivered_at, last_shown_at)
            SELECT ?, 'writer', ?, ?, ?, ?, c, t, t, t
            FROM (SELECT ? AS c, CASE WHEN ? IS NOT NULL THEN CURRENT_TIMESTAMP END AS t)
            """,
            (decision_id, writer_activity, writer_session_id, int(human_voice), writer_window, unknown, unknown),
        )
    return add_partner_rows(conn, decision_id, partners, human_voice=human_voice, writer_session_id=writer_session_id)


def add_partner_rows(
    conn: sqlite3.Connection, decision_id: int, partners: dict[int, str | None], *, human_voice: bool, writer_session_id: str | None
) -> list[str]:
    """相手の作業ごとに返事の欄を置き、作業の題を返す。"""
    # 相手の欄は人の声の決定でだけ相手に届け、数える。印の無い決定では書いた窓に相手を見せるためだけに置く
    live: dict[int, list[str]] = {}
    for r in live_session_rows(conn):
        if r[0] != writer_session_id:
            live.setdefault(r[1], []).append(r[0])
    for aid, matched in partners.items():
        nobody = human_voice and aid not in live
        why = _why_unreachable(conn, aid, live.get(aid, []), writer_session_id) if human_voice else None
        conn.execute(
            "INSERT INTO warnings (decision_id, role, activity_id, human_voice, missed_at, missed_cause, "
            "unreachable_reason, match_kind) "
            "VALUES (?, 'partner', ?, ?, CASE WHEN ? THEN CURRENT_TIMESTAMP END, CASE WHEN ? THEN 'no_live_window' END, ?, ?)",
            (decision_id, aid, int(human_voice), nobody, nobody, why, matched),
        )
    rows = conn.execute(
        f"SELECT title FROM activities WHERE id IN ({','.join('?' * len(partners))})", list(partners)
    ).fetchall()
    return [r[0] for r in rows]


def unidentified_ask(conn: sqlite3.Connection, decision_id: int) -> str | None:
    """窓の識別が無い呼び出しで書いた決定の、返事待ちの文。応答の先頭の返事待ちはこの窓には出せないので、書いた応答で見せる。"""
    row = conn.execute(
        "SELECT w.id, COALESCE(d.title, d.decision) FROM warnings w JOIN decisions d ON d.id = w.decision_id "
        "WHERE w.decision_id = ? AND w.role = 'writer' AND w.near_decision_id IS NULL AND w.session_id IS NULL AND w.replied_at IS NULL",
        (decision_id,),
    ).fetchone()
    if row is None:
        return None
    return render([{
        "warning_id": row[0], "role": "writer", "decision_id": decision_id, "decision_title": row[1],
        "partners": _partners(conn, decision_id), "unreachable": unreachable_partners(conn, decision_id),
    }])


def _partners(conn: sqlite3.Connection, decision_id: int) -> list[dict]:
    return [
        {"activity_id": p[0], "title": p[1]}
        for p in conn.execute(
            "SELECT a.id, a.title FROM warnings w JOIN activities a ON a.id = w.activity_id "
            "WHERE w.decision_id = ? AND w.role = 'partner' ORDER BY w.id",
            (decision_id,),
        ).fetchall()
    ]


def unreachable_partners(conn: sqlite3.Connection, decision_id: int) -> list[dict]:
    """決定の相手のうち、起こせる窓が無く、まだ誰にも届いていない作業。

    reason は UNREACHABLE_LABEL の鍵、topic_id は書き置きの置き場。
    """
    rows = conn.execute(
        """
        SELECT a.id, a.title, w.unreachable_reason,
               (SELECT rv.target_id FROM relations_view rv
                WHERE rv.source_type = 'activity' AND rv.source_id = a.id AND rv.target_type = 'topic'
                ORDER BY rv.relation_type != 'belongs_to', rv.target_id LIMIT 1)
        FROM warnings w JOIN activities a ON a.id = w.activity_id
        WHERE w.decision_id = ? AND w.role = 'partner' AND w.unreachable_reason IS NOT NULL
          AND w.delivered_at IS NULL AND w.replied_at IS NULL AND w.obsolete_at IS NULL
        ORDER BY w.id
        """,
        (decision_id,),
    ).fetchall()
    return [
        {"activity_id": r[0], "title": r[1], "reason": r[2], "topic_id": r[3]} for r in rows
    ]


def render_unreachable(targets: list[dict]) -> str:
    """起こせない相手を、書いた窓に代わりに確かめてもらう文。"""
    names = "、".join(f'「{t["title"]}」（{UNREACHABLE_LABEL[t["reason"]]}）' for t in targets)
    notes = "、".join(
        f'「{t["title"]}」は add_logs の topic_id={t["topic_id"]}' if t["topic_id"] is not None
        else f'「{t["title"]}」は add_logs で書いて add_relation で作業 {t["activity_id"]} に結ぶ'
        for t in targets
    )
    return (
        f"起こせない相手: {names}。この警告は、相手にすぐ届くとは限りません。相手の決定と理由をあなたが読んで確かめ、"
        f"分かったことを相手の作業に書き置きしてください（{notes}）"
    )


def pending_for_session(conn: sqlite3.Connection, session_id: str | None) -> list[dict]:
    """この窓が返事を書くべき警告（check_in先の作業に宛てたものと、自分が書いた決定のもの）。"""
    if not session_id:
        return []
    from src.services import (
        conflict_service,
        near_decision_service,
        stop_notice_service,
    )

    activity_id = activity_for_session(conn, session_id)
    rows = conn.execute(
        """
        SELECT w.id, w.role, w.decision_id, w.activity_id, w.delivered_at,
               COALESCE(d.title, d.decision) AS decision_title, a.title AS activity_title,
               w.human_words, w.created_at, a.status,
               (SELECT a2.title FROM sessions s2 JOIN activities a2 ON a2.id = s2.last_checkin_activity_id
                WHERE s2.session_id = w.session_id) AS sender_activity_title,
               ? IN (w.delivered_session_id, w.woken_session_id)
                 AND (w.asked_human_at IS NOT NULL OR w.missed_cause IN (?, ?, ?)) AS ended_turn,
               ? = w.delivered_session_id AND w.read_at IS NULL AS unread,
               w.last_shown_at IS NULL OR w.last_shown_at <= datetime('now', ?) AS show_due,
               w.near_decision_id, w.rechecked,
               -- 近い決定の欄を求め終えたか。返さずにターンを終えたら次のターンで1度だけ出し直し、
               -- それ以外は初めて見せてから一定の時間まで出す
               CASE WHEN COALESCE(w.missed_at, w.asked_human_at) IS NOT NULL
                    THEN w.last_shown_at > COALESCE(w.missed_at, w.asked_human_at)
                    ELSE w.delivered_at <= datetime('now', ?) END AS quiet,
               w.session_id, n.remote, n.quote, n.scope, root.id, root.title, root.status
        FROM warnings w
        JOIN decisions d ON d.id = w.decision_id
        LEFT JOIN activities a ON a.id = w.activity_id
        LEFT JOIN stop_notices n ON n.warning_id = w.id
        LEFT JOIN warnings sent ON w.human_words IS NOT NULL AND sent.decision_id = w.decision_id
                                AND sent.role = 'writer' AND sent.human_words IS NOT NULL
        LEFT JOIN activities root ON root.id = sent.activity_id
        WHERE w.replied_at IS NULL AND w.answered_in_conversation_at IS NULL AND d.retracted_at IS NULL
          AND w.obsolete_at IS NULL
          AND ((w.role = 'partner' AND w.human_voice = 1 AND w.activity_id = ?
                AND (w.session_id IS NULL OR w.session_id != ?))
               OR (w.role = 'writer' AND w.session_id = ?
                   -- 古くなった止める知らせには、もう範囲を返せない
                   AND (w.human_words IS NULL OR w.created_at >= datetime('now', ?))))
        ORDER BY w.id
        """,
        (
            session_id, *_ENDED_AFTER_DELIVERY, session_id, f"-{_SHOWN_INTERVAL_SECONDS} seconds",
            f"-{near_decision_service.ASK_SECONDS} seconds", activity_id, session_id, session_id,
            f"-{stop_notice_service.ACTIVE_DAYS} days",
        ),
    ).fetchall()
    out = []
    for r in rows:
        item = {
            "warning_id": r[0], "role": r[1], "decision_id": r[2], "activity_id": r[3],
            "delivered": r[4] is not None, "decision_title": r[5], "activity_title": r[6],
            "ended_turn": bool(r[11]), "unread": bool(r[12]), "show_due": bool(r[13]),
        }
        if r[7] is not None:
            item.update(
                human_words=r[7], said_at=r[8], activity_status=r[9], sender_activity_title=r[10],
                sender_session_id=r[17], remote=bool(r[18]), quote=r[19], scope=r[20],
            )
            if r[21] is not None and r[21] != r[3]:
                # 下の作業に届いた知らせ。止められたのは上の作業
                item.update(stopped_title=r[22], activity_status=r[23])
        if r[14] is not None:
            item["near"] = {**near_decision_service.describe(conn, r[14]), "quiet": bool(r[16])}
            out.append(item)
            continue
        if r[1] == "writer":
            item["rechecked"] = bool(r[15])
            item["partners"] = _partners(conn, r[2])
            item["unreachable"] = unreachable_partners(conn, r[2])
        item["replies"] = _replies(conn, r[2], exclude_id=r[0])
        item["questions"] = conflict_service.question_lines(conn, r[2])
        out.append(item)
    instruction_scope_service.attach(
        conn, [i for i in out if "human_words" not in i], instruction_scope_service.Window.of(conn, session_id),
        id_key="decision_id",
    )
    return out


def _replies(conn: sqlite3.Connection, decision_id: int, exclude_id: int | None = None) -> list[dict]:
    rows = conn.execute(
        "SELECT w.id, w.role, CASE WHEN w.off_target = 1 THEN 'off_target' ELSE w.verdict END, w.reason, a.title FROM warnings w LEFT JOIN activities a ON a.id = w.activity_id "
        "WHERE w.decision_id = ? AND w.near_decision_id IS NULL AND (w.replied_at IS NOT NULL OR w.answered_in_conversation_at IS NOT NULL) "
        "ORDER BY COALESCE(w.replied_at, w.answered_in_conversation_at)",
        (decision_id,),
    ).fetchall()
    return [
        {"from": "書いた窓" if r[1] == "writer" else f"作業「{r[4]}」の窓", "verdict": _VERDICT_LABEL.get(r[2], "人との会話で答えた"), "reason": r[3]}
        for r in rows if r[0] != exclude_id
    ]


_STATUS_LABEL = {
    "pending": "中断", "snoozed": "寝かせる", "shelved": "棚上げ", "completed": "完了", "in_progress": "進行中",
}


def _local_time(ts: str | None) -> str:
    """DBの時刻（UTC）を手元の時刻の 'MM/DD HH:MM' にする。読めなければそのまま。"""
    from datetime import UTC, datetime

    try:
        return datetime.fromisoformat(str(ts)).replace(tzinfo=UTC).astimezone().strftime("%m/%d %H:%M")
    except (TypeError, ValueError):
        return str(ts)


def _scope_note(it: dict) -> str:
    return f"［{it['scope']}］" if it.get("scope") else ""


def render_stop(it: dict) -> str:
    """止める指示の行1件の文。誰が・いつ・どの窓で言ったか、すること・しないことを分けて書く。"""
    from src.services.stop_notice_service import SCOPE_ALL

    where = f"作業「{it['sender_activity_title']}」の窓" if it.get("sender_activity_title") else "別の窓"
    status = _STATUS_LABEL.get(it.get("activity_status") or "", it.get("activity_status") or "?")
    stopped = it.get("stopped_title")
    about = (
        f"作業「{stopped}」について言いました。あなたが入っている作業「{it['activity_title']}」は、その下の作業です:"
        if stopped else f"あなたが入っている作業「{it['activity_title']}」について言いました:"
    )
    scope = it.get("scope")
    limited = bool(scope) and scope != SCOPE_ALL
    how = [
        "すること: 範囲に触る書き換えだけをやめ、範囲の外は続ける。" if limited
        else "すること: 次の書き換えをせずに作業を止め、人の指示で止めたことを人に言う。",
        "手伝い役（サブエージェント）に任せた分も同じように止める。",
    ]
    if not scope:
        how.append("止めた窓が後から範囲を絞ることがあり、絞られたら知らせます。それまでは全部止めておきます。")
    return "\n".join([
        f"⛔ [人の指示] 人が{_local_time(it.get('said_at'))}に{where}で、{about}",
        f"「{it.get('quote') or it['human_words']}」",
        *([f"止める範囲: {scope}"] if limited else []),
        ("これは遠隔の窓が伝えた人の言葉です（発言の控えが無く、照らせていません）。" if it.get("remote")
         else "これはあなたの窓が書いた物ではなく、人の言葉です。")
        + f"その窓は{'その' if stopped else 'この'}作業を「{status}」にしました（決定「{it['decision_title']}」）。",
        "".join(how),
        "しないこと: 作った物・変えた物を消すか戻すかを自分で決めない。人の言葉に書いてあればそれに従い、無ければ人に聞く。",
        f'受けたら reply_warning(warning_id={it["warning_id"]}, verdict="conflict", '
        'reason="済んだ所: <…>／まだの所: <…>") で返事を書く。止めた窓に届き、人に伝わります'
        "（読み込まれていなければ ToolSearch で読み込む）。",
    ])


def render_scope_ask(it: dict) -> str:
    """止める知らせを出した窓に、範囲を返すよう頼む文。"""
    from src.services.stop_notice_service import scope_ask

    return (
        f"⛔ [止める範囲を返す] 作業「{it['activity_title']}」を止める知らせは、人の発言の全文のまま届き、全部が止まります。"
        f"{scope_ask(it['activity_id'])}"
    )


def render(items: list[dict]) -> str:
    """応答の先頭に置く返事待ちの文。止める指示の行は先に別の形で出す。"""
    stops = [it for it in items if it.get("human_words") is not None]
    near = [it for it in items if it.get("near")]
    items = [it for it in items if it.get("human_words") is None and not it.get("near")]
    blocks = [render_scope_ask(it) if it.get("role") == "writer" else render_stop(it) for it in stops]
    tail = []
    if near:
        from src.services import near_decision_service

        tail = [near_decision_service.render(near)]
    if not items:
        return "\n".join([*blocks, *tail])
    lines = [f"⚠️ [確かめ中の決定] 返事待ちの警告が{len(items)}件あります。読んで確かめ、1件ずつ reply_warning で返事を書いてください。"]
    for it in items:
        read_x = f'get_by_ids(items=[{{"type": "decision", "id": {it["decision_id"]}}}])'
        if it["role"] == "writer":
            targets = "、".join(
                f'「{p["title"]}」（読む: get_by_ids(items=[{{"type": "activity", "id": {p["activity_id"]}}}]) と '
                f'get_decisions(entity_type="activity", entity_id={p["activity_id"]})）'
                for p in it["partners"]
            )
            # 照らし直しは、書いた窓が閉じていれば別の窓に頼む
            whose = "前に書かれた決定" if it.get("rechecked") else "あなたが書いた決定"
            lines.append(
                f'- 警告{it["warning_id"]}: {whose}「{it["decision_title"]}」{_scope_note(it)}と食い違うかもしれない作業があります: {targets}。'
                "相手の決定と理由を読み、両方が同時に成り立つかを確かめます"
            )
            verdicts = "conflict | compatible | off_target | unverifiable | supersede"
        else:
            lines.append(
                f'- 警告{it["warning_id"]}: 人が決めた決定「{it["decision_title"]}」{_scope_note(it)}（読む: {read_x}）が、'
                f'この作業「{it["activity_title"]}」の前提と食い違うかもしれません。自分の作業の前提と照らします'
            )
            verdicts = "conflict | compatible | off_target | unverifiable"
        for rep in it.get("replies", []):
            lines.append(f'  ほかの窓の返事: {rep["from"]}は「{rep["verdict"]}」（{rep["reason"]}）')
        if it.get("unreachable"):
            lines.append("  " + render_unreachable(it["unreachable"]))
        lines.extend(f"  {q}" for q in it.get("questions", []))
        lines.append(
            f'  返事: reply_warning(warning_id={it["warning_id"]}, verdict="{verdicts}", reason="<1文>", against=<相手の決定>)'
        )
        if it.get("ended_turn"):
            lines.append(
                f'  前のターンで人にもう答えていたなら: reply_warning(warning_id={it["warning_id"]}, '
                f'verdict="{IN_CONVERSATION}", reason="<人に伝えたことを1文>")'
            )
    lines.append(_HOW_TO_SETTLE + "。reply_warning が読み込まれていなければ ToolSearch で読み込みます。")
    return "\n".join([*blocks, *lines, *tail])


def mark_items_delivered(conn: sqlite3.Connection, items: list[dict], session_id: str | None) -> None:
    """pending_for_session の項目に見せた印を付ける。未配達のものには届けた印も付ける。"""
    mark_delivered(conn, [i["warning_id"] for i in items if not i["delivered"]], session_id)
    again = [i["warning_id"] for i in items if i["delivered"] and i["show_due"]]
    if again:
        conn.execute(
            f"UPDATE warnings SET last_shown_at = CURRENT_TIMESTAMP WHERE id IN ({','.join('?' * len(again))})", again
        )


def mark_read(conn: sqlite3.Connection, items: list[dict], session_id: str, called_at: float) -> bool:
    """届いた後にこの窓が始めた呼び出しなら、読まれた印を付ける。書いたかを返す。

    called_at（epoch秒）は呼び出しの始まり。並べて呼んだ道具の応答どうしを、読んだ後の動きと取り違えないために見る。
    """
    ids = [i["warning_id"] for i in items if i.get("unread")]
    if not ids:
        return False
    return conn.execute(
        f"UPDATE warnings SET read_at = CURRENT_TIMESTAMP WHERE read_at IS NULL "
        f"AND CAST(strftime('%s', delivered_at) AS INTEGER) < ? AND id IN ({','.join('?' * len(ids))})",
        (int(called_at), *ids),
    ).rowcount > 0


def mark_delivered(conn: sqlite3.Connection, warning_ids: list[int], session_id: str | None) -> None:
    if not warning_ids:
        return
    conn.execute(
        f"UPDATE warnings SET delivered_at = CURRENT_TIMESTAMP, last_shown_at = CURRENT_TIMESTAMP, "
        f"delivered_session_id = ?, window_kind = ? "
        f"WHERE delivered_at IS NULL AND id IN ({','.join('?' * len(warning_ids))})",
        (session_id, window_kind(conn, session_id), *warning_ids),
    )


def _own_ids(conn: sqlite3.Connection, cli_session_id: str) -> list[str]:
    return [
        r[0] for r in conn.execute(
            "SELECT session_id FROM sessions WHERE cli_session_id = ? AND ended_at IS NULL", (cli_session_id,)
        )
    ]


def _last_spoken(conn: sqlite3.Connection, cli_session_id: str | None) -> int | None:
    """人がこの会話に最後に話しかけた時刻（epoch秒）。"""
    row = conn.execute(
        "SELECT MAX(CAST(strftime('%s', last_human_prompt_at) AS INTEGER)) FROM sessions WHERE cli_session_id = ?",
        (cli_session_id,),
    ).fetchone()
    return row[0] if row else None


def _spoke_after(conn: sqlite3.Connection, cli_session_id: str | None, stopped_at: float) -> bool:
    last = _last_spoken(conn, cli_session_id)
    return last is not None and last > stopped_at


def human_is_here(conn: sqlite3.Connection, cli_session_id: str, stopped_at: float, now: float) -> bool:
    """人がこの窓にいるか。数分以内に話しかけたか、待機を張った後に話しかけた（いまターンの途中）。"""
    last = _last_spoken(conn, cli_session_id)
    return last is not None and (last > stopped_at or now - last < HUMAN_RECENT_SECONDS)


def wakeable_ids(conn: sqlite3.Connection, cli_session_id: str, activity_id: int, since: float) -> list[int]:
    """止まっているこの会話の窓を起こしてよい警告。読むだけで、読み取り専用の接続からも呼べる。

    人の声の決定（人の止める指示を含む）で、この作業に宛てられ、まだ誰も読んでいないもの。読んだ窓が
    返さずに閉じていれば、読まれていないものとして扱う。人に問うたもの・一度起こしたものは除く。
    since（epoch秒）はこの仕組みを使い始めた時刻で、それより前の警告では起こさない。
    """
    return [
        int(r[0]) for r in conn.execute(
            f"""
            SELECT DISTINCT w.id FROM warnings w
            JOIN decisions d ON d.id = w.decision_id
            JOIN activities a ON a.id = w.activity_id
            JOIN sessions s ON s.last_checkin_activity_id = w.activity_id
            WHERE s.cli_session_id = ? AND s.ended_at IS NULL AND w.activity_id = ?
              AND w.role = 'partner' AND w.human_voice = 1
              AND (w.session_id IS NULL OR w.session_id != s.session_id)
              AND w.replied_at IS NULL AND w.answered_in_conversation_at IS NULL
              AND w.asked_human_at IS NULL AND w.woken_at IS NULL AND w.obsolete_at IS NULL
              AND (w.delivered_at IS NULL OR w.delivered_session_id IN (
                     SELECT session_id FROM sessions WHERE ended_at IS NOT NULL AND cli_session_id IS NOT ?))
              AND d.retracted_at IS NULL AND a.status != 'completed'
              AND w.created_at >= datetime('now', '-{WAKE_DAYS} days')
              AND w.created_at >= datetime(?, 'unixepoch')
            ORDER BY w.id
            """,
            (cli_session_id, activity_id, cli_session_id, int(since)),
        )
    ]


def take_for_wake(conn: sqlite3.Connection, cli_session_id: str, activity_id: int, since: float) -> list[dict]:
    """wakeable_ids の警告に起こした印と届けた印を付けて取る。取れた項目だけを返す（commit は呼び出し元）。

    印は1件に1回しか付かないので、同じ警告で2つの窓は起きない。
    """
    conn.execute("BEGIN IMMEDIATE")
    ids = set(wakeable_ids(conn, cli_session_id, activity_id, since))
    items: list[dict] = []
    for sid in _own_ids(conn, cli_session_id):
        got = [i for i in pending_for_session(conn, sid) if i["warning_id"] in ids and i["role"] == "partner"]
        for i in got:
            conn.execute(
                "UPDATE warnings SET woken_at = CURRENT_TIMESTAMP, woken_session_id = ? WHERE id = ?",
                (sid, i["warning_id"]),
            )
            ids.discard(i["warning_id"])
        mark_items_delivered(conn, got, sid)
        items.extend(got)
    return items


WAKE_HEAD = (
    "CALM: 止まっている間に、人が別の窓で決めたことの警告がこの作業に届きました。"
    "このターンでするのは、警告を読んで確かめ、reply_warning で返事を書くことだけです。"
    "待っていた答えが来たのではないので、待っていた作業の続きは始めません。"
    "直しが要ると分かっても（下の決め方に「直して合わせる」とあっても）ここでは直さず、返事の reason に書き、"
    "最後に人へ1〜2文で伝えて終わります。"
)


def render_wake(items: list[dict]) -> str:
    return f"{WAKE_HEAD}\n{render(items)}"


def reply(
    conn: sqlite3.Connection, warning_id: int, verdict: str, reason: str, session_id: str | None, against: int | None = None
) -> dict:
    """返事の欄に返事を書く。書き直しもできる。同じ決定のほかの返事を返す。

    against: 食い違う（置き換える）相手の決定。相手の前提が決定に残っていなければ 0。近い決定との関係の欄では使わない。
    "_notify" は commit の後に答えを知らせる問いで、応答には出さない。
    """
    from src.services import conflict_service

    if verdict not in _ACCEPTED:
        raise ValueError(f"verdict は {', '.join(_ACCEPTED)} のどれか")
    if not reason or not reason.strip():
        raise ValueError("reason に1文を書く")
    row = conn.execute(
        "SELECT role, decision_id, session_id, activity_id, delivered_at, replied_at, delivered_session_id, "
        "woken_session_id, near_decision_id, verdict, human_words, human_voice FROM warnings WHERE id = ?",
        (warning_id,),
    ).fetchone()
    if row is None:
        raise LookupError(f"warning_id={warning_id} の警告が無い")
    if row[10] is not None and row[0] == "writer":
        raise ValueError("止める範囲は update_activity の stop_quote と stop_scope で返す")
    near_id = row[8]
    if near_id is not None:
        from src.services import near_decision_service

        near_decision_service.check_reply(conn, warning_id, verdict, session_id)
    if verdict == "supersede" and row[0] != "writer":
        raise ValueError("supersede を返せるのは決定を書いた窓だけ")
    # 呼び出し元が分からないときは確かめられないので通す
    if session_id is not None:
        if row[0] == "writer" and row[2] != session_id:
            raise ValueError("この欄に返せるのは決定を書いた窓だけ")
        if row[0] == "partner":
            # 起動器が入れ替わると、同じ会話の新しい行はまだ check_in 先を持たない
            held = conn.execute(
                "SELECT 1 FROM sessions WHERE last_checkin_activity_id = ? AND (session_id = ? OR cli_session_id = "
                "(SELECT cli_session_id FROM sessions WHERE session_id = ? AND last_checkin_activity_id IS NULL))",
                (row[3], session_id, session_id),
            ).fetchone()
            if held is None:
                raise ValueError("この欄に返せるのは宛先の作業に check_in している窓だけ")
    settles = near_id is None and row[10] is None and verdict != IN_CONVERSATION
    others = conflict_service.check_against(conn, row[1], verdict, against, human_voice=bool(row[11])) if settles else []
    if verdict == IN_CONVERSATION:
        if row[5] is not None:
            raise ValueError("この欄にはもう返事がある")
        if row[4] is None:
            raise ValueError("まだ届いていない警告に、会話で答えた印は付けられない")
        if session_id is not None and session_id not in (row[6], row[7]):
            raise ValueError("会話で答えた印を付けられるのは、この警告が届いた窓だけ")
        conn.execute(
            "UPDATE warnings SET answered_in_conversation_at = CURRENT_TIMESTAMP, reason = ?, replied_session_id = ? "
            "WHERE id = ?",
            (reason.strip(), session_id, warning_id),
        )
    else:
        off_target = verdict == OFF_TARGET
        conn.execute(
            "UPDATE warnings SET verdict = ?, off_target = ?, reason = ?, replied_at = CURRENT_TIMESTAMP, "
            "replied_session_id = ? WHERE id = ?",
            ("compatible" if off_target else verdict, int(off_target), reason.strip(), session_id, warning_id),
        )
    if row[10] is not None:
        # 書き直した返事も、止めた窓にもう一度見せる
        conn.execute("UPDATE stop_notices SET reply_seen_at = NULL WHERE warning_id = ?", (warning_id,))
    if session_id is not None:
        conn.execute("UPDATE warnings SET window_kind = ? WHERE id = ?", (window_kind(conn, session_id), warning_id))
    if near_id is not None:
        out = {"warning_id": warning_id, "verdict": verdict, **near_decision_service.apply_reply(conn, row[1], near_id, verdict, row[9])}
        # この返事で、食い違いの問いが開いていた決定が人の決定に置き換わったなら、その決定が答え
        if verdict == "supersede" and (notify := conflict_service.close_questions(conn, [near_id])):
            out["_notify"] = notify
        if "supersedes_removed" in out:
            conflict_service.forget_settled(conn, row[1], near_id)
        return out
    out = {"warning_id": warning_id, "verdict": verdict, "other_replies": _replies(conn, row[1], exclude_id=warning_id)}
    if settles and (settled := conflict_service.record_reply(
        conn, warning_id, verdict, reason.strip(), others, session_id,
        unrecorded=verdict == "conflict" and against == 0,
    )):
        if notify := settled.pop("_notify", None):
            out["_notify"] = notify
        out["conflict"] = settled
    return out


_GRAM = 3
_NOT_WORD_RE = re.compile(r"[^0-9a-zぁ-んァ-ヶー一-龥々]")
_KANA_ONLY_RE = re.compile(r"[ぁ-んー]+")


def _grams(texts: list[str]) -> set[str]:
    """比べる文字の並び。ひらがなだけの並び（「してよいか」等の言い回し）は数えない。"""
    grams: set[str] = set()
    for text in texts:
        t = _NOT_WORD_RE.sub("", text.lower())
        grams.update(t[i:i + _GRAM] for i in range(len(t) - _GRAM + 1))
    return {g for g in grams if not _KANA_ONLY_RE.fullmatch(g)}


def touches_warning(conn: sqlite3.Connection, warning_id: int, request: str) -> bool:
    """人への頼みが警告の中身に触れているか。文字の並びの重なりだけで見る（意味の近さは使わない）。

    比べるのは、その窓にとって警告で初めて知る側: 相手の窓なら書かれた決定、書いた窓なら
    相手の作業の題とその作業の決定（書かれた決定そのものは除く）、近い決定の欄ならその決定。窓が自分の作業の題に
    出てくる並び（「summary コマンドの作業を完了してよいか」の summary 等）は重なりに数えない。
    """
    role, did, aid, near_id = conn.execute(
        "SELECT role, decision_id, activity_id, near_decision_id FROM warnings WHERE id = ?", (warning_id,)
    ).fetchone()
    if role == "partner" or near_id is not None:
        other = [r[0] for r in conn.execute(
            "SELECT COALESCE(title, '') || ' ' || decision FROM decisions WHERE id = ?", (near_id or did,)
        )]
    else:
        other = []
        for pid, title in conn.execute(
            "SELECT a.id, a.title FROM warnings w JOIN activities a ON a.id = w.activity_id "
            "WHERE w.decision_id = ? AND w.role = 'partner'",
            (did,),
        ).fetchall():
            other.append(title)
            other.extend(r[0] for r in conn.execute(
                """
                SELECT COALESCE(d.title, '') || ' ' || d.decision FROM relations_view rv
                JOIN relations r ON r.target_type = 'topic' AND r.target_id = rv.target_id
                                AND r.source_type = 'decision' AND r.relation_type = 'belongs_to'
                JOIN decisions d ON d.id = r.source_id AND d.retracted_at IS NULL AND d.id != ?
                WHERE rv.source_type = 'activity' AND rv.source_id = ? AND rv.target_type = 'topic'
                """,
                (did, pid),
            ))
    own = [r[0] for r in conn.execute("SELECT title FROM activities WHERE id = ?", (aid,))] if aid else []
    return bool(_grams([request]) & (_grams(other) - _grams(own)))

def count_unanswered(
    conn: sqlite3.Connection,
    session_ids: list[str],
    activity_id: int | None,
    *,
    closing: bool = False,
    expired: bool = False,
    request: str | None = None,
) -> int:
    """返事のないまま窓がターンを終えた（closing=Trueなら窓が閉じた）警告を、台帳に1件ずつ数える。

    数えるのは、この窓のcheck_in先に宛てた警告と、この窓が書いた決定の返事の欄で、まだ
    数えていないもの。数えたあとに返事が来ても、数えた記録は残す（遅れて返ったことになる）。
    返事不明と、書いた時点で相手の窓がいなかった分は、後から窓に届いてターンが終わればその結末に数え直す。

    expired は、窓の終わりの知らせではなく心拍の期限で閉じたこと。窓の終わりのhookが無い Codex では、
    ふつうに終えた窓と落ちた窓の区別が付かないので、返事不明に入れて台帳には積まない。

    request はそのターンの最後の出力で人に出した頼み。窓に届いていた警告は、頼みがあれば
    本文を行に残す。頼みが警告の中身に触れていれば「人に問うた」として台帳には積まない
    （返事でも見逃しでもない）。触れていなければ「警告と関係ない頼み」として数える。
    届いていない警告は頼みがあっても「作りで届かなかった」として数える。
    戻り値は台帳に積んだ件数。
    """
    if not session_ids and activity_id is None:
        return 0
    marks = ",".join("?" * len(session_ids)) or "NULL"
    rows = conn.execute(
        f"""
        SELECT w.id, w.role, w.decision_id, w.activity_id, w.delivered_at,
               COALESCE(d.title, d.decision), a.title, w.woken_at, w.read_at, w.unreachable_reason,
               w.near_decision_id, (SELECT COALESCE(n.title, n.decision) FROM decisions n WHERE n.id = w.near_decision_id)
        FROM warnings w
        JOIN decisions d ON d.id = w.decision_id
        LEFT JOIN activities a ON a.id = w.activity_id
        WHERE w.replied_at IS NULL AND w.asked_human_at IS NULL
          AND (w.missed_at IS NULL OR (w.delivered_at IS NOT NULL AND (
                 w.missed_cause = 'no_live_window' OR (w.missed_cause IN ({_UNKNOWN_SQL}) AND ? = 0))))
          AND w.answered_in_conversation_at IS NULL AND d.retracted_at IS NULL AND w.obsolete_at IS NULL
          AND ((w.role = 'partner' AND w.human_voice = 1 AND w.activity_id = ?)
               OR (w.role = 'writer' AND w.session_id IN ({marks})))
        """,
        (int(closing), activity_id, *session_ids),
    ).fetchall()
    counted = 0
    window = window_kind(conn, session_ids[0]) if rows and session_ids else None
    for wid, role, did, aid, delivered, dtitle, atitle, woken, read, unreachable, near_id, near_title in rows:
        asked = request if delivered and not closing else None
        if asked:
            conn.execute(
                "UPDATE warnings SET asked_human_at = CURRENT_TIMESTAMP, asked_human_text = ? WHERE id = ?",
                (asked[:_ASKED_TEXT_LIMIT], wid),
            )
            if touches_warning(conn, wid, asked):
                continue
            cause = "asked_unrelated"
        elif closing and expired and window == "codex":
            cause = "unknown_codex_closed"
        elif closing and delivered and not read:
            cause = "no_read_mark"
        elif role == "writer":
            cause = "writer_no_reply"
        elif closing:
            cause = "window_closed"
        else:
            cause = "received_no_reply" if delivered else "ended_before_delivery"
        conn.execute(
            "UPDATE warnings SET missed_at = CURRENT_TIMESTAMP, missed_cause = ?, window_kind = COALESCE(?, window_kind) "
            "WHERE id = ?",
            (cause, window, wid),
        )
        if cause in UNKNOWN_CAUSES:
            continue
        target = f"近い決定「{near_title}」との関係" if near_id else f"作業「{atitle}」" if atitle else "書いた窓"
        signal_service.record_signal(
            UNANSWERED_KIND,
            f"返らない警告: 決定「{dtitle}」→ {target}（{_CAUSE_LABEL[cause]}）",
            source="hook:stop",
            refs=[{"type": "decision", "id": i} for i in (did, near_id) if i] + ([{"type": "activity", "id": aid}] if aid else []),
            context={
                "warning_id": wid, "role": role, "cause": cause, "activity_id": aid,
                "fault": "undelivered" if not delivered else "unread" if cause == "no_read_mark" else "silent",
                "window_kind": window, "unreachable_reason": unreachable,
                "woken": woken is not None, **({"near_decision_id": near_id} if near_id else {}),
            },
            session_id=session_ids[0] if session_ids else None,
            conn=conn,
        )
        counted += 1
    return counted


def count_unanswered_for_cli(cli_session_id: str, activity_id: int | None, request: str | None = None) -> int:
    """Stop hookから呼ぶ。会話識別子から台帳のセッションを引いて count_unanswered する。"""
    from src.db import get_connection

    with contextlib.closing(get_connection(load_vec=False)) as conn:
        ids = [r[0] for r in conn.execute("SELECT session_id FROM sessions WHERE cli_session_id = ?", (cli_session_id,))]
        settle_silent(conn)
        n = count_unanswered(conn, ids, activity_id, request=request)
        conn.commit()
        from src.services import conflict_service

        try:
            conflict_service.mark_turn_end(conn, ids)
            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            logger.warning("mark_turn_end failed", exc_info=True)
    return n


def settle_silent(conn: sqlite3.Connection) -> None:
    """閉じたことを知らせてこない窓の、返事の無い欄に結末を付ける（commit は呼び出し元）。

    返らない警告を数えるとき・新しい警告を置くとき・集計を読むときに呼ぶ。台帳に無い窓は閉じる処理を
    通らず、サーバーの起動時に閉じた窓はそこで数えないので、どちらもここで拾う。

    読み取りの道からも呼ばれるので、付ける欄が無ければ書き込みの鍵を取らない。失敗したらここで書いた分だけを
    戻し、例外を出さない（呼び出し元の一覧・警告の作成・数え上げを巻き添えにしない）。
    """
    try:
        unlisted = [r[0] for r in conn.execute(
            f"""
            SELECT id FROM warnings
            WHERE role = 'writer' AND session_id IS NOT NULL AND replied_at IS NULL AND missed_at IS NULL
              AND asked_human_at IS NULL AND answered_in_conversation_at IS NULL AND obsolete_at IS NULL
              AND COALESCE(last_shown_at, created_at) <= datetime('now', '-{UNLISTED_HOURS} hours')
              AND session_id NOT IN (SELECT session_id FROM sessions)
            """
        )]
        # 相手の欄は、窓が最後に入っていた作業の分だけを数えられる（count_on_close）
        closed = [r[0] for r in conn.execute(
            f"""
            SELECT DISTINCT s.session_id FROM sessions s
            JOIN warnings w ON (w.role = 'writer' AND w.session_id = s.session_id)
                 OR (w.role = 'partner' AND w.delivered_session_id = s.session_id
                     AND w.activity_id = s.last_checkin_activity_id)
            WHERE s.ended_reason = 'stale_on_startup' AND s.ended_at <= datetime('now', '-{CLOSED_GRACE_HOURS} hours')
              AND w.replied_at IS NULL AND w.missed_at IS NULL AND w.asked_human_at IS NULL
              AND w.answered_in_conversation_at IS NULL AND w.obsolete_at IS NULL
            """
        )]
    except sqlite3.Error:
        logger.warning("settle_silent failed to read", exc_info=True)
        return
    if not unlisted and not closed:
        return
    from src.services import session_ledger_service

    try:
        conn.execute("SAVEPOINT settle_silent")
        try:
            conn.executemany(
                "UPDATE warnings SET missed_at = CURRENT_TIMESTAMP, missed_cause = 'unknown_unlisted', "
                "window_kind = 'unlisted' WHERE id = ? AND missed_at IS NULL AND replied_at IS NULL",
                [(i,) for i in unlisted],
            )
            for sid in closed:
                session_ledger_service.count_on_close(conn, sid, expired=True)
        except Exception:
            conn.execute("ROLLBACK TO settle_silent")
            raise
        finally:
            conn.execute("RELEASE settle_silent")
    except Exception:  # noqa: BLE001 添え物。次に呼ばれたときにやり直す
        logger.warning("settle_silent failed", exc_info=True)


def gone_cause(conn: sqlite3.Connection, decision_id: int) -> str | None:
    """決定がもう有効でない理由（retracted・superseded）。有効なら None。"""
    row = conn.execute(
        """
        SELECT CASE WHEN d.retracted_at IS NOT NULL THEN 'retracted'
                    WHEN EXISTS (SELECT 1 FROM decision_supersedes ds JOIN decisions n ON n.id = ds.source_id
                                 WHERE ds.target_id = d.id AND ds.kind = 'replaces' AND n.retracted_at IS NULL)
                    THEN 'superseded' END
        FROM decisions d WHERE d.id = ?
        """,
        (decision_id,),
    ).fetchone()
    return row[0] if row else None


def refresh_obsolete(conn: sqlite3.Connection, decision_ids: list[int]) -> None:
    """決定の取り下げ・置き換えの今の状態に、返事の無い欄の用済みの印を合わせる（commit は呼び出し元）。

    数えた後の欄も用済みにし、積んだ見逃しを台帳から外す。取り下げや置き換えが戻れば、印も台帳も戻す。
    人の止める指示の行（human_words）は、決定が書き直されても人の言葉は生きているので、取り下げでだけ用済みにする。
    """
    for did in dict.fromkeys(decision_ids):
        cause = gone_cause(conn, did)
        if cause:
            conn.execute(
                "UPDATE warnings SET obsolete_at = COALESCE(obsolete_at, CURRENT_TIMESTAMP), obsolete_cause = ? "
                "WHERE decision_id = ? AND near_decision_id IS NULL AND obsolete_cause IS NOT ? AND replied_at IS NULL "
                "AND answered_in_conversation_at IS NULL AND (? = 'retracted' OR human_words IS NULL)",
                (cause, did, cause, cause),
            )
        else:
            conn.execute(
                "UPDATE warnings SET obsolete_at = NULL, obsolete_cause = NULL "
                "WHERE decision_id = ? AND near_decision_id IS NULL AND obsolete_at IS NOT NULL",
                (did,),
            )
        if cause == "superseded":
            conn.execute(
                "UPDATE warnings SET obsolete_at = NULL, obsolete_cause = NULL "
                "WHERE decision_id = ? AND human_words IS NOT NULL AND obsolete_at IS NOT NULL",
                (did,),
            )
        for wid, is_stop in conn.execute(
            "SELECT id, human_words IS NOT NULL FROM warnings WHERE decision_id = ? AND near_decision_id IS NULL "
            "AND missed_at IS NOT NULL",
            (did,),
        ).fetchall():
            _sync_signal(conn, wid, None if is_stop and cause == "superseded" else cause)
    from src.services import near_decision_service

    near_decision_service.refresh_obsolete(conn, decision_ids)


def refresh_after_retract(conn: sqlite3.Connection, decision_ids: list[int]) -> None:
    """決定を取り下げた・戻した後に呼ぶ。その決定が置き換えていた決定も、置き換えが無くなる（戻せば逆）ので一緒に見直す。"""
    if not decision_ids:
        return
    replaced = conn.execute(
        "SELECT target_id FROM decision_supersedes WHERE kind = 'replaces' "
        f"AND source_id IN ({','.join('?' * len(decision_ids))})",
        decision_ids,
    ).fetchall()
    refresh_obsolete(conn, [*decision_ids, *(r[0] for r in replaced)])


def _sync_signal(conn: sqlite3.Connection, warning_id: int, cause: str | None) -> None:
    """見逃しとして積んだ台帳の行を、用済みなら閉じ、用済みでなくなれば開き直す。

    同じ文の行には別の警告も畳まれる。2件以上が畳まれた行は、残りの警告のために触らない。
    """
    if cause:
        conn.execute(
            "UPDATE signal_events SET status = 'dismissed', context = json_set(context, '$.obsolete', ?) "
            "WHERE kind = ? AND status = 'new' AND occurrence_count = 1 AND json_extract(context, '$.warning_id') = ?",
            (cause, UNANSWERED_KIND, warning_id),
        )
    else:
        # 同じ文の行が別に開いていれば戻さない（開いた行は1つに限る索引がある）
        conn.execute(
            "UPDATE OR IGNORE signal_events SET status = 'new', context = json_remove(context, '$.obsolete') "
            "WHERE kind = ? AND status = 'dismissed' AND json_extract(context, '$.obsolete') IS NOT NULL "
            "AND json_extract(context, '$.warning_id') = ?",
            (UNANSWERED_KIND, warning_id),
        )


def outcome_stats(conn: sqlite3.Connection) -> dict | None:
    """直近の警告の結末の内訳。警告が無ければ None。

    miss_rate は、返せたはずの警告のうち返らなかった割合（返事不明・用済み・届かなかった・読まれた印なしは
    入れない）。off_target は、相手を見つけた条件ごとの外れ。近い決定との関係の欄は near_decisions に分けて数える。
    """
    by_window: dict[str, dict] = {}
    undelivered: dict[str, int] = {}
    for window, outcome, why, n in conn.execute(
        f"""
        SELECT COALESCE(window_kind, 'none'), outcome,
               CASE WHEN outcome = 'undelivered' THEN COALESCE(unreachable_reason, missed_cause) END, COUNT(*)
        FROM (SELECT w.*, {_OUTCOME_SQL} AS outcome FROM warnings w
              WHERE (w.role = 'writer' OR w.human_voice = 1) AND w.created_at >= datetime('now', '-{STATS_DAYS} days')
                AND w.near_decision_id IS NULL AND NOT (w.role = 'writer' AND w.verdict IS 'supersede'))
        GROUP BY 1, 2, 3 ORDER BY 1, 2
        """
    ).fetchall():
        counts = by_window.setdefault(window, {})
        counts[outcome] = counts.get(outcome, 0) + n
        if why:
            undelivered[why] = undelivered.get(why, 0) + n
    from src.services import near_decision_service

    near = near_decision_service.stats(conn)
    if not by_window and near is None:
        return None
    for counts in by_window.values():
        missed = counts.get("missed", 0)
        reached = missed + sum(counts.get(k, 0) for k in ("replied", "off_target", "in_conversation", "asked_human"))
        if reached:
            counts["miss_rate"] = round(missed / reached, 2)
    out: dict = {"days": STATS_DAYS, "by_window": by_window}
    if undelivered:
        out["undelivered_by_reason"] = undelivered
    if matched := _off_target_counts(conn):
        out["off_target_by_match"] = {
            k: {"off_target": off, "judged": judged, "rate": round(off / judged, 2)} for k, (off, judged) in matched.items()
        }
    out["near_limit"] = near_limit(conn)
    if near:
        out["near_decisions"] = near
    return out
