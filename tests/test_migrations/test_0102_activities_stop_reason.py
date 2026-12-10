"""migration 0102_activities_stop_reason のテスト

- 適用後: activitiesに止まっている理由の4列が足され、既存行はNULLのまま
- stop_holder・stop_reason_source は決まった値とNULLだけを受ける
"""
import sqlite3

import pytest
from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration, get_column_names

_PAST = "2026-01-02 03:04:05"


def _apply_migration_0102(db_path: str) -> None:
    # 後続のmigrationがスキーマを変えても崩れないよう、0102だけを当てる
    backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
    only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0102")])
    with backend.lock():
        backend.apply_migrations(only)
    backend.connection.close()


@pytest.fixture
def migrated():
    with db_before_migration("0102") as db_path:
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO activities (id, title, description, status, created_at, updated_at) "
            "VALUES (1, '植物の相談', 'd', 'in_progress', ?, ?)",
            (_PAST, _PAST),
        )
        conn.commit()
        conn.close()
        _apply_migration_0102(db_path)
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()


def test_adds_the_four_columns_and_leaves_existing_rows_null(migrated):
    columns = get_column_names(migrated, "activities")
    assert {"stop_reason", "stop_holder", "stop_reason_source", "stop_reason_at"} <= set(columns)
    row = migrated.execute(
        "SELECT title, updated_at, stop_reason, stop_holder, stop_reason_source, stop_reason_at "
        "FROM activities WHERE id = 1"
    ).fetchone()
    assert tuple(row) == ("植物の相談", _PAST, None, None, None, None)


@pytest.mark.parametrize("holder", ["human", "claude", "external"])
def test_accepts_known_holders(migrated, holder):
    migrated.execute(
        "UPDATE activities SET stop_reason = 'r', stop_holder = ?, stop_reason_source = 'worker', "
        "stop_reason_at = ? WHERE id = 1",
        (holder, _PAST),
    )
    assert migrated.execute("SELECT stop_holder FROM activities WHERE id = 1").fetchone()[0] == holder


@pytest.mark.parametrize(
    "column, value",
    [("stop_holder", "none"), ("stop_holder", "user"), ("stop_reason_source", "derived"), ("stop_reason_source", "x")],
)
def test_rejects_unknown_values(migrated, column, value):
    with pytest.raises(sqlite3.IntegrityError):
        migrated.execute(f"UPDATE activities SET {column} = ? WHERE id = 1", (value,))
