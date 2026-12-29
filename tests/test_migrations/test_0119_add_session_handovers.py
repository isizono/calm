"""migration 0119 のテスト: 今開いている窓は渡し済みとして始め、終わった窓の行は作らない"""
import sqlite3
from contextlib import closing

from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration


def test_windows_already_open_are_marked_as_given():
    with db_before_migration("0119") as db_path:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executemany(
                "INSERT INTO sessions (session_id, id_kind, cli_session_id, ended_at, ended_reason) VALUES (?, 'bridge', ?, ?, ?)",
                [
                    ("open", "talk", None, None),
                    ("unresolved", None, None, None),
                    ("guessed", None, "2026-01-01 00:00:00", "ttl"),
                    ("closed", None, "2026-01-01 00:00:00", "unregister"),
                ],
            )
            conn.commit()
        backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
        only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0119")])
        with backend.lock():
            backend.apply_migrations(only)
        backend.connection.close()
        with closing(sqlite3.connect(db_path)) as conn:
            rows = dict(conn.execute("SELECT session_id, cli_session_id FROM session_handovers").fetchall())
    assert rows == {"open": "talk", "unresolved": None, "guessed": None}
