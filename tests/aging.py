"""作業を「しばらく進んでいない」状態にする、テスト用の道具。"""
from __future__ import annotations

import sqlite3

_RECORDS = (("decision", "decisions"), ("material", "materials"), ("log", "discussion_logs"))


def age_work(conn: sqlite3.Connection, activity_id: int, at: str, *, touched: str | None = None) -> None:
    """作業の時刻（起票・再開・窓の動き）と、結んだ記録・答え・充足の時刻のうち at より新しいものを at へ戻す。

    touchedを渡すと、行を触った時刻（updated_at）だけをそれにする。commitは呼び出し側。
    """
    conn.execute(
        "UPDATE activities SET updated_at = ?, created_at = MIN(created_at, ?), resumed_at = MIN(resumed_at, ?), "
        "last_heartbeat_at = MIN(last_heartbeat_at, ?) WHERE id = ?",
        (touched or at, at, at, at, activity_id),
    )
    for record_type, table in _RECORDS:
        conn.execute(
            f"UPDATE {table} SET created_at = ? WHERE created_at > ? AND id IN (SELECT target_id FROM relations "
            "WHERE source_type = 'activity' AND source_id = ? AND target_type = ?)",
            (at, at, activity_id, record_type),
        )
    conn.execute(
        "UPDATE asks SET answered_at = ? WHERE answered_at > ? AND id IN (SELECT ask_id FROM ask_blocks WHERE activity_id = ?)",
        (at, at, activity_id),
    )
    conn.execute(
        "UPDATE goal_conditions SET last_satisfied_at = ? WHERE last_satisfied_at > ? "
        "AND goal_id IN (SELECT goal_id FROM goal_activities WHERE activity_id = ?)",
        (at, at, activity_id),
    )
