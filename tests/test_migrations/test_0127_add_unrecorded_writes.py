"""migration 0127_add_unrecorded_writes のテスト

- まだ記録の無い行は、会話と作業の組に1行まで。閉じた行は何行でも置ける
- 閉じた時刻と、誰の記録で閉じたかは、両方が揃ったときだけ入る
"""
import sqlite3
from contextlib import closing

import pytest
from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration


@pytest.fixture
def db():
    with db_before_migration("0127") as db_path:
        backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
        only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0127")])
        with backend.lock():
            backend.apply_migrations(only)
        backend.connection.close()
        with closing(sqlite3.connect(db_path)) as conn:
            yield conn


def _insert(conn: sqlite3.Connection, **cols) -> None:
    row = {"cli_session_id": "cli-a", "activity_id": 1, "write_count": 1, **cols}
    conn.execute(f"INSERT INTO unrecorded_writes ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))


def test_one_open_row_per_conversation_and_activity(db):
    closed = {"closed_at": "2026-01-01 00:00:00", "closed_by": "self"}
    _insert(db, **closed)
    _insert(db, **closed)
    _insert(db)
    _insert(db, activity_id=2)
    with pytest.raises(sqlite3.IntegrityError):
        _insert(db)


@pytest.mark.parametrize(
    "cols",
    [
        {"write_count": 0},
        {"closed_at": "2026-01-01 00:00:00"},
        {"closed_by": "self"},
        {"closed_at": "2026-01-01 00:00:00", "closed_by": "other"},
    ],
)
def test_inconsistent_rows_are_rejected(db, cols):
    with pytest.raises(sqlite3.IntegrityError):
        _insert(db, **cols)
