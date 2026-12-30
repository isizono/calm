"""判断委譲（asks）の記録・状態遷移サービス。

AIエージェントが人間の判断を待つ問いを1件積み、人間が回答するだけで作業を
再開できるようにする受け皿。answer時点ではトリアージ（promote/dismiss）を
実行せず、次のcheck_inで配達されるまで遅延する（判定はLLMの仕事のため）。

状態遷移: open → answered → promoted/dismissed、open → withdrawn（reopenでopenに戻せる）。
訂正（answered/promoted/dismissedの再答弁）は新規post（別ライフ、別行）で
行い、supersedesのようなリンクは張らない。
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3

from src.db import get_connection, inserted_row_id, row_to_dict
from src.services import (
    ask_lines,
    ask_notify,
    ask_shape,
    human_queue,
    instruction_scope_service,
    search_service,
    write_receipt_service,
)
from src.services.ask_constants import (
    ANSWER_RECORDED_PREFIXES,
    AUTO_ASK_TAG,
    CHOICE_MAX_LEN,
    CHOICES_MAX_COUNT,
    DECIDE_LABEL,
    QUESTION_MAX_LEN,
    RESOLVES_CLOSED_MARK,
    SUPERSEDED_REASON,
    USER_RETURNED_REASON,
)
from src.services.decision_service import add_decisions
from src.services.dedup_helpers import compute_fingerprint16, normalize_text
from src.services.embedding_service import (
    encode_document,
    encode_document_if_running,
    insert_ask_embedding_with_conn,
)
from src.services.readable_id import strip_entity_id_inplace
from src.services.tag_service import (
    get_entity_tags_batch,
    link_tags,
    resolve_tag_ids,
    resolve_tags,
    validate_and_parse_tags,
)

logger = logging.getLogger(__name__)

CONTEXT_MAX_LEN = 8000
ANSWER_BODY_MAX_LEN = 8000
# 推奨（recommended）と選ばれた答え（chosen）の長さ。選択肢が無いときは自由文で書くので、
# 選択肢1件より長く、問いと同じ上限にする
JUDGMENT_TEXT_MAX_LEN = 500
# 誰が選んだか（decided_by）。human=人が選んだ、claude=人に委ねられてClaudeが選んだ
VALID_DECIDED_BY = ("human", "claude")

# fingerprint単位でのwithdraw直後の再post拒否ウィンドウ（誤操作保護、session条件なし）。
WITHDRAW_COOLDOWN_MINUTES = 5

# 「もう要らないと判断して取り下げた」印（asks.withdraw_kind）。NULLはそれ以外（誤って積んだ等）の取り下げ
OBSOLETE_WITHDRAW_KIND = "obsolete"
# 開いたaskの止めていた作業がすべて閉じたときに付ける目印（get_asksのobsolete_hint）
OBSOLETE_HINT_ALL_BLOCKS_CLOSED = "止めていた作業がすべて閉じた"
# reopenで戻した作業がどれも閉じていた（控えが無かった）とき。止める作業の無いopen askは人待ちとして宙に浮くため
REOPEN_NO_OPEN_WORK_HINT = (
    "このaskが止めている開いた作業が無い。続きの作業があれば update_activity(<止めていた作業>, "
    "move_asks_to=<続きの作業>, move_ask_ids=[このask]) で付け替える。結びが戻らなかったときは、"
    "同じ問いを add_ask(blocks=[続きの作業]) で積むとこのaskに結びが足される"
)

# 受け箱（askボード）とHTTP APIから人が操作したときのセッションid
DASHBOARD_SESSION_ID = "dashboard"

VALID_STATUSES = {"open", "answered", "promoted", "dismissed", "withdrawn"}
VALID_KINDS = {"ask", "meta"}
VALID_ORIGINS = {"inbox", "inline"}
# get_asksの並べ方。recent=最後に積まれた順、importance=人に見せる順（human_queueの並べ方）
VALID_ORDERS = {"recent", "importance"}
_RECENT_ORDER_SQL = "a.last_seen_at DESC, a.id DESC"

# get_asks の limit 引数の上限。get_signals と同じ値を採用する
# （設計文書は上限を明記していないため、他の一覧系ツールより広めの値を実装判断で採用する）。
_MAX_LIMIT = 100

# stats.last_30d の集計期間。get_signals と同じ固定値。
_STATS_RECENT_DAYS = 30


def _validation_error(message: str) -> dict:
    return {"error": {"code": "VALIDATION_ERROR", "message": message}}


# ========================================
# add_ask
# ========================================


_GOAL_UNLINKED_HINT = (
    "goal_unlinkedの作業はgoalが無い（未定義か不要印）か判定済みのため、この答え待ちが人の条件に載っていない。"
    "人の返事を待つならset_goalでgoalを作り（判定済みならupdate_goal(reopen_reason=...)で差し戻し）、"
    "actor='human'・bound={type:'ask', id:このask}の条件を置く"
)


# add_ask が自動で足した人の条件の note に入れる印。人が足した条件と見分け、取り下げのときに
# 見送る（waived）か束縛を外すだけにするかを決めるのに使う。
LINKED_CONDITION_NOTE = "askの起票で自動で足した"
# resolves で ask を振り分けたとき、同じ ask に束縛されたほかの条件に付ける印
SETTLED_BY_RESOLVES_NOTE = "同じaskの答えがresolvesで記録されたため自動で閉じた"


def _parse_condition_ids(value: object) -> list[int] | dict:
    if value is None:
        return []
    if not isinstance(value, list) or not all(
        isinstance(v, int) and not isinstance(v, bool) for v in value
    ):
        return _validation_error("condition_ids must be a list of goal condition ids (integers)")
    return list(dict.fromkeys(value))


def _has_human_wait_of_same_text(conn: sqlite3.Connection, block_ids: list[int], question: str) -> bool:
    """止める作業のgoalに、同じ文の人の待ち（openの人の条件）がもうあるか。"""
    if not block_ids:
        return False
    wanted = normalize_text(question)
    return any(
        normalize_text(r["statement"]) == wanted
        for r in conn.execute(
            f"""
            SELECT gc.statement FROM goal_conditions gc
            JOIN goals g ON g.id = gc.goal_id JOIN goal_activities ga ON ga.goal_id = g.id
            WHERE ga.activity_id IN ({",".join("?" * len(block_ids))})
              AND g.closed = 0 AND gc.actor = 'human' AND gc.state = 'open'
            """,
            block_ids,
        ).fetchall()
    )


def _link_goal_conditions_with_conn(
    conn: sqlite3.Connection,
    ask_id: int,
    question: str,
    block_ids: list[int],
    condition_ids: list[int],
) -> dict:
    """この ask の答え待ちを goal の人の条件（actor='human'）に結ぶ。

    人を待つ状態の正本は goal の人の条件なので、ask は必ずどれかの人の条件の束縛先になる。
    - condition_ids を渡したら、それらの条件をこの ask に束縛する。open・actor='human'・
      未判定の goal で、まだ何にも束縛されていない（かこの ask に束縛済みの）条件に限る
    - 渡さなければ、blocks の作業が紐づく未判定の goal ごとに、この ask に束縛した条件が
      まだ無ければ、問いを文にした open の人の条件を足して束縛する（同じ問いの再投稿では
      足さない。同じ問いを下げたときに残した待ちがあれば、それに結び直す）。足した条件の note には
      LINKED_CONDITION_NOTE の印を入れる。戻すときは update_goal でその条件を waived にする
    ask が閉じるとき、結んだ条件は close_ask_conditions_with_conn で一緒に閉じる。
    goal の無い（未定義・不要印の）か goal が判定済みの、completed でない作業は goal_unlinked
    として返す（判定済みの goal には条件を足さないため）。

    Returns:
        {"goal_conditions": [{condition_id_raw, goal_handle, created}], "goal_unlinked": [activity_id]}
        または検証エラーの dict
    """
    linked: list[dict] = []
    if condition_ids:
        for cond_id in condition_ids:
            row = conn.execute(
                """
                SELECT gc.actor, gc.state, gc.bound_type, gc.bound_id, g.closed, g.handle
                FROM goal_conditions gc JOIN goals g ON g.id = gc.goal_id
                WHERE gc.id = ?
                """,
                (cond_id,),
            ).fetchone()
            if row is None:
                return _validation_error(f"condition_ids: condition {cond_id} not found")
            if row["closed"] == 1:
                return _validation_error(f"condition_ids: condition {cond_id} belongs to a judged (closed) goal")
            if row["actor"] != "human" or row["state"] != "open":
                return _validation_error(
                    f"condition_ids: condition {cond_id} must be an open condition with actor='human'"
                )
            already_this = row["bound_type"] == "ask" and row["bound_id"] == ask_id
            if row["bound_type"] is not None and not already_this:
                return _validation_error(
                    f"condition_ids: condition {cond_id} is already bound to "
                    f"{row['bound_type']} {row['bound_id']}"
                )
            if not already_this:
                conn.execute(
                    "UPDATE goal_conditions SET bound_type = 'ask', bound_id = ?, "
                    "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (ask_id, cond_id),
                )
            linked.append({"condition_id_raw": cond_id, "goal_handle": row["handle"], "created": False})
        return {"goal_conditions": linked, "goal_unlinked": []}

    if not block_ids:
        return {"goal_conditions": [], "goal_unlinked": []}
    placeholders = ",".join("?" * len(block_ids))
    rows = conn.execute(
        f"""
        SELECT a.id AS activity_id, a.status, ga.goal_id, g.closed, g.handle
        FROM activities a
        LEFT JOIN goal_activities ga ON ga.activity_id = a.id
        LEFT JOIN goals g ON g.id = ga.goal_id
        WHERE a.id IN ({placeholders})
        ORDER BY a.id
        """,
        tuple(block_ids),
    ).fetchall()
    unlinked: list[int] = []
    seen_goals: set[int] = set()
    for row in rows:
        goal_id = row["goal_id"]
        if goal_id is None:
            if row["status"] != "completed":
                unlinked.append(row["activity_id"])
            continue
        if row["closed"] == 1:
            if row["status"] != "completed":
                unlinked.append(row["activity_id"])
            continue
        if goal_id in seen_goals:
            continue
        seen_goals.add(goal_id)
        existing = conn.execute(
            "SELECT id FROM goal_conditions WHERE goal_id = ? AND bound_type = 'ask' AND bound_id = ? "
            "ORDER BY id LIMIT 1",
            (goal_id, ask_id),
        ).fetchone()
        if existing is not None:
            linked.append({"condition_id_raw": existing["id"], "goal_handle": row["handle"], "created": False})
            continue
        # 同じ問いを下げたときに残した待ちがあれば、足さずに結び直す
        kept_id = _rebind_kept_wait(conn, goal_id, ask_id, question)
        if kept_id is not None:
            linked.append({"condition_id_raw": kept_id, "goal_handle": row["handle"], "created": False})
            continue
        cursor = conn.execute(
            "INSERT INTO goal_conditions (goal_id, statement, actor, state, note, bound_type, bound_id) "
            "VALUES (?, ?, 'human', 'open', ?, 'ask', ?)",
            (goal_id, question, LINKED_CONDITION_NOTE, ask_id),
        )
        linked.append({"condition_id_raw": cursor.lastrowid, "goal_handle": row["handle"], "created": True})
    return {"goal_conditions": linked, "goal_unlinked": unlinked}


def close_ask_conditions_with_conn(
    conn: sqlite3.Connection,
    ask_id: int,
    *,
    state: str,
    note: str,
    rebind: tuple[str, int] | None = None,
    unbind_note: str | None = None,
    goal_id: int | None = None,
    keep_wait: bool = False,
) -> list[dict]:
    """ask が閉じたとき、その ask に束縛された未判定 goal の open の条件を一緒に閉じる。

    ask を閉じる経路（triage の promote/dismiss、withdraw、resolves での振り分け）はすべて
    ここを通す。ask と条件の片方だけが閉じて、答え済みの問いが人待ちに残るのを防ぐため。
    - state='satisfied'（答えが出た）: 条件を satisfied にする。rebind を渡せば束縛を
      その記録（("decision", id) など）に向け替える
    - state='waived'（取り下げ）: add_ask が自動で足した条件（note に LINKED_CONDITION_NOTE）
      は waived にする。condition_ids で結んだ既存の条件は、待ちが ask より前からあるので
      束縛だけ外して open に残す。keep_wait=True（答えを確かめずに下げる取り下げ）なら、
      自動で足した条件も束縛だけ外して open に残す
    note は自動で閉じた印として既存の note の頭に足し、確認の主体は claude にする。束縛だけ外す
    ときは unbind_note（無ければ note）を同じように頭に足す。
    戻すときは update_goal でその条件を open に戻す。goal_id を渡すと、その goal の条件だけを閉じる。

    Returns:
        [{"condition_id_raw", "goal_handle", "state"}]（state は閉じた後の状態。束縛を外しただけ
        の条件は "open"）
    """
    goal_filter = "" if goal_id is None else " AND gc.goal_id = ?"
    rows = conn.execute(
        f"""
        SELECT gc.id, gc.note, g.handle FROM goal_conditions gc JOIN goals g ON g.id = gc.goal_id
        WHERE gc.bound_type = 'ask' AND gc.bound_id = ? AND gc.state = 'open' AND g.closed = 0{goal_filter}
        ORDER BY gc.id
        """,
        (ask_id,) if goal_id is None else (ask_id, goal_id),
    ).fetchall()
    closed: list[dict] = []
    for row in rows:
        auto_added = LINKED_CONDITION_NOTE in (row["note"] or "")
        if state == "waived" and (keep_wait or not auto_added):
            # 待ちが残るので open のまま束縛だけ外す。誰がなぜ外したかを note の頭に残す
            conn.execute(
                """
                UPDATE goal_conditions
                SET bound_type = NULL, bound_id = NULL,
                    note = CASE WHEN TRIM(COALESCE(note, '')) = '' THEN :note
                                ELSE :note || char(10) || note END,
                    checked_at = CURRENT_TIMESTAMP, checked_by = 'claude',
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = :id
                """,
                {"note": unbind_note or note, "id": row["id"]},
            )
            closed.append({"condition_id_raw": row["id"], "goal_handle": row["handle"], "state": "open"})
            continue
        bound_type, bound_id = rebind if rebind is not None else ("ask", ask_id)
        conn.execute(
            """
            UPDATE goal_conditions
            SET state = :state,
                note = CASE WHEN TRIM(COALESCE(note, '')) = '' THEN :note
                            ELSE :note || char(10) || note END,
                bound_type = :bound_type, bound_id = :bound_id,
                last_satisfied_at = CASE WHEN :state = 'satisfied' THEN CURRENT_TIMESTAMP
                                         ELSE last_satisfied_at END,
                checked_at = CURRENT_TIMESTAMP, checked_by = 'claude',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = :id
            """,
            {"state": state, "note": note, "bound_type": bound_type, "bound_id": bound_id, "id": row["id"]},
        )
        closed.append({"condition_id_raw": row["id"], "goal_handle": row["handle"], "state": state})
    return closed


def _rebind_kept_wait(conn: sqlite3.Connection, goal_id: int, ask_id: int, question: str) -> int | None:
    """問いを下げて残した待ち（openのまま何にも束縛されていない人の条件）のうち、文が同じ問いの
    ものをこのaskに束縛し直す。束縛した条件のidを返す（無ければNone）。

    文の比べ方はaskの重複判定と同じ（空白と大文字小文字の違いは同じ扱い）。noteは
    update_goalで書き換わるので、目印には使わない。
    """
    wanted = normalize_text(question)
    rows = conn.execute(
        "SELECT id, statement FROM goal_conditions WHERE goal_id = ? AND actor = 'human' AND state = 'open' "
        "AND bound_type IS NULL ORDER BY id",
        (goal_id,),
    ).fetchall()
    row = next((r for r in rows if normalize_text(r["statement"]) == wanted), None)
    if row is None:
        return None
    conn.execute(
        "UPDATE goal_conditions SET bound_type = 'ask', bound_id = ?, "
        "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        (ask_id, row["id"]),
    )
    return row["id"]


def rebind_kept_waits_to_open_asks_with_conn(conn: sqlite3.Connection, goal_id: int) -> None:
    """goalの作業を止めている開いたaskのうち、残した待ちと同じ問いのものに束縛し直す。

    goalが判定済みの間に開き直されたaskは、条件に結ばれないまま残る。差し戻しで
    goalを開いた後にこれを呼び、答えたら待ちも閉じる状態にする。
    """
    rows = conn.execute(
        "SELECT DISTINCT a.id, a.question FROM goal_activities ga "
        "JOIN ask_blocks b ON b.activity_id = ga.activity_id "
        "JOIN asks a ON a.id = b.ask_id "
        "WHERE ga.goal_id = ? AND a.status = 'open' ORDER BY a.id",
        (goal_id,),
    ).fetchall()
    for row in rows:
        bound = conn.execute(
            "SELECT 1 FROM goal_conditions WHERE goal_id = ? AND bound_type = 'ask' AND bound_id = ?",
            (goal_id, row["id"]),
        ).fetchone()
        if bound is None:
            _rebind_kept_wait(conn, goal_id, row["id"], row["question"])


def close_conditions_of_closed_asks_with_conn(conn: sqlite3.Connection, goal_id: int) -> list[dict]:
    """goal の open の条件のうち、束縛先の ask がもう閉じているものを、ask の今の状態に合わせて閉じる。

    判定済みの goal の条件は、ask を閉じても close_ask_conditions_with_conn が触らない（判定で
    見送られている）。差し戻しで open に戻した後にこれを呼び、判定済みの間に閉じた ask の条件を、
    その時に閉じていたら閉じたのと同じ形にする。答えも取り下げも済んだ問いが、人待ちに戻らないため。
    ask が閉じたのが判定より前なら触らない（そのとき閉じた条件を人が open に戻していれば、それを残す）。
    - promoted: satisfied にし、束縛を昇格した決定へ向ける
    - dismissed: satisfied
    - withdrawn: add_ask が自動で足した条件は waived、condition_ids で結んだ条件は束縛を外して open
    - open・answered（振り分け前）: そのまま（answered の条件は振り分けで閉じる）

    Returns: close_ask_conditions_with_conn と同じ形の、閉じた（束縛を外した）条件の列
    """
    rows = conn.execute(
        """
        SELECT DISTINCT k.id, k.status, k.promoted_decision_id, k.withdraw_reason
        FROM goal_conditions gc JOIN asks k ON k.id = gc.bound_id JOIN goals g ON g.id = gc.goal_id
        WHERE gc.goal_id = ? AND gc.bound_type = 'ask' AND gc.state = 'open'
          AND k.status IN ('promoted', 'dismissed', 'withdrawn')
          AND COALESCE(k.triaged_at, k.withdrawn_at) >= g.judged_at
        ORDER BY k.id
        """,
        (goal_id,),
    ).fetchall()
    closed: list[dict] = []
    for row in rows:
        if row["status"] == "withdrawn":
            closed += close_ask_conditions_with_conn(
                conn, row["id"], state="waived",
                note=_close_note("goalの差し戻しで、askが取り下げ済みのため自動で見送った"),
                unbind_note=_close_note(
                    "goalの差し戻しで、askが取り下げ済みのため束縛を外した（待ちが残るためopenのまま）"
                ),
                goal_id=goal_id,
                # 答えを確かめずに下げた取り下げなら、差し戻しでも待ちを残す
                keep_wait=row["withdraw_reason"] in (USER_RETURNED_REASON, SUPERSEDED_REASON),
            )
            continue
        rebind = (
            ("decision", row["promoted_decision_id"])
            if row["status"] == "promoted" and row["promoted_decision_id"] is not None
            else None
        )
        closed += close_ask_conditions_with_conn(
            conn, row["id"], state="satisfied",
            note=_close_note(f"goalの差し戻しで、askが振り分け済み（{row['status']}）のため自動で閉じた"),
            rebind=rebind,
            goal_id=goal_id,
        )
    return closed


def _close_note(prefix: str, detail: str | None = None) -> str:
    detail = " ".join((detail or "").split())
    return f"{prefix}（{detail[:200]}）" if detail else prefix


def _normalize_choices(choices: object) -> list[str] | dict:
    """選択肢を前後の空白を落として検証する（1〜CHOICES_MAX_COUNT件、各CHOICE_MAX_LEN字以内）。"""
    if not isinstance(choices, list) or not (1 <= len(choices) <= CHOICES_MAX_COUNT):
        return _validation_error(f"choices must contain between 1 and {CHOICES_MAX_COUNT} items")
    stripped_choices = []
    for choice in choices:
        if choice is not None and not isinstance(choice, str):
            return _validation_error("choices must be strings")
        choice = (choice or "").strip()
        if not choice:
            return _validation_error("choices must not contain empty strings")
        if len(choice) > CHOICE_MAX_LEN:
            return _validation_error(f"each choice must not exceed {CHOICE_MAX_LEN} characters")
        stripped_choices.append(choice)
    return stripped_choices


def _normalize_judgment_text(
    value: object, field: str, choices: list[str] | None
) -> str | None | dict:
    """推奨（recommended）・選ばれた答え（chosen）を検証する。

    空・空白だけはNone（未指定）に寄せる。選択肢があるときはそのどれかと一致しなければならない
    （推奨と選ばれた答えを比べて「推奨を覆したか」を出すので、言い換えを許すと比べられない）。
    選択肢が無いときは自由文（JUDGMENT_TEXT_MAX_LEN字以内）。
    """
    if value is None:
        return None
    if not isinstance(value, str):
        return _validation_error(f"{field} must be a string")
    value = value.strip()
    if not value:
        return None
    if len(value) > JUDGMENT_TEXT_MAX_LEN:
        return _validation_error(f"{field} must not exceed {JUDGMENT_TEXT_MAX_LEN} characters")
    if choices is not None and value not in choices:
        return _validation_error(f"{field} must be one of choices: {choices}")
    return value


def _merge_target_with_conn(conn: sqlite3.Connection, fingerprint: str, same_as: int | None) -> int | None | dict:
    """今回の問いを合流させる開いたaskのid（無ければNone）。same_asの0は「どれとも違う」。"""
    exact = conn.execute(
        "SELECT id FROM asks WHERE fingerprint = ? AND status = 'open' AND kind = 'ask'", (fingerprint,)
    ).fetchone()
    if not same_as:
        return exact["id"] if exact else None
    row = conn.execute("SELECT status, kind FROM asks WHERE id = ?", (same_as,)).fetchone()
    if row is None or row["kind"] != "ask":
        return _validation_error(f"same_as: ask {same_as} is not a question in the inbox")
    if row["status"] != "open":
        return _validation_error(
            f"same_as: ask {same_as} is already {row['status']}. "
            f"get_asks(ids=[{same_as}], status=null)で答えを読み、それで足りなければsame_as=0で積む"
        )
    if exact and exact["id"] != same_as:
        return _validation_error(f"same_as: the same question is already open as ask {exact['id']}; pass that id")
    return same_as


def _merge_with_conn(
    conn: sqlite3.Connection,
    ask_id: int,
    *,
    question: str,
    context: str | None,
    fingerprint: str,
    choices_json: str | None,
    recommended: str | None,
    ask_type: str | None,
    risks_json: str | None,
    session_id: str | None,
    notify: bool,
    due_on: str | None,
) -> int | None:
    """開いたaskの中身を今回の問いに替えて、積まれた回数を返す。もう開いていなければ何も書かずNone。

    問いの文には選択肢とおすすめも入っているので、文だけ・選択肢だけを残すと食い違う。まとめて替える。
    askを積んだときに自動で足した人の条件も、同じ文に替える。自動で作ったaskに合流したら自動の印を外す
    （手で積んだaskになったので、人が窓に戻っただけでは取り下げない）。
    """
    row = conn.execute(
        """
        UPDATE asks
        SET question = ?, context = ?, fingerprint = ?, choices = ?, recommended = ?, ask_type = ?, risks = ?,
            notify_wanted = MAX(notify_wanted, ?), occurrence_count = occurrence_count + 1,
            last_seen_at = CURRENT_TIMESTAMP, last_seen_session_id = ?, due_on = COALESCE(?, due_on)
        WHERE id = ? AND status = 'open' RETURNING occurrence_count
        """,
        (
            question, context, fingerprint, choices_json, recommended, ask_type, risks_json,
            int(notify), session_id, due_on, ask_id,
        ),
    ).fetchone()
    if row is None:
        return None
    conn.execute(
        """
        UPDATE goal_conditions SET statement = ?, updated_at = CURRENT_TIMESTAMP
        WHERE bound_type = 'ask' AND bound_id = ? AND actor = 'human' AND state = 'open'
          AND instr(COALESCE(note, ''), ?) > 0
          AND goal_id IN (SELECT id FROM goals WHERE closed = 0)
        """,
        (question, ask_id, LINKED_CONDITION_NOTE),
    )
    conn.execute(
        "DELETE FROM ask_tags WHERE ask_id = ? "
        "AND tag_id IN (SELECT id FROM tags WHERE namespace = '' AND name = ?)",
        (ask_id, AUTO_ASK_TAG),
    )
    return row[0]


def add_ask_with_conn(
    conn: sqlite3.Connection,
    question: str,
    blocks: list[int] | None,
    tags: list[str],
    kind: str = "ask",
    context: str | None = None,
    choices: list[str] | None = None,
    session_id: str | None = None,
    notify: bool = True,
    condition_ids: list[int] | None = None,
    recommended: str | None = None,
    ask_type: str | None = None,
    risks: list[str] | None = None,
    due_on: str | None = None,
    shape: ask_shape.Shape | None = None,
    same_as: int | None = None,
) -> dict:
    """検証 + upsert + ask_blocks/ask_requestersのUNION追記をconn上で行う。

    commitは呼び出し側の責任（embedding生成の前段でコミットし、HTTP呼び出しの間
    書き込みトランザクションを開いたままにしないため。topic_service.add_topicと
    同じ二段コミットパターン）。tags/kindのフォーマット検証（必須・domain:必須・
    kind値チェック）はここで行うが、実際のタグ解決（`tag_service.resolve_tags`）と
    `ask_tags`への紐付けは呼び出し元の`add_ask`が最初のcommit後に行う
    （resolve_tagsは自前でconnを開いてcommitするため、ここでの未commitな書き込み
    トランザクション中に呼ぶと別connからのINSERTが `database is locked` になる）。

    kindはask新規作成（fingerprint一致なし）のときのみ適用される。dedup時
    （同一fingerprintのopen ask再post）は今回渡されたkindを無視し、初回投入時の
    値を保持する（判断が迷いうる点: dedupは同一問いの再出現であり、初回の分類が正で
    よいという方針を採用した）。choicesもdedup時は今回渡された値を無視し、初回投入時の
    値を保持する（kindと同じ考え方に揃える）。notifyも同様にdedup時は無視し、初回投入時の
    notify_wantedを保持する（unsubscribe_ask済みのaskが再postで通知希望に戻ってしまう
    ことを防ぐ）。recommended（問いを立てた側の推奨。choicesがあればそのどれか）も
    dedup時は初回値を保持する。tagsの扱いは呼び出し元（add_ask）がask_tagsの実在で判定する
    （本関数の責務外、add_askのdocstring参照）。
    due_on（期限）だけは、渡されればdedup時も書き換える（延びた・縮んだ期限を積み直しで直せるように）。

    ask_type（問いの型）・risks（1件ごとの危なさ）はdedup時も、まだ書かれていなければ埋める。
    型が「聞かない」に入り、1件ごとの条件も満たす新しい問いは、人に聞かずおすすめで答え済みに
    する（ask_lines。人の条件は足さない）。既に人を待っている問い（同じ問いのopenのask・
    condition_idsの条件・同じ文の人の条件）と、同じ問いに人が前に違う答えを選んだものは人に聞く。

    shape（ask_shape.checkを通った問い）を渡すと、作業名と決めることを頭に置いた問いの文を組んで
    書き、同じ問いかは決めることと事情の文で比べる。同じ問いか、same_asで指した問いが開いていれば、
    その行の問いの文・選択肢・おすすめを今回のものに替えて合流する（_merge_with_conn）。

    ask の行を書いた後、同じトランザクションで答え待ちを goal の人の条件に結ぶ
    （_link_goal_conditions_with_conn。メタaskは condition_ids を渡したときだけ）。結べない条件を condition_ids に渡すと
    VALIDATION_ERROR になり、呼び出し側が ask ごと巻き戻す。

    Returns:
        成功時: {"id": int, "deduped": bool, "occurrence_count": int,
            "goal_conditions": [...], "goal_unlinked": [...]}。型を書いた問いには"ask_line"、
            聞かずに答え済みにしたら"status"・"answer"・"next_step"も付く
        失敗時: {"error": {"code": "VALIDATION_ERROR", "message": ...}}
    """
    parsed_condition_ids = _parse_condition_ids(condition_ids)
    if isinstance(parsed_condition_ids, dict):
        return parsed_condition_ids
    question = (question or "").strip()
    if not question:
        return _validation_error("question must not be empty")
    if len(question) > QUESTION_MAX_LEN:
        return _validation_error(f"question must not exceed {QUESTION_MAX_LEN} characters")
    if context is not None and len(context) > CONTEXT_MAX_LEN:
        return _validation_error(f"context must not exceed {CONTEXT_MAX_LEN} characters")
    if kind not in VALID_KINDS:
        return _validation_error(f"Invalid kind: {kind!r}. Must be one of {sorted(VALID_KINDS)}")
    if (type_error := ask_lines.check_type(ask_type, kind=kind)) is not None:
        return type_error
    normalized_risks = ask_lines.normalize_risks(risks)
    if isinstance(normalized_risks, dict):
        return normalized_risks
    # メタaskは特定のactivityを止めない裁定依頼（格上げの承認など）にも使うため、
    # blocksなしを許す。通常askは答え待ちで止める作業が必須。
    blocks = blocks or []
    if not blocks and kind != "meta":
        return _validation_error("blocks must not be empty")

    if choices is not None:
        normalized_choices = _normalize_choices(choices)
        if isinstance(normalized_choices, dict):
            return normalized_choices
        choices = normalized_choices
    recommended_or_error = _normalize_judgment_text(recommended, "recommended", choices)
    if isinstance(recommended_or_error, dict):
        return recommended_or_error
    recommended = recommended_or_error

    try:
        due_on = human_queue.parse_due_on(due_on)
    except ValueError as e:
        return _validation_error(str(e))

    parsed_tags = validate_and_parse_tags(tags, required=True)
    if isinstance(parsed_tags, dict):
        return parsed_tags
    if not any(ns == "domain" for ns, _ in parsed_tags):
        return _validation_error("tags must include at least one 'domain:' tag")

    # duplicate activity_idはサービス層でset化して静かにdedupeする（エラーにしない）。
    block_ids = list(dict.fromkeys(blocks))
    if block_ids:
        placeholders = ",".join("?" * len(block_ids))
        rows = conn.execute(
            f"SELECT id, status FROM activities WHERE id IN ({placeholders})",
            tuple(block_ids),
        ).fetchall()
        status_by_id = {row["id"]: row["status"] for row in rows}
        missing = [bid for bid in block_ids if bid not in status_by_id]
        if missing:
            return _validation_error(f"blocks references nonexistent activity id(s): {missing}")
        if all(status == "completed" for status in status_by_id.values()):
            return _validation_error(
                "blocks must include at least one activity that is not completed"
            )

    fingerprint = compute_fingerprint16(normalize_text(shape.identity if shape else question))
    if shape is not None:
        titles = {
            r["id"]: r["title"]
            for r in conn.execute(
                f"SELECT id, title FROM activities WHERE id IN ({','.join('?' * len(block_ids))})", block_ids
            )
        }
        question = shape.compose([titles[bid] for bid in block_ids])
    merge_id = _merge_target_with_conn(conn, fingerprint, same_as) if shape is not None else None
    if isinstance(merge_id, dict):
        return merge_id

    recent_withdraw = conn.execute(
        """
        SELECT 1 FROM asks
        WHERE fingerprint = ? AND status = 'withdrawn'
          AND withdrawn_at >= datetime('now', ?)
        LIMIT 1
        """,
        (fingerprint, f"-{WITHDRAW_COOLDOWN_MINUTES} minutes"),
    ).fetchone()
    if recent_withdraw and merge_id is None:
        return _validation_error(
            "this question was withdrawn within the last "
            f"{WITHDRAW_COOLDOWN_MINUTES} minutes; wait before re-posting"
        )

    choices_json = json.dumps(choices, ensure_ascii=False) if choices is not None else None

    if merge_id is not None:
        ask_id, stored_kind = merge_id, "ask"
        occurrence_count = _merge_with_conn(
            conn, ask_id, question=question, context=context, fingerprint=fingerprint, choices_json=choices_json,
            recommended=recommended, ask_type=ask_type, risks_json=ask_lines.dumps_risks(normalized_risks),
            session_id=session_id, notify=notify and bool(same_as), due_on=due_on,
        )
        if occurrence_count is None:
            return _validation_error(
                f"ask {ask_id} was answered or withdrawn just now. "
                f"get_asks(ids=[{ask_id}], status=null)で答えを読み、それで足りなければsame_as=0で積む"
            )
    else:
        cursor = conn.execute(
            """
            INSERT INTO asks (
                question, context, fingerprint, kind, choices,
                first_seen_session_id, last_seen_session_id, notify_wanted, recommended,
                ask_type, risks, due_on
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(fingerprint) WHERE status = 'open'
            DO UPDATE SET
                occurrence_count = asks.occurrence_count + 1,
                last_seen_at = CURRENT_TIMESTAMP,
                context = excluded.context,
                last_seen_session_id = excluded.last_seen_session_id,
                ask_type = CASE WHEN asks.kind = 'ask' THEN COALESCE(asks.ask_type, excluded.ask_type) END,
                risks = COALESCE(asks.risks, excluded.risks),
                due_on = COALESCE(excluded.due_on, asks.due_on)
            RETURNING id, occurrence_count, kind
            """,
            (
                question, context, fingerprint, kind, choices_json,
                session_id, session_id, 1 if notify else 0, recommended,
                ask_type, ask_lines.dumps_risks(normalized_risks), due_on,
            ),
        )
        ask_id, occurrence_count, stored_kind = cursor.fetchone()

    for bid in block_ids:
        conn.execute(
            "INSERT OR IGNORE INTO ask_blocks (ask_id, activity_id) VALUES (?, ?)",
            (ask_id, bid),
        )
    if session_id:
        conn.execute(
            "INSERT OR IGNORE INTO ask_requesters (ask_id, requester_session_id) VALUES (?, ?)",
            (ask_id, session_id),
        )

    line: dict = {}
    if ask_type is not None:
        verdict = ask_lines.judge(conn, ask_type, recommended=recommended, risks=normalized_risks)
        if not verdict["ask_human"] and (
            occurrence_count > 1
            or parsed_condition_ids
            or _has_human_wait_of_same_text(conn, block_ids, question)
            or (shape is not None and _has_human_wait_of_same_text(conn, block_ids, shape.decide))
        ):
            verdict |= {"ask_human": True, "why": "この問いはもう人の答えを待っているので、受け箱で待つ"}
        elif not verdict["ask_human"] and ask_lines.human_chose_otherwise(conn, fingerprint, recommended):
            verdict |= {"ask_human": True, "why": "同じ問いに人が前に違う答えを選んでいるので人に聞く"}
        line = {"ask_line": verdict}
        if not verdict["ask_human"]:
            ask_lines.settle_with_conn(conn, ask_id, session_id)
            return {
                "id": ask_id, "status": "answered", "answer": recommended,
                "next_step": ask_lines.SETTLED_NEXT_STEP, **line,
                "deduped": False, "occurrence_count": occurrence_count,
                "goal_conditions": [], "goal_unlinked": [],
            }

    # メタaskは作業を止める答え待ちではない（格上げの承認などの裁定依頼）ので、条件を足さない。
    # condition_ids を明示したときだけ結ぶ
    link_blocks = [] if stored_kind == "meta" else block_ids
    link = _link_goal_conditions_with_conn(conn, ask_id, question, link_blocks, parsed_condition_ids)
    if "error" in link:
        return link

    return {
        "id": ask_id,
        "deduped": occurrence_count > 1,
        "occurrence_count": occurrence_count,
        **line,
        **link,
    }


# 積む前に文の埋め込みを待つ秒数。越えたら語の重なりだけで見て積む
_NEAR_ENCODE_TIMEOUT_SEC = 5


def _near_open_asks(conn: sqlite3.Connection, shape: ask_shape.Shape) -> tuple[list[dict], list[float] | None]:
    """近い開いた問いと、使った埋め込み。まったく同じ問いなら聞き返さず合流するので空を返す。

    確かめられなかったときは近い問いは無いものとして積む（人への問いを失うより重なるほうがよい）。
    """
    fingerprint = compute_fingerprint16(normalize_text(shape.identity))
    embedding = None
    try:
        if isinstance(_merge_target_with_conn(conn, fingerprint, None), int):
            return [], None
        embedding = encode_document_if_running(shape.identity.strip(), _NEAR_ENCODE_TIMEOUT_SEC)
        return ask_shape.find_near_open_asks(conn, shape, embedding), embedding
    except Exception:
        logger.warning("add_ask: looking for near open asks failed", exc_info=True)
        return [], embedding


def add_ask(
    question: str,
    blocks: list[int] | None,
    tags: list[str],
    kind: str = "ask",
    context: str | None = None,
    choices: list[str] | None = None,
    session_id: str | None = None,
    notify: bool = True,
    condition_ids: list[int] | None = None,
    recommended: str | None = None,
    ask_type: str | None = None,
    risks: list[str] | None = None,
    due_on: str | None = None,
    shape: ask_shape.Shape | None = None,
    same_as: int | None = None,
) -> dict:
    """MCPツール本体。add_ask_with_connで書き込みcommit後、タグ解決・紐付け、
    embedding生成と近傍検索（similar_precedents/similar_asks）を行う。

    shape/same_as: add_askツールが宛先と形を確かめた問いと、近い開いた問いへの答え（合流先のid、
        どれとも違えば0）。shapeがあり、近い開いた問いがあるのにsame_asが無ければ、積まずに
        VALIDATION_ERROR（near_open_asks付き）を返す。

    choices: 選択肢テンプレート（optional、最大4件、1件100字以内）。指定すると
        AskUserQuestion風の選択式UIをダッシュボード等で組み立てられる。回答
        （answer_ask）は引き続き自由文字列のまま。

    notify: 既定True（通知希望）。answer_ask/triage_ask(dismiss)実行時、
        戻り値のnotify_pathへ完了通知を書き込んでほしい場合はTrueのままにする。
        不要ならFalseを渡すか、後からunsubscribe_ask(ask_id)で外す。Falseに
        しても回答自体はpull（check_in/get_asks）で通常通り見える。

    due_on: 任意の期限（YYYY-MM-DD）。人に見せる順に効く。

    タグ解決（`tag_service.resolve_tags`）は、このask（ask_id）にまだ1件も
    タグが紐付いていない場合にのみ行う（occurrence_countではなくask_tagsの実在で
    判定する）。既にタグが付いているaskの再post（dedup）では今回渡されたtagsを
    無視し、既存の紐付けを保持する（add_ask_with_connのdocstring参照）。
    resolve_tagsは自前のconnでcommitするため、add_ask_with_connの書き込みが
    確定した後（＝この最初のcommit後）に呼ぶ。

    ask_tagsの実在で判定することで、resolve_tags失敗（DATABASE_ERROR等）により
    ask行だけが確定してタグが空のまま残ったケースでも、同じ問いを再postすれば
    （dedupで同一ask_idにヒットしてもタグ0件なので）タグ解決が再試行される
    （自己修復的リトライ）。resolve_tagsが失敗した場合、ask自体は既に作成済み
    （commit済み）のため、エラー応答に "id" を含めて呼び出し側が作成済みaskの
    存在を把握できるようにする。

    Returns:
        成功時: {"id", "deduped", "occurrence_count", "goal_conditions", "notify_path",
            "similar_precedents", "similar_asks"}（goal_conditionsはこのaskに結んだgoalの人の条件
            [{condition_id_raw, goal_handle, created}]。goalの無い作業がblocksにあれば
            goal_unlinked（作業のid）とgoal_hintも付く。notify_pathは、answer_ask/
            triage_ask(dismiss)完了時に追記されうるファイルの絶対パス文字列。
            Claude Codeでは通常CALMのhookが検知して呼び出し元セッションを
            起こすため、直接tailする必要はない。
            ファイルはこの時点では存在しない場合がある）
        失敗時: {"error": {"code": ..., "message": ...}}（ask作成後にタグ解決・紐付けが
            失敗した場合は "id" も含む。ask自体は作成済みでタグは空のまま残る）
        ask作成後のembedding・近傍検索・答え候補は補助なので、失敗してもログに残して成功として
        返す（similar_precedents/similar_asksは空、答え候補は付かない）。
    """
    conn = get_connection()
    created_id: int | None = None
    try:
        text = shape.identity if shape is not None else question
        embedding = None
        if shape is not None and same_as is None:
            near, embedding = _near_open_asks(conn, shape)
            if near:
                return ask_shape.near_error(near)
        result = add_ask_with_conn(
            conn,
            question,
            blocks,
            tags,
            kind=kind,
            context=context,
            choices=choices,
            session_id=session_id,
            notify=notify,
            condition_ids=condition_ids,
            recommended=recommended,
            ask_type=ask_type,
            risks=risks,
            due_on=due_on,
            shape=shape,
            same_as=same_as,
        )
        if "error" in result:
            conn.rollback()
            return result
        write_receipt_service.mark_with_conn(conn, [("ask", result["id"])])
        conn.commit()

        ask_id = result["id"]
        created_id = ask_id
        settled = result.get("status") == "answered"
        if not result["goal_unlinked"]:
            result.pop("goal_unlinked")
        else:
            result["goal_hint"] = _GOAL_UNLINKED_HINT
        if settled:
            # 決定に残さないまま窓が閉じたら記録役に渡す。循環importを避けて関数内でimportする
            from src.services import unattended_pickup

            unattended_pickup.notify()
        else:
            result["notify_path"] = str(ask_notify.notify_path(ask_id))

        has_tags = conn.execute(
            "SELECT 1 FROM ask_tags WHERE ask_id = ? LIMIT 1", (ask_id,)
        ).fetchone() is not None
        if not has_tags:
            resolved = resolve_tags(tags)
            if isinstance(resolved, dict):
                resolved["id"] = ask_id
                return resolved
            tag_ids, _merged_tags = resolved
            link_tags(conn, "ask_tags", "ask_id", ask_id, tag_ids)
            conn.commit()

        # ここから先は補助。askはもう確定しているので、失敗しても成功として返す
        # （エラーを返すと、呼び出し側は作られたaskを知らないまま作り直す）
        similar_precedents: list = []
        similar_asks: list = []
        try:
            embedding = embedding or encode_document(text.strip())
            if embedding is not None:
                insert_ask_embedding_with_conn(conn, ask_id, embedding)
                conn.commit()
                similar_precedents = search_service.find_similar_decisions(embedding=embedding, limit=3)
                similar_asks = search_service.find_similar_asks(embedding=embedding, exclude_id=ask_id, limit=3)
        except Exception:
            conn.rollback()
            similar_precedents, similar_asks = [], []
            logger.warning("add_ask: embedding/similar search failed for ask %s", ask_id, exc_info=True)

        result["similar_precedents"] = similar_precedents
        result["similar_asks"] = similar_asks
        try:
            _attach_answer_candidates(conn, result, text, session_id)
        except Exception:
            logger.warning("add_ask: answer candidates failed for ask %s", ask_id, exc_info=True)
        return result
    except Exception as e:
        conn.rollback()
        error: dict = {"error": {"code": "DATABASE_ERROR", "message": str(e)}}
        if created_id is not None:
            error["id"] = created_id
        return error
    finally:
        conn.close()


# ========================================
# get_asks
# ========================================


def _bound_conditions_batch(conn: sqlite3.Connection, ask_ids: list[int]) -> dict[int, list[dict]]:
    """askごとの、そのaskに結んだgoalの条件（状態を問わない）。

    回答を決定として残すとき add_decisions の resolves に渡す条件idを、askを積んだときの
    返り値を覚えていないセッション（compact後・別セッション）でも get_asks から引けるようにする。
    """
    if not ask_ids:
        return {}
    placeholders = ",".join("?" * len(ask_ids))
    rows = conn.execute(
        f"""
        SELECT gc.bound_id, gc.id, gc.state, g.handle FROM goal_conditions gc
        JOIN goals g ON g.id = gc.goal_id
        WHERE gc.bound_type = 'ask' AND gc.bound_id IN ({placeholders})
        ORDER BY gc.id
        """,
        ask_ids,
    ).fetchall()
    result: dict[int, list[dict]] = {}
    for row in rows:
        result.setdefault(row["bound_id"], []).append(
            {"condition_id_raw": row["id"], "goal_handle": row["handle"], "state": row["state"]}
        )
    return result


def overrode_recommendation(choices: object, recommended: str | None, chosen: str | None) -> bool | None:
    """推奨が覆されたか。選択肢があり、推奨と選ばれた答えの両方があるときだけ真偽、それ以外はNone。

    選択肢があれば推奨も答えも選択肢のどれかと完全に一致するので、文字列の比較で足りる。
    選択肢の無い問いでは両方が自由文で、言い回しの違いを覆したと数えてしまうため比べない。
    """
    if not choices or recommended is None or chosen is None:
        return None
    return recommended != chosen


def _blocks_and_requesters_batch(
    conn: sqlite3.Connection, ask_ids: list[int]
) -> tuple[dict[int, list[dict]], dict[int, list[str]]]:
    """askごとの止めている作業（blocks）と要求元セッション（requesters）を、それぞれ1本の問い合わせで引く。

    どちらも足された順（added_at）。同じ時刻に足したものは作業のid・セッションid順。
    """
    if not ask_ids:
        return {}, {}
    placeholders = ",".join("?" * len(ask_ids))
    blocks: dict[int, list[dict]] = {}
    for row in conn.execute(
        f"""
        SELECT ab.ask_id, act.id, act.title, act.status
        FROM ask_blocks ab
        JOIN activities act ON act.id = ab.activity_id
        WHERE ab.ask_id IN ({placeholders})
        ORDER BY ab.ask_id, ab.added_at ASC, ab.activity_id ASC
        """,
        ask_ids,
    ).fetchall():
        item = {"id": row["id"], "title": row["title"], "status": row["status"]}
        strip_entity_id_inplace(item)
        blocks.setdefault(row["ask_id"], []).append(item)
    requesters: dict[int, list[str]] = {}
    for row in conn.execute(
        f"""
        SELECT ask_id, requester_session_id FROM ask_requesters
        WHERE ask_id IN ({placeholders})
        ORDER BY ask_id, added_at ASC, requester_session_id ASC
        """,
        ask_ids,
    ).fetchall():
        requesters.setdefault(row["ask_id"], []).append(row["requester_session_id"])
    return blocks, requesters


def _build_ask_item(
    ask: dict,
    tags: list[str],
    conditions: list[dict] | None = None,
    blocks: list[dict] | None = None,
    requesters: list[str] | None = None,
) -> dict:
    """ask 1件にblocks/requesters/tagsを合流し、内部専用フィールドを整形する。

    blocks・requesters・tags・conditions は呼び出し側がまとめて引いたものを渡す
    （_blocks_and_requesters_batch など。askごとに問い合わせない）。
    tags はタグ文字列のリストのみを合流する（タグnotesは返さない。決定済み仕様）。
    """
    ask.pop("fingerprint", None)

    if ask.get("choices") is not None:
        ask["choices"] = json.loads(ask["choices"])

    ask["blocks"] = blocks if blocks is not None else []
    ask["requesters"] = requesters if requesters is not None else []

    ask["tags"] = tags
    if ask.get("risks") is not None:
        ask["risks"] = json.loads(ask["risks"])
    if not ask.get("settled_by_line"):
        ask.pop("settled_by_line", None)

    ask["goal_conditions"] = conditions if conditions is not None else []

    # 開いたaskの止めていた作業がすべて閉じていれば、要らなくなった候補として印を付ける。
    # 閉じるかはClaudeが判断する（後続の作業へ付け替えるならupdate_activityのmove_asks_to）
    if ask.get("status") == "open" and ask["blocks"] and all(
        b.get("status") == "completed" for b in ask["blocks"]
    ):
        ask["obsolete_hint"] = OBSOLETE_HINT_ALL_BLOCKS_CLOSED

    if ask.get("withdrawn_blocks"):
        try:
            ask["withdrawn_blocks"] = json.loads(ask["withdrawn_blocks"])
        except (TypeError, ValueError):
            pass

    # 選択肢があり、推奨と選ばれた答えの両方があるときだけ、推奨が覆されたかを出す（それ以外は
    # None）。選択肢の無い問いの推奨・答えは自由文で、句読点ひとつの違いでも「覆した」になるため比べない
    ask["overrode_recommendation"] = overrode_recommendation(
        ask.get("choices"), ask.get("recommended"), ask.get("chosen")
    )

    strip_entity_id_inplace(ask, id_key="promoted_decision_id")
    strip_entity_id_inplace(ask)
    return ask


def _compute_ask_stats(conn: sqlite3.Connection) -> dict:
    by_status: dict[str, int] = {}
    for row in conn.execute("SELECT status, COUNT(*) AS c FROM asks GROUP BY status").fetchall():
        by_status[row["status"]] = row["c"]

    # inbox=受け箱に積んだ問い、inline=その場で決めてadd_decisionsに書いた判断
    by_origin: dict[str, int] = {}
    for row in conn.execute("SELECT origin, COUNT(*) AS c FROM asks GROUP BY origin").fetchall():
        by_origin[row["origin"]] = row["c"]

    last_period_row = conn.execute(
        f"SELECT COUNT(*) FROM asks WHERE first_seen_at >= datetime('now', '-{_STATS_RECENT_DAYS} days')"
    ).fetchone()

    return {
        "by_status": by_status,
        "by_origin": by_origin,
        "by_type": ask_lines.counts_by_type(conn),
        f"last_{_STATS_RECENT_DAYS}d": last_period_row[0],
    }


def get_asks_with_conn(
    conn: sqlite3.Connection,
    status: str | None = "open",
    blocking_activity_id: int | None = None,
    triage_pending_only: bool = False,
    tags: list[str] | None = None,
    kind: str | None = None,
    ids: list[int] | None = None,
    limit: int = 20,
    offset: int = 0,
    include_stats: bool = False,
    unbound_only: bool = False,
    order: str = "recent",
    origin: str | None = None,
    with_human_waiting: bool = False,
    skip_conflicts: bool = False,
) -> dict:
    """askを一覧・集計する（conn共有版）。呼び出し元のconnをそのまま使い、
    自前でget_connection()を呼ばない・commit/closeもしない（read-onlyのため
    そもそもcommit不要。closeは呼び出し元の責務）。hook等、既に開いている
    connを使い回したい呼び出し元から使う（例: hooks/ask_notify_section.py）。

    Args:
        status: フィルタ対象のstatus（"open"|"answered"|"promoted"|"dismissed"|"withdrawn"）。
            null指定で全status横断（文字列"null"も大小文字不問で同じ）。triage_pending_only=Trueのときは無視される
        blocking_activity_id: 指定時はそのactivityをblockしているaskだけに絞る
        triage_pending_only: Trueでstatus='answered' AND triage IS NULLのみに絞る
            （statusの指定は無視される）
        tags: タグ配列（optional。指定時はAND条件でフィルタ、未指定時は全件。
            空配列を明示指定した場合はadd_ask等と同じくTAGS_REQUIREDエラーになる）
        kind: フィルタ対象のkind（"ask"|"meta"）。Noneでフィルタなし
        ids: 指定時はこのask idの集合だけに絞る（他のフィルタとAND条件）。
            通知の受信側（自分がadd_askしたask_id一覧を持っている場合）が
            状態を直接引き当てるための絞り込み。空配列はids条件なし（他の
            引数と異なりTAGS_REQUIREDのようなエラーにはしない、空集合の
            意図的な明示より「未指定」の可能性が高いため）。null（既定）も
            ids条件なし
        limit: 取得件数上限（最大100件）
        offset: 取得開始位置
        include_stats: Trueのときstatus別クロス集計と直近30日サマリを付与
        unbound_only: Trueで、人待ちとして数えるgoalの人の条件に束縛されていないaskだけに絞る
            （get_overviewが、条件の側で数えた待ちをaskとして二度出さないために使う。ツールには出さない）
        order: 並べ方。"recent"（既定）は最後に積まれた順。"importance"は人に見せる順で、
            並べ方と理由の付け方は human_queue。上の数件に order_reason（並べた理由）が付く
        origin: "inbox"（受け箱に積んだ問い）|"inline"（その場で決めて決定と一緒に残した判断）で絞る。
            Noneで両方。人の受け箱の一覧（ask board）が、その場で決めた判断を並べないために使う
        with_human_waiting: Trueで、本人が答える件数を human_waiting（human_queue.human_waiting）に付ける
        skip_conflicts: Trueで、食い違いの組について積んだ問い（conflict_pairs）を除く。人の受け箱にだけ
            出す問いなので、窓の始まりに差し込む一覧が使う（ツールには出さない）

    Returns:
        {"asks": [...], "total_count": int, "stats": {...}(include_stats時)}
        失敗時: {"error": {"code": ..., "message": ...}}
        各askはidをid_rawへ退避しfingerprintを含まない。promoted_decision_idも
        他エンティティへの内部ID参照のためpromoted_decision_id_rawへ退避される。
        blocks/requesters/tags（タグ文字列のリスト。notesは含まない）が合流される
        （blocksの各要素はid_raw/title/status、requestersはsession_id文字列のリスト）。
        choicesはadd_ask時に指定していればstring配列、未指定ならnull。
        notify_wanted（0または1）は通知希望の有無（add_askのnotify引数、
        またはunsubscribe_askでの解除状態）を示す。
    """
    if isinstance(status, str) and status.lower() == "null":
        status = None
    if isinstance(kind, str) and kind.lower() == "null":
        kind = None

    if not triage_pending_only and status is not None and status not in VALID_STATUSES:
        return _validation_error(
            f"Invalid status: {status!r}. Must be one of {sorted(VALID_STATUSES)} or null"
        )
    if kind is not None and kind not in VALID_KINDS:
        return _validation_error(f"Invalid kind: {kind!r}. Must be one of {sorted(VALID_KINDS)} or null")
    if order not in VALID_ORDERS:
        return _validation_error(f"Invalid order: {order!r}. Must be one of {sorted(VALID_ORDERS)}")
    if isinstance(origin, str) and origin.lower() == "null":
        origin = None
    if origin is not None and origin not in VALID_ORIGINS:
        return _validation_error(f"Invalid origin: {origin!r}. Must be one of {sorted(VALID_ORIGINS)} or null")

    parsed_tags: list[tuple[str, str]] | None = None
    if tags is not None:
        parsed = validate_and_parse_tags(tags, required=True)
        if isinstance(parsed, dict):
            return parsed
        parsed_tags = parsed

    limit = min(max(limit, 1), _MAX_LIMIT)
    offset = max(offset, 0)

    try:
        # タグフィルタでask_idsを絞り込む（tags指定時のみ、AND条件）
        if parsed_tags is not None:
            tag_ids = resolve_tag_ids(conn, parsed_tags)
            if not tag_ids or len(tag_ids) < len(parsed_tags):
                empty_result: dict = {"asks": [], "total_count": 0}
                if include_stats:
                    empty_result["stats"] = _compute_ask_stats(conn)
                return empty_result
            # 別名と正規のタグを両方渡すと同じidが並ぶ。重ねたままだと COUNT(DISTINCT) が届かない
            tag_ids = list(dict.fromkeys(tag_ids))
            tag_placeholders = ",".join("?" * len(tag_ids))
            ask_ids_rows = conn.execute(
                f"""
                SELECT ask_id FROM ask_tags
                WHERE tag_id IN ({tag_placeholders})
                GROUP BY ask_id
                HAVING COUNT(DISTINCT tag_id) = ?
                """,
                (*tag_ids, len(tag_ids)),
            ).fetchall()
            matched_ask_ids = [row["ask_id"] for row in ask_ids_rows]
            if not matched_ask_ids:
                empty_result = {"asks": [], "total_count": 0}
                if include_stats:
                    empty_result["stats"] = _compute_ask_stats(conn)
                return empty_result
        else:
            matched_ask_ids = None

        where_parts = []
        params: list = []
        if triage_pending_only:
            where_parts.append("a.status = 'answered' AND a.triage IS NULL")
        elif status is not None:
            where_parts.append("a.status = ?")
            params.append(status)
        if blocking_activity_id is not None:
            where_parts.append("a.id IN (SELECT ask_id FROM ask_blocks WHERE activity_id = ?)")
            params.append(blocking_activity_id)
        if kind is not None:
            where_parts.append("a.kind = ?")
            params.append(kind)
        if origin is not None:
            where_parts.append("a.origin = ?")
            params.append(origin)
        if skip_conflicts:
            where_parts.append("a.id NOT IN (SELECT ask_id FROM conflict_pairs WHERE ask_id IS NOT NULL)")
        if ids:
            ids_placeholders = ",".join("?" * len(ids))
            where_parts.append(f"a.id IN ({ids_placeholders})")
            params.extend(ids)
        if unbound_only:
            from src.services import wait_evidence_service

            where_parts.append(f"NOT {wait_evidence_service.ask_bound_to_human_wait_sql('a')}")
        if matched_ask_ids is not None:
            id_placeholders = ",".join("?" * len(matched_ask_ids))
            where_parts.append(f"a.id IN ({id_placeholders})")
            params.extend(matched_ask_ids)
        where_clause = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""

        total_count = conn.execute(
            f"SELECT COUNT(*) FROM asks a {where_clause}", params
        ).fetchone()[0]

        reasons: dict[int, str] = {}
        if order == "importance":
            light = conn.execute(
                "SELECT a.id, a.risks, a.due_on, a.first_seen_at, a.last_seen_at, a.occurrence_count "
                f"FROM asks a {where_clause}",
                params,
            ).fetchall()
            ranked = human_queue.rank_asks(conn, light)
            reasons = {ask_id: reason for ask_id, reason in ranked[: human_queue.REASON_TOP] if reason}
            page = [ask_id for ask_id, _ in ranked[offset : offset + limit]]
            by_id = {
                r["id"]: r
                for r in conn.execute(f"SELECT * FROM asks WHERE id IN ({','.join('?' * len(page))})", page)
            }
            rows = [by_id[ask_id] for ask_id in page]
        else:
            rows = conn.execute(
                f"SELECT a.* FROM asks a {where_clause} ORDER BY {_RECENT_ORDER_SQL} LIMIT ? OFFSET ?",
                params + [limit, offset],
            ).fetchall()

        fetched_ids = [row["id"] for row in rows]
        tags_map = get_entity_tags_batch(conn, "ask_tags", "ask_id", fetched_ids)
        conditions_map = _bound_conditions_batch(conn, fetched_ids)
        blocks_map, requesters_map = _blocks_and_requesters_batch(conn, fetched_ids)
        asks = [
            _build_ask_item(
                row_to_dict(row),
                tags_map.get(row["id"], []),
                conditions_map.get(row["id"], []),
                blocks_map.get(row["id"], []),
                requesters_map.get(row["id"], []),
            )
            for row in rows
        ]
        for ask in asks:
            if ask["id_raw"] in reasons:
                ask["order_reason"] = reasons[ask["id_raw"]]

        result: dict = {"asks": asks, "total_count": total_count}
        if with_human_waiting:
            result["human_waiting"] = human_queue.human_waiting(conn)
        if include_stats:
            result["stats"] = _compute_ask_stats(conn)
        return result
    except Exception as e:
        return {"error": {"code": "DATABASE_ERROR", "message": str(e)}}


def get_asks(
    status: str | None = "open",
    blocking_activity_id: int | None = None,
    triage_pending_only: bool = False,
    tags: list[str] | None = None,
    kind: str | None = None,
    ids: list[int] | None = None,
    limit: int = 20,
    offset: int = 0,
    include_stats: bool = False,
    unbound_only: bool = False,
    order: str = "recent",
    origin: str | None = None,
    with_human_waiting: bool = False,
) -> dict:
    """askを一覧・集計する（get_asks_with_connのdocstring参照）。自前でconnを
    開いて閉じるだけの薄いラッパー。"""
    conn = get_connection()
    try:
        result = get_asks_with_conn(
            conn,
            status=status,
            blocking_activity_id=blocking_activity_id,
            triage_pending_only=triage_pending_only,
            tags=tags,
            kind=kind,
            ids=ids,
            limit=limit,
            offset=offset,
            include_stats=include_stats,
            unbound_only=unbound_only,
            order=order,
            origin=origin,
            with_human_waiting=with_human_waiting,
        )
        _attach_later_records(conn, result)
        return result
    finally:
        conn.close()


def _attach_answer_candidates(
    conn: sqlite3.Connection, result: dict, question: str, session_id: str | None
) -> None:
    """起票した問いと同じ語を含む記録（答えになりそうなもの）と、同じ語の問いに過去に出た
    判断（past_judgments）があれば足す（in-place）。

    人に聞く前に記録で答えが分からないかを、askの経路では起票の応答で自動で確かめる。
    """
    from src.services import wait_evidence_service

    window = instruction_scope_service.Window.of(conn, session_id)
    found = wait_evidence_service.find_answers(conn, question, window=window)
    if found["records"]:
        result["answer_candidates"] = found["records"]
        result["answer_candidates_hint"] = wait_evidence_service.ANSWER_HINT
    for key in ("not_checked", "past_judgments", "past_judgments_summary", "past_judgments_hint"):
        if key in found:
            result[key] = found[key]


def _attach_later_records(conn: sqlite3.Connection, result: dict) -> None:
    """openのaskに、初出より後の別の記録があれば足す（in-place）。hookが使う
    get_asks_with_connには足さない（hookの応答時間を増やさないため）。"""
    from src.services import wait_evidence_service

    open_ids = [a["id_raw"] for a in result.get("asks", []) if a.get("status") == "open"]
    found = wait_evidence_service.later_records_for_asks(conn, open_ids)
    if not found:
        return
    for ask in result["asks"]:
        if ask["id_raw"] in found:
            ask["later_records"] = found[ask["id_raw"]]
    result["later_records_hint"] = wait_evidence_service.HINT


# ========================================
# answer_ask
# ========================================


def ask_version(question: str | None, context: str | None, choices: object) -> str:
    """人が読んだ問いの版。問い・背景・選択肢のどれかが変われば変わる短い文字列。

    同じ問いが積み直されると背景（context）が書き換わる（add_ask_with_conn）ので、
    読んだ後に背景が変わっていないかを回答の受け付けで確かめるのに使う。choicesは
    DBの文字列（JSON）でもリストでもよい。"""
    if isinstance(choices, str):
        try:
            choices = json.loads(choices)
        except ValueError:
            pass
    payload = json.dumps([question or "", context or "", choices or []], ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def answer_ask_with_conn(
    conn: sqlite3.Connection,
    ask_id: int,
    answer_body: str,
    session_id: str | None = None,
    decided_by: str | None = None,
    expected_question: str | None = None,
    expected_version: str | None = None,
) -> dict:
    """状態確認とUPDATEを1段クエリに畳んでopen→answeredに遷移する（TOCTOU回避）。

    decided_by は誰が選んだか（"human" | "claude" | None=分からない、既定）。回答がaskの
    選択肢のどれかと完全に一致したら、それを chosen（選ばれた答え）に残す。推奨
    （recommended）と比べて、推奨が覆されたかを後から引けるようにするため。

    open askを一覧して1件ずつ回答する定型作業は`ask-answer` skillを経由すること。

    トリアージ（promote/dismiss）はここでは実行しない。次のcheck_inで配達
    されるまで遅延する（判定はLLMの仕事のため）。

    notify_pathへの通知書き込みはここでは行わない。呼び出し元（answer_ask）が
    commit成功後に行う責務を持つ。本関数自体はcommit境界を所有しない（自前で
    conn.commit()を呼ばない）ため、呼び出し元が外側で既に大きなトランザクション
    を開いた状態でこの関数を呼ぶと、ここでのSAVEPOINTはネストしたsavepointになり
    RELEASE SAVEPOINTはcommitを意味しなくなる。そのような呼び出しコンテキストで
    ここに直接ファイル書き込みを置くと、未コミットの状態を外部プロセスへ通知
    しうる。そのため対象askのnotify_wanted値だけをここで読み取り、
    "_notify_wanted"として戻り値に含める（呼び出し元がcommit後にこれを見て
    書き込みを行い、公開レスポンスからは取り除く）。

    expected_question・expected_version は、答える人が読んだ問いの文と版（ask_version）。
    渡されたときだけ確かめ、読んだ後に問い・背景・選択肢が書き換わっていれば書き込まずに
    CONFLICTを返す（古い問いへの答えとして届かないように）。渡さない呼び出しは今まで通り。

    Returns:
        成功時: {"id", "status": "answered", "triage_pending": True, "blocked_activities",
            "next_step", "_notify_wanted"}（"_notify_wanted"は呼び出し元専用の内部
            フィールドで、公開レスポンスには含めない）
        失敗時: {"error": {"code": "VALIDATION_ERROR", "message": ...}}
    """
    answer_body = (answer_body or "").strip()
    if not answer_body:
        return _validation_error("answer_body must not be empty")
    if len(answer_body) > ANSWER_BODY_MAX_LEN:
        return _validation_error(f"answer_body must not exceed {ANSWER_BODY_MAX_LEN} characters")
    if decided_by is not None and decided_by not in VALID_DECIDED_BY:
        return _validation_error(f"decided_by must be one of {list(VALID_DECIDED_BY)}")

    conn.execute("SAVEPOINT answer_ask")
    try:
        if expected_question is not None or expected_version is not None:
            current = conn.execute(
                "SELECT question, context, choices, status FROM asks WHERE id = ?", (ask_id,)
            ).fetchone()
            if current is not None and current["status"] == "open":
                changed = (
                    expected_question is not None and expected_question != current["question"]
                ) or (
                    expected_version is not None
                    and expected_version != ask_version(current["question"], current["context"], current["choices"])
                )
                if changed:
                    conn.execute("RELEASE SAVEPOINT answer_ask")
                    return {
                        "error": {
                            "code": "CONFLICT",
                            "message": f"ask id={ask_id} was rewritten after it was read; read it again before answering",
                        }
                    }
        _revive_if_user_returned(conn, ask_id, session_id)
        cursor = conn.execute(
            """
            UPDATE asks
            SET status = 'answered', answer_body = ?, answered_at = CURRENT_TIMESTAMP,
                answered_session_id = ?, last_seen_at = CURRENT_TIMESTAMP,
                decided_by = ?,
                chosen = CASE
                    WHEN asks.choices IS NOT NULL
                     AND EXISTS (SELECT 1 FROM json_each(asks.choices) WHERE value = ?)
                    THEN ? ELSE asks.chosen END
            WHERE id = ? AND status = 'open'
            RETURNING notify_wanted
            """,
            (answer_body, session_id, decided_by, answer_body, answer_body, ask_id),
        )
        row = cursor.fetchone()
        if row is None:
            conn.execute("RELEASE SAVEPOINT answer_ask")
            return _validation_error(f"ask id={ask_id} is not in 'open' status")
        notify_wanted = bool(row[0])
        ask_lines.record_answer_with_conn(conn, ask_id)

        blocked_rows = conn.execute(
            "SELECT activity_id FROM ask_blocks WHERE ask_id = ?", (ask_id,)
        ).fetchall()
        blocked_activities = [row["activity_id"] for row in blocked_rows]

        conn.execute("RELEASE SAVEPOINT answer_ask")
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT answer_ask")
        conn.execute("RELEASE SAVEPOINT answer_ask")
        raise

    return {
        "id": ask_id,
        "status": "answered",
        "triage_pending": True,
        "blocked_activities": blocked_activities,
        "next_step": (
            "質問したセッションには回答が届いたことが自動で知らされる。"
            "振り分けは回答を読んで作業を続けるセッションが行う: 答えを決定として残すなら"
            "add_decisionsのitemにanswers_asks=[このaskのid]を付けて記録する（同じ書き込みでこの決定に振り分ける）。"
            "決定がもう記録済みならresolve_ask(action=\"answer\", decision_id=その決定)で振り分け、"
            "メタaskはresolve_ask(action=\"triage\")でpromote/dismissへ振り分ける。"
            "残さないならresolve_ask(action=\"triage\", verdict=\"dismiss\")で閉じる。"
        ),
        "_notify_wanted": notify_wanted,
    }


def answer_ask(
    ask_id: int,
    answer_body: str,
    session_id: str | None = None,
    decided_by: str | None = None,
    expected_question: str | None = None,
    expected_version: str | None = None,
) -> dict:
    conn = get_connection()
    try:
        result = answer_ask_with_conn(
            conn,
            ask_id,
            answer_body,
            session_id=session_id,
            decided_by=decided_by,
            expected_question=expected_question,
            expected_version=expected_version,
        )
        if "error" in result:
            conn.rollback()
            return result
        conn.commit()
        # notify_pathへの書き込みはconn.commit()より後で行う（answer_ask_with_conn
        # のdocstring参照）。この関数がcommit境界を所有するため、書き込みの
        # 前提となる状態が常に確定済みであることをここで保証する。
        if result.pop("_notify_wanted", False):
            ask_notify.write_notification(ask_id, "answered")
        # 誰も片づけなければ記録役に渡す。循環importを避けて関数内でimportする
        from src.services import unattended_pickup

        unattended_pickup.notify()
        return result
    except Exception as e:
        conn.rollback()
        return {"error": {"code": "DATABASE_ERROR", "message": str(e)}}
    finally:
        conn.close()


def settle_by_record_with_conn(
    conn: sqlite3.Connection,
    ask_id: int,
    record_type: str,
    record_id: int,
    session_id: str | None = None,
    answer_body: str | None = None,
    decided_by: str | None = None,
) -> dict:
    """答えを書いた記録（add_decisions / add_logs の resolves、add_decisions の answers_asks、
    resolve_ask の decision_id）で、ask を振り分け済みまで進める。

    呼び出し側のトランザクションの中で使う。open なら answered にしてから、answered で
    未振り分けなら、decision の記録は promoted（promoted_decision_id にその decision）、
    log の記録は dismissed（理由に答えの記録）にする。答えはもう記録にあるので、
    振り分け待ちに残して同じ内容の decision をもう1件作らせないため。回答本文と理由
    （triage_reason。promote でも書き、resolves で自動で振り分けたことを残す）は記録の題で
    書き、内部番号は書かない。振り分けたら、同じ ask に束縛された別の条件
    （ask が二つ以上の goal の作業を止めていたときの、ほかの goal の条件）も
    close_ask_conditions_with_conn で satisfied にし、束縛をその記録に向ける。resolves で
    閉じる条件そのものは、呼び出し側が先に束縛を記録へ向けておく。answer_body を渡せば
    open からの回答本文にそれを使い（無ければ記録の題から作る）、decided_by は回答に残す
    誰が選んだか（無ければ不明）。

    Returns:
        {"answered": bool, "_notify_wanted": bool}（answered は open から回答したか）
        または {"error": ...}
    """
    row = conn.execute("SELECT status, triage FROM asks WHERE id = ?", (ask_id,)).fetchone()
    if row is None:
        return {"answered": False, "_notify_wanted": False}
    table, title_sql = ("decisions", "COALESCE(title, decision)") if record_type == "decision" else ("discussion_logs", "COALESCE(title, content)")
    title_row = conn.execute(f"SELECT {title_sql} AS t FROM {table} WHERE id = ?", (record_id,)).fetchone()
    title = " ".join(((title_row["t"] if title_row else "") or "").split())[:60]
    label = "決定" if record_type == "decision" else "ログ"
    answered = False
    notify_wanted = False
    if row["status"] == "open":
        # 誰が選んだかは渡されなければ分からない（add_decisionsのitemにaskを書けば後で埋まる）
        result = answer_ask_with_conn(
            conn, ask_id, answer_body or f"答えは{label}「{title}」に記録した",
            session_id=session_id, decided_by=decided_by,
        )
        if "error" in result:
            return result
        answered = True
        notify_wanted = bool(result.get("_notify_wanted"))
    elif row["status"] != "answered" or row["triage"] is not None:
        return {"answered": False, "_notify_wanted": False}

    auto_reason = f"答えは{label}「{title}」に記録済み（{RESOLVES_CLOSED_MARK}）"
    if record_type == "decision":
        cursor = conn.execute(
            """
            UPDATE asks
            SET status = 'promoted', triage = 'promote', triaged_at = CURRENT_TIMESTAMP,
                triaged_session_id = ?, promoted_decision_id = ?, triage_reason = ?
            WHERE id = ? AND status = 'answered' AND triage IS NULL
            """,
            (session_id, record_id, auto_reason, ask_id),
        )
    else:
        cursor = conn.execute(
            """
            UPDATE asks
            SET status = 'dismissed', triage = 'dismiss', triaged_at = CURRENT_TIMESTAMP,
                triaged_session_id = ?, triage_reason = ?
            WHERE id = ? AND status = 'answered' AND triage IS NULL
            """,
            (session_id, auto_reason, ask_id),
        )
    if cursor.rowcount == 0:
        # 読んでから書くまでに別セッションが振り分けた
        return _validation_error(f"ask id={ask_id} is no longer awaiting triage")
    close_ask_conditions_with_conn(
        conn, ask_id, state="satisfied",
        note=_close_note(SETTLED_BY_RESOLVES_NOTE, f"{label}「{title}」"),
        rebind=(record_type, record_id),
    )
    return {"answered": answered, "_notify_wanted": notify_wanted}


def _meta_ask_refusal(ask_id: int, by_what: str) -> str:
    return (
        f"ask {ask_id} is a meta ask; settle it with resolve_ask(action=\"triage\") "
        f"after rule placement, not by linking {by_what}"
    )


def check_not_waiting_meta_ask_with_conn(conn: sqlite3.Connection, ask_id: int) -> None:
    """resolves で閉じる条件の束縛先が、まだ振り分けていないメタ ask なら ValueError。

    resolves は束縛先の ask を振り分け済みまで進める（settle_by_record_with_conn）。メタ ask は
    answers_asks と同じく、人の promote 裁定と配置を経ずに振り分けない。もう閉じたメタ ask は
    振り分けが起きないので通す。
    """
    row = conn.execute("SELECT kind, status, triage FROM asks WHERE id = ?", (ask_id,)).fetchone()
    if row is None or row["kind"] != "meta":
        return
    if row["status"] == "open" or (row["status"] == "answered" and row["triage"] is None):
        raise ValueError(_meta_ask_refusal(ask_id, "a record via resolves"))


def check_settleable_by_decision_with_conn(
    conn: sqlite3.Connection, ask_id: int, settled_to: frozenset[int] = frozenset()
) -> bool:
    """決定で閉じられる ask か確かめる。閉じられなければ ValueError。

    閉じられるのは、open か、回答済みで振り分け前の通常の ask。メタ ask（kind='meta'）は
    一般化ルールの発効に人の promote 裁定と配置を要するので、決定に結んで自動で振り分けない。
    settled_to（同じ add_decisions の呼び出しで先に作った決定）のどれかにもう振り分け済みなら、
    同じ ask を二つの item に渡しただけなので、エラーにせず False（閉じる必要なし）を返す。

    人が窓に戻ったので下げただけのaskは、開き直してから確かめる。

    Returns: 閉じる必要があれば True
    """
    _revive_if_user_returned(conn, ask_id)
    row = conn.execute(
        "SELECT status, triage, kind, promoted_decision_id FROM asks WHERE id = ?", (ask_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"ask {ask_id} not found")
    if row["kind"] == "meta":
        raise ValueError(_meta_ask_refusal(ask_id, "a decision"))
    if row["status"] == "promoted" and row["promoted_decision_id"] in settled_to:
        return False
    if not (row["status"] == "open" or (row["status"] == "answered" and row["triage"] is None)):
        raise ValueError(
            f"ask {ask_id} is {row['status']} and no longer waiting; only open asks or answered "
            "asks awaiting triage can be closed by a decision"
        )
    return True


def _revive_if_user_returned(conn: sqlite3.Connection, ask_id: int, session_id: str | None = None) -> None:
    """人が窓に戻ったので下げただけの問いを開き直す。答えや取り下げを書く直前に呼ぶ。

    下げた時点では答えを確かめていないので、開いている問いと同じように閉じられるようにする。
    同じ問いがもう別のaskで開いていれば開き直せない（呼び出し側の状態の確かめがそのまま断る）。
    """
    row = conn.execute("SELECT status, withdraw_reason FROM asks WHERE id = ?", (ask_id,)).fetchone()
    if row is not None and row["status"] == "withdrawn" and row["withdraw_reason"] == USER_RETURNED_REASON:
        reopen_ask_with_conn(conn, ask_id, session_id=session_id)


def parse_answers_asks(value: object) -> list[int]:
    """add_decisions の item の answers_asks を検証し、重複を除いた ask id の列を返す。不正なら ValueError。"""
    if value is None:
        return []
    if not isinstance(value, list) or not all(
        isinstance(v, int) and not isinstance(v, bool) for v in value
    ):
        raise ValueError("answers_asks must be a list of ask ids (integers)")
    return list(dict.fromkeys(value))


def settle_asks_by_decision_with_conn(
    conn: sqlite3.Connection,
    ask_ids: list[int],
    decision_id: int,
    notify_asks: list[int],
    session_id: str | None = None,
) -> list[int]:
    """add_decisions の answers_asks: 決定の答えになった ask を、その決定に振り分けて閉じる。

    item の SAVEPOINT の中で呼ぶ。閉じられるかは呼び出し側が check_settleable_by_decision_with_conn
    で先に確かめ、閉じる必要のある ask だけを渡す（resolves が同じ ask を先に閉じていれば、
    ここでは何もしない）。通知が要る
    ask の id は notify_asks に積み、commit 後に呼び出し側が書く。

    Returns: 閉じた（この決定に振り分けた）ask の id
    """
    for ask_id in ask_ids:
        settled = settle_by_record_with_conn(conn, ask_id, "decision", decision_id, session_id=session_id)
        if "error" in settled:
            raise ValueError(f"answers_asks: {settled['error']['message']}")
        if settled["_notify_wanted"]:
            notify_asks.append(ask_id)
    return list(ask_ids)


def _attach_repeat_question(conn: sqlite3.Connection, result: dict, session_id: str | None) -> None:
    """振り分け先の決定の問いに人が前にも答えていれば、二度聞きの候補を積んで応答に添える。"""
    from src.services import repeat_question_service

    if (decision_id := result.get("promoted_decision_id")) is not None:
        repeat_question_service.attach_from_answer(conn, result, decision_id, session_id)


def settle_with_decision(
    ask_id: int,
    decision_id: int,
    answer_body: str | None = None,
    decided_by: str | None = None,
    session_id: str | None = None,
) -> dict:
    """記録済みの決定でaskを閉じる（resolve_ask(action="answer", decision_id=...)）。

    会話の外や別のセッションで決まり、決定はもう記録した後に、答えを待っていた ask を
    その決定に振り分ける。open なら回答してから（answer_body が無ければ決定の題から作る）、
    回答済みで振り分け前ならそのまま（元の回答を残し、answer_body は使わない）、
    promoted（promoted_decision_id にその決定）にする。新しい決定は作らない。decided_by は
    渡せば上書きする（add_decisions の item の ask と同じ）。

    Returns: {"id", "status": "promoted", "promoted_decision_id", "answered"} または {"error": ...}
    """
    if decided_by is not None and decided_by not in VALID_DECIDED_BY:
        return _validation_error(f"decided_by must be one of {list(VALID_DECIDED_BY)}")
    conn = get_connection()
    try:
        # 状態を確かめてから書くまでを、別セッションの振り分けと直列化する
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM decisions WHERE id = ? AND retracted_at IS NULL", (decision_id,)
        ).fetchone() is None:
            conn.rollback()
            return _validation_error(f"decision {decision_id} not found (or retracted)")
        try:
            check_settleable_by_decision_with_conn(conn, ask_id)
        except ValueError as e:
            conn.rollback()
            return _validation_error(str(e))
        settled = settle_by_record_with_conn(
            conn, ask_id, "decision", decision_id, session_id=session_id,
            answer_body=answer_body, decided_by=decided_by,
        )
        if "error" in settled:
            conn.rollback()
            return settled
        if decided_by is not None and not settled["answered"]:
            # 回答済みから振り分けたときも、誰が決めたかを残す
            conn.execute("UPDATE asks SET decided_by = ? WHERE id = ?", (decided_by, ask_id))
            ask_lines.record_answer_with_conn(conn, ask_id)
        if decided_by == "human":
            # 聞かずに決めた問いを、人が決めた決定に振り分けたなら直しとして数える
            ask_lines.record_correction_with_conn(conn, decision_id, [ask_id], None)
        conn.commit()
        if settled["_notify_wanted"]:
            ask_notify.write_notification(ask_id, "answered")
        result = {
            "id": ask_id,
            "status": "promoted",
            "promoted_decision_id": decision_id,
            "answered": settled["answered"],
        }
        _attach_repeat_question(conn, result, session_id)
        return result
    except Exception as e:
        conn.rollback()
        return {"error": {"code": "DATABASE_ERROR", "message": str(e)}}
    finally:
        conn.close()


# ========================================
# add_decisions の item に書いた判断（ask）
# ========================================

_JUDGMENT_KEYS = frozenset({"question", "context", "choices", "recommended", "chosen", "decided_by", "answer", "scope"})


def parse_decision_judgment(value: object) -> dict | None:
    """add_decisions の item の ask（その決定で答えた判断）を検証して正規化する。

    受け付けるキー: decided_by（必須、"human"|"claude"）、question、context、choices、
    recommended、chosen、answer（人の言葉そのもの）、scope（人の指示が効く範囲。返り値では
    instruction_scope_service.Scope）。choicesがあれば recommended・chosen はそのどれか。誤りは ValueError
    （呼び出し側が item ごと巻き戻す）。question が要るかどうかは、resolves が ask に結んだ
    条件を閉じるかで決まるので、record_decision_judgment_with_conn で確かめる。
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("ask must be an object")
    unknown = sorted(set(value) - _JUDGMENT_KEYS)
    if unknown:
        raise ValueError(f"ask does not take: {', '.join(unknown)}")
    decided_by = value.get("decided_by")
    if decided_by not in VALID_DECIDED_BY:
        raise ValueError(f"ask.decided_by is required and must be one of {list(VALID_DECIDED_BY)}")

    question = value.get("question")
    if question is not None:
        if not isinstance(question, str):
            raise ValueError("ask.question must be a string")
        question = question.strip() or None
        if question is not None and len(question) > QUESTION_MAX_LEN:
            raise ValueError(f"ask.question must not exceed {QUESTION_MAX_LEN} characters")
    context = value.get("context")
    if context is not None:
        if not isinstance(context, str):
            raise ValueError("ask.context must be a string")
        if len(context) > CONTEXT_MAX_LEN:
            raise ValueError(f"ask.context must not exceed {CONTEXT_MAX_LEN} characters")
        context = context.strip() or None

    choices = value.get("choices")
    if choices is not None:
        normalized = _normalize_choices(choices)
        if isinstance(normalized, dict):
            raise ValueError(f"ask.{normalized['error']['message']}")
        choices = normalized
    judged: dict = {
        "decided_by": decided_by, "question": question, "context": context, "choices": choices,
    }
    for field in ("recommended", "chosen"):
        text = _normalize_judgment_text(value.get(field), field, choices)
        if isinstance(text, dict):
            raise ValueError(f"ask.{text['error']['message']}")
        judged[field] = text
    answer = value.get("answer")
    if answer is not None and not isinstance(answer, str):
        raise ValueError("ask.answer must be a string")
    judged["answer"] = (answer or "").strip()[:ANSWER_BODY_MAX_LEN] or None
    judged["scope"] = instruction_scope_service.parse(value.get("scope"))
    return judged


def bound_ask_ids_with_conn(conn: sqlite3.Connection, condition_ids: list[int]) -> list[int]:
    """渡した goal の条件が答えを待っていた ask の id（重複なし、条件の順）。

    resolves が条件の束縛を記録へ張り替える前に読む（張り替えたあとは ask を辿れない）。open で
    ask に結ばれた条件に加え、同じ ask の別の条件を resolves で閉じたときに一緒に閉じた条件
    （resolve_conditions_with_conn が already_resolved で返すもの）も辿る。その条件の束縛は
    先に答えを書いた decision に向いているので、その decision に振り分けた受け箱の ask を引く。
    """
    if not condition_ids:
        return []
    placeholders = ",".join("?" * len(condition_ids))
    rows = conn.execute(
        f"""
        SELECT id, state, bound_type, bound_id, note FROM goal_conditions
        WHERE id IN ({placeholders})
        """,
        condition_ids,
    ).fetchall()
    order = {cid: i for i, cid in enumerate(condition_ids)}
    ask_ids: list[int] = []
    for row in sorted(rows, key=lambda r: order[r["id"]]):
        if row["state"] == "open" and row["bound_type"] == "ask":
            ask_ids.append(row["bound_id"])
        elif (
            row["state"] == "satisfied"
            and row["bound_type"] == "decision"
            and (row["note"] or "").split("\n", 1)[0].startswith(SETTLED_BY_RESOLVES_NOTE)
        ):
            ask_ids.extend(
                r["id"] for r in conn.execute(
                    """
                    SELECT id FROM asks
                    WHERE promoted_decision_id = ? AND status = 'promoted' AND origin = 'inbox'
                    ORDER BY id
                    """,
                    (row["bound_id"],),
                ).fetchall()
            )
    return list(dict.fromkeys(ask_ids))


def _waiting_ask_deciding(conn: sqlite3.Connection, question: str) -> sqlite3.Row | None:
    """答えか振り分けを待つ受け箱のaskのうち、「決めてほしいこと」の行がこの文と同じもの。

    add_askが組んだ問いの指紋は事情の文も含むので、決めることだけを書かれると指紋では一致しない。
    """
    wanted = normalize_text(question)
    for row in conn.execute(
        """
        SELECT id, question FROM asks
        WHERE kind = 'ask' AND (status = 'open' OR (status = 'answered' AND triage IS NULL))
          AND instr(question, ?) > 0 ORDER BY id DESC
        """,
        (DECIDE_LABEL,),
    ):
        if any(
            line.startswith(DECIDE_LABEL) and normalize_text(line[len(DECIDE_LABEL):]) == wanted
            for line in row["question"].splitlines()[:2]
        ):
            return row
    return None


def record_decision_judgment_with_conn(
    conn: sqlite3.Connection,
    judgment: dict,
    decision_id: int,
    bound_ask_ids: list[int],
    session_id: str | None = None,
) -> list[dict]:
    """決定で答えた判断を ask の行に残す（add_decisions の item の SAVEPOINT の中で呼ぶ）。

    resolves が ask に結んだ条件を閉じた（bound_ask_ids がある）ときは、その ask に
    decided_by・chosen を書き、recommended はまだ無いときだけ埋める（問いを立てた側の推奨を
    上書きしない）。問い・背景・選択肢はもう ask にあるので、渡すと ValueError。

    結んだ ask が無いときは、その場で聞いて決めた判断として、振り分け済み（promoted、
    promoted_decision_id にこの決定）の ask を1件作る（origin='inline'）。question 必須。
    回答本文は chosen、無ければ決定の題（無ければ本文の先頭）。タグは決定の有効タグ
    （topic の継承込み）を写す。通知は要らないので notify_wanted=0。問いの embedding は
    commit 後に呼び出し側が insert_ask_embedding_with_conn で足す。

    Returns: [{"ask_id": int, "created": bool}, ...]
    """
    if bound_ask_ids:
        given = [f for f in ("question", "context", "choices") if judgment.get(f) is not None]
        if given:
            raise ValueError(
                f"ask: {', '.join(given)} cannot be given when resolves or answers_asks closes an ask "
                "(that ask already has them); give only decided_by/recommended/chosen"
            )
        results = []
        for ask_id in bound_ask_ids:
            row = conn.execute("SELECT choices, recommended FROM asks WHERE id = ?", (ask_id,)).fetchone()
            choices = json.loads(row["choices"]) if row and row["choices"] else None
            if choices is not None:
                # 推奨はaskにまだ無いときだけ書くので、書かない推奨は確かめない
                fields = ["chosen"] if row["recommended"] is not None else ["recommended", "chosen"]
                for field in fields:
                    if judgment.get(field) is not None and judgment[field] not in choices:
                        raise ValueError(f"ask.{field} must be one of the ask's choices: {choices}")
            # 取り下げた・見送ったaskは答えが出ていないので、判断を書かない
            written = conn.execute(
                """
                UPDATE asks
                SET decided_by = ?, chosen = COALESCE(?, chosen),
                    recommended = COALESCE(recommended, ?),
                    -- 記録の題から作った回答本文は、人の言葉があればそれに置き換える
                    answer_body = CASE WHEN substr(answer_body, 1, 6) IN (?, ?)
                                       THEN COALESCE(?, answer_body) ELSE answer_body END
                WHERE id = ? AND status IN ('open', 'answered', 'promoted')
                """,
                (
                    judgment["decided_by"], judgment.get("chosen"), judgment.get("recommended"),
                    *ANSWER_RECORDED_PREFIXES, judgment.get("answer"), ask_id,
                ),
            ).rowcount
            if written:
                ask_lines.record_answer_with_conn(conn, ask_id, judgment.get("answer"))
                results.append({"ask_id": ask_id, "created": False})
        return results

    question = judgment.get("question")
    if not question:
        raise ValueError(
            "ask.question is required unless resolves or answers_asks closes an ask"
        )
    fingerprint = compute_fingerprint16(normalize_text(question))
    # 同じ問いが受け箱で答えを待っている（open か、回答済みで振り分け前）なら、別の行を作らず
    # その ask の条件を resolves で閉じさせる。作ると同じ判断が2行に割れ、受け箱の ask は残り続ける
    pending = conn.execute(
        """
        SELECT id FROM asks
        WHERE fingerprint = ? AND (status = 'open' OR (status = 'answered' AND triage IS NULL))
        LIMIT 1
        """,
        (fingerprint,),
    ).fetchone() or _waiting_ask_deciding(conn, question)
    if pending:
        raise ValueError(
            f"ask: the same question is waiting in the inbox as ask {pending['id']} (open or answered, "
            f"not triaged); pass answers_asks=[{pending['id']}] instead of ask.question"
        )
    row = conn.execute(
        "SELECT COALESCE(title, decision) AS t FROM decisions WHERE id = ?", (decision_id,)
    ).fetchone()
    decision_title = " ".join(((row["t"] if row else "") or "").split())
    answer_body = judgment.get("answer") or judgment.get("chosen") or decision_title[:ANSWER_BODY_MAX_LEN]
    choices = judgment.get("choices")
    cursor = conn.execute(
        """
        INSERT INTO asks (
            question, context, fingerprint, kind, choices, status,
            answer_body, answered_at, answered_session_id,
            triage, triaged_at, triaged_session_id, triage_reason, promoted_decision_id,
            first_seen_session_id, last_seen_session_id, notify_wanted,
            origin, recommended, chosen, decided_by
        )
        VALUES (?, ?, ?, 'ask', ?, 'promoted',
                ?, CURRENT_TIMESTAMP, ?,
                'promote', CURRENT_TIMESTAMP, ?, ?, ?,
                ?, ?, 0,
                'inline', ?, ?, ?)
        RETURNING id
        """,
        (
            question, judgment.get("context"), fingerprint,
            json.dumps(choices, ensure_ascii=False) if choices is not None else None,
            answer_body, session_id,
            session_id, f"その場で決めて決定「{decision_title[:60]}」に記録した", decision_id,
            session_id, session_id,
            judgment.get("recommended"), judgment.get("chosen"), judgment["decided_by"],
        ),
    )
    ask_id = cursor.fetchone()[0]
    conn.execute(
        """
        INSERT OR IGNORE INTO ask_tags (ask_id, tag_id)
        SELECT ?, tt.tag_id FROM relations r
        JOIN topic_tags tt ON tt.topic_id = r.target_id
        WHERE r.source_type = 'decision' AND r.source_id = ?
          AND r.target_type = 'topic' AND r.relation_type = 'belongs_to'
        UNION
        SELECT ?, tag_id FROM decision_tags WHERE decision_id = ?
        """,
        (ask_id, decision_id, ask_id, decision_id),
    )
    return [{"ask_id": ask_id, "created": True}]


def record_board_answer_with_conn(conn: sqlite3.Connection, goal_id: int, statement: str, answer: str) -> int:
    """人がボードで待ちを済みにしたときの一言を、答えた問いとして残す。askのidを返す。

    受け箱の問いではないので振り分け待ちにせず、決定も作らない（dismissed、origin='inline'）。
    """
    question = statement[:QUESTION_MAX_LEN]
    cursor = conn.execute(
        """
        INSERT INTO asks (
            question, fingerprint, kind, status, answer_body, answered_at,
            triage, triaged_at, triage_reason, notify_wanted, origin, decided_by
        )
        VALUES (?, ?, 'ask', 'dismissed', ?, CURRENT_TIMESTAMP,
                'dismiss', CURRENT_TIMESTAMP, '人が作業の一覧で待ちを済みにした', 0, 'inline', 'human')
        """,
        (question, compute_fingerprint16(normalize_text(question)), answer[:ANSWER_BODY_MAX_LEN]),
    )
    ask_id = inserted_row_id(cursor)
    conn.execute(
        "INSERT OR IGNORE INTO ask_tags (ask_id, tag_id) SELECT ?, t.tag_id FROM goal_activities ga "
        "JOIN activity_tags t ON t.activity_id = ga.activity_id WHERE ga.goal_id = ?",
        (ask_id, goal_id),
    )
    return ask_id


def add_judgment_embeddings(conn: sqlite3.Connection, ask_ids: list[int]) -> None:
    """その場で決めた判断の ask に問いの embedding を足す（commit 後に呼ぶ。失敗しても止めない）。"""
    if not ask_ids:
        return
    placeholders = ",".join("?" * len(ask_ids))
    rows = conn.execute(
        f"SELECT id, question FROM asks WHERE id IN ({placeholders})", ask_ids
    ).fetchall()
    for row in rows:
        embedding = encode_document(row["question"])
        if embedding is not None:
            insert_ask_embedding_with_conn(conn, row["id"], embedding)
    conn.commit()


# ========================================
# triage_ask
# ========================================


def triage_ask_with_conn(
    conn: sqlite3.Connection,
    ask_id: int,
    action: str,
    decision: str | None = None,
    reason: str | None = None,
    title: str | None = None,
    tags: list[str] | None = None,
    topic_id: int | None = None,
    dismiss_reason: str | None = None,
    session_id: str | None = None,
    scope: str | None = None,
    require_scope: bool = False,
) -> dict:
    """answered状態のaskをpromote（decision化）またはdismissへトリアージする。

    promote失敗時（decision_service例外・並行更新によるTOCTOU検知）はSAVEPOINTで
    ask側のstatus変更もロールバックし、'answered'のまま残す。ただしdecision自体は
    decision_serviceが自前のconnで既にcommit済みのため、promote処理の途中で
    ask側の更新が失敗した場合、作成済みのdecisionはask未紐付けのまま残る
    （decision_serviceがconn共有版を提供していないための制約。極めて稀な
    競合時のみ発生し、孤立decision自体は無効なデータではない）。

    ask_blocksは削除しない（どの作業を止めていたaskかを決着後も辿れるように残す）。
    「待ち」の判定はaskのstatusで行う。このaskに束縛されたgoalの条件は、同じSAVEPOINTで
    satisfiedにする（promoteは束縛を昇格したdecisionに向け替える。
    close_ask_conditions_with_conn）。

    notify_pathへの通知書き込みはここでは行わない。呼び出し元（triage_ask）が
    commit成功後に行う責務を持つ（answer_ask_with_connと同じ理由。docstring
    参照）。dismissかつ対象askがnotify_wanted=trueのときのみ、戻り値に
    "_notify_wanted": Trueを含める（呼び出し元がcommit後にこれを見て
    ask_notify.write_notificationを呼び、公開レスポンスからは取り除く）。
    promoteでは通知しない（answer_ask時点で既に一度通知済みのため、
    "_notify_wanted"自体を含めない）。

    scope は昇格した決定が効く範囲（add_decisions の ask.scope と同じ書き方）。require_scope=True なら、
    人が答えたask（decided_by="human"）のpromoteで、範囲が無いときエラーにする。

    Returns:
        成功時(promote): {"id", "status": "promoted", "promoted_decision_id"}（scopeを渡せば範囲の文の"scope"も）
            （kind="meta"のaskのみ、配置フローへ誘導する"next_step"を追加で含む。
            閉じた条件があれば"goal_conditions_closed"も含む。dismissも同じ）
        成功時(dismiss): {"id", "status": "dismissed"}（notify_wanted=trueのときのみ
            "_notify_wanted": Trueを追加で含む。呼び出し元専用の内部フィールドで、
            公開レスポンスには含めない）
        失敗時: {"error": {"code": ..., "message": ...}}
    """
    if action not in ("promote", "dismiss"):
        return _validation_error(f"Invalid action: {action!r}. Must be 'promote' or 'dismiss'")

    pre_row = conn.execute(
        "SELECT status, triage, kind, notify_wanted, settled_by_line, decided_by FROM asks WHERE id = ?", (ask_id,)
    ).fetchone()
    if pre_row is None or pre_row["status"] != "answered" or pre_row["triage"] is not None:
        return _validation_error(
            f"ask id={ask_id} is not awaiting triage "
            "(must be status='answered' with triage not yet set)"
        )

    # 決定は別の接続で先に確定するので、付けられない範囲はその前に断る
    parsed_scope = None
    if action == "promote":
        try:
            parsed_scope = instruction_scope_service.parse(scope)
            if parsed_scope is not None:
                instruction_scope_service.settle(
                    conn, parsed_scope, instruction_scope_service.Window.of(conn, session_id)
                )
            elif require_scope and pre_row["decided_by"] == "human":
                raise ValueError(f"scope is required to promote a human's answer。{instruction_scope_service.HOW_TO_CHOOSE}")
        except ValueError as e:
            return _validation_error(str(e))

    conn.execute("SAVEPOINT triage_ask")
    try:
        if action == "promote":
            decision = (decision or "").strip()
            reason = (reason or "").strip()
            if not decision:
                raise ValueError("decision is required for action='promote'")
            if not reason:
                raise ValueError("reason is required for action='promote'")

            decision_result = add_decisions(
                items=[{
                    "topic_id": topic_id, "decision": decision, "reason": reason,
                    "title": title, "tags": tags,
                }]
            )
            if decision_result.get("errors"):
                raise ValueError(
                    f"decision creation failed: {decision_result['errors'][0]['error']['message']}"
                )
            promoted_decision_id = decision_result["created"][0]["decision_id"]

            cursor = conn.execute(
                """
                UPDATE asks
                SET status = 'promoted', triage = 'promote', triaged_at = CURRENT_TIMESTAMP,
                    triaged_session_id = ?, promoted_decision_id = ?
                WHERE id = ? AND status = 'answered' AND triage IS NULL
                """,
                (session_id, promoted_decision_id, ask_id),
            )
            if cursor.rowcount == 0:
                raise ValueError(f"ask id={ask_id} is no longer awaiting triage")
            scope_label = (
                instruction_scope_service.save_with_conn(conn, promoted_decision_id, parsed_scope, session_id)
                if parsed_scope else None
            )
            closed = close_ask_conditions_with_conn(
                conn, ask_id, state="satisfied",
                note=_close_note("askの振り分け（promote）で自動で閉じた"),
                rebind=("decision", promoted_decision_id),
            )

            conn.execute("RELEASE SAVEPOINT triage_ask")
            result = {"id": ask_id, "status": "promoted", "promoted_decision_id": promoted_decision_id}
            if scope_label:
                result["scope"] = scope_label
            if closed:
                result["goal_conditions_closed"] = closed
            if pre_row["kind"] == "meta":
                result["next_step"] = (
                    "rule-placement skillの配置計画が実行済みか確認してください。"
                    "未実行なら配置を完了させること。"
                )
            return result

        dismiss_reason = (dismiss_reason or "").strip()
        if not dismiss_reason:
            raise ValueError("dismiss_reason is required for action='dismiss'")
        if pre_row["settled_by_line"] and session_id != DASHBOARD_SESSION_ID:
            # 決定が無いと、後で人が直したときに型を聞く側へ戻せない
            raise ValueError(
                "this ask was settled without asking a human; record it with "
                f"add_decisions(answers_asks=[{ask_id}]) instead of dismissing it"
            )

        cursor = conn.execute(
            """
            UPDATE asks
            SET status = 'dismissed', triage = 'dismiss', triaged_at = CURRENT_TIMESTAMP,
                triaged_session_id = ?, triage_reason = ?
            WHERE id = ? AND status = 'answered' AND triage IS NULL
            """,
            (session_id, dismiss_reason, ask_id),
        )
        if cursor.rowcount == 0:
            raise ValueError(f"ask id={ask_id} is no longer awaiting triage")
        closed = close_ask_conditions_with_conn(
            conn, ask_id, state="satisfied",
            note=_close_note("askの振り分け（dismiss）で自動で閉じた", dismiss_reason),
        )

        conn.execute("RELEASE SAVEPOINT triage_ask")
        result = {"id": ask_id, "status": "dismissed"}
        if closed:
            result["goal_conditions_closed"] = closed
        if pre_row["notify_wanted"]:
            result["_notify_wanted"] = True
        return result

    except ValueError as e:
        conn.execute("ROLLBACK TO SAVEPOINT triage_ask")
        conn.execute("RELEASE SAVEPOINT triage_ask")
        return _validation_error(str(e))
    except Exception as e:
        conn.execute("ROLLBACK TO SAVEPOINT triage_ask")
        conn.execute("RELEASE SAVEPOINT triage_ask")
        return {"error": {"code": "DATABASE_ERROR", "message": str(e)}}


def triage_ask(
    ask_id: int,
    action: str,
    decision: str | None = None,
    reason: str | None = None,
    title: str | None = None,
    tags: list[str] | None = None,
    topic_id: int | None = None,
    dismiss_reason: str | None = None,
    session_id: str | None = None,
    scope: str | None = None,
    require_scope: bool = False,
) -> dict:
    conn = get_connection()
    try:
        result = triage_ask_with_conn(
            conn,
            ask_id,
            action,
            decision=decision,
            reason=reason,
            title=title,
            tags=tags,
            topic_id=topic_id,
            dismiss_reason=dismiss_reason,
            session_id=session_id,
            scope=scope,
            require_scope=require_scope,
        )
        if "error" in result:
            conn.rollback()
            return result
        conn.commit()
        # notify_pathへの書き込みはcommit成功後にのみ行う（answer_askと同じ理由。
        # triage_ask_with_connのdocstring参照）。
        if result.pop("_notify_wanted", False):
            ask_notify.write_notification(ask_id, "dismissed")
        _attach_repeat_question(conn, result, session_id)
        return result
    except Exception as e:
        conn.rollback()
        return {"error": {"code": "DATABASE_ERROR", "message": str(e)}}
    finally:
        conn.close()


# ========================================
# withdraw_ask
# ========================================


def withdraw_ask_with_conn(
    conn: sqlite3.Connection,
    ask_id: int,
    reason: str,
    session_id: str | None = None,
    obsolete: bool = False,
    keep_wait: bool = False,
) -> dict:
    """openのaskを取り下げる（状態確認とUPDATEを1段クエリに畳む、TOCTOU回避）。

    ask_blocksは削除するが、ask_requestersは参照ログとして残す（削除しない）。
    消す前の止めていた作業のidはwithdrawn_blocksに控え、reopen_askで結びを戻せるようにする。
    obsolete=Trueは「もう要らないと判断して取り下げた」印（withdraw_kind='obsolete'）を残す
    （止めていた作業が全部閉じた・別の決定や新しいaskで用が済んだ・重複している、など）。
    このaskに束縛されたgoalの条件は、同じSAVEPOINTで閉じる（add_askが自動で足した条件は
    waived、condition_idsで結んだ既存の条件は束縛を外してopenに残す。
    close_ask_conditions_with_conn）。
    keep_wait=Trueは、問いを下げるだけで答えは確かめていない取り下げ（人が戻った・新しい問いに
    置き換わった）。自動で足した条件も見送らず、束縛を外して待ちとして残す。

    Returns:
        成功時: {"id", "status": "withdrawn"}（閉じた条件があれば"goal_conditions_closed"も含む）
        失敗時: {"error": {"code": "VALIDATION_ERROR", "message": ...}}
    """
    reason = (reason or "").strip()
    if not reason:
        return _validation_error("reason must not be empty")

    conn.execute("SAVEPOINT withdraw_ask")
    try:
        _revive_if_user_returned(conn, ask_id, session_id)
        cursor = conn.execute(
            """
            UPDATE asks
            SET status = 'withdrawn', withdrawn_at = CURRENT_TIMESTAMP,
                withdrawn_session_id = ?, withdraw_reason = ?, withdraw_kind = ?,
                withdrawn_blocks = (
                    SELECT json_group_array(activity_id)
                    FROM (SELECT activity_id FROM ask_blocks WHERE ask_id = ? ORDER BY activity_id)
                )
            WHERE id = ? AND status = 'open'
            """,
            (session_id, reason, OBSOLETE_WITHDRAW_KIND if obsolete else None, ask_id, ask_id),
        )
        if cursor.rowcount == 0:
            conn.execute("RELEASE SAVEPOINT withdraw_ask")
            return _validation_error(f"ask id={ask_id} is not in 'open' status")

        ask_lines.record_withdraw_with_conn(conn, ask_id, reason, by_human=session_id == DASHBOARD_SESSION_ID)
        conn.execute("DELETE FROM ask_blocks WHERE ask_id = ?", (ask_id,))
        unbind_prefix = (
            "問いを下げたので束縛を外した（答えは未確認のため待ちはopenのまま）"
            if keep_wait
            else "askの取り下げで束縛を外した（待ちはaskより前からあるためopenのまま）"
        )
        closed = close_ask_conditions_with_conn(
            conn, ask_id, state="waived", note=_close_note("askの取り下げで自動で見送った", reason),
            unbind_note=_close_note(unbind_prefix, reason), keep_wait=keep_wait,
        )
        conn.execute("RELEASE SAVEPOINT withdraw_ask")
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT withdraw_ask")
        conn.execute("RELEASE SAVEPOINT withdraw_ask")
        raise

    result: dict = {"id": ask_id, "status": "withdrawn"}
    if obsolete:
        result["withdraw_kind"] = OBSOLETE_WITHDRAW_KIND
    if closed:
        result["goal_conditions_closed"] = closed
    return result


def withdraw_ask(
    ask_id: int,
    reason: str,
    session_id: str | None = None,
    obsolete: bool = False,
    keep_wait: bool = False,
) -> dict:
    conn = get_connection()
    try:
        result = withdraw_ask_with_conn(
            conn, ask_id, reason, session_id=session_id, obsolete=obsolete, keep_wait=keep_wait
        )
        if "error" in result:
            conn.rollback()
        else:
            conn.commit()
        return result
    except Exception as e:
        conn.rollback()
        return {"error": {"code": "DATABASE_ERROR", "message": str(e)}}
    finally:
        conn.close()


# ========================================
# reopen_ask（取り下げたaskを開き直す）
# ========================================


def reopen_ask_with_conn(conn: sqlite3.Connection, ask_id: int, session_id: str | None = None) -> dict:
    """取り下げたaskをopenに戻す。Claudeが要らないと判断して閉じたaskを、間違いだったときに戻す経路。

    - 取り下げた時点で止めていた作業（withdrawn_blocks）との結びを戻す。消えた作業は飛ばす
    - 取り下げでwaivedにした、add_askが自動で足した条件のうち、まだ判定していないgoalのものをopenに戻す
      （束縛だけ外した既存の条件は、どれだったか残っていないので戻さない）
    - 取り下げの列（日時・セッション・理由・印・作業の控え）は空に戻し、打ち消した取り下げ
      （印と理由）は reopened_from に、開き直した日時とセッションは reopened_at /
      reopened_session_id に残す（要らないと閉じたのが間違いだったことを後から見返せるように）
    - 同じ問いが別のaskで開いていれば戻さない（開いている同じ問いは1件だけ）
    - 戻した作業がどれも閉じている（または控えが無い）ときは、このaskが止める作業が無いので
      付け替えを促す hint を付ける

    Returns:
        成功時: {"id", "status": "open", "blocks_restored", "goal_conditions_reopened"(, "hint")}
        失敗時: {"error": {"code": "VALIDATION_ERROR", "message": ...}}
    """
    row = conn.execute(
        "SELECT status, question, fingerprint, withdrawn_blocks, withdrawn_at, withdraw_kind, "
        "withdraw_reason FROM asks WHERE id = ?",
        (ask_id,),
    ).fetchone()
    if row is None:
        return _validation_error(f"ask id={ask_id} not found")
    if row["status"] != "withdrawn":
        return _validation_error(f"ask id={ask_id} is not in 'withdrawn' status")
    twin = conn.execute(
        "SELECT id FROM asks WHERE fingerprint = ? AND status = 'open' AND id != ?",
        (row["fingerprint"], ask_id),
    ).fetchone()
    if twin is not None:
        return _validation_error(
            f"the same question is already open as ask id={twin['id']}; answer that one instead"
        )
    try:
        saved_blocks = [int(x) for x in json.loads(row["withdrawn_blocks"] or "[]")]
    except (TypeError, ValueError):
        saved_blocks = []

    undone = f"[{row['withdraw_kind']}] " if row["withdraw_kind"] else ""
    undone += row["withdraw_reason"] or ""
    conn.execute("SAVEPOINT reopen_ask")
    try:
        try:
            cursor = conn.execute(
                """
                UPDATE asks
                SET status = 'open', withdrawn_at = NULL, withdrawn_session_id = NULL,
                    withdraw_reason = NULL, withdraw_kind = NULL, withdrawn_blocks = NULL,
                    answer_signal = NULL, signal_at = NULL,
                    reopened_at = CURRENT_TIMESTAMP, reopened_session_id = ?, reopened_from = ?,
                    last_seen_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status = 'withdrawn'
                """,
                (session_id, undone or None, ask_id),
            )
        except sqlite3.IntegrityError:
            # 確かめた後に同じ問いが別のaskで積まれた（開いている同じ問いは1件だけ）
            conn.execute("ROLLBACK TO SAVEPOINT reopen_ask")
            conn.execute("RELEASE SAVEPOINT reopen_ask")
            return _validation_error(
                "the same question is already open as another ask; answer that one instead"
            )
        if cursor.rowcount == 0:
            conn.execute("RELEASE SAVEPOINT reopen_ask")
            return _validation_error(f"ask id={ask_id} is not in 'withdrawn' status")
        restored: list[dict] = []
        for activity_id in saved_blocks:
            act = conn.execute(
                "SELECT id, title, status FROM activities WHERE id = ?", (activity_id,)
            ).fetchone()
            if act is None:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO ask_blocks (ask_id, activity_id) VALUES (?, ?)",
                (ask_id, activity_id),
            )
            item = {"id": act["id"], "title": act["title"], "status": act["status"]}
            strip_entity_id_inplace(item)
            restored.append(item)
        reopened: list[dict] = []
        for cond in conn.execute(
            """
            SELECT gc.id, g.handle FROM goal_conditions gc JOIN goals g ON g.id = gc.goal_id
            WHERE gc.bound_type = 'ask' AND gc.bound_id = ? AND gc.state = 'waived'
              AND g.closed = 0 AND gc.note LIKE ? AND gc.checked_at >= ?
            ORDER BY gc.id
            """,
            (ask_id, f"%{LINKED_CONDITION_NOTE}%", row["withdrawn_at"]),
        ).fetchall():
            conn.execute(
                """
                UPDATE goal_conditions
                SET state = 'open',
                    note = :note || char(10) || note,
                    checked_at = CURRENT_TIMESTAMP, checked_by = 'claude',
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = :id
                """,
                {"note": _close_note("askを開き直したので、取り下げで見送った条件を戻した"), "id": cond["id"]},
            )
            reopened.append({"condition_id_raw": cond["id"], "goal_handle": cond["handle"], "state": "open"})
        # 下げるときに束縛を外して残した待ちは、結び直す（同じ待ちがaskと条件の二つに分かれないように）
        placeholders = ",".join("?" * len(saved_blocks))
        goals = conn.execute(
            f"SELECT DISTINCT g.id, g.handle FROM goal_activities ga JOIN goals g ON g.id = ga.goal_id "
            f"WHERE g.closed = 0 AND ga.activity_id IN ({placeholders}) ORDER BY g.id",
            saved_blocks,
        ).fetchall() if saved_blocks else []
        for goal in goals:
            kept_id = _rebind_kept_wait(conn, goal["id"], ask_id, row["question"])
            if kept_id is not None:
                reopened.append({"condition_id_raw": kept_id, "goal_handle": goal["handle"], "state": "open"})
        conn.execute("RELEASE SAVEPOINT reopen_ask")
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT reopen_ask")
        conn.execute("RELEASE SAVEPOINT reopen_ask")
        raise
    result: dict = {
        "id": ask_id,
        "status": "open",
        "blocks_restored": restored,
        "goal_conditions_reopened": reopened,
    }
    if not any(b["status"] != "completed" for b in restored):
        result["hint"] = REOPEN_NO_OPEN_WORK_HINT
    return result


def reopen_ask(ask_id: int, session_id: str | None = None) -> dict:
    conn = get_connection()
    try:
        result = reopen_ask_with_conn(conn, ask_id, session_id=session_id)
        if "error" in result:
            conn.rollback()
        else:
            conn.commit()
        return result
    except Exception as e:
        conn.rollback()
        return {"error": {"code": "DATABASE_ERROR", "message": str(e)}}
    finally:
        conn.close()


# ========================================
# unsubscribe_ask（notify希望の明示的解除）
# ========================================


def unsubscribe_ask_with_conn(conn: sqlite3.Connection, ask_id: int) -> dict:
    """このaskのnotify_wantedをfalseにする。statusは問わずいつでも呼べる。

    「サブスクを外した＝完全に見えなくなる」ではない。以後answer_ask/
    triage_ask(dismiss)が実行されてもnotify_pathへの書き込みが行われなく
    なるだけで、pull（check_in/get_asks）では通常通り見える。

    ローカルstate（このセッションが追跡中のask_id一覧）からの除去は本関数の
    責務外。hook層（Stop hookのtranscriptスキャン）がunsubscribe_ask呼び出し
    自体を検出し、HookStateの追跡対象から外す（add_ask登録と対になる経路）。

    同一fingerprintのopen askは複数セッションからのadd_ask再postでdedupされ、
    ask_requestersにUNION蓄積される。notify_wantedはasks側の単一列（ask単位）
    でありrequester単位ではないため、要求元セッションが2件以上のaskに対しては
    unsubscribeを拒否し、状態を一切変更しない（まだ通知を必要としている他の
    requesterを巻き添えで止めないための安全側の対応。requester単位への設計変更
    は本関数のスコープ外）。要求元が1件以下（未指定でadd_askされたaskを含む）
    なら従来通り動作する。

    existence確認とrequester数条件は1段のUPDATEに畳む（TOCTOU回避、他の
    _with_conn関数と同じ方針）。rowcountが0のときのみ追加のSELECTで
    「存在しない」か「複数requesterで拒否」かを判別してエラーメッセージを
    出し分ける。

    Returns:
        成功時: {"id": ask_id, "notify_wanted": False}
        失敗時: {"error": {"code": "VALIDATION_ERROR", "message": ...}}
            （対象askが存在しない場合、または要求元セッションが2件以上の場合）
    """
    cursor = conn.execute(
        """
        UPDATE asks SET notify_wanted = 0
        WHERE id = ?
          AND (SELECT COUNT(*) FROM ask_requesters WHERE ask_id = ?) < 2
        """,
        (ask_id, ask_id),
    )
    if cursor.rowcount == 0:
        exists = conn.execute("SELECT 1 FROM asks WHERE id = ?", (ask_id,)).fetchone()
        if exists is None:
            return _validation_error(f"ask id={ask_id} does not exist")
        requester_count = conn.execute(
            "SELECT COUNT(*) FROM ask_requesters WHERE ask_id = ?", (ask_id,)
        ).fetchone()[0]
        return _validation_error(
            f"ask id={ask_id} is shared by {requester_count} requester sessions; "
            "unsubscribe_ask does not support multi-requester asks in this version"
        )
    return {"id": ask_id, "notify_wanted": False}


def unsubscribe_ask(ask_id: int) -> dict:
    conn = get_connection()
    try:
        result = unsubscribe_ask_with_conn(conn, ask_id)
        if "error" in result:
            conn.rollback()
        else:
            conn.commit()
        return result
    except Exception as e:
        conn.rollback()
        return {"error": {"code": "DATABASE_ERROR", "message": str(e)}}
    finally:
        conn.close()


# ========================================
# check_inから呼ばれる配達クエリ
# ========================================


def get_pending_asks_with_conn(conn: sqlite3.Connection, activity_id: int) -> dict:
    """指定activityをblockしているaskを、フェーズ別に返す（check_inから呼ばれる）。

    activities.statusがcompleted以外（pending/in_progress/snoozed/shelved）の
    ときのみ配達する。

    Returns:
        {"awaiting_answer": [...], "awaiting_triage": [...]}
        awaiting_answer要素: {"id_raw", "question", "last_seen_at"}
        awaiting_triage要素: {"id_raw", "question", "answer_body", "last_seen_at"}
    """
    rows = conn.execute(
        """
        SELECT a.id, a.question, a.status, a.answer_body, a.triage, a.last_seen_at
        FROM asks a
        JOIN ask_blocks ab ON ab.ask_id = a.id
        JOIN activities act ON act.id = ab.activity_id
        WHERE ab.activity_id = ?
          AND a.status IN ('open', 'answered')
          AND act.status != 'completed'
        ORDER BY a.last_seen_at DESC
        """,
        (activity_id,),
    ).fetchall()

    awaiting_answer = []
    awaiting_triage = []
    for row in rows:
        r = row_to_dict(row)
        if r["status"] == "open":
            item = {"id": r["id"], "question": r["question"], "last_seen_at": r["last_seen_at"]}
            strip_entity_id_inplace(item)
            awaiting_answer.append(item)
        elif r["status"] == "answered" and r["triage"] is None:
            item = {
                "id": r["id"],
                "question": r["question"],
                "answer_body": r["answer_body"],
                "last_seen_at": r["last_seen_at"],
            }
            strip_entity_id_inplace(item)
            awaiting_triage.append(item)

    return {"awaiting_answer": awaiting_answer, "awaiting_triage": awaiting_triage}
