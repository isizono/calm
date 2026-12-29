"""migration 0133 のテスト: 控えと結びの表が空で足され、控えを消しても引用は残る"""
import sqlite3
from contextlib import closing

from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration


def test_tables_start_empty_and_a_quote_outlives_the_words():
    with db_before_migration("0133") as db_path:
        backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
        only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0133")])
        with backend.lock():
            backend.apply_migrations(only)
        backend.connection.close()
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            assert conn.execute("SELECT COUNT(*) FROM human_words").fetchone()[0] == 0
            conn.execute("INSERT INTO human_words (id, cli_session_id, body) VALUES (1, 'talk', '公開はしない')")
            conn.execute(
                "INSERT INTO human_word_links (word_id, owner_type, owner_id, quote, state) "
                "VALUES (1, 'decision', 9, '公開はしない', 'verified')"
            )
            conn.execute("DELETE FROM human_words")
            assert conn.execute("SELECT word_id, quote FROM human_word_links").fetchall() == [(None, "公開はしない")]
