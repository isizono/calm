"""goal機構（goals / goal_conditions / goal_activities）のサービス。

set_goal・update_goal・judge_goal・get_goalの4ツールを実装する。書き込み系
3ツールは、読んでから書くまでを他の書き込みと直列化するため、どのDMLよりも
前にBEGIN IMMEDIATEを発行する。1回の呼び出しは1トランザクションで、1件でも
エラーなら何も書かない（エラーはconn.rollback()で戻す）。

goal ブロック（ラベル・次の一手・束縛先の状態）は保存せず、読み出すたびに
導出する（保存するのは条件の状態と goal の判定記録だけ）。束縛先の状態は、
goal の条件が何件あっても束縛先の型（activity/decision/ask/log/material）ごとに
1本の問い合わせでまとめて読み、条件の数に比例して問い合わせが増えないように
してある（`_fetch_bound_states`）。

goal_activities は activity_id を単独主キーにした WITHOUT ROWID の表で、
1つの activity が属する goal は高々1つである。goal の書き込みツールは
どれもこの表と goals・goal_conditions・activities・signal_events だけを
書き、update_activity は呼ばない（自前の接続で完了をコミットするため、
判定・差し戻しと同じトランザクションにできない）。
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from typing import TypeGuard, cast

from src.config import GOAL_RECHECK_HOURS, HEARTBEAT_TIMEOUT_MINUTES
from src.db import get_connection, inserted_row_id
from src.services import ask_service, done_check_service, wait_evidence_service
from src.services.ask_constants import strip_auto_head
from src.services.check_target import parse_check, parse_seen
from src.services.condition_resolution import (
    CHECK_HOW_TO_FIX,
    UNCONFIRMED_HOW_TO_FIX,
    UNCONFIRMED_WHERE,
    VALID_CHECKED_BY,
    how_to_confirm,
    unconfirmed_conditions_with_conn,
)
from src.services.readable_id import strip_entity_id_inplace
from src.services.signal_service import record_signal
from src.services.supersede_service import (
    get_superseded_by_batch,
    is_open_question_decision,
)

HANDLE_MAX_LEN = 40
_HANDLE_RE = re.compile(r"^[a-z0-9-]+$")

VALID_ACTORS = {"claude", "human", "external"}
VALID_STATES = {"open", "satisfied", "waived"}
VALID_BOUND_TYPES = {"activity", "decision", "ask", "log", "material"}
VALID_VERDICTS = {"achieved", "failed"}
VALID_JUDGED_BY = {"session", "human"}

# 判定時に自動でwaivedにした条件の目印。差し戻しはこの文と一致する（または
# この文+改行で始まる）noteを持つ条件だけをopenに戻すため、文を変えると
# 判定済みのgoalの条件が戻らなくなる。
_AUTO_WAIVE_NOTE = "goal判定時に自動で閉じた"
# 判定時に見送るようになる前に判定したgoalの取り残しを、保守スクリプトで閉じたときの目印
_LEFTOVER_WAIVE_NOTE = "判定済みgoalの取り残しを保守スクリプトで自動で閉じた"
# 差し戻しでopenに戻す、自動で見送った目印
_REOPENABLE_WAIVE_NOTES = (_AUTO_WAIVE_NOTE, _LEFTOVER_WAIVE_NOTE)
_JUDGED_BY_TO_CHECKED_BY = {"session": "claude", "human": "human"}

_BOUND_TABLE = {
    "activity": "activities",
    "decision": "decisions",
    "ask": "asks",
    "log": "discussion_logs",
    "material": "materials",
}


# 充足済みの条件の崩れを検査する束縛型（記録そのものを指す型。activity/askは対象外）
_RECORD_BOUND_TYPES = ("decision", "log", "material")


def _validation_error(message: str) -> dict:
    return {"error": {"code": "VALIDATION_ERROR", "message": message}}


def _not_found(message: str) -> dict:
    return {"error": {"code": "NOT_FOUND", "message": message}}


def _database_error(message: str) -> dict:
    return {"error": {"code": "DATABASE_ERROR", "message": message}}


def _is_non_empty_str(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and value.strip() != ""


# ========================================
# 束縛先の実在・状態
# ========================================


def _bound_exists(conn: sqlite3.Connection, bound_type: str, bound_id: int) -> bool:
    table = _BOUND_TABLE[bound_type]
    row = conn.execute(f"SELECT 1 FROM {table} WHERE id = ?", (bound_id,)).fetchone()
    return row is not None


def _is_open_question_decision(row: sqlite3.Row) -> bool:
    """decisionの本文かtitleが「[議論中]」で始まるかを判定する。

    判定の正本は supersede_service.is_open_question_decision（add_decisions の拒否・
    判例の配信の除外と同じ判定）。新しくは作れないので、既存の行だけが当たる。
    """
    return is_open_question_decision(row["title"], row["decision"])


def _decision_is_done(conn: sqlite3.Connection, decision_id: int) -> bool:
    """束縛したdecisionが「済」かどうかを返す。

    通常のdecisionは「retract されておらず、生きた置き換えが無い」ときに済。
    [議論中] decisionは逆に「retract されておらず、生きた置き換えがある」ときに済。
    行が無い（削除された）decisionは済でないとして扱う（satisfied側の崩れの
    判定にそのまま合流させる）。
    """
    row = conn.execute(
        "SELECT retracted_at, title, decision FROM decisions WHERE id = ?",
        (decision_id,),
    ).fetchone()
    if row is None:
        return False
    has_living_replacement = get_superseded_by_batch(conn, [decision_id])[decision_id] is not None
    if _is_open_question_decision(row):
        return row["retracted_at"] is None and has_living_replacement
    return row["retracted_at"] is None and not has_living_replacement


# ========================================
# 条件の形の検証
# ========================================


def _validate_condition_form(condition: object) -> dict:
    """set_goal(new)・update_goal(add) が受け取る条件1件の形を検証し、正規化する。

    Returns:
        {"ok": True, "value": {statement, actor, state, note, bound_type, bound_id, check, seen}}
        または {"ok": False, "error": <VALIDATION_ERROR dict>}
    """
    if not isinstance(condition, dict):
        return {"ok": False, "error": _validation_error("condition must be an object")}

    statement = condition.get("statement")
    if not _is_non_empty_str(statement):
        return {"ok": False, "error": _validation_error("condition.statement must be a non-empty string")}

    actor = condition.get("actor")
    if actor not in VALID_ACTORS:
        return {"ok": False, "error": _validation_error(f"condition.actor must be one of {sorted(VALID_ACTORS)}")}

    state = condition.get("state", "open")
    if state not in VALID_STATES:
        return {"ok": False, "error": _validation_error(f"condition.state must be one of {sorted(VALID_STATES)}")}

    note = condition.get("note")
    if note is not None and not isinstance(note, str):
        return {"ok": False, "error": _validation_error("condition.note must be a string")}
    if state == "waived" and not _is_non_empty_str(note):
        return {"ok": False, "error": _validation_error("condition.note is required when state='waived'")}

    bound = condition.get("bound")
    bound_type = None
    bound_id = None
    if bound is not None:
        if not isinstance(bound, dict):
            return {"ok": False, "error": _validation_error("condition.bound must be an object or null")}
        bound_type = bound.get("type")
        bound_id = bound.get("id")
        if bound_type not in VALID_BOUND_TYPES:
            return {"ok": False, "error": _validation_error(f"condition.bound.type must be one of {sorted(VALID_BOUND_TYPES)}")}
        if not isinstance(bound_id, int) or isinstance(bound_id, bool):
            return {"ok": False, "error": _validation_error("condition.bound.id must be an integer")}

    try:
        check = None if condition.get("check") is None else parse_check(condition["check"], "condition.check")
        seen = None if condition.get("seen") is None else parse_seen(condition["seen"], "condition.seen")
    except ValueError as e:
        return {"ok": False, "error": _validation_error(str(e))}
    if seen is not None and (check is None or state != "satisfied"):
        return {"ok": False, "error": _validation_error("condition.seen needs check and state='satisfied'")}

    return {
        "ok": True,
        "value": {
            "statement": statement.strip(),
            "actor": actor,
            "state": state,
            "note": note,
            "bound_type": bound_type,
            "bound_id": bound_id,
            "check": check,
            "seen": seen,
        },
    }


def _insert_condition(conn: sqlite3.Connection, goal_id: int, value: dict) -> int:
    last_satisfied_at = "CURRENT_TIMESTAMP" if value["state"] == "satisfied" else None
    seen_at = "CURRENT_TIMESTAMP" if value["seen"] is not None else "NULL"
    checked_by = "claude" if value["seen"] is not None else None
    check = value["check"] or {}
    cursor = conn.execute(
        f"""
        INSERT INTO goal_conditions
            (goal_id, statement, actor, state, note, bound_type, bound_id, last_satisfied_at,
             check_target, check_done, check_seen, check_passed_at, checked_at, checked_by)
        VALUES (?, ?, ?, ?, ?, ?, ?, {last_satisfied_at or 'NULL'}, ?, ?, ?, {seen_at}, {seen_at}, ?)
        """,
        (
            goal_id,
            value["statement"],
            value["actor"],
            value["state"],
            value["note"],
            value["bound_type"],
            value["bound_id"],
            check.get("target"),
            check.get("done"),
            value["seen"],
            checked_by,
        ),
    )
    return inserted_row_id(cursor)


# ========================================
# set_goal
# ========================================


def _validate_handle(handle: object) -> dict | None:
    if not isinstance(handle, str) or not _HANDLE_RE.match(handle):
        return _validation_error("handle must contain only lowercase letters, digits, and hyphens")
    if len(handle) > HANDLE_MAX_LEN:
        return _validation_error(f"handle must be {HANDLE_MAX_LEN} characters or fewer")
    return None


def _validate_goal_arg(goal: object) -> dict | None:
    """set_goalのgoal引数（4形のいずれか）の形を検証する。中身の詳細検証は各分岐で行う。"""
    if goal is None:
        return None
    if not isinstance(goal, dict):
        return _validation_error("goal must be an object or null")
    keys = {k for k in ("new", "goal_id", "waiver") if k in goal}
    if len(keys) != 1:
        return _validation_error("goal must have exactly one of: new, goal_id, waiver")
    return None


def set_goal_with_conn(conn: sqlite3.Connection, activity_id: int, goal: dict | None, replace: bool = False) -> dict:
    err = _validate_goal_arg(goal)
    if err:
        return err

    goal_spec = goal or {}
    form = next((k for k in ("new", "goal_id", "waiver") if k in goal_spec), None)

    if form == "new":
        new_spec = goal_spec["new"]
        if not isinstance(new_spec, dict):
            return _validation_error("goal.new must be an object")
        handle_err = _validate_handle(new_spec.get("handle"))
        if handle_err:
            return handle_err
        statement = new_spec.get("statement")
        if not _is_non_empty_str(statement):
            return _validation_error("goal.new.statement must be a non-empty string")
        conditions = new_spec.get("conditions")
        if not isinstance(conditions, list) or len(conditions) == 0:
            return _validation_error("goal.new.conditions must be a non-empty list")
        normalized_conditions = []
        for cond in conditions:
            checked = _validate_condition_form(cond)
            if not checked["ok"]:
                return checked["error"]
            normalized_conditions.append(checked["value"])
        handle = new_spec["handle"]
        statement = statement.strip()
    elif form == "goal_id":
        target_goal_id = goal_spec["goal_id"]
        if not isinstance(target_goal_id, int) or isinstance(target_goal_id, bool):
            return _validation_error("goal.goal_id must be an integer")
    elif form == "waiver":
        waiver_reason = goal_spec["waiver"]
        if not _is_non_empty_str(waiver_reason):
            return _validation_error("goal.waiver must be a non-empty string")
        waiver_reason = waiver_reason.strip()

    activity_row = conn.execute("SELECT id FROM activities WHERE id = ?", (activity_id,)).fetchone()
    if activity_row is None:
        return _not_found(f"activity {activity_id} not found")

    target_goal_row = None
    if form == "goal_id":
        target_goal_row = conn.execute("SELECT * FROM goals WHERE id = ?", (target_goal_id,)).fetchone()
        if target_goal_row is None:
            return _not_found(f"goal {target_goal_id} not found")

    current_row = conn.execute(
        "SELECT * FROM goal_activities WHERE activity_id = ?", (activity_id,)
    ).fetchone()
    current_goal_row = None
    if current_row is not None and current_row["goal_id"] is not None:
        current_goal_row = conn.execute(
            "SELECT * FROM goals WHERE id = ?", (current_row["goal_id"],)
        ).fetchone()

    # 3. 同じ内容なら何もせずに成功を返す
    is_same = False
    if form is None:
        is_same = current_row is None
    elif form == "goal_id":
        is_same = current_row is not None and current_row["goal_id"] == target_goal_id
    elif form == "waiver":
        is_same = (
            current_row is not None
            and current_row["goal_id"] is None
            and current_row["waiver_reason"] == waiver_reason
        )
    elif form == "new":
        is_same = (
            current_goal_row is not None and current_goal_row["handle"] == handle
        )

    if is_same:
        result_goal_id = current_row["goal_id"] if current_row is not None else None
        result: dict = {"activity_id": activity_id, "no_op": True}
        if result_goal_id is not None:
            result["goal_id"] = result_goal_id
            strip_entity_id_inplace(result, "goal_id")
        strip_entity_id_inplace(result, "activity_id")
        return result

    # 4. 既に行があり、内容が違い、replace=false なら ACTIVITY_GOAL_EXISTS
    if current_row is not None and not replace:
        current: dict
        if current_row["goal_id"] is not None:
            current = {
                "goal_id": current_row["goal_id"],
                "handle": current_goal_row["handle"] if current_goal_row else None,
                "statement": current_goal_row["statement"] if current_goal_row else None,
            }
            strip_entity_id_inplace(current, "goal_id")
        else:
            current = {"waiver": current_row["waiver_reason"]}
        return {"info": "ACTIVITY_GOAL_EXISTS", "current": current}

    # 5. 付け先の goal か外す側の goal が判定済みなら GOAL_CLOSED
    if form == "goal_id" and target_goal_row is not None and target_goal_row["closed"] == 1:
        goal_ref = {"goal_id": target_goal_row["id"]}
        strip_entity_id_inplace(goal_ref, "goal_id")
        return {"info": "GOAL_CLOSED", "goal": goal_ref}
    if current_goal_row is not None and current_goal_row["closed"] == 1:
        goal_ref = {"goal_id": current_goal_row["id"]}
        strip_entity_id_inplace(goal_ref, "goal_id")
        return {"info": "GOAL_CLOSED", "goal": goal_ref}

    # 6. 未判定 goal の最後の activity を外す結果になるなら GOAL_WOULD_ORPHAN
    if current_row is not None and current_row["goal_id"] is not None:
        linked_count = conn.execute(
            "SELECT COUNT(*) AS c FROM goal_activities WHERE goal_id = ?",
            (current_row["goal_id"],),
        ).fetchone()["c"]
        if linked_count <= 1:
            return {
                "error": {
                    "code": "GOAL_WOULD_ORPHAN",
                    "message": "removing this activity would leave the goal with no linked activity",
                }
            }

    # 7. new: handle の重複、束縛先の実在
    new_goal_id = None
    if form == "new":
        taken = conn.execute("SELECT 1 FROM goals WHERE handle = ?", (handle,)).fetchone()
        if taken is not None:
            return {"error": {"code": "HANDLE_TAKEN", "message": f"handle {handle!r} is already used"}}
        for cond in normalized_conditions:
            if cond["bound_type"] is not None and not _bound_exists(conn, cond["bound_type"], cond["bound_id"]):
                return _not_found(f"{cond['bound_type']} {cond['bound_id']} not found")

        cursor = conn.execute(
            "INSERT INTO goals (handle, statement) VALUES (?, ?)", (handle, statement)
        )
        new_goal_id = inserted_row_id(cursor)
        new_condition_ids = [_insert_condition(conn, new_goal_id, cond) for cond in normalized_conditions]

    # 8. goal_activities への書き込み
    write_goal_id = new_goal_id if form == "new" else (target_goal_id if form == "goal_id" else None)
    write_waiver = waiver_reason if form == "waiver" else None

    if form is None:
        conn.execute("DELETE FROM goal_activities WHERE activity_id = ?", (activity_id,))
    elif current_row is None:
        conn.execute(
            "INSERT INTO goal_activities (activity_id, goal_id, waiver_reason) VALUES (?, ?, ?)",
            (activity_id, write_goal_id, write_waiver),
        )
    else:
        conn.execute(
            """
            UPDATE goal_activities
            SET goal_id = ?, waiver_reason = ?, added_at = CURRENT_TIMESTAMP
            WHERE activity_id = ?
            """,
            (write_goal_id, write_waiver, activity_id),
        )

    result = {"activity_id": activity_id}
    if form == "new" and (request := done_check_service.condition_request(conn, new_condition_ids)):
        result["check_request"] = request
    if write_goal_id is not None:
        result["goal_id"] = write_goal_id
        strip_entity_id_inplace(result, "goal_id")
    strip_entity_id_inplace(result, "activity_id")
    return result


def set_goal(activity_id: int, goal: dict | None, replace: bool = False) -> dict:
    """activityのgoal上の立場を決める（新規作成/既存への紐づけ/不要印/未定義への解除）。

    成功時は、このactivityを指定した読み出しとしてgoalブロック（規則1〜4を
    含めて評価）を添える。GOAL_CLOSEDは、対象のgoal自身のブロックを添える
    （このactivityの現在の立場ではない）。ACTIVITY_GOAL_EXISTSにはgoalブロックを
    添えない（既存の行をcurrentに同梱するだけ）。
    """
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        result = set_goal_with_conn(conn, activity_id, goal, replace)
        if "error" in result:
            conn.rollback()
            return result
        conn.commit()
        if result.get("info") == "GOAL_CLOSED":
            closed_goal_id = result["goal"]["goal_id_raw"]
            result["goal"] = build_goal_block_by_goal_id(conn, closed_goal_id)
        elif result.get("info") != "ACTIVITY_GOAL_EXISTS":
            result["goal"] = build_goal_block_for_activity(conn, activity_id)
        return result
    except sqlite3.Error as e:
        conn.rollback()
        return _database_error(str(e))
    finally:
        conn.close()


# ========================================
# update_goal
# ========================================


def _apply_change_add(conn: sqlite3.Connection, goal_id: int, change: dict, _satisfied: set[int]) -> dict | None:
    result = _validate_condition_form(change)
    if not result["ok"]:
        return result["error"]
    value = result["value"]
    if value["bound_type"] is not None and not _bound_exists(conn, value["bound_type"], value["bound_id"]):
        return _not_found(f"{value['bound_type']} {value['bound_id']} not found")
    _insert_condition(conn, goal_id, value)
    return None


def _get_condition_for_goal(conn: sqlite3.Connection, goal_id: int, condition_id: object) -> dict:
    """条件idの検証結果を返す。

    Returns: {"ok": True, "row": <Row>} | {"ok": False, "error": <error dict>}
    """
    if not isinstance(condition_id, int) or isinstance(condition_id, bool):
        return {"ok": False, "error": _validation_error("changes[].id must be an integer")}
    row = conn.execute("SELECT * FROM goal_conditions WHERE id = ?", (condition_id,)).fetchone()
    if row is None:
        return {"ok": False, "error": _not_found(f"condition {condition_id} not found")}
    if row["goal_id"] != goal_id:
        return {"ok": False, "error": _validation_error(f"condition {condition_id} does not belong to goal {goal_id}")}
    return {"ok": True, "row": row}


def _apply_change_set(conn: sqlite3.Connection, goal_id: int, change: dict, satisfied: set[int]) -> dict | None:
    """条件の状態を書く。open/waivedからsatisfiedへ移した条件のidをsatisfiedに積む。"""
    lookup = _get_condition_for_goal(conn, goal_id, change.get("id"))
    if not lookup["ok"]:
        return lookup["error"]
    row = lookup["row"]

    checked = change.get("checked", False)
    if not isinstance(checked, bool):
        return _validation_error("changes[].checked must be a boolean")
    checked_by = change.get("checked_by", "claude")
    if checked_by not in VALID_CHECKED_BY:
        return _validation_error(f"changes[].checked_by must be one of {list(VALID_CHECKED_BY)}")
    try:
        seen = None if change.get("seen") is None else parse_seen(change["seen"], "changes[].seen")
    except ValueError as e:
        return _validation_error(str(e))
    if seen is not None and row["check_target"] is None:
        return _validation_error(
            f"changes[].seen: condition {row['id']} has no check; add it first with "
            '{"op": "edit", "id", "check": {"target", "done"}} in the same call'
        )
    if checked:
        # 「確認したがまだ待ち」: 状態は変えず、checked_at/checked_byだけを書く
        if change.get("state", "open") != "open" or row["state"] != "open":
            return _validation_error("changes[].checked=true is only for an open condition that stays open")
        if change.get("note") is not None:
            return _validation_error("changes[].checked=true cannot be combined with note")
        if row["check_target"] is not None and seen is None:
            return _validation_error("changes[].seen is required: write what you saw at the condition's check target")
        conn.execute(
            "UPDATE goal_conditions SET checked_at = CURRENT_TIMESTAMP, checked_by = ?, "
            "check_seen = COALESCE(?, check_seen) WHERE id = ?",
            (checked_by, seen, row["id"]),
        )
        return None

    state = change.get("state")
    if state not in VALID_STATES:
        return _validation_error(f"changes[].state must be one of {sorted(VALID_STATES)}")
    note = change.get("note")
    if note is not None and not isinstance(note, str):
        return _validation_error("changes[].note must be a string")
    if state == "waived" and not _is_non_empty_str(note):
        return _validation_error("changes[].note is required when state='waived'")
    if seen is not None and state == "waived":
        return _validation_error("changes[].seen is only for an open or satisfied condition")
    if (
        state == "satisfied" and row["state"] != "satisfied" and row["check_target"] is not None
        and seen is None and checked_by == "claude"
    ):
        # 人の「やった」を写すだけなら checked_by="human" で書ける。その場合も見るまでは未確認のまま残る
        return _validation_error(
            f"condition {row['id']} has a check: look at {row['check_target']!r} for {row['check_done']!r} and pass "
            "what you saw as seen. Someone saying it is done is not enough"
        )
    if "checked_by" in change and state == row["state"] and seen is None:
        return _validation_error("changes[].checked_by applies only with checked=true or a state change")

    set_parts = ["state = ?", "note = ?", "updated_at = CURRENT_TIMESTAMP"]
    if seen is not None and "note" not in change:
        note = row["note"]
    values: list = [state, note]
    if state == "satisfied" and (row["state"] != "satisfied" or seen is not None):
        set_parts.append("last_satisfied_at = CURRENT_TIMESTAMP")
    if state == "satisfied" and row["state"] != "satisfied":
        satisfied.add(row["id"])
    if seen is not None:
        set_parts.append("check_seen = ?")
        values.append(seen)
    if state != "satisfied" or seen is not None:
        set_parts.append(f"check_passed_at = {'CURRENT_TIMESTAMP' if state == 'satisfied' else 'NULL'}")
    if state != row["state"] or seen is not None:
        set_parts.append("checked_at = CURRENT_TIMESTAMP, checked_by = ?")
        values.append(checked_by)
    values.append(row["id"])
    conn.execute(f"UPDATE goal_conditions SET {', '.join(set_parts)} WHERE id = ?", tuple(values))
    return None


def _check_human_satisfied_evidence(conn: sqlite3.Connection, condition_ids: list[int]) -> dict | None:
    """setでsatisfiedにした人待ち（actor=human/external）の条件に、答えの在り処があるかを確かめる。

    同じ呼び出しのeditで束縛を張る順序に依らないよう、全changesの適用後に見る。
    答えの在り処と数えるのは、記録（decision/log/material）への束縛、回答済み（open・
    withdrawn以外）のaskへの束縛、空でないnote、確かめ方で見て済みと確かめたことのいずれか。activityへの束縛や未回答の
    askへの束縛は答えそのものではないため数えない。
    自動経路（add_logs/add_decisionsのresolves、addで終端の条件を作る事後記録）は対象外。
    """
    for cond_id in condition_ids:
        row = conn.execute(
            """
            SELECT gc.actor, gc.state, gc.note, gc.bound_type, gc.check_passed_at, k.status AS ask_status
            FROM goal_conditions gc
            LEFT JOIN asks k ON gc.bound_type = 'ask' AND k.id = gc.bound_id
            WHERE gc.id = ?
            """,
            (cond_id,),
        ).fetchone()
        has_answer = (
            row["bound_type"] in _RECORD_BOUND_TYPES
            or (row["bound_type"] == "ask" and row["ask_status"] not in (None, "open", "withdrawn"))
            or _is_non_empty_str(row["note"])
            or row["check_passed_at"] is not None
        )
        if row["actor"] in ("human", "external") and row["state"] == "satisfied" and not has_answer:
            return _validation_error(
                f"condition {cond_id} is a {row['actor']} wait: bind the record holding the answer "
                "(edit bound to a log/decision/material or an answered ask) or pass a note saying what answered it"
            )
    return None


def _apply_change_edit(conn: sqlite3.Connection, goal_id: int, change: dict, _satisfied: set[int]) -> dict | None:
    lookup = _get_condition_for_goal(conn, goal_id, change.get("id"))
    if not lookup["ok"]:
        return lookup["error"]
    row = lookup["row"]

    set_parts = []
    values: list = []

    if "actor" in change:
        actor = change["actor"]
        if actor not in VALID_ACTORS:
            return _validation_error(f"changes[].actor must be one of {sorted(VALID_ACTORS)}")
        set_parts.append("actor = ?")
        values.append(actor)

    if "bound" in change:
        bound = change["bound"]
        if bound is None:
            set_parts.append("bound_type = NULL, bound_id = NULL")
        else:
            if not isinstance(bound, dict):
                return _validation_error("changes[].bound must be an object or null")
            bound_type = bound.get("type")
            bound_id = bound.get("id")
            if bound_type not in VALID_BOUND_TYPES:
                return _validation_error(f"changes[].bound.type must be one of {sorted(VALID_BOUND_TYPES)}")
            if not isinstance(bound_id, int) or isinstance(bound_id, bool):
                return _validation_error("changes[].bound.id must be an integer")
            if not _bound_exists(conn, bound_type, bound_id):
                return _not_found(f"{bound_type} {bound_id} not found")
            set_parts.append("bound_type = ?, bound_id = ?")
            values.extend([bound_type, bound_id])

    if "check" in change:
        try:
            check = {} if change["check"] is None else parse_check(change["check"], "changes[].check")
        except ValueError as e:
            return _validation_error(str(e))
        set_parts.append("check_target = ?, check_done = ?, check_seen = NULL, check_passed_at = NULL")
        values.extend([check.get("target"), check.get("done")])

    # updated_atは待ち始めとして後の記録の突き合わせに使うので、確かめ方を足すだけでは動かさない
    if "actor" in change or "bound" in change or "check" not in change:
        set_parts.append("updated_at = CURRENT_TIMESTAMP")
    values.append(row["id"])
    conn.execute(f"UPDATE goal_conditions SET {', '.join(set_parts)} WHERE id = ?", tuple(values))
    return None


_CHANGE_APPLIERS = {"add": _apply_change_add, "set": _apply_change_set, "edit": _apply_change_edit}


def _validate_changes_structure(changes: list) -> dict | None:
    if not isinstance(changes, list):
        return _validation_error("changes must be a list")
    seen: set[tuple[int, str]] = set()
    for change in changes:
        if not isinstance(change, dict):
            return _validation_error("each change must be an object")
        op = change.get("op")
        if op not in _CHANGE_APPLIERS:
            return _validation_error(f"changes[].op must be one of {sorted(_CHANGE_APPLIERS)}")
        if op in ("set", "edit"):
            condition_id = change.get("id")
            if isinstance(condition_id, int) and not isinstance(condition_id, bool):
                key = (condition_id, op)
                if key in seen:
                    return _validation_error(
                        f"duplicate op {op!r} for the same condition {condition_id} in one call"
                    )
                seen.add(key)
    return None


def update_goal_with_conn(
    conn: sqlite3.Connection,
    goal_id: int,
    changes: list[dict] | None = None,
    statement: str | None = None,
    reopen_reason: str | None = None,
    session_id: str | None = None,
) -> dict:
    changes = changes or []

    goal_row = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
    if goal_row is None:
        return _not_found(f"goal {goal_id} not found")

    if reopen_reason is not None and not _is_non_empty_str(reopen_reason):
        return _validation_error("reopen_reason must be a non-empty string")
    if statement is not None and not _is_non_empty_str(statement):
        return _validation_error("statement must be a non-empty string")

    if reopen_reason is not None:
        if goal_row["closed"] == 0:
            goal_ref = {"goal_id": goal_id}
            strip_entity_id_inplace(goal_ref, "goal_id")
            return {"info": "GOAL_ALREADY_OPEN", "goal": goal_ref}
    else:
        if goal_row["closed"] == 1 and (len(changes) > 0 or statement is not None):
            goal_ref = {"goal_id": goal_id}
            strip_entity_id_inplace(goal_ref, "goal_id")
            return {"info": "GOAL_CLOSED", "goal": goal_ref}

    structure_err = _validate_changes_structure(changes)
    if structure_err:
        return structure_err

    reopened_info = None
    if reopen_reason is not None:
        reopened_info = {
            "verdict": goal_row["verdict"],
            "judged_by": goal_row["judged_by"],
            "judged_at": goal_row["judged_at"],
            "judge_note": goal_row["judge_note"],
        }
        conn.execute("UPDATE goals SET closed = 0 WHERE id = ? AND closed = 1", (goal_id,))
        for marker in _REOPENABLE_WAIVE_NOTES:
            conn.execute(
                """
                UPDATE goal_conditions
                SET state = 'open',
                    note = CASE WHEN note = :auto THEN NULL ELSE substr(note, length(:auto) + 2) END,
                    checked_at = NULL, checked_by = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE goal_id = :goal_id AND state = 'waived'
                  AND (note = :auto OR substr(note, 1, length(:auto) + 1) = :auto || char(10))
                """,
                {"auto": marker, "goal_id": goal_id},
            )
        # 判定済みの間に閉じた ask（振り分け・取り下げ）の条件は、ask の今の状態に合わせて閉じる
        ask_service.close_conditions_of_closed_asks_with_conn(conn, goal_id)
        # 判定済みの間に開き直したaskは条件に結ばれていないので、残した待ちと結び直す
        ask_service.rebind_kept_waits_to_open_asks_with_conn(conn, goal_id)
        linked_activity_rows = conn.execute(
            "SELECT activity_id FROM goal_activities WHERE goal_id = ?", (goal_id,)
        ).fetchall()
        conn.execute(
            """
            UPDATE activities
            SET status = 'pending', updated_at = CURRENT_TIMESTAMP, resumed_at = CURRENT_TIMESTAMP
            WHERE id IN (SELECT activity_id FROM goal_activities WHERE goal_id = ?)
              AND status = 'completed' AND closed_by = 'goal_judge'
            """,
            (goal_id,),
        )
        summary = f"goal判定の差し戻し: {goal_row['handle']}（{goal_row['judged_at']} の判定）"
        record_signal(
            "goal_rollback",
            summary,
            source="tool:update_goal",
            detail=reopen_reason,
            context=reopened_info,
            refs=[{"type": "activity", "id": r["activity_id"]} for r in linked_activity_rows],
            session_id=session_id,
            conn=conn,
        )

    if statement is not None:
        conn.execute("UPDATE goals SET statement = ? WHERE id = ?", (statement.strip(), goal_id))

    applied = 0
    already_unconfirmed = {c["id_raw"] for c in unconfirmed_conditions_with_conn(conn, goal_id)}
    newly_satisfied: set[int] = set()
    last_condition_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM goal_conditions").fetchone()[0]
    for change in changes:
        applier = _CHANGE_APPLIERS[change["op"]]
        err = applier(conn, goal_id, change, newly_satisfied)
        if err:
            return err
        applied += 1
    evidence_err = _check_human_satisfied_evidence(conn, sorted(newly_satisfied))
    if evidence_err:
        return evidence_err

    result: dict = {"goal_id": goal_id, "applied": applied}
    if reopened_info is not None:
        result["reopened"] = reopened_info
    unconfirmed = [
        c for c in unconfirmed_conditions_with_conn(conn, goal_id) if c["id_raw"] not in already_unconfirmed
    ]
    if unconfirmed:
        result["unconfirmed_conditions"] = unconfirmed
        result["unconfirmed_hint"] = how_to_confirm(unconfirmed)
    touched = [
        r["id"] for r in conn.execute(
            "SELECT id FROM goal_conditions WHERE goal_id = ? AND id > ?", (goal_id, last_condition_id)
        )
    ] + [c["id"] for c in changes if c["op"] == "edit" and "actor" in c]
    if request := done_check_service.condition_request(conn, touched):
        result["check_request"] = request
    strip_entity_id_inplace(result, "goal_id")
    return result


def update_goal(
    goal_id: int,
    changes: list[dict] | None = None,
    statement: str | None = None,
    reopen_reason: str | None = None,
    session_id: str | None = None,
    build_changes: Callable[[sqlite3.Connection], list[dict]] | None = None,
) -> dict:
    """条件の追加・状態の書き込み・担い手と束縛の変更、goalの一文の修正、差し戻しを行う。

    成功時・GOAL_CLOSED・GOAL_ALREADY_OPENのいずれも、このgoal自身のブロック
    （規則5〜14から評価。activity単位の規則1〜4は評価しない）を添える。

    build_changes: 同じトランザクションの中でほかの行も書いてからchangesを組み立てるときに渡す。
    """
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if build_changes is not None:
            changes = build_changes(conn)
        result = update_goal_with_conn(conn, goal_id, changes, statement, reopen_reason, session_id)
        if "error" in result or (build_changes is not None and "info" in result):
            conn.rollback()
            return result
        conn.commit()
        result["goal"] = build_goal_block_by_goal_id(conn, goal_id)
        return result
    except sqlite3.Error as e:
        conn.rollback()
        return _database_error(str(e))
    finally:
        conn.close()


# ========================================
# judge_goal
# ========================================


def _auto_waive_open_conditions(
    conn: sqlite3.Connection, goal_id: int, checked_by: str, marker: str = _AUTO_WAIVE_NOTE
) -> int:
    """判定したgoalのopenの条件を、差し戻しで戻せる目印付きでwaivedにする。件数を返す。

    状態を変えた書き込みは確認の主体も残す。判定時は判定者（session なら claude、human なら
    human）、保守スクリプトでは claude を当て、目印も分ける（誰の操作で閉じたかを取り違えない）。
    """
    cursor = conn.execute(
        """
        UPDATE goal_conditions
        SET state = 'waived',
            note = CASE WHEN TRIM(COALESCE(note, '')) = '' THEN :auto
                        ELSE :auto || char(10) || note END,
            updated_at = CURRENT_TIMESTAMP,
            checked_at = CURRENT_TIMESTAMP, checked_by = :checked_by
        WHERE goal_id = :goal_id AND state = 'open'
        """,
        {"auto": marker, "goal_id": goal_id, "checked_by": checked_by},
    )
    return cursor.rowcount


def find_closed_goal_leftovers_with_conn(conn: sqlite3.Connection) -> list[dict]:
    """判定済み（closed=1）なのにopenの条件が残るgoalを、判定の古い順に返す。

    judge_goalは判定時に残りの条件をwaivedにするので、ここに出るのはそうなる前に判定した
    goalだけ。各要素は {goal_id, handle, judged_by, judged_at, open_conditions}。
    """
    rows = conn.execute(
        """
        SELECT g.id, g.handle, g.judged_by, g.judged_at, COUNT(gc.id) AS open_conditions
        FROM goals g JOIN goal_conditions gc ON gc.goal_id = g.id
        WHERE g.closed = 1 AND gc.state = 'open'
        GROUP BY g.id
        ORDER BY g.judged_at ASC, g.id ASC
        """
    ).fetchall()
    return [
        {
            "goal_id": r["id"], "handle": r["handle"], "judged_by": r["judged_by"],
            "judged_at": r["judged_at"], "open_conditions": r["open_conditions"],
        }
        for r in rows
    ]


def waive_closed_goal_leftovers_with_conn(conn: sqlite3.Connection) -> int:
    """判定済みgoalに残ったopenの条件をwaivedにする。件数を返す。

    判定で条件を見送るようになる前に判定したgoalの片付け用（一度だけ走らせる保守
    スクリプトから呼ぶ）。保守スクリプトで閉じた目印付きのnoteにするので、差し戻せばopenに
    戻る。判定者が閉じたのではないので、確認の主体はclaude。トランザクションは呼び出し側が持つ。
    """
    return sum(
        _auto_waive_open_conditions(conn, g["goal_id"], "claude", _LEFTOVER_WAIVE_NOTE)
        for g in find_closed_goal_leftovers_with_conn(conn)
    )


def judge_goal_with_conn(
    conn: sqlite3.Connection,
    goal_id: int,
    verdict: str,
    note: str | None = None,
    judged_by: str = "session",
    before_close: Callable[[sqlite3.Connection, list[int]], dict | None] | None = None,
) -> dict:
    if verdict not in VALID_VERDICTS:
        return _validation_error(f"verdict must be one of {sorted(VALID_VERDICTS)}")
    if judged_by not in VALID_JUDGED_BY:
        return _validation_error(f"judged_by must be one of {sorted(VALID_JUDGED_BY)}")
    if verdict == "failed" and not _is_non_empty_str(note):
        return _validation_error("note is required when verdict='failed'")

    goal_row = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
    if goal_row is None:
        return _not_found(f"goal {goal_id} not found")

    if goal_row["closed"] == 1:
        goal_ref = {"goal_id": goal_id}
        strip_entity_id_inplace(goal_ref, "goal_id")
        return {"info": "GOAL_ALREADY_CLOSED", "goal": goal_ref}

    if verdict == "achieved":
        conditions = conn.execute(
            "SELECT * FROM goal_conditions WHERE goal_id = ?", (goal_id,)
        ).fetchall()
        open_conditions = [c for c in conditions if c["state"] == "open"]
        if open_conditions:
            return {
                "error": {
                    "code": "GOAL_NOT_READY",
                    "message": "goal has open conditions",
                    "open_conditions": [
                        {"id_raw": c["id"], "statement": c["statement"]} for c in open_conditions
                    ],
                }
            }
        satisfied_conditions = [c for c in conditions if c["state"] == "satisfied"]
        if not satisfied_conditions:
            return {
                "error": {
                    "code": "GOAL_NOTHING_SATISFIED",
                    "message": "goal has no satisfied conditions",
                }
            }
        record_specs = [
            (c["bound_type"], c["bound_id"])
            for c in satisfied_conditions
            if c["bound_type"] in _RECORD_BOUND_TYPES
        ]
        record_states = (
            _fetch_bound_states(conn, record_specs, exclude_goal_id=None) if record_specs else {}
        )
        broken = [
            c
            for c in satisfied_conditions
            if c["bound_type"] in _RECORD_BOUND_TYPES
            and record_states[(c["bound_type"], c["bound_id"])]["state"] != "done"
        ]
        if broken:
            return {
                "error": {
                    "code": "GOAL_BINDING_BROKEN",
                    "message": "a satisfied condition's record binding (decision/log/material) is no longer done",
                    "broken_conditions": [
                        {"id_raw": c["id"], "statement": c["statement"]} for c in broken
                    ],
                }
            }
        unconfirmed = unconfirmed_conditions_with_conn(conn, goal_id)
        if unconfirmed:
            return {
                "error": {
                    "code": "GOAL_HUMAN_ANSWER_UNCONFIRMED",
                    "message": f"satisfied conditions are not confirmed: {how_to_confirm(unconfirmed)}",
                    "unconfirmed_conditions": unconfirmed,
                }
            }

    cursor = conn.execute(
        """
        UPDATE goals
        SET closed = 1, verdict = ?, judged_by = ?, judged_at = CURRENT_TIMESTAMP, judge_note = ?
        WHERE id = ? AND closed = 0
        """,
        (verdict, judged_by, note, goal_id),
    )
    if cursor.rowcount == 0:
        goal_ref = {"goal_id": goal_id}
        strip_entity_id_inplace(goal_ref, "goal_id")
        return {"info": "GOAL_ALREADY_CLOSED", "goal": goal_ref}

    _auto_waive_open_conditions(conn, goal_id, _JUDGED_BY_TO_CHECKED_BY[judged_by])

    to_close = conn.execute(
        """
        SELECT a.id AS id, a.title AS title
        FROM activities a
        JOIN goal_activities ga ON ga.activity_id = a.id
        WHERE ga.goal_id = ? AND a.status <> 'completed'
        """,
        (goal_id,),
    ).fetchall()
    if before_close is not None and (refused := before_close(conn, [r["id"] for r in to_close])):
        return refused
    conn.execute(
        """
        UPDATE activities
        SET status = 'completed', closed_by = 'goal_judge', closed_reason = ?,
            closed_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
        WHERE id IN (SELECT activity_id FROM goal_activities WHERE goal_id = ?)
          AND status <> 'completed'
        """,
        (note, goal_id),
    )

    closed_activities = []
    for row in to_close:
        item = {"id": row["id"], "title": row["title"]}
        strip_entity_id_inplace(item)
        closed_activities.append(item)

    result = {"goal_id": goal_id, "verdict": verdict, "closed_activities": closed_activities}
    strip_entity_id_inplace(result, "goal_id")
    return result


def judge_goal(
    goal_id: int,
    verdict: str,
    note: str | None = None,
    judged_by: str = "session",
    before_close: Callable[[sqlite3.Connection, list[int]], dict | None] | None = None,
) -> dict:
    """goalの終了を明示的に判定して閉じる。紐づく未完了のactivityも同時に閉じ、
    openのまま残る条件はwaivedにする（checked_at=今、checked_byは判定者。
    sessionならclaude、humanならhuman）。

    成功時・GOAL_ALREADY_CLOSEDのいずれも、このgoal自身のブロック
    （label=closed。規則5〜14から評価）を添える。エラー
    （GOAL_NOT_READY・GOAL_NOTHING_SATISFIED・GOAL_BINDING_BROKEN・
    GOAL_HUMAN_ANSWER_UNCONFIRMED等）には
    goalブロックを添えない（同梱する条件一覧で十分なため）。

    before_close: 判定が通り、紐づく作業を閉じる直前に、接続と閉じる作業のidの列で呼ぶ。
    エラーのdictを返したら、判定も含めて何も書かずにそれを返す。
    """
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        result = judge_goal_with_conn(conn, goal_id, verdict, note, judged_by, before_close)
        if "error" in result:
            conn.rollback()
            return result
        conn.commit()
        result["goal"] = build_goal_block_by_goal_id(conn, goal_id)
        return result
    except sqlite3.Error as e:
        conn.rollback()
        return _database_error(str(e))
    finally:
        conn.close()


# ========================================
# 束縛先の状態（読み出し側、goalごとに型別1本の問い合わせ）
# ========================================


def _fetch_bound_states(
    conn: sqlite3.Connection,
    bound_specs: list[tuple[str, int]],
    *,
    exclude_goal_id: int | None,
) -> dict:
    """複数の束縛先の現在状態を、束縛の型（最大5種）ごとに1本の問い合わせで読む。

    goalの条件が何件あっても、型の数だけ問い合わせを発行する（条件の数に比例しない）。
    decisionは、生きた置き換え（supersede_service.get_superseded_by_batch。retractされて
    いないdecisionからkind='replaces'の辺で直接指されていること）もまとめて読む。

    exclude_goal_idはキーワード専用の必須引数（呼び出し元に自己参照循環を意識
    させるため既定値を持たせない。渡さなければ呼び出し時点でTypeErrorになる）。
    今まさに読んでいるgoal自身のid、または自己参照の懸念が無い呼び出し
    （decision束縛しか読まない等）ならNoneを明示的に渡す。activity束縛の束縛先が
    このgoalに紐づいている（＝自分自身のgoalを束縛先にする循環）場合、goal無し
    （不要印・未定義と同じ扱い）としてstatusで読む。自分のgoalは自分が閉じる
    まで判定されないため、goal経由の判定に頼ると開いている間ずっとpendingの
    ままになり、次の一手も自分自身のgoalを指し続けてしまうため。

    Returns:
        {(bound_type, bound_id): {"state": "done"|"pending"|"gone"|"failed",
                                   "title": str | None,
                                   "reason": "retracted"|"replaced"|"withdrawn"|"missing"|None,
                                   "successor_title": str | None,
                                   "via": "goal"|None,
                                   "judge_note": str | None,
                                   "activity_status": str | None}}
        reasonはstate="gone"のときだけ意味を持つ。"failed"はactivity束縛だけが持ち、
        束縛先activityが自分のgoalをfailedで判定終了したことを示す（judge_noteに
        判定理由）。via="goal"は、activity束縛のdone/failedが束縛先activity自身の
        statusではなく、束縛先activityに紐づくgoalの判定から導かれたことを示す
        （done・failedのどちらでも付く）。
        activity_statusはactivity束縛だけが持つ束縛先の生のstatusで、
        state="pending"かつactivity_status="completed"の組み合わせは
        「束縛先activityは閉じているが、そのgoalがまだ未判定」を意味する。
    """
    result: dict = {}
    by_type: dict[str, set[int]] = {}
    for bound_type, bound_id in bound_specs:
        by_type.setdefault(bound_type, set()).add(bound_id)

    if "activity" in by_type:
        ids = sorted(by_type["activity"])
        placeholders = ",".join("?" * len(ids))
        found = {
            r["id"]: r
            for r in conn.execute(
                f"""
                SELECT a.id AS id, a.title AS title, a.status AS status,
                       ga.goal_id AS goal_id, g.closed AS goal_closed,
                       g.verdict AS goal_verdict, g.judge_note AS goal_judge_note
                FROM activities a
                LEFT JOIN goal_activities ga ON ga.activity_id = a.id
                LEFT JOIN goals g ON g.id = ga.goal_id
                WHERE a.id IN ({placeholders})
                """,
                ids,
            ).fetchall()
        }
        for i in ids:
            row = found.get(i)
            if row is None:
                result[("activity", i)] = {
                    "state": "gone", "title": None, "reason": "missing",
                    "successor_title": None, "via": None, "judge_note": None,
                    "activity_status": None,
                }
                continue
            via = None
            judge_note = None
            row_goal_id = row["goal_id"]
            if row_goal_id is not None and row_goal_id == exclude_goal_id:
                # 束縛先activityが自分自身のgoalに紐づく循環。goal無し扱いに落とす
                row_goal_id = None
            if row_goal_id is not None and row["goal_closed"] == 1:
                if row["goal_verdict"] == "achieved":
                    state, via = "done", "goal"
                else:
                    state, via, judge_note = "failed", "goal", row["goal_judge_note"]
            elif row_goal_id is not None:
                # goalが紐づくが未判定（差し戻し後の再判定待ちを含む）。束縛先activityの
                # statusは見ない（read-for-checkinで揺れ動く値のため）
                state = "pending"
            else:
                # goalが無い（不要印・未定義）束縛先は、今までどおりstatusで読む
                state = "done" if row["status"] == "completed" else "pending"
            result[("activity", i)] = {
                "state": state, "title": row["title"], "reason": None,
                "successor_title": None, "via": via, "judge_note": judge_note,
                "activity_status": row["status"],
            }

    if "ask" in by_type:
        ids = sorted(by_type["ask"])
        placeholders = ",".join("?" * len(ids))
        found = {
            r["id"]: r
            for r in conn.execute(
                f"SELECT id, question, status FROM asks WHERE id IN ({placeholders})", ids
            ).fetchall()
        }
        for i in ids:
            row = found.get(i)
            if row is None:
                result[("ask", i)] = {"state": "gone", "title": None, "reason": "missing", "successor_title": None}
            elif row["status"] == "open":
                result[("ask", i)] = {"state": "pending", "title": row["question"], "reason": None, "successor_title": None}
            elif row["status"] == "withdrawn":
                result[("ask", i)] = {"state": "gone", "title": row["question"], "reason": "withdrawn", "successor_title": None}
            else:
                result[("ask", i)] = {
                    "state": "done", "title": row["question"], "reason": None, "successor_title": None,
                    "ask_status": row["status"],
                }

    if "decision" in by_type:
        ids = sorted(by_type["decision"])
        placeholders = ",".join("?" * len(ids))
        found = {
            r["id"]: r
            for r in conn.execute(
                f"SELECT id, title, decision, retracted_at FROM decisions WHERE id IN ({placeholders})", ids
            ).fetchall()
        }
        superseded_by = {
            target: source
            for target, source in get_superseded_by_batch(conn, ids).items()
            if source is not None
        }
        successor_titles: dict[int, str] = {}
        if superseded_by:
            successor_ids = sorted(set(superseded_by.values()))
            successor_marks = ",".join("?" * len(successor_ids))
            successor_titles = {
                r["id"]: r["title"] or r["decision"]
                for r in conn.execute(
                    f"SELECT id, title, decision FROM decisions WHERE id IN ({successor_marks})",
                    successor_ids,
                ).fetchall()
            }
        living_replacement: dict[int, dict] = {
            target: {"source_id": source, "title": successor_titles.get(source)}
            for target, source in superseded_by.items()
        }

        for i in ids:
            row = found.get(i)
            if row is None:
                result[("decision", i)] = {"state": "gone", "title": None, "reason": "missing", "successor_title": None}
                continue
            title = row["title"] or row["decision"]
            repl = living_replacement.get(i)
            retracted = row["retracted_at"] is not None
            if _is_open_question_decision(row):
                if retracted:
                    state, reason = "gone", "retracted"
                elif repl is not None:
                    state, reason = "done", None
                else:
                    state, reason = "pending", None
            else:
                if retracted:
                    state, reason = "gone", "retracted"
                elif repl is not None:
                    # 通常decisionはpending状態を持たない。生きた置き換えは崩れとして出る
                    state, reason = "gone", "replaced"
                else:
                    state, reason = "done", None
            result[("decision", i)] = {
                "state": state,
                "title": title,
                "reason": reason,
                "successor_title": repl["title"] if repl is not None else None,
            }

    for record_type in ("log", "material"):
        if record_type not in by_type:
            continue
        ids = sorted(by_type[record_type])
        placeholders = ",".join("?" * len(ids))
        found = {
            r["id"]: r
            for r in conn.execute(
                f"SELECT id, title, retracted_at FROM {_BOUND_TABLE[record_type]} WHERE id IN ({placeholders})",
                ids,
            ).fetchall()
        }
        for i in ids:
            row = found.get(i)
            # log/materialは書かれた時点で済。消えた・取り消されたら崩れ
            if row is None:
                state, title, reason = "gone", None, "missing"
            elif row["retracted_at"] is not None:
                state, title, reason = "gone", row["title"], "retracted"
            else:
                state, title, reason = "done", row["title"], None
            result[(record_type, i)] = {"state": state, "title": title, "reason": reason, "successor_title": None}

    return result


def _condition_flags(cond_row, bound_state: dict | None) -> list[str]:
    """条件1行のフラグ（reopened/broken/bound_done/bound_failed/recheck/unconfirmed）を導く。

    崩れ（broken）は、充足済みの条件が記録（decision/log/material）を束縛している場合だけ検査する
    （activity/askの束縛は、read-for-checkinが子activityをin_progressへ戻す
    副作用と地続きになり、正しく達成したgoalが閉じられなくなるため対象外とする）。
    open側の崩れ（束縛先が消えた）は型を問わない。束縛先activityのgoalがfailedで
    閉じたこと（bound_failed）は、崩れとは別物として扱う（崩れの範囲を広げない）。
    """
    flags = []
    if cond_row["state"] == "open" and cond_row["last_satisfied_at"] is not None:
        flags.append("reopened")

    broken = False
    if cond_row["state"] == "satisfied" and cond_row["bound_type"] in _RECORD_BOUND_TYPES:
        broken = bound_state is None or bound_state["state"] != "done"
    elif cond_row["state"] == "open" and cond_row["bound_type"] is not None:
        broken = bound_state is not None and bound_state["state"] == "gone"
    if broken:
        flags.append("broken")

    if cond_row["state"] == "open" and bound_state is not None and bound_state["state"] == "done":
        flags.append("bound_done")

    if cond_row["state"] == "open" and bound_state is not None and bound_state["state"] == "failed":
        flags.append("bound_failed")

    if cond_row["state"] == "open" and cond_row["is_recheck"]:
        flags.append("recheck")

    if cond_row["is_unconfirmed"]:
        flags.append("unconfirmed")

    return flags


def _load_conditions(conn: sqlite3.Connection, goal_id: int):
    """goalの全条件をid順で読む。フラグ用のis_recheckとis_unconfirmedをSQLで一緒に計算する。"""
    return conn.execute(
        f"""
        SELECT *,
               CASE WHEN state = 'open' AND actor IN ('human', 'external')
                        AND MAX(updated_at, COALESCE(checked_at, updated_at))
                            < datetime('now', '-' || ? || ' hours')
                    THEN 1 ELSE 0 END AS is_recheck,
               {UNCONFIRMED_WHERE} AS is_unconfirmed
        FROM goal_conditions gc
        WHERE goal_id = ?
        ORDER BY id
        """,
        (GOAL_RECHECK_HOURS, goal_id),
    ).fetchall()


def _enrich_conditions(condition_rows, bound_states: dict) -> list[dict]:
    """条件行に束縛先の状態とフラグを合流させ、扱いやすい辞書のリストにする。"""
    enriched = []
    for c in condition_rows:
        bound_state = bound_states.get((c["bound_type"], c["bound_id"])) if c["bound_type"] else None
        enriched.append(
            {
                "id": c["id"],
                "statement": c["statement"],
                "actor": c["actor"],
                "state": c["state"],
                "note": c["note"],
                "last_satisfied_at": c["last_satisfied_at"],
                "updated_at": c["updated_at"],
                "checked_at": c["checked_at"],
                "checked_by": c["checked_by"],
                "bound_type": c["bound_type"],
                "bound_id": c["bound_id"],
                "bound_state": bound_state,
                "flags": _condition_flags(c, bound_state),
                "check": _check_of(c),
            }
        )
    return enriched


def _check_of(c) -> dict | None:
    """条件の確かめ方と、最後に見て分かったこと（見た時刻はchecked_at）。"""
    if c["check_target"] is None:
        return None
    check = {"target": c["check_target"], "done": c["check_done"]}
    if c["check_seen"] is not None:
        check["seen"] = c["check_seen"]
    return check


def _bound_states_for_conditions(
    conn: sqlite3.Connection, condition_rows, *, exclude_goal_id: int | None
) -> dict:
    bound_specs = [(c["bound_type"], c["bound_id"]) for c in condition_rows if c["bound_type"] is not None]
    if not bound_specs:
        return {}
    return _fetch_bound_states(conn, bound_specs, exclude_goal_id=exclude_goal_id)


# ========================================
# 判定待ちの未決（open_questions）
# ========================================


def _open_questions_for_activities(conn: sqlite3.Connection, activity_ids: list[int]) -> list[dict]:
    """判定待ちのとき、閉じることになるactivityに紐づく未決を読む。

    未決は、それらのactivityをブロックしているstatus='open'のaskと、
    relationsのrelated（source_type='activity'の側がそれらのactivity、
    target_type='decision'）で結ばれたdecisionのうち、文頭が「[議論中]」で
    まだ結論から置き換えられていない（pending）ものである。
    """
    if not activity_ids:
        return []
    placeholders = ",".join("?" * len(activity_ids))
    items: list[dict] = []

    ask_rows = conn.execute(
        f"""
        SELECT DISTINCT a.id, a.question
        FROM asks a
        JOIN ask_blocks ab ON ab.ask_id = a.id
        WHERE ab.activity_id IN ({placeholders}) AND a.status = 'open'
        ORDER BY a.id
        """,
        activity_ids,
    ).fetchall()
    for r in ask_rows:
        items.append({"type": "ask", "id": r["id"], "title": r["question"]})

    decision_rows = conn.execute(
        f"""
        SELECT DISTINCT d.id, d.title, d.decision, d.retracted_at
        FROM decisions d
        JOIN relations r ON r.source_type = 'activity' AND r.target_type = 'decision'
                         AND r.target_id = d.id AND r.relation_type = 'related'
        WHERE r.source_id IN ({placeholders})
        ORDER BY d.id
        """,
        activity_ids,
    ).fetchall()
    for r in decision_rows:
        if not _is_open_question_decision(r):
            continue
        if r["retracted_at"] is not None:
            continue
        if _decision_is_done(conn, r["id"]):
            continue
        items.append({"type": "decision", "id": r["id"], "title": r["title"] or r["decision"]})

    for item in items:
        strip_entity_id_inplace(item)
    return items


# ========================================
# goal ブロックの組み立て（次の一手の選択規則1〜14）
# ========================================

_REMAINING_MAX = 3
_OTHER_ACTIVITIES_MAX = 3
_OPEN_QUESTIONS_MAX = 3
_ATTENTION_MAX = 3
_GOAL_BLOCK_BUDGET_CHARS = 800
# 受け箱から下げた問いの待ち（unanswered）に出す件数と、1件の文の長さ
_UNANSWERED_MAX = 3
_UNANSWERED_STATEMENT_LEN = 120

_CHILD_CATEGORY_LABELS = [
    ("achieved", "達成"),
    ("in_progress", "進行中"),
    ("failed_unhandled", "失敗未処理"),
    ("stalled", "停止"),
]

_UNDEFINED_NEXT = {
    "rule": 4,
    "what": (
        "終了条件が未定義。真偽の付く終了条件が言われている・推せるならset_goalで書く"
        "（追認は不要）。候補が複数で1つに定まらない、またはこの活動には終わりが"
        "あるはずだが何なのか推せないときはユーザーに聞き、定まれば書く。"
        "終わりの無い活動なら不要印を付ける。聞いても定まらない、または"
        "そもそも判断材料が無いときは何もしない"
    ),
    "actor": "claude",
}


def _activity_scope_next(pending_asks: dict | None) -> dict | None:
    """規則1（回答待ちのask）・規則2（振り分け待ちのask）。

    activityを指定した読み出しでだけ評価する。completedのactivityでは
    pending_asksが空になるので（`ask_service.get_pending_asks_with_conn`が
    completedを除外する）、自然に一致しない。
    """
    if pending_asks is None:
        return None
    answer = pending_asks.get("awaiting_answer") or []
    if answer:
        return {"rule": 1, "what": f"人間の回答待ち: {answer[0]['question']}", "actor": "human"}
    triage = pending_asks.get("awaiting_triage") or []
    if triage:
        return {"rule": 2, "what": f"resolve_ask(action=\"triage\")で振り分ける: {triage[0]['question']}", "actor": "claude"}
    return None


def _rule6_what(cond: dict) -> str:
    if cond["state"] == "satisfied":
        bound_state = cond["bound_state"] or {}
        reason = bound_state.get("reason")
        if reason == "replaced":
            succ = bound_state.get("successor_title") or "?"
            phrase = f"後継に置き換えられた（後継『{succ}』）"
        elif reason == "retracted":
            phrase = "撤回された"
        else:
            phrase = "崩れた"
        return (
            f"「{cond['statement']}」の束縛先が{phrase}。後継でも満たすなら束縛を張り替え、"
            "満たさなければopenに戻す"
        )
    return f"「{cond['statement']}」の束縛先が消えた。束縛を外すかwaivedにする"


def _rule_context(goal_row, conditions: list[dict], activity_scoped: bool) -> dict:
    """規則5〜16の各一致条件が参照する集合を、条件リストから1回だけ切り出す。"""
    open_conds = [c for c in conditions if c["state"] == "open"]
    return {
        "goal_row": goal_row,
        "activity_scoped": activity_scoped,
        "open": open_conds,
        "broken": [c for c in conditions if "broken" in c["flags"]],
        "unconfirmed": [c for c in conditions if "unconfirmed" in c["flags"]],
        "reopened_claude": [c for c in conditions if c["actor"] == "claude" and "reopened" in c["flags"]],
        "satisfied": [c for c in conditions if c["state"] == "satisfied"],
        "bound_done": [c for c in conditions if "bound_done" in c["flags"]],
        "bound_failed": [c for c in conditions if "bound_failed" in c["flags"]],
        "claude_open": [c for c in open_conds if c["actor"] == "claude"],
        "claude_total": [c for c in conditions if c["actor"] == "claude"],
        "recheck": [c for c in open_conds if "recheck" in c["flags"]],
        # 束縛先activityは閉じているのにそのgoalが未判定の条件。担い手を問わない
        # （human/external担い手でも、確かめるのはClaudeの仕事であるため規則11の
        # 対象に含める。actorをclaudeに絞ると、この状態が規則13/14に落ちて
        # 「手でsatisfiedにする」方向に流れてしまう）
        "bound_child_closed_unjudged": [
            c
            for c in open_conds
            if c["bound_type"] == "activity"
            and (c["bound_state"] or {}).get("state") == "pending"
            and (c["bound_state"] or {}).get("activity_status") == "completed"
        ],
    }


def _rule5_judged(ctx: dict) -> dict:
    goal_row = ctx["goal_row"]
    what = f"判定済み（{goal_row['verdict']}・{goal_row['judged_at']}）。"
    if ctx["activity_scoped"]:
        what += "このactivityがcompletedでなく残作業が無ければ、update_activity(status=completed)で閉じ直す。"
    what += "判定が誤りならupdate_goal(reopen_reason=...)で差し戻す。別の終わりを目指すなら新しいactivityを起票する"
    return {"rule": 5, "what": what, "actor": "claude"}


def _rule6_broken(ctx: dict) -> dict:
    chosen = sorted(
        ctx["broken"], key=lambda c: (c["last_satisfied_at"] is None, c["last_satisfied_at"] or "", c["id"])
    )[0]
    return {"rule": 6, "what": _rule6_what(chosen), "actor": "claude", "condition_id_raw": chosen["id"]}


def _truncate_note(text: str, limit: int = 30) -> str:
    """judge_noteの先頭を短く切って表示用にする。judge_goalはverdict='failed'のとき
    noteを非空文字列（空白のみも不可）に強制する（アプリ側検証とgoalsテーブルの
    CHECK制約の両方）ので、textは常に非空である前提で扱う。
    """
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _rule15_bound_failed(ctx: dict) -> dict:
    """規則15（失敗した子の手当て）。番号は規則5〜14を詰め直さず新規に振る一方、
    評価の順番は規則6（崩れの手当て）の直後・規則7（差し戻し）の前に置く。
    """
    chosen = sorted(ctx["bound_failed"], key=lambda c: c["id"])[0]
    bound_state = chosen["bound_state"] or {}
    child_title = bound_state.get("title") or "?"
    reason = _truncate_note(bound_state["judge_note"])
    what = (
        f"子『{child_title}』のgoalが失敗で閉じた（{reason}）。"
        "やり直しの子を起票してeditで束縛を張り替えるか、理由を書いてwaivedにする"
    )
    return {"rule": 15, "what": what, "actor": "claude", "condition_id_raw": chosen["id"]}


def _rule7_reopened(ctx: dict) -> dict:
    chosen = sorted(ctx["reopened_claude"], key=lambda c: (c["last_satisfied_at"] or "", c["id"]))[0]
    return {"rule": 7, "what": chosen["statement"], "actor": "claude", "condition_id_raw": chosen["id"]}


def _rule8_achieved_ready(ctx: dict) -> dict:
    what = (
        f"全条件が終端し、充足は{len(ctx['satisfied'])}件。judge_goal(achieved)で閉じる。"
        "judge_noteに何をもって達成としたかを1文で書いてよい。閉じるactivityに未決"
        "（open_questions）が残っていれば、先に畳むかユーザーに1ターン聞く"
    )
    return {"rule": 8, "what": what, "actor": "claude"}


def _rule9_nothing_satisfied(ctx: dict) -> dict:
    what = (
        "1件も充足せずに全条件が終端した。judge_goal(failed, 理由)で閉じるか、条件を足す。"
        "閉じるactivityに未決（open_questions）が残っていれば、先に畳むかユーザーに1ターン聞く"
    )
    return {"rule": 9, "what": what, "actor": "claude"}


def _rule10_bound_done(ctx: dict) -> dict:
    chosen = sorted(ctx["bound_done"], key=lambda c: c["id"])[0]
    bound_state = chosen["bound_state"] or {}
    if bound_state.get("via") == "goal":
        what = f"「{chosen['statement']}」の束縛先は子のgoalが達成で閉じた。確かめてsatisfiedに書く"
    elif chosen["bound_type"] == "ask" and bound_state.get("ask_status") == "answered":
        # 回答済みで振り分け前の ask は、振り分けると条件も一緒に閉じる（update_goal で閉じ直さない）
        what = f"「{chosen['statement']}」の束縛先のaskは回答済み。resolve_ask(action=\"triage\")で振り分けると条件も閉じる"
    else:
        what = f"「{chosen['statement']}」の束縛先は済んでいる。確かめてsatisfiedに書く"
    return {
        "rule": 10,
        "what": what,
        "actor": "claude",
        "condition_id_raw": chosen["id"],
    }


def _rule11_claude_turn(ctx: dict) -> dict:
    """規則11（claudeの手番）。束縛先activityが閉じているのにそのgoalが未判定の
    条件（bound_child_closed_unjudged）は、担い手の実際のactorに関わらずここで
    拾う。確かめるのがClaudeの仕事であることに変わりはないため、返すactorは
    常に'claude'で固定する（下のreturn文と同じ）。この状態は放置するほど
    「判定せずに閉じた子」が積み上がるため、idの大小に関わらず、単なる
    claude担当の未束縛条件（claude_open）より優先して選ぶ。
    """
    chosen_pool = ctx["bound_child_closed_unjudged"] or ctx["claude_open"]
    chosen = sorted(chosen_pool, key=lambda c: c["id"])[0]
    what = chosen["statement"]
    bound_state = chosen["bound_state"]
    if chosen["bound_type"] == "activity" and bound_state and bound_state.get("title"):
        title = bound_state["title"]
        if bound_state.get("state") == "pending" and bound_state.get("activity_status") == "completed":
            # 束縛先activityは閉じているが、そのgoalが未判定（差し戻し後の再判定待ちを
            # 含む）。「進める」ではなく、子のgoalを読んで判定することを指す
            what = f"子『{title}』のgoalを判定する（get_goalで子を読んでjudge_goal）"
        else:
            what = f"activity『{title}』を進める"
    return {"rule": 11, "what": what, "actor": "claude", "condition_id_raw": chosen["id"]}


def _rule16_unconfirmed(ctx: dict) -> dict:
    """規則16（済みとした待ちを、見て確かめるか人の答えに結ぶ）。Claudeの仕事なので人の番にはしない。"""
    chosen = ctx["unconfirmed"][0]
    todo = f"未確認。{CHECK_HOW_TO_FIX}" if chosen["check"] else f"人の答え未確認。{UNCONFIRMED_HOW_TO_FIX}"
    return {
        "rule": 16,
        "what": f"「{chosen['statement']}」は{todo}",
        "actor": "claude",
        "condition_id_raw": chosen["id"],
    }


def _rule12_no_stop_line(ctx: dict) -> dict:
    return {
        "rule": 12,
        "what": "停止線が書かれていない。Claudeが自力で到達できる条件を1本書く",
        "actor": "claude",
    }


def _rule13_recheck(ctx: dict) -> dict:
    chosen = sorted(ctx["recheck"], key=lambda c: c["id"])[0]
    what = (
        f"「{chosen['statement']}」は最後の確認から時間が経っている。確かめ、"
        "済んでいればsatisfiedに書いて事実をmaterialかlogに残す。未決着なら確認済み"
        "（state=open）を記録して待つ"
    )
    if chosen["check"]:
        what = (
            f"「{chosen['statement']}」は最後の確認から時間が経っている。{chosen['check']['target']} を見て、"
            f"済んだ印（{chosen['check']['done']}）があればsatisfiedに、無ければchecked=trueに、見たものをseenで付けて書く"
        )
    return {"rule": 13, "what": what, "actor": "claude", "condition_id_raw": chosen["id"]}


def _rule14_waiting(ctx: dict) -> dict:
    chosen = sorted(ctx["open"], key=lambda c: c["id"])[0]
    return {"rule": 14, "what": f"待ち: {chosen['statement']}", "actor": chosen["actor"], "condition_id_raw": chosen["id"]}


# 規則5〜14と規則15・16。上から順に評価し、最初に一致した1件だけを返す。各行は
# (規則番号, 一致条件, 返すものの組み立て) の3つ組で、規則の追加・並べ替えは
# ここに1行足すか動かすだけでよい。規則15（失敗した子の手当て）は既存の
# 規則5〜14を詰め直さずに追加したため番号は末尾だが、評価の順番は規則6の
# 直後・規則7の前に置く（子の崩れの手当てが先、差し戻しの手当てが次）。規則16
# （済みと確かめられていない）も同じく番号は末尾で、Claudeの手番（規則11）の次に置く。
_GOAL_SCOPE_RULES: list[tuple[int, Callable[[dict], bool], Callable[[dict], dict]]] = [
    (5, lambda ctx: ctx["goal_row"]["closed"] == 1, _rule5_judged),
    (6, lambda ctx: bool(ctx["broken"]), _rule6_broken),
    (15, lambda ctx: bool(ctx["bound_failed"]), _rule15_bound_failed),
    (7, lambda ctx: bool(ctx["reopened_claude"]), _rule7_reopened),
    (8, lambda ctx: not ctx["open"] and bool(ctx["satisfied"]) and not ctx["unconfirmed"], _rule8_achieved_ready),
    (9, lambda ctx: not ctx["open"] and not ctx["satisfied"], _rule9_nothing_satisfied),
    (10, lambda ctx: bool(ctx["bound_done"]), _rule10_bound_done),
    (11, lambda ctx: bool(ctx["claude_open"]) or bool(ctx["bound_child_closed_unjudged"]), _rule11_claude_turn),
    (16, lambda ctx: bool(ctx["unconfirmed"]), _rule16_unconfirmed),
    (12, lambda ctx: not ctx["claude_total"], _rule12_no_stop_line),
    (13, lambda ctx: bool(ctx["recheck"]), _rule13_recheck),
    (14, lambda ctx: True, _rule14_waiting),
]


def _select_next_goal_scope(goal_row, conditions: list[dict], *, activity_scoped: bool) -> dict:
    """規則5〜14と規則15・16（図2）。goal_id/handleで指した読み出しはこの入口から評価し、
    activity_idで指した読み出しは規則1〜4が一致しなかったときにこの入口へ進む。
    """
    ctx = _rule_context(goal_row, conditions, activity_scoped)
    for _rule_number, predicate, build in _GOAL_SCOPE_RULES:
        if predicate(ctx):
            return build(ctx)
    raise AssertionError("規則14が常にTrueを返すため、ここには到達しない")


def _bound_display(bound_type: str, bound_state: dict | None) -> str | None:
    """goalブロック表示用の束縛先1行 `"<型>『<タイトル>』: <済/未/失敗/崩れの理由>"` を作る。"""
    if bound_state is None:
        return None
    title = bound_state.get("title") or "?"
    state = bound_state["state"]
    if state == "done":
        return f"{bound_type}『{title}』: 済"
    if state == "pending":
        return f"{bound_type}『{title}』: 未"
    if state == "failed":
        judge_note = _truncate_note(bound_state["judge_note"])
        return f"{bound_type}『{title}』: 失敗（判定: {judge_note}）"
    reason = bound_state.get("reason")
    if reason == "replaced":
        succ = bound_state.get("successor_title") or "?"
        return f"{bound_type}『{title}』: 置き換え済み（後継『{succ}』）"
    if reason == "retracted":
        return f"{bound_type}『{title}』: 撤回済み"
    if reason == "withdrawn":
        return f"{bound_type}『{title}』: 取り下げ済み"
    return f"{bound_type}『{title}』: 崩れ（束縛先が消えた）"


def _fetch_child_liveness(conn: sqlite3.Connection, activity_ids: list[int]) -> dict[int, dict]:
    """「止まっている」判定に使う情報を、活動idごとに1本の問い合わせでまとめて読む。

    open askの有無（あればその問い文の先頭）と、max(updated_at, last_heartbeat_at)
    からの経過分を返す。決定事項「orchのcheck-inに要対応の子を畳まず出す」の
    「止まっている」の判定条件1・2に対応する（条件3の判定せず完了はactivities.status
    だけで読めるためここには含めない）。
    """
    if not activity_ids:
        return {}
    placeholders = ",".join("?" * len(activity_ids))
    rows = conn.execute(
        f"""
        SELECT a.id AS id, a.status AS status,
               CAST(
                   (julianday('now') - julianday(MAX(a.updated_at, COALESCE(a.last_heartbeat_at, ''))))
                   * 24 * 60 AS INTEGER
               ) AS minutes_since,
               (
                   SELECT ak.question FROM ask_blocks ab
                   JOIN asks ak ON ak.id = ab.ask_id
                   WHERE ab.activity_id = a.id AND ak.status = 'open'
                   ORDER BY ak.id LIMIT 1
               ) AS open_ask_question
        FROM activities a
        WHERE a.id IN ({placeholders})
        """,
        activity_ids,
    ).fetchall()
    return {r["id"]: dict(r) for r in rows}


def _stalled_hint(liveness: dict | None) -> str | None:
    """「止まっている」根拠のhintを返す。止まっていなければNone。

    優先順位は、人間の判断待ち（open ask）、判定せず完了、heartbeat途切れの順。
    どれにも当たらなければ止まっていない。snoozed/shelvedはheartbeatが
    途切れていても「止まっている」扱いにしない（寝かせている最中で当然の
    無音期間であり、overview_serviceのbacklog判定と同じ扱いに揃える）。
    """
    if liveness is None:
        return None
    if liveness["open_ask_question"] is not None:
        return f"ask待ち『{_truncate_note(strip_auto_head(liveness['open_ask_question']))}』"
    if liveness["status"] == "completed":
        return "判定せず完了"
    if liveness["status"] in ("snoozed", "shelved"):
        return None
    minutes_since = liveness["minutes_since"]
    if minutes_since is not None and minutes_since > HEARTBEAT_TIMEOUT_MINUTES:
        return f"最終活動{minutes_since}分前"
    return None


def _classify_activity_bound(cond: dict, liveness: dict | None) -> str:
    """activity束縛の条件1件を、achieved/in_progress/failed_unhandled/stalledの
    いずれかに分類する（goalブロックのchildren・attentionが共有する分類）。

    束縛先activityのgoalが未判定（gone=活動そのものが消えた場合を含む）で、かつ
    _stalled_hintの判定条件に当たらなければin_progressとする。
    """
    if cond["state"] in ("satisfied", "waived"):
        return "achieved"
    bound_state = cond["bound_state"] or {}
    bs_state = bound_state.get("state")
    if bs_state == "failed":
        return "failed_unhandled"
    if bs_state == "done":
        return "achieved"
    if _stalled_hint(liveness) is not None:
        return "stalled"
    return "in_progress"


def _children_summary(categories: list[str]) -> str:
    """activity束縛の条件の内訳を1行の文字列にする（0件のカテゴリは省く）。"""
    counts = {key: 0 for key, _ in _CHILD_CATEGORY_LABELS}
    for category in categories:
        counts[category] += 1
    parts = [f"{label}{counts[key]}" for key, label in _CHILD_CATEGORY_LABELS if counts[key] > 0]
    return f"子{len(categories)}: " + "・".join(parts)


def _build_attention(
    activity_bound: list[dict], liveness_map: dict[int, dict]
) -> tuple[list[dict], int]:
    """手を打つべき子（失敗して未処理・止まっている）を最大_ATTENTION_MAX件返す。

    Returns: (表示するattention項目のリスト, 表示しきれなかった件数)
    """
    items = []
    for cond in activity_bound:
        if cond["state"] != "open":
            continue
        bound_state = cond["bound_state"] or {}
        title = _truncate_note(bound_state.get("title") or "?", limit=40)
        if bound_state.get("state") == "failed":
            items.append(
                {
                    "condition_id_raw": cond["id"],
                    "title": title,
                    "mark": "失敗",
                    "hint": _truncate_note(bound_state["judge_note"]),
                }
            )
            continue
        liveness = liveness_map.get(cond["bound_id"])
        hint = _stalled_hint(liveness)
        if hint is not None:
            items.append(
                {"condition_id_raw": cond["id"], "title": title, "mark": "止まっている", "hint": hint}
            )
    items.sort(key=lambda item: item["condition_id_raw"])
    shown = items[:_ATTENTION_MAX]
    return shown, len(items) - len(shown)


def _condition_entry(cond: dict, *, terminal: bool = False) -> dict:
    """remaining用は{id, statement, actor, state, flags, bound}、terminal用は
    {id, statement, state, note, bound}を返す（actor/flagsはremaining専用）。
    """
    entry: dict = {"id": cond["id"], "statement": cond["statement"]}
    if not terminal:
        entry["actor"] = cond["actor"]
    entry["state"] = cond["state"]
    if not terminal and cond["flags"]:
        entry["flags"] = cond["flags"]
    if terminal and cond["note"] is not None:
        entry["note"] = cond["note"]
    if cond["bound_type"] is not None:
        bound_disp = _bound_display(cond["bound_type"], cond["bound_state"])
        if bound_disp:
            entry["bound"] = bound_disp
    strip_entity_id_inplace(entry)
    return entry


def _activity_ref(row) -> dict:
    d = {"id": row["id"], "title": row["title"], "status": row["status"]}
    strip_entity_id_inplace(d)
    return d


def _approx_chars(block: dict) -> int:
    return len(json.dumps(block, ensure_ascii=False))


def _fold_to_budget(block: dict) -> None:
    """goalブロックが目安の800字を超えそうなとき、other_activities→remaining→
    terminalの順に、リストを件数の表示へ畳む（in-place）。statementと条件文は
    ここでは一切削らない（畳むのはリストの掲載件数だけ）。
    """
    if _approx_chars(block) <= _GOAL_BLOCK_BUDGET_CHARS:
        return
    for key in ("other_activities", "remaining", "terminal"):
        value = block.get(key)
        if isinstance(value, list):
            block[key] = f"{len(value)}件"
            if key == "remaining":
                block.pop("others", None)
            if _approx_chars(block) <= _GOAL_BLOCK_BUDGET_CHARS:
                return


def _goal_core_fields(goal_row, conditions: list[dict], next_info: dict) -> tuple[dict, str]:
    """goalブロック・get_goalの両方が共有する核（label・progress・claude内訳・
    last_verdict）を組み立てる。
    """
    open_conds = [c for c in conditions if c["state"] == "open"]
    broken_conds = [c for c in conditions if "broken" in c["flags"]]
    unconfirmed_conds = [c for c in conditions if "unconfirmed" in c["flags"]]
    terminal_conds = [
        c for c in conditions if c["state"] in ("satisfied", "waived") and "unconfirmed" not in c["flags"]
    ]
    claude_conds = [c for c in conditions if c["actor"] == "claude"]
    claude_terminal = [c for c in claude_conds if c["state"] in ("satisfied", "waived")]
    ready = not open_conds and not broken_conds and not unconfirmed_conds
    label = "closed" if goal_row["closed"] == 1 else ("judge_ready" if ready else "active")

    block: dict = {
        "goal_id": goal_row["id"],
        "handle": goal_row["handle"],
        "statement": goal_row["statement"],
        "label": label,
        "progress": f"{len(terminal_conds)}/{len(conditions)}",
        "claude": f"claude条件 {len(claude_conds)}件中{len(claude_terminal)}件終端",
        "next": next_info,
    }
    strip_entity_id_inplace(block, "goal_id")
    if goal_row["judged_at"] is not None:
        block["last_verdict"] = {
            "verdict": goal_row["verdict"],
            "judged_by": goal_row["judged_by"],
            "judged_at": goal_row["judged_at"],
            "judge_note": goal_row["judge_note"],
        }
    return block, label


def _linked_activity_rows(conn: sqlite3.Connection, goal_id: int):
    return conn.execute(
        """
        SELECT a.id, a.title, a.status
        FROM activities a
        JOIN goal_activities ga ON ga.activity_id = a.id
        WHERE ga.goal_id = ?
        ORDER BY a.id
        """,
        (goal_id,),
    ).fetchall()


def _attach_children_attention(conn: sqlite3.Connection, block: dict, conditions: list[dict]) -> None:
    """goalブロックに、activity束縛の内訳（children）と要対応の子（attention）を足す（in-place）。

    check_in・get_goal・set_goal・update_goal・judge_goalの応答すべてに同じ形で出す
    （決定事項「orchのcheck-inに要対応の子を畳まず出す」）。activity束縛の条件が
    1件も無ければ何も足さない。
    """
    activity_bound = [c for c in conditions if c["bound_type"] == "activity"]
    if not activity_bound:
        return
    pending_ids = sorted(
        {
            c["bound_id"]
            for c in activity_bound
            if c["state"] == "open" and (c["bound_state"] or {}).get("state") == "pending"
        }
    )
    liveness_map = _fetch_child_liveness(conn, pending_ids)
    categories = [_classify_activity_bound(c, liveness_map.get(c["bound_id"])) for c in activity_bound]
    block["children"] = _children_summary(categories)
    attention_shown, attention_overflow = _build_attention(activity_bound, liveness_map)
    if attention_shown:
        block["attention"] = attention_shown
        if attention_overflow > 0:
            block["attention_more"] = f"他 {attention_overflow} 件"


def _assemble_goal_block(
    conn: sqlite3.Connection,
    goal_row,
    conditions: list[dict],
    next_info: dict,
    linked_rows,
    *,
    exclude_activity_id: int | None = None,
) -> dict:
    """check_in・set_goal・update_goal・judge_goal・goal_hintが共有するgoalブロックを
    組み立てる（remaining/terminal/other_activities/open_questionsの畳み込みを含む）。
    """
    block, label = _goal_core_fields(goal_row, conditions, next_info)

    remaining_pool = [
        c for c in conditions if c["state"] == "open" or "broken" in c["flags"] or "unconfirmed" in c["flags"]
    ]
    next_cid = next_info.get("condition_id_raw")
    remaining_sorted = sorted(
        remaining_pool,
        key=lambda c: (0 if c["id"] == next_cid else 1, 0 if "broken" in c["flags"] else 1, c["id"]),
    )
    if remaining_sorted:
        shown = remaining_sorted[:_REMAINING_MAX]
        block["remaining"] = [_condition_entry(c) for c in shown]
        overflow = len(remaining_sorted) - len(shown)
        if overflow > 0:
            block["others"] = f"他 {overflow} 件"

    if len(linked_rows) > 1:
        others_rows = [r for r in linked_rows if r["id"] != exclude_activity_id]
        if others_rows:
            block["other_activities"] = [_activity_ref(r) for r in others_rows[:_OTHER_ACTIVITIES_MAX]]

    if label == "judge_ready":
        block["terminal"] = [_condition_entry(c, terminal=True) for c in conditions]
        closing_ids = [r["id"] for r in linked_rows if r["status"] != "completed"]
        open_qs = _open_questions_for_activities(conn, closing_ids)
        if open_qs:
            shown_oq = open_qs[:_OPEN_QUESTIONS_MAX]
            block["open_questions"] = shown_oq
            more = len(open_qs) - len(shown_oq)
            if more > 0:
                block["open_questions_more"] = more

    _attach_children_attention(conn, block, conditions)

    # children・attentionは、goalブロックが目安の800字を超えても畳まない
    # （決定事項「orchのcheck-inに要対応の子を畳まず出す」）。_fold_to_budgetの
    # 畳み対象（other_activities・remaining・terminal）には含めない。
    _fold_to_budget(block)
    _attach_unanswered(block, conditions)
    return block


def _attach_unanswered(block: dict, conditions: list[dict]) -> None:
    """問いを受け箱から下げて残った待ちのうち、条件の一覧に出ていないものを足す（in-place）。

    文が長いと畳み（_fold_to_budget）で件数表示になり、答えていない問いが次の作業開始で
    目に入らなくなるため、畳んだ後に短くした文で出す。
    """
    shown = block.get("remaining")
    shown_ids = {e.get("id_raw") for e in shown} if isinstance(shown, list) else set()
    hidden = [
        c for c in conditions
        if c["actor"] == "human" and c["state"] == "open" and c["bound_type"] is None
        and ask_service.LINKED_CONDITION_NOTE in (c["note"] or "") and c["id"] not in shown_ids
    ]
    if not hidden:
        return
    block["unanswered"] = [
        {"id_raw": c["id"], "statement": _truncate_note(strip_auto_head(c["statement"]), _UNANSWERED_STATEMENT_LEN)}
        for c in hidden[:_UNANSWERED_MAX]
    ]
    if len(hidden) > _UNANSWERED_MAX:
        block["unanswered_more"] = len(hidden) - _UNANSWERED_MAX


def build_goal_block_for_activity(conn: sqlite3.Connection, activity_id: int) -> dict:
    """activity_idを指定した読み出し（check_in・set_goalの応答・update_activityの
    goal_hint）向けのgoalブロックを組み立てる。規則1〜4を含めて評価する。
    """
    pending_asks = ask_service.get_pending_asks_with_conn(conn, activity_id)
    scope_next = _activity_scope_next(pending_asks)
    link_row = conn.execute("SELECT * FROM goal_activities WHERE activity_id = ?", (activity_id,)).fetchone()

    if link_row is None:
        return {"label": "undefined", "next": scope_next or _UNDEFINED_NEXT}
    if link_row["goal_id"] is None:
        result: dict = {"label": "not_needed", "reason": link_row["waiver_reason"]}
        if scope_next is not None:
            result["next"] = scope_next
        return result

    goal_id = link_row["goal_id"]
    goal_row = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
    condition_rows = _load_conditions(conn, goal_id)
    bound_states = _bound_states_for_conditions(conn, condition_rows, exclude_goal_id=goal_id)
    enriched = _enrich_conditions(condition_rows, bound_states)
    next_info = scope_next or _select_next_goal_scope(goal_row, enriched, activity_scoped=True)
    linked_rows = _linked_activity_rows(conn, goal_id)
    block = _assemble_goal_block(conn, goal_row, enriched, next_info, linked_rows, exclude_activity_id=activity_id)
    # 畳み（_fold_to_budget）の後に足す。条件の一覧が件数表示に畳まれても、後の記録は残す。
    _attach_later_records(conn, block, enriched)
    return block


def _human_waits(conditions: list[dict]) -> list[int]:
    return [c["id"] for c in conditions if c["actor"] == "human" and c["state"] == "open"]


def _attach_later_records(conn: sqlite3.Connection, block: dict, conditions: list[dict]) -> None:
    """人担当のopen条件に、待ち始めより後の別の記録があれば、goalブロックに足す（in-place）。"""
    found = wait_evidence_service.later_records_for_conditions(conn, _human_waits(conditions))
    if not found:
        return
    block["later_records"] = [
        {"condition_id_raw": cid, "records": found[cid]} for cid in sorted(found)
    ]
    block["later_records_hint"] = wait_evidence_service.HINT


def build_goal_block_by_goal_id(conn: sqlite3.Connection, goal_id: int) -> dict | None:
    """goal_idで指した読み出し（update_goal・judge_goalの応答）向けのgoalブロックを
    組み立てる。規則5〜14だけを評価する（activity単位の規則1〜4は評価しない）。
    """
    goal_row = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
    if goal_row is None:
        return None
    condition_rows = _load_conditions(conn, goal_id)
    bound_states = _bound_states_for_conditions(conn, condition_rows, exclude_goal_id=goal_id)
    enriched = _enrich_conditions(condition_rows, bound_states)
    next_info = _select_next_goal_scope(goal_row, enriched, activity_scoped=False)
    linked_rows = _linked_activity_rows(conn, goal_id)
    return _assemble_goal_block(conn, goal_row, enriched, next_info, linked_rows)


def build_goal_hint(conn: sqlite3.Connection, activity_id: int) -> dict | None:
    """update_activityでcompletedにした直後、紐づくgoalが未判定なら添えるgoal_hintを
    組み立てる。completedの書き込みをコミットした後の接続で呼ぶ想定である。

    紐づくgoalが無い、または既に判定済みならNoneを返す（goal_hintを付けない）。
    """
    link_row = conn.execute("SELECT * FROM goal_activities WHERE activity_id = ?", (activity_id,)).fetchone()
    if link_row is None or link_row["goal_id"] is None:
        return None
    goal_id = link_row["goal_id"]
    goal_row = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
    if goal_row is None or goal_row["closed"] == 1:
        return None

    condition_rows = _load_conditions(conn, goal_id)
    bound_states = _bound_states_for_conditions(conn, condition_rows, exclude_goal_id=goal_id)
    enriched = _enrich_conditions(condition_rows, bound_states)
    next_info = _select_next_goal_scope(goal_row, enriched, activity_scoped=False)

    open_conds = [c for c in enriched if c["state"] == "open"]
    needs_repair = [c for c in enriched if "broken" in c["flags"] or "unconfirmed" in c["flags"]]
    label = "judge_ready" if not open_conds and not needs_repair else "active"

    linked_rows = _linked_activity_rows(conn, goal_id)
    open_activities_left = sum(1 for r in linked_rows if r["status"] != "completed")

    hint: dict = {
        "goal_id": goal_id,
        "handle": goal_row["handle"],
        "label": label,
        "next": next_info,
        "open_activities_left": open_activities_left,
    }
    strip_entity_id_inplace(hint, "goal_id")

    if label == "judge_ready":
        closing_ids = [r["id"] for r in linked_rows if r["status"] != "completed"]
        open_qs = _open_questions_for_activities(conn, closing_ids)
        if open_qs:
            hint["open_questions"] = open_qs[:_OPEN_QUESTIONS_MAX]

    if open_activities_left == 0:
        hint["warning"] = "goalが未判定のまま、紐づくactivityがすべて閉じた。条件を確かめてjudge_goalを呼ぶ"

    return hint


# ========================================
# get_goal
# ========================================


def _full_condition_entry(c: dict) -> dict:
    entry: dict = {
        "id": c["id"],
        "statement": c["statement"],
        "actor": c["actor"],
        "state": c["state"],
        "flags": c["flags"],
        "note": c["note"],
        "last_satisfied_at": c["last_satisfied_at"],
        "updated_at": c["updated_at"],
        "checked_at": c["checked_at"],
        "checked_by": c["checked_by"],
        "bound": None,
    }
    if c["check"] is not None:
        entry["check"] = c["check"]
    if c["bound_type"] is not None:
        bs = c["bound_state"] or {}
        bound: dict = {"type": c["bound_type"], "id": c["bound_id"], "title": bs.get("title"), "state": bs.get("state")}
        if bs.get("successor_title") is not None:
            bound["successor_title"] = bs["successor_title"]
        strip_entity_id_inplace(bound)
        entry["bound"] = bound
    strip_entity_id_inplace(entry)
    return entry


def _topic_ids_for_activities(conn: sqlite3.Connection, activity_ids: list[int]) -> list[int]:
    """複数activityが直接属するtopicのidを重複除去して返す(親帰属のbelongs_toのみ、逆引きは含まない)。"""
    if not activity_ids:
        return []
    placeholders = ",".join("?" * len(activity_ids))
    rows = conn.execute(
        f"""
        SELECT DISTINCT target_id FROM relations
        WHERE source_type = 'activity' AND source_id IN ({placeholders})
          AND target_type = 'topic' AND relation_type = 'belongs_to'
        """,
        tuple(activity_ids),
    ).fetchall()
    return [r["target_id"] for r in rows]


def _log_count_since(conn: sqlite3.Connection, topic_ids: list[int], since: str) -> int:
    """指定topic群へ、指定時刻以降に付いた(取り消されていない)ログの件数を返す。"""
    if not topic_ids:
        return 0
    placeholders = ",".join("?" * len(topic_ids))
    row = conn.execute(
        f"""
        SELECT COUNT(*) AS c
        FROM discussion_logs d
        JOIN relations r ON r.source_type = 'log' AND r.source_id = d.id
                         AND r.target_type = 'topic' AND r.relation_type = 'belongs_to'
                         AND r.target_id IN ({placeholders})
        WHERE d.retracted_at IS NULL AND d.created_at >= ?
        """,
        (*topic_ids, since),
    ).fetchone()
    return row["c"]


def _linked_activities_payload(conn: sqlite3.Connection, goal_id: int) -> list[dict]:
    rows = conn.execute(
        """
        SELECT a.id, a.title, a.status, a.closed_by
        FROM activities a
        JOIN goal_activities ga ON ga.activity_id = a.id
        WHERE ga.goal_id = ?
        ORDER BY a.id
        """,
        (goal_id,),
    ).fetchall()
    result = []
    for r in rows:
        d = {"id": r["id"], "title": r["title"], "status": r["status"], "closed_by": r["closed_by"]}
        strip_entity_id_inplace(d)
        result.append(d)
    return result


def get_goal(
    goal_id: int | None = None,
    activity_id: int | None = None,
    handle: str | None = None,
) -> dict:
    """1つのgoalの全条件（充足済みを含む）とid、紐づくactivityを読む（読み取り専用）。

    goal_id・activity_id・handleのちょうど1つを指定する。activity_idを指定して
    goalが無い場合は、未定義ならlabel=undefinedとnext、不要ならlabel=not_needed
    とreason（規則1・2が一致したときはnextも）を返す。

    goalが見つかった場合、logs_since_created（{count, since}）を常に添える。
    countは、このgoalに紐づく全activityが直接属するtopicへ、goalのcreated_at
    以降に付いた（取り消されていない）ログの件数。委譲先が記録したかどうかを、
    受け取る側が自己申告に頼らず確かめるための事実。
    """
    specified = [v for v in (goal_id, activity_id, handle) if v is not None]
    if len(specified) != 1:
        return _validation_error("exactly one of goal_id, activity_id, handle must be given")
    if goal_id is not None and (not isinstance(goal_id, int) or isinstance(goal_id, bool)):
        return _validation_error("goal_id must be an integer")
    if activity_id is not None and (not isinstance(activity_id, int) or isinstance(activity_id, bool)):
        return _validation_error("activity_id must be an integer")
    if handle is not None and not isinstance(handle, str):
        return _validation_error("handle must be a string")

    conn = get_connection()
    try:
        activity_scope_id = None
        resolved_goal_id: int
        pending_asks = None

        if activity_id is not None:
            if conn.execute("SELECT 1 FROM activities WHERE id = ?", (activity_id,)).fetchone() is None:
                return _not_found(f"activity {activity_id} not found")
            link_row = conn.execute(
                "SELECT * FROM goal_activities WHERE activity_id = ?", (activity_id,)
            ).fetchone()
            pending_asks = ask_service.get_pending_asks_with_conn(conn, activity_id)
            scope_next = _activity_scope_next(pending_asks)
            if link_row is None:
                return {"label": "undefined", "next": scope_next or _UNDEFINED_NEXT}
            if link_row["goal_id"] is None:
                result: dict = {"label": "not_needed", "reason": link_row["waiver_reason"]}
                if scope_next is not None:
                    result["next"] = scope_next
                return result
            resolved_goal_id = link_row["goal_id"]
            activity_scope_id = activity_id
        elif handle is not None:
            row = conn.execute("SELECT id FROM goals WHERE handle = ?", (handle,)).fetchone()
            if row is None:
                return _not_found(f"goal with handle {handle!r} not found")
            resolved_goal_id = row["id"]
        else:
            if conn.execute("SELECT 1 FROM goals WHERE id = ?", (goal_id,)).fetchone() is None:
                return _not_found(f"goal {goal_id} not found")
            # 冒頭の検証で activity_id / handle / goal_id のちょうど1つの指定を保証済みのため、この分岐では goal_id は None でない
            resolved_goal_id = cast(int, goal_id)

        goal_row = conn.execute("SELECT * FROM goals WHERE id = ?", (resolved_goal_id,)).fetchone()
        if goal_row is None:
            return _not_found(f"goal {resolved_goal_id} not found")

        condition_rows = _load_conditions(conn, resolved_goal_id)
        bound_states = _bound_states_for_conditions(conn, condition_rows, exclude_goal_id=resolved_goal_id)
        enriched = _enrich_conditions(condition_rows, bound_states)

        scope_next = _activity_scope_next(pending_asks) if pending_asks is not None else None
        next_info = scope_next or _select_next_goal_scope(
            goal_row, enriched, activity_scoped=(activity_scope_id is not None)
        )

        block, label = _goal_core_fields(goal_row, enriched, next_info)
        block["conditions"] = [_full_condition_entry(c) for c in enriched]
        if goal_row["closed"] == 0:
            later = wait_evidence_service.later_records_for_conditions(conn, _human_waits(enriched))
            for entry in block["conditions"]:
                if entry["id_raw"] in later:
                    entry["later_records"] = later[entry["id_raw"]]
            if later:
                block["later_records_hint"] = wait_evidence_service.HINT
        block["activities"] = _linked_activities_payload(conn, resolved_goal_id)
        _attach_children_attention(conn, block, enriched)

        topic_ids = _topic_ids_for_activities(conn, [a["id_raw"] for a in block["activities"]])
        block["logs_since_created"] = {
            "count": _log_count_since(conn, topic_ids, goal_row["created_at"]),
            "since": goal_row["created_at"],
        }

        if label == "judge_ready":
            closing_ids = [a["id_raw"] for a in block["activities"] if a["status"] != "completed"]
            open_qs = _open_questions_for_activities(conn, closing_ids)
            if open_qs:
                shown_oq = open_qs[:_OPEN_QUESTIONS_MAX]
                block["open_questions"] = shown_oq
                more = len(open_qs) - len(shown_oq)
                if more > 0:
                    block["open_questions_more"] = more
        return block
    except sqlite3.Error as e:
        return _database_error(str(e))
    finally:
        conn.close()
