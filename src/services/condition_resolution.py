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

# 済みと書かれているのに、済んだと確かめられていない待ち（未確認）。列に持たず読み出すたびに導く。
# - 確かめ方（check_target）のある待ち: 見て済みと確かめた時刻が、済みにした時刻より前か無い。
#   誰かの言葉や答えの記録だけでは確かめたことにしない
# - 無い人の待ち: 答えの在り処（答えの入った問いか、答えを書いた記録）に結ばれていない
# goal_conditions を gc の名で引く文に埋めて使う。
UNCONFIRMED_WHERE = """(
    gc.state = 'satisfied' AND CASE WHEN gc.check_target IS NOT NULL
    THEN COALESCE(gc.check_passed_at, '') < gc.last_satisfied_at
    ELSE gc.actor = 'human'
    AND COALESCE(gc.bound_type, '') NOT IN ('decision', 'log', 'material')
    AND NOT (COALESCE(gc.bound_type, '') = 'ask' AND EXISTS (
        SELECT 1 FROM asks WHERE id = gc.bound_id AND status IN ('answered', 'promoted', 'dismissed')
    )) END
)"""

UNCONFIRMED_HOW_TO_FIX = (
    "人の答えに結ばれていない。答えの記録があればupdate_goalのeditでboundに結び、会話で答えが出ていれば"
    "（条件のnoteに答えの中身が残っているときも）それを書いてadd_decisions/add_logsのresolvesに渡す。Claudeが確かめて済むものならeditでactor='claude'にし、"
    "要らなくなったならwaivedにする。どれでもなければopenに戻す（このためだけに人へ聞き直さない）"
)

CHECK_HOW_TO_FIX = (
    "済みと言われただけで、まだ見て確かめていない。確かめ方（check）の対象を見て、済んだ印があれば"
    "update_goalのset（state='satisfied'）に、無ければset（state='open'）に、見たものをseenで付けて書く"
)


def unconfirmed_conditions_with_conn(conn: sqlite3.Connection, goal_id: int) -> list[dict]:
    """goalの条件のうち、済みと確かめられていないもの。確かめ方のあるものにはcheckを付ける。"""
    items = []
    for r in conn.execute(
        f"SELECT gc.id, gc.statement, gc.check_target, gc.check_done FROM goal_conditions gc "
        f"WHERE gc.goal_id = ? AND {UNCONFIRMED_WHERE} ORDER BY gc.id",
        (goal_id,),
    ):
        item: dict = {"id_raw": r["id"], "statement": r["statement"]}
        if r["check_target"] is not None:
            item["check"] = {"target": r["check_target"], "done": r["check_done"]}
        items.append(item)
    return items


def how_to_confirm(items: list[dict]) -> str:
    """未確認の条件の直し方。確かめ方のあるものと無いものが混ざれば両方。"""
    texts = []
    if any("check" in i for i in items):
        texts.append(f"checkのある条件は、{CHECK_HOW_TO_FIX}")
    if any("check" not in i for i in items):
        texts.append(UNCONFIRMED_HOW_TO_FIX)
    return "。".join(texts)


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

    未確認の条件（済みだが、答えの在り処に結ばれていないか、見て確かめていない待ち）も、同じように記録へ
    結び直せる。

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

    確かめ方（check）のある条件は、答えの記録に結んでも見て確かめるまで未確認のまま残る。その要素には
    check と check_hint を付ける。

    Returns: [{"id_raw": 条件id, "goal_handle": str, "already_resolved"?: True, "check"?, "check_hint"?}, ...]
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
            f"""
            SELECT gc.state, gc.bound_type, gc.bound_id, gc.note, gc.check_target, gc.check_done,
                   g.closed, g.handle,
                   {UNCONFIRMED_WHERE} AS unconfirmed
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
        if row["state"] != "open" and not row["unconfirmed"]:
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
        if row["bound_type"] not in (None, "ask") and not row["unconfirmed"]:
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
            WHERE id = ? AND state = ?
            """,
            (record_type, record_id, cond_id, row["state"]),
        )
        if cursor.rowcount != 1:
            raise ValueError(f"resolves: condition {cond_id} is no longer open")
        if row["bound_type"] == "ask" and row["bound_id"] not in asks_to_settle:
            asks_to_settle.append(row["bound_id"])
        entry: dict = {"id_raw": cond_id, "goal_handle": row["handle"]}
        if row["check_target"] is not None:
            # 答えの記録ができても、済んだことは見て確かめるまで未確認のまま残す
            entry["check"] = {"target": row["check_target"], "done": row["check_done"]}
            entry["check_hint"] = CHECK_HOW_TO_FIX
        resolved.append(entry)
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


_REOPENED_NOTE = "答えの記録が取り下げられたため開き直した"


def _reopened_note(record_type: str, record_id: int, title: str | None) -> str:
    return f"{_REOPENED_NOTE}（{record_type} {record_id}「{' '.join((title or '').split())[:60]}」）"


def reopen_waits_of_retracted_with_conn(
    conn: sqlite3.Connection, record_type: str, record_id: int, title: str | None
) -> list[dict]:
    """取り下げた記録を答えとしていた人の待ちを open に戻し、束縛を外す。判定済みの goal は触らない。"""
    rows = conn.execute(
        """
        SELECT gc.id, gc.statement, g.handle FROM goal_conditions gc JOIN goals g ON g.id = gc.goal_id
        WHERE gc.bound_type = ? AND gc.bound_id = ? AND gc.actor = 'human' AND gc.state = 'satisfied'
          AND g.closed = 0
        ORDER BY gc.id
        """,
        (record_type, record_id),
    ).fetchall()
    note = _reopened_note(record_type, record_id, title)
    for row in rows:
        conn.execute(
            """
            UPDATE goal_conditions
            SET state = 'open', bound_type = NULL, bound_id = NULL,
                note = CASE WHEN TRIM(COALESCE(note, '')) = '' THEN :note ELSE :note || char(10) || note END,
                checked_at = CURRENT_TIMESTAMP, checked_by = 'claude', updated_at = CURRENT_TIMESTAMP
            WHERE id = :id
            """,
            {"note": note, "id": row["id"]},
        )
    return [{"condition_id_raw": r["id"], "statement": r["statement"], "goal_handle": r["handle"]} for r in rows]


def restore_waits_of_unretracted_with_conn(
    conn: sqlite3.Connection, record_type: str, record_id: int, title: str | None
) -> list[dict]:
    """取り下げを戻した記録で、取り下げのときに開き直した待ちを済みに戻す。その後に触られたものは戻さない。"""
    note = _reopened_note(record_type, record_id, title)
    rows = conn.execute(
        """
        SELECT gc.id, gc.statement, gc.note, g.handle
        FROM goal_conditions gc JOIN goals g ON g.id = gc.goal_id
        WHERE gc.state = 'open' AND gc.bound_type IS NULL AND g.closed = 0
          AND (gc.note = :note OR substr(gc.note, 1, length(:note) + 1) = :note || char(10))
        ORDER BY gc.id
        """,
        {"note": note},
    ).fetchall()
    for row in rows:
        conn.execute(
            """
            UPDATE goal_conditions
            SET state = 'satisfied', bound_type = ?, bound_id = ?, note = ?,
                last_satisfied_at = CURRENT_TIMESTAMP,
                checked_at = CURRENT_TIMESTAMP, checked_by = 'claude', updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (record_type, record_id, row["note"][len(note) + 1:] or None, row["id"]),
        )
    return [{"condition_id_raw": r["id"], "statement": r["statement"], "goal_handle": r["handle"]} for r in rows]


REOPENED_WAITS_NOTE = (
    "人の答えとして結んでいた記録が取り下げられ、開き直した待ちです。書き直した記録があれば"
    "update_goalのset（state='satisfied'）とeditでboundに結び直します。無ければ答えはまだ出ていません"
)
_REOPENED_WAITS_MAX = 3


def reopened_waits_with_conn(conn: sqlite3.Connection, activity_id: int) -> dict | None:
    """この作業のgoalで、答えの記録が取り下げられて開き直したままの人の待ち。"""
    rows = conn.execute(
        """
        SELECT gc.id, gc.statement, gc.note
        FROM goal_activities ga
        JOIN goals g ON g.id = ga.goal_id AND g.closed = 0
        JOIN goal_conditions gc ON gc.goal_id = g.id
        WHERE ga.activity_id = ? AND gc.state = 'open' AND gc.bound_type IS NULL
          AND substr(gc.note, 1, length(?)) = ?
        ORDER BY gc.id
        """,
        (activity_id, _REOPENED_NOTE, _REOPENED_NOTE),
    ).fetchall()
    if not rows:
        return None
    result: dict = {
        "note": REOPENED_WAITS_NOTE,
        "items": [
            {"condition_id_raw": r["id"], "statement": r["statement"][:120], "reason": r["note"].split("\n", 1)[0]}
            for r in rows[:_REOPENED_WAITS_MAX]
        ],
    }
    if len(rows) > _REOPENED_WAITS_MAX:
        result["more"] = len(rows) - _REOPENED_WAITS_MAX
    return result


def notify_answered_asks(ask_ids: list[int]) -> None:
    """resolves で answered にした ask の通知を書く。commit の後に呼ぶ。"""
    if not ask_ids:
        return
    from src.services import ask_notify

    for ask_id in ask_ids:
        ask_notify.write_notification(ask_id, "answered")
