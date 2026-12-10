"""migration 0103_activities_last_read_log_id のテスト

- 適用後: activitiesにlast_read_log_idが足され、既存行はNULLのまま（他の列も変わらない）
"""
import sqlite3

from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration

_PAST = "2026-01-02 03:04:05"


def _apply_migration_0103(db_path: str) -> None:
    # 後続のmigrationがスキーマを変えても崩れないよう、0103だけを当てる
    backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
    only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0103")])
    with backend.lock():
        backend.apply_migrations(only)
    backend.connection.close()


def test_adds_the_column_and_leaves_existing_rows_null():
    with db_before_migration("0103") as db_path:
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO activities (id, title, description, status, created_at, updated_at) "
            "VALUES (1, '植物の相談', 'd', 'in_progress', ?, ?)",
            (_PAST, _PAST),
        )
        conn.commit()
        conn.close()

        _apply_migration_0103(db_path)

        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute(
                "SELECT title, status, updated_at, last_read_log_id FROM activities WHERE id = 1"
            ).fetchone()
            assert row == ("植物の相談", "in_progress", _PAST, None)
            conn.execute("UPDATE activities SET last_read_log_id = 42 WHERE id = 1")
            assert conn.execute("SELECT last_read_log_id FROM activities WHERE id = 1").fetchone()[0] == 42
        finally:
            conn.close()
