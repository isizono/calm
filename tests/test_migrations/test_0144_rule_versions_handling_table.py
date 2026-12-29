"""migration 0144 のテスト: 決まりの版の表を作り直しても、残した版と渡した版が残り、新しい種類を書ける"""
import sqlite3
from contextlib import closing

import pytest
from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration


def test_versions_survive_and_new_kinds_are_accepted():
    with db_before_migration("0144") as db_path:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executemany(
                "INSERT INTO rule_versions (kind, name, version, body, changed_at) VALUES (?, ?, ?, ?, '2026-01-01 00:00:00')",
                [("guide", "local", 1, "前"), ("guide", "local", 2, "後"), ("tag_notes", "domain:a", 1, "注意")],
            )
            conn.execute("INSERT INTO session_rules (session_id, kind, name, version) VALUES ('w', 'guide', 'local', 1)")
            conn.commit()

        backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
        only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0144")])
        with backend.lock():
            backend.apply_migrations(only)
        backend.connection.close()

        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            assert conn.execute("SELECT * FROM rule_versions ORDER BY kind, version").fetchall() == [
                ("guide", "local", 1, "前", "2026-01-01 00:00:00"),
                ("guide", "local", 2, "後", "2026-01-01 00:00:00"),
                ("tag_notes", "domain:a", 1, "注意", "2026-01-01 00:00:00"),
            ]
            assert conn.execute("SELECT session_id, version FROM session_rules").fetchall() == [("w", 1)]
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            for kind in ("handling", "limits"):
                conn.execute("INSERT INTO rule_versions (kind, name, version, body) VALUES (?, '', 1, '')", (kind,))
                conn.execute("INSERT INTO session_rules (session_id, kind, name, version) VALUES ('w', ?, '', 1)", (kind,))
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO rule_versions (kind, name, version, body) VALUES ('other', '', 1, '')")
            # 渡した版からの外部キーは、作り直した表を指し続ける
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO session_rules (session_id, kind, name, version) VALUES ('x', 'guide', 'local', 9)")
