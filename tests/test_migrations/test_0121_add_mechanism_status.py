"""migration 0121_add_mechanism_status のテスト: 教訓の回数を保ったまま、結末と手入れの記録を足す"""
import sqlite3
from contextlib import closing

import pytest
from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration


def _tables(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_counts_are_kept_and_all_of_them_count_as_since_review():
    with db_before_migration("0121") as db_path:
        with closing(sqlite3.connect(db_path)) as conn:
            assert not {"feedback_deliveries", "mechanism_notices"} & _tables(conn)
            conn.execute(
                "INSERT INTO feedback_entries (name, body, strength, timing, condition_json, delivered_count, "
                "overridden_count) VALUES ('old', '本文', 'block', 'pre_tool', '{}', 70, 61)"
            )
            conn.commit()
            before = conn.execute("SELECT * FROM feedback_entries").fetchone()

        backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
        only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0121")])
        with backend.lock():
            backend.apply_migrations(only)
        backend.connection.close()

        with closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute("SELECT * FROM feedback_entries").fetchone() == (*before, 0, 0)
            assert {"feedback_deliveries", "mechanism_notices"} <= _tables(conn)
            for column, value in (("outcome", "good"), ("timing", "later")):
                row = {"outcome": "fixed", "timing": "pre_tool", column: value}
                with pytest.raises(sqlite3.IntegrityError):
                    conn.execute(
                        "INSERT INTO feedback_deliveries (entry_id, session_id, timing, outcome) VALUES (1, 's', ?, ?)",
                        (row["timing"], row["outcome"]),
                    )
