"""migration 0134 のテスト: 既にある警告の行は変えず、組は小さい番号の決定を先に1行だけ持てる"""
import sqlite3
from contextlib import closing

import pytest
from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration


def test_existing_warnings_are_kept_and_pairs_are_unique():
    with db_before_migration("0134") as db_path:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executemany("INSERT INTO decisions (id, decision, reason) VALUES (?, 'd', 'r')", [(9001,), (9002,)])
            conn.execute(
                "INSERT INTO warnings (decision_id, role, human_voice, verdict, reason, replied_at) VALUES (9002, 'writer', 1, 'conflict', 'x', CURRENT_TIMESTAMP)"
            )
            conn.commit()
        backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
        only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0134")])
        with backend.lock():
            backend.apply_migrations(only)
        backend.connection.close()
        with closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute("SELECT verdict, rechecked FROM warnings WHERE decision_id = 9002").fetchall() == [("conflict", 0)]
            assert conn.execute("SELECT COUNT(*) FROM conflict_pairs").fetchone()[0] == 0
            add = "INSERT INTO conflict_pairs (earlier_decision_id, later_decision_id) VALUES (?, ?)"
            conn.execute(add, (9001, 9002))
            for bad in ((9001, 9002), (9002, 9001)):
                with pytest.raises(sqlite3.IntegrityError):
                    conn.execute(add, bad)
