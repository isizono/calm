"""migration 0141 のテスト: 前に動きの無さで閉じた作業だけを写し、開いているものは戻されたと数える"""
import sqlite3
from contextlib import closing

from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration

_ONEOFF = "一回きりの相談・調査で、20日動きが無かったため自動で閉じた（済み: 成果の記録あり）"
_STALE = "40日動きが無かったため自動で閉じた（途中: 成果の記録なし）"


def test_past_auto_closes_are_copied_and_open_ones_count_as_reopened():
    with db_before_migration("0141") as db_path:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executemany(
                "INSERT INTO activities (id, title, description, status, closed_by, closed_reason, closed_at, updated_at) "
                "VALUES (?, 't', 'd', ?, ?, ?, ?, '2026-12-05 00:00:00')",
                [
                    (1, "completed", "auto", _ONEOFF, "2026-12-01 00:00:00"),
                    (2, "in_progress", "auto", _STALE, "2026-12-01 00:00:00"),
                    (3, "completed", "auto", "子が全部閉じたので閉じた", "2026-12-01 00:00:00"),
                    (4, "completed", "claude", "済んだ", "2026-12-01 00:00:00"),
                    (5, "pending", None, None, None),
                ],
            )
            conn.commit()
        backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
        only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0141")])
        with backend.lock():
            backend.apply_migrations(only)
        backend.connection.close()
        with closing(sqlite3.connect(db_path)) as conn:
            closes = conn.execute("SELECT activity_id, kind, status, closed_at, reopened_at FROM auto_closes ORDER BY id").fetchall()
            resumed = conn.execute("SELECT id, resumed_at FROM activities ORDER BY id").fetchall()
            floors = conn.execute("SELECT id, idle_floor_at FROM activities WHERE idle_floor_at IS NOT NULL ORDER BY id").fetchall()
    assert closes == [
        (1, "oneoff", "completed", "2026-12-01 00:00:00", None),
        (2, "unknown", "shelved", "2026-12-01 00:00:00", "2026-12-05 00:00:00"),
    ]
    assert resumed == [(1, None), (2, "2026-12-05 00:00:00"), (3, None), (4, None), (5, None)]
    assert floors == [(2, "2026-12-05 00:00:00"), (5, "2026-12-05 00:00:00")]
