"""migration 0129 のテスト: 前からある問いには期限を持たせず、前からある返事は届け済みとして始める"""
import sqlite3
from contextlib import closing

from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration


def test_existing_questions_and_replies_start_quiet():
    with db_before_migration("0129") as db_path:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executemany("INSERT INTO discussion_logs (id, title, content) VALUES (?, 't', 'c')", [(1,), (2,)])
            conn.execute("INSERT INTO board_questions (log_id, asked_to) VALUES (1, 'なし')")
            conn.execute("INSERT INTO board_replies (log_id, question_log_id) VALUES (2, 1)")
            conn.commit()
        backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
        only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0129")])
        with backend.lock():
            backend.apply_migrations(only)
        backend.connection.close()
        with closing(sqlite3.connect(db_path)) as conn:
            question = conn.execute("SELECT asked_to, reply_by, routed_at FROM board_questions").fetchone()
            reply = conn.execute(
                "SELECT question_log_id, delivered_at IS NOT NULL, delivered_session_id FROM board_replies"
            ).fetchone()
    assert question == ("なし", None, None)
    assert reply == (1, 1, None)
