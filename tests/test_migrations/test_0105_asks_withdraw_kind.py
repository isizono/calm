"""migration 0105_asks_withdraw_kind のテスト

- 既存のaskは印も控えも空のまま残る
- withdraw_kind は 'obsolete' か NULL しか入らない
"""
import sqlite3
from contextlib import closing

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


def _insert_ask(conn: sqlite3.Connection, fingerprint: str) -> int:
    return conn.execute(
        "INSERT INTO asks (question, fingerprint) VALUES (?, ?)", ("q " + fingerprint, fingerprint)
    ).lastrowid


def test_existing_asks_keep_empty_columns():
    with db_before_migration("0105") as db_path:
        with closing(sqlite3.connect(db_path)) as conn, conn:
            ask_id = _insert_ask(conn, "fp-before")

        _apply_migration_0105(db_path)

        with closing(sqlite3.connect(db_path)) as conn:
            row = conn.execute(
                "SELECT withdraw_kind, withdrawn_blocks, reopened_at, reopened_session_id, reopened_from "
                "FROM asks WHERE id = ?",
                (ask_id,),
            ).fetchone()
        assert row == (None, None, None, None, None)


def test_withdraw_kind_accepts_only_obsolete():
    with db_before_migration("0105") as db_path:
        _apply_migration_0105(db_path)
        with closing(sqlite3.connect(db_path)) as conn, conn:
            ask_id = _insert_ask(conn, "fp-after")
            conn.execute("UPDATE asks SET withdraw_kind = 'obsolete' WHERE id = ?", (ask_id,))
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("UPDATE asks SET withdraw_kind = 'other' WHERE id = ?", (ask_id,))
