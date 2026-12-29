"""migration 0138_add_ask_due_on のテスト: 既にある問いは期限なしのまま残る"""
import sqlite3
from contextlib import closing

from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration


def test_existing_asks_stay_without_a_due_date():
    with db_before_migration("0138") as db_path:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("INSERT INTO asks (question, fingerprint) VALUES ('q', 'f')")
            conn.commit()

        backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
        only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0138")])
        with backend.lock():
            backend.apply_migrations(only)
        backend.connection.close()

        with closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute("SELECT question, due_on FROM asks").fetchall() == [("q", None)]
