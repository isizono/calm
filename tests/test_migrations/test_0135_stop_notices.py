"""migration 0135_stop_notices のテスト: 前からある警告は変えず、警告と一緒に消える表を足す"""
import sqlite3
from contextlib import closing

import pytest
from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration


def test_adds_an_empty_table_that_follows_its_warning():
    with db_before_migration("0135") as db_path:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("INSERT INTO decisions (id, decision, reason) VALUES (1, 'd', 'r')")
            conn.execute("INSERT INTO warnings (id, decision_id, role, human_words) VALUES (1, 1, 'writer', '止めて')")
            conn.commit()
        backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
        only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0135")])
        with backend.lock():
            backend.apply_migrations(only)
        backend.connection.close()

        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            assert conn.execute("SELECT COUNT(*) FROM stop_notices").fetchone() == (0,)
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO stop_notices (warning_id, quote) VALUES (1, '一節だけ')")
            conn.execute("INSERT INTO stop_notices (warning_id) VALUES (1)")
            conn.execute("DELETE FROM warnings WHERE id = 1")
            assert conn.execute("SELECT COUNT(*) FROM stop_notices").fetchone() == (0,)
