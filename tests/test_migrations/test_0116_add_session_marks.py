"""migration 0105_add_session_marks のテスト

- 適用前: session_marks・session_mark_counters が無い
- 適用後: 両方の表と索引ができ、既存の sessions の行はそのまま
- (session_id, kind, fingerprint) の一意性と、kind・name の CHECK が効く
"""
import sqlite3

import pytest
from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration


def _apply_migration_0105(db_path: str) -> None:
    backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
    only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0105")])
    with backend.lock():
        backend.apply_migrations(only)
    backend.connection.close()


def _tables(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_creates_tables_and_keeps_sessions():
    with db_before_migration("0105") as db_path:
        conn = sqlite3.connect(db_path)
        assert {"session_marks", "session_mark_counters"} & _tables(conn) == set()
        conn.execute(
            "INSERT INTO sessions (session_id, id_kind, harness, host) VALUES ('s1', 'bridge', 'codex', 'h')"
        )
        conn.commit()
        conn.close()

        _apply_migration_0105(db_path)

        conn = sqlite3.connect(db_path)
        try:
            assert {"session_marks", "session_mark_counters"} <= _tables(conn)
            indexes = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'session_marks'"
            )}
            assert {"idx_session_marks_match", "idx_session_marks_updated"} <= indexes
            assert conn.execute("SELECT session_id, harness, host FROM sessions").fetchall() == [("s1", "codex", "h")]
        finally:
            conn.close()


def test_constraints():
    with db_before_migration("0105") as db_path:
        _apply_migration_0105(db_path)
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "INSERT INTO session_marks (session_id, kind, fingerprint, label) VALUES ('s1', 'file', 'o/r:a.py', 'a.py')"
            )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO session_marks (session_id, kind, fingerprint, label) "
                    "VALUES ('s1', 'file', 'o/r:a.py', 'a.py')"
                )
            # 同じ指紋でも別のセッション・別の種類なら別の行
            conn.execute(
                "INSERT INTO session_marks (session_id, kind, fingerprint, label) VALUES ('s2', 'file', 'o/r:a.py', 'a.py')"
            )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO session_marks (session_id, kind, fingerprint, label) VALUES ('s1', 'path', 'x', 'x')"
                )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO session_marks (session_id, kind, fingerprint, label) VALUES ('s1', 'error', 'x', '')"
                )
            conn.execute(
                "INSERT INTO session_mark_counters (day, harness, name, count) VALUES ('2026-12-16', 'codex', 'marks_written', 3)"
            )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO session_mark_counters (day, harness, name) VALUES ('2026-12-16', 'codex', 'other')"
                )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO session_mark_counters (day, harness, name, count) "
                    "VALUES ('2026-12-17', 'codex', 'marks_written', -1)"
                )
        finally:
            conn.close()
