"""migration 0145 のテスト: 範囲の表が空で足され、範囲と宛先の食い違う行は入らない"""
import sqlite3
from contextlib import closing

import pytest
from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration

INSERT = "INSERT INTO decision_scopes (decision_id, scope, activity_id, repo) VALUES (1, ?, ?, ?)"


def test_table_starts_empty_and_goes_with_the_decision():
    with db_before_migration("0145") as db_path:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("INSERT INTO decisions (id, decision, reason) VALUES (1, 'd', 'r')")
            conn.commit()
        backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
        only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0145")])
        with backend.lock():
            backend.apply_migrations(only)
        backend.connection.close()
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            assert conn.execute("SELECT COUNT(*) FROM decision_scopes").fetchone()[0] == 0
            for bad in (("repo", None, None), ("all", None, "o/r"), ("all", 3, None), ("topic", None, None)):
                with pytest.raises(sqlite3.IntegrityError):
                    conn.execute(INSERT, bad)
            conn.execute(INSERT, ("activity", None, None))
            conn.execute("DELETE FROM decision_scopes")
            conn.execute(INSERT, ("repo", None, "o/r"))
            assert conn.execute("SELECT decision FROM decisions").fetchall() == [("d",)]
