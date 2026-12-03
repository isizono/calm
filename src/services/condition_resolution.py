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
    そのポインタを失うため、update_goal で扱わせる）とき。束縛先が ask なら、
    ask_service.settle_by_record_with_conn でその ask を振り分け済みまで進める（open なら
    回答者を session_id として answered にし、decision の記録なら promoted・log なら
    dismissed にする。同じ ask に束縛されたほかの goal の条件も一緒に閉じる）。通知の書き込みは commit 後に呼び出し側が行うので、通知が要る
    ask の id を notify_asks に積む。

    Returns: [{"id_raw": 条件id, "goal_handle": str}, ...]
    """
    if record_type not in ("log", "decision"):
        raise ValueError(f"resolves: unsupported record type {record_type!r}")
    # ask_service は decision_service を import しているため遅延 import にする
    from src.services import ask_service

    resolved: list[dict] = []
    for cond_id in condition_ids:
        row = conn.execute(
            """
            SELECT gc.state, gc.bound_type, gc.bound_id, g.closed, g.handle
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
            raise ValueError(f"resolves: condition {cond_id} is {row['state']}, not open")
        if row["bound_type"] not in (None, "ask"):
            raise ValueError(
                f"resolves: condition {cond_id} is bound to {row['bound_type']} {row['bound_id']}; "
                "rebinding would lose it, so close it with update_goal (set + note) instead"
            )
        # 先にこの条件の束縛を記録へ向ける。そのあと ask を振り分けると、同じ ask に束縛された
        # ほかの goal の条件だけが ask_service.close_ask_conditions_with_conn で閉じる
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
        if row["bound_type"] == "ask":
            settled = ask_service.settle_by_record_with_conn(
                conn, row["bound_id"], record_type, record_id, session_id=session_id
            )
            if "error" in settled:
                raise ValueError(f"resolves: {settled['error']['message']}")
            if settled["_notify_wanted"]:
                notify_asks.append(row["bound_id"])
        resolved.append({"id_raw": cond_id, "goal_handle": row["handle"]})
    return resolved


def notify_answered_asks(ask_ids: list[int]) -> None:
    """resolves で answered にした ask の通知を書く。commit の後に呼ぶ。"""
    if not ask_ids:
        return
    from src.services import ask_notify

    for ask_id in ask_ids:
        ask_notify.write_notification(ask_id, "answered")
