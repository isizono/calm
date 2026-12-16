"""migration 0106_add_session_notes のテスト

- 適用前: session_notes が無い。session_mark_counters の名前は4つだけ
- 適用後: session_notes と索引ができ、session_mark_counters の既存の行はそのまま残り、
  突き合わせ・知らせの名前を受け付ける
- pair_key の一意性、strength・kind・届けた/上限の CHECK が効く
"""
import sqlite3

import pytest
from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration


def _apply_migration_0106(db_path: str) -> None:
    backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
    only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0106")])
    with backend.lock():
        backend.apply_migrations(only)
    backend.connection.close()


def _note(conn, key: str, **over) -> None:
    values = {"recipient_session_id": "r", "peer_session_id": "p", "strength": "strong", "kind": "file",
              "fingerprint": "o/r", "label": "2件（a.py ほか）", "pair_key": key}
    values.update(over)
    cols = ",".join(values)
    conn.execute(f"INSERT INTO session_notes ({cols}) VALUES ({','.join('?' * len(values))})", tuple(values.values()))


def test_creates_notes_and_keeps_counter_rows():
    with db_before_migration("0106") as db_path:
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO session_mark_counters (day, harness, name, count) VALUES ('2026-12-16', 'codex', 'marks_written', 4)"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO session_mark_counters (day, harness, name) VALUES ('2026-12-16', 'codex', 'notes_queued')"
            )
        conn.commit()
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'session_notes'").fetchone() is None
        conn.close()

        _apply_migration_0106(db_path)

        conn = sqlite3.connect(db_path)
        try:
            assert conn.execute("SELECT day, harness, name, count FROM session_mark_counters").fetchall() == [
                ("2026-12-16", "codex", "marks_written", 4)
            ]
            for name in (
                "matched_strong", "matched_medium", "notes_queued", "notes_delivered", "urgent_asks",
                "match_failed", "deliver_failed", "jobs_dropped",
            ):
                conn.execute(
                    "INSERT INTO session_mark_counters (day, harness, name, count) VALUES ('2026-12-16', 'codex', ?, 1)",
                    (name,),
                )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO session_mark_counters (day, harness, name) VALUES ('2026-12-16', 'codex', 'other')"
                )
            indexes = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'session_notes'"
            )}
            assert {"idx_session_notes_pending", "idx_session_notes_delivered"} <= indexes
        finally:
            conn.close()


def test_notes_constraints():
    with db_before_migration("0106") as db_path:
        _apply_migration_0106(db_path)
        conn = sqlite3.connect(db_path)
        try:
            _note(conn, "a1|a2|file|o/r")
            with pytest.raises(sqlite3.IntegrityError):
                _note(conn, "a1|a2|file|o/r", recipient_session_id="other")
            # 接続IDの無いリモートへ渡した分は宛先がNULL
            _note(conn, "anon|a1|2026-12-16|0", recipient_session_id=None, delivered_at="2026-12-16 00:00:00")
            with pytest.raises(sqlite3.IntegrityError):
                _note(conn, "k-medium", strength="medium")
            with pytest.raises(sqlite3.IntegrityError):
                _note(conn, "k-repo", kind="repo")
            with pytest.raises(sqlite3.IntegrityError):
                _note(conn, "k-both", delivered_at="2026-12-16 00:00:00", capped_at="2026-12-16 00:00:00")
            with pytest.raises(sqlite3.IntegrityError):
                _note(conn, "k-urgent", urgent=2)
        finally:
            conn.close()
