"""0143: 前からある教訓の行を保ったまま、索引と添えた回数の列が足される。"""
from sqlite_vec import serialize_float32
from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend, get_connection
from test_migrations.conftest import db_before_migration, table_exists


def test_existing_lesson_survives_and_can_be_indexed():
    with db_before_migration("0143") as db_path:
        conn = get_connection()
        assert not table_exists(conn, "feedback_vec")
        conn.execute(
            "INSERT INTO feedback_entries (name, body, strength, timing, condition_json, delivered_count) "
            "VALUES ('old', '本文', 'notify', 'utterance', '{}', 7)"
        )
        conn.commit()
        conn.close()

        backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
        only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0143")])
        with backend.lock():
            backend.apply_migrations(only)

        conn = get_connection()
        row = conn.execute("SELECT id, delivered_count, attached_count, last_attached_at FROM feedback_entries").fetchone()
        assert tuple(row)[1:] == (7, 0, None)
        vector = serialize_float32([1.0] + [0.0] * 383)
        conn.execute("INSERT INTO feedback_vec(rowid, embedding) VALUES (?, ?)", (row["id"], vector))
        hit = conn.execute(
            "SELECT rowid, distance FROM feedback_vec WHERE embedding MATCH ? AND k = 1", (vector,)
        ).fetchone()
        assert (hit["rowid"], round(hit["distance"], 5)) == (row["id"], 0)
        conn.close()
