"""migration 0107_session_mark_counters_add_cwd_read のテスト

- 適用前: session_mark_counters は cwd_read を受け付けない
- 適用後: 既存の行はそのまま残り、cwd_read を受け付け、知らない名前は断る
"""
import sqlite3

import pytest
from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration


def _apply_migration_0107(db_path: str) -> None:
    backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
    only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0107")])
    with backend.lock():
        backend.apply_migrations(only)
    backend.connection.close()


def test_accepts_cwd_read_and_keeps_counter_rows():
    with db_before_migration("0107") as db_path:
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO session_mark_counters (day, harness, name, count) VALUES ('2026-12-16', 'codex', 'cwd_unavailable', 3)"
        )
        conn.execute(
            "INSERT INTO session_mark_counters (day, harness, name, count) VALUES ('2026-12-16', 'unknown', 'jobs_dropped', 1)"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO session_mark_counters (day, harness, name) VALUES ('2026-12-16', 'codex', 'cwd_read')"
            )
        conn.commit()
        conn.close()

        _apply_migration_0107(db_path)

        conn = sqlite3.connect(db_path)
        try:
            assert conn.execute(
                "SELECT day, harness, name, count FROM session_mark_counters ORDER BY harness"
            ).fetchall() == [
                ("2026-12-16", "codex", "cwd_unavailable", 3),
                ("2026-12-16", "unknown", "jobs_dropped", 1),
            ]
            conn.execute(
                "INSERT INTO session_mark_counters (day, harness, name, count) VALUES ('2026-12-16', 'codex', 'cwd_read', 2)"
            )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO session_mark_counters (day, harness, name) VALUES ('2026-12-16', 'codex', 'other')"
                )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO session_mark_counters (day, harness, name, count) "
                    "VALUES ('2026-12-17', 'codex', 'cwd_read', -1)"
                )
        finally:
            conn.close()
