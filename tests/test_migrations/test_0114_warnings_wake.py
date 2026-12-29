"""migration 0114_warnings_wake のテスト: 既にある警告の行を変えずに、空の列を足す"""
import sqlite3
from contextlib import closing

from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration

_NEW = ("woken_at", "woken_session_id", "unreachable_reason", "answered_in_conversation_at")


def test_existing_rows_are_kept_and_new_columns_are_empty():
    with db_before_migration("0114") as db_path:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "INSERT INTO warnings (decision_id, role, activity_id, human_voice, verdict, reason, replied_at) "
                "VALUES (1, 'partner', 7, 1, 'conflict', 'r', '2026-01-01 00:00:00')"
            )
            conn.commit()
            before = conn.execute("SELECT * FROM warnings").fetchone()

        backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
        only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0114")])
        with backend.lock():
            backend.apply_migrations(only)
        backend.connection.close()

        with closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute("SELECT * FROM warnings").fetchone() == (*before, *(None,) * len(_NEW))
            assert conn.execute(f"SELECT {', '.join(_NEW)} FROM warnings").fetchone() == (None,) * len(_NEW)
