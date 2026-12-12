"""goal条件（待ち）を、答えになった記録でその場で閉じる処理（add_logs / add_decisions の resolves）。

閉じた条件の束縛（bound）を新しい記録に向ける。束縛は条件が指す記録の唯一の
ポインタで、済/崩れは読み出し時に束縛先の生死から導出する（goal_service）。
goal_service は ask_service 経由で decision_service を import するため、
decision_service・discussion_log_service から goal_service を import すると循環する。
そこで src.db 以外にトップレベルで依存しない小さなモジュールに切り出している。
"""
from __future__ import annotations

import sqlite3
from typing import Literal

VALID_CHECKED_BY = ("claude", "human")


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def parse_resolves(value: object) -> list[int]:
    """items[].resolves を検証し、重複を除いた条件idの列を返す。不正ならValueError。"""
    if value is None:
        return []
    if not isinstance(value, list) or not all(_is_int(v) for v in value):
        raise ValueError("resolves must be a list of condition ids (integers)")
    return list(dict.fromkeys(value))


def resolve_conditions_with_conn(
    conn: sqlite3.Connection,
    condition_ids: list[int],
    record_type: Literal["log", "decision"],
    record_id: int,
    notify_asks: list[int],
    session_id: str | None = None,
) -> list[dict]:
    """open の条件を satisfied にし、束縛を（record_type, record_id）に向ける。

    呼び出し側の SAVEPOINT の中で呼ぶ前提で、エラーは ValueError を投げて
    呼び出し側に item ごと巻き戻させる。拒否するのは、条件が無い・open でない・
    goal が判定済み・束縛が activity/decision/log/material を指している（張り替えると
    そのポインタを失うため、update_goal で扱わせる）とき、束縛先がまだ振り分けていない
    メタ ask のとき（answers_asks と同じく、人の promote 裁定と配置を経て閉じるため）。束縛先が ask なら、
    ask_service.settle_by_record_with_conn でその ask を振り分け済みまで進める（open なら
    回答者を session_id として answered にし、decision の記録なら promoted・log なら
    dismissed にする。同じ ask に束縛されたほかの goal の条件も一緒に閉じる）。通知の書き込みは commit 後に呼び出し側が行うので、通知が要る
    ask の id を notify_asks に積む。

    同じ ask に束縛された別の条件を resolves で閉じたときに一緒に閉じた条件が、別の item や後の
    呼び出しで渡されたら、エラーにせず already_resolved: true を付けて返す。見分けは note の1行目の
    印（ask_service.SETTLED_BY_RESOLVES_NOTE）で行うので、そのあと update_goal の set で note を
    書き換えた条件は見分けられず、従来どおり「open でない」のエラーになる（印を note でなく列で持てば見分けられるが、表の変更が要る）。

    Returns: [{"id_raw": 条件id, "goal_handle": str, "already_resolved"?: True}, ...]
    """
    if record_type not in ("log", "decision"):
        raise ValueError(f"resolves: unsupported record type {record_type!r}")
    # ask_service は decision_service を import しているため遅延 import にする
    from src.services import ask_service

    resolved: list[dict] = []
    asks_to_settle: list[int] = []
    # 1段目: 渡された条件を全部確かめて satisfied にし、束縛を記録へ向ける。ask の振り分けは
    # 2段目でまとめて行う。先に振り分けると、同じ ask に束縛されたほかの goal の条件が
    # close_ask_conditions_with_conn で閉じ、同じ呼び出しで渡されたその条件が「open でない」で落ちるため
    for cond_id in dict.fromkeys(condition_ids):
        row = conn.execute(
            """
            SELECT gc.state, gc.bound_type, gc.bound_id, gc.note, g.closed, g.handle
            FROM goal_conditions gc JOIN goals g ON g.id = gc.goal_id
            WHERE gc.id = ?
            """,
            (cond_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"resolves: condition {cond_id} not found")
        # 判定済みgoalの条件は判定時にwaivedへ倒れていることがあるので、closedを先に見る
        if row["closed"] == 1:
            raise ValueError(f"resolves: condition {cond_id} belongs to a judged (closed) goal")
        if row["state"] != "open":
            # 同じ ask に束縛されていた別の条件を resolves で閉じたとき、この条件も一緒に閉じている
            # （別の item や前の呼び出しで渡した場合）。答えはもう記録にあるので、エラーにせず
            # 済んだものとして返す
            first_note_line = (row["note"] or "").split("\n", 1)[0]
            if (
                row["state"] == "satisfied"
                and row["bound_type"] in ("log", "decision")
                and first_note_line.startswith(ask_service.SETTLED_BY_RESOLVES_NOTE)
            ):
                resolved.append({"id_raw": cond_id, "goal_handle": row["handle"], "already_resolved": True})
                continue
            raise ValueError(f"resolves: condition {cond_id} is {row['state']}, not open")
        if row["bound_type"] not in (None, "ask"):
            raise ValueError(
                f"resolves: condition {cond_id} is bound to {row['bound_type']} {row['bound_id']}; "
                "rebinding would lose it, so close it with update_goal (set + note) instead"
            )
        if row["bound_type"] == "ask":
            try:
                ask_service.check_not_waiting_meta_ask_with_conn(conn, row["bound_id"])
            except ValueError as e:
                raise ValueError(f"resolves: condition {cond_id}: {e}") from None
        cursor = conn.execute(
            """
            UPDATE goal_conditions
            SET state = 'satisfied', last_satisfied_at = CURRENT_TIMESTAMP,
                bound_type = ?, bound_id = ?,
                checked_at = CURRENT_TIMESTAMP, checked_by = 'claude',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND state = 'open'
            """,
            (record_type, record_id, cond_id),
        )
        if cursor.rowcount != 1:
            raise ValueError(f"resolves: condition {cond_id} is no longer open")
        if row["bound_type"] == "ask" and row["bound_id"] not in asks_to_settle:
            asks_to_settle.append(row["bound_id"])
        resolved.append({"id_raw": cond_id, "goal_handle": row["handle"]})
    # 2段目: 束縛先の ask を1件につき1回だけ振り分ける。渡された条件はもう記録に向いているので、
    # 閉じるのは同じ ask に束縛されたほかの goal の条件だけになる
    for ask_id in asks_to_settle:
        settled = ask_service.settle_by_record_with_conn(
            conn, ask_id, record_type, record_id, session_id=session_id
        )
        if "error" in settled:
            raise ValueError(f"resolves: {settled['error']['message']}")
        if settled["_notify_wanted"]:
            notify_asks.append(ask_id)
    return resolved


def notify_answered_asks(ask_ids: list[int]) -> None:
    """resolves で answered にした ask の通知を書く。commit の後に呼ぶ。"""
    if not ask_ids:
        return
    from src.services import ask_notify

    for ask_id in ask_ids:
        ask_notify.write_notification(ask_id, "answered")
