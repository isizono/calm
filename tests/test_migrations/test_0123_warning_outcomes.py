"""migration 0123_warning_outcomes のテスト: 既にある警告に、返事不明・用済み・窓の種類の印を付ける"""
import json
import sqlite3
from contextlib import closing

from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration


def test_existing_warnings_get_outcome_marks():
    with db_before_migration("0123") as db_path:
        with closing(sqlite3.connect(db_path)) as conn:
            for i, retracted in ((1, None), (2, "2026-01-02 00:00:00"), (3, None), (4, None)):
                conn.execute("INSERT INTO decisions (id, decision, reason, retracted_at) VALUES (?, 'd', 'r', ?)", (i, retracted))
            conn.execute("INSERT INTO decision_supersedes (source_id, target_id, kind) VALUES (4, 3, 'replaces')")
            conn.execute("INSERT INTO sessions (session_id, id_kind, harness) VALUES ('cx', 'bridge', 'codex')")
            ins = (
                "INSERT INTO warnings (id, decision_id, role, activity_id, session_id, delivered_at, delivered_session_id, "
                "verdict, replied_at, missed_at, missed_cause) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            )
            t = "2026-01-01 00:00:00"
            conn.execute(ins, (1, 1, "writer", None, None, None, None, None, None, None, None))
            conn.execute(ins, (2, 2, "partner", 7, None, t, "cx", None, None, t, "received_no_reply"))
            conn.execute(ins, (3, 3, "writer", None, "gone", t, "gone", None, None, None, None))
            conn.execute(ins, (4, 3, "partner", 7, None, t, "cx", "conflict", t, None, None))
            conn.execute(
                "INSERT INTO signal_events (kind, source, summary, context, fingerprint) "
                "VALUES ('custom:unanswered_warning', 'hook:stop', 's', ?, 'f')",
                (json.dumps({"warning_id": 2}),),
            )
            conn.commit()

        backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
        only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0123")])
        with backend.lock():
            backend.apply_migrations(only)
        backend.connection.close()

        with closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute(
                "SELECT id, window_kind, missed_cause, obsolete_cause, off_target, verdict FROM warnings ORDER BY id"
            ).fetchall() == [
                (1, "unidentified", "unknown_no_identity", None, 0, None),
                (2, "codex", "received_no_reply", "retracted", 0, None),
                (3, "unlisted", None, "superseded", 0, None),
                (4, "codex", None, None, 0, "conflict"),
            ]
            status, ctx = conn.execute("SELECT status, context FROM signal_events").fetchone()
            assert (status, json.loads(ctx)["obsolete"]) == ("dismissed", "retracted")
