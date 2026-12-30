"""migration 0107_add_warnings のテスト

- 決定を書いた窓への欄（writer）は作業が無くても置ける
- 相手への欄（partner）は作業が要る
- 返事は種類と時刻の両方が揃ったときだけ、返らなかった印は時刻と理由の両方が揃ったときだけ入る
- 返事の種類は決まった4つだけ
"""
import sqlite3
from contextlib import closing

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


def _insert(conn: sqlite3.Connection, **cols) -> int:
    row = {"decision_id": 1, "role": "writer", **cols}
    names = ", ".join(row)
    return conn.execute(f"INSERT INTO warnings ({names}) VALUES ({', '.join('?' * len(row))})", tuple(row.values())).lastrowid


@pytest.fixture
def db():
    with db_before_migration("0107") as db_path:
        _apply_migration_0107(db_path)
        with closing(sqlite3.connect(db_path)) as conn:
            yield conn


def test_writer_slot_without_activity_and_partner_slot_with_activity_are_accepted(db):
    _insert(db, session_id="win-a")
    _insert(db, role="partner", activity_id=7)
    assert db.execute("SELECT role, activity_id FROM warnings ORDER BY id").fetchall() == [("writer", None), ("partner", 7)]


@pytest.mark.parametrize(
    "cols",
    [
        {"role": "partner"},
        {"role": "other", "activity_id": 7},
        {"verdict": "conflict"},
        {"replied_at": "2026-01-01 00:00:00"},
        {"verdict": "maybe", "replied_at": "2026-01-01 00:00:00"},
        {"missed_at": "2026-01-01 00:00:00"},
        {"missed_cause": "window_closed"},
        {"human_voice": 2},
    ],
)
def test_inconsistent_rows_are_rejected(db, cols):
    with pytest.raises(sqlite3.IntegrityError):
        _insert(db, **cols)
