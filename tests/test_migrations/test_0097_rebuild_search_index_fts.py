"""migration 0097_rebuild_search_index_fts のテスト

0097はsearch_index_ftsを全量で作り直す。題付きの決定の取り下げで削除に題を渡して
いた壊れ方（本文の語がそのrowidに残る）と、search_indexに対応行の無い孤立行が、
適用後に消え、生きている記録は引き続き当たることを確認する。
"""
import pytest
from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend, get_connection
from src.services.tag_service import _injected_tags
from test_migrations.conftest import db_before_migration


@pytest.fixture
def db_before_0097():
    with db_before_migration("0097") as db_path:
        _injected_tags.clear()
        yield db_path


def _apply_migration_0097(db_path: str) -> None:
    parsed = parse_uri(f"sqlite:///{db_path}")
    backend = _VecSQLiteBackend(parsed, default_migration_table)
    all_migs = read_migrations(str(MIGRATIONS_DIR))
    only_0097 = MigrationList([m for m in all_migs if m.id.startswith("0097")])
    with backend.lock():
        backend.apply_migrations(only_0097)


def _hits(conn, term: str) -> list[int]:
    return [r[0] for r in conn.execute(
        "SELECT rowid FROM search_index_fts WHERE search_index_fts MATCH ?", (term,)
    ).fetchall()]


def test_rebuild_removes_leftovers_and_keeps_live_rows(db_before_0097):
    conn = get_connection()
    try:
        # 題付きの決定を、古い削除（search_index.title=題 を渡す）で取り下げた状態を作る
        retracted = conn.execute(
            "INSERT INTO decisions (decision, reason, title) VALUES (?, ?, ?)",
            ("取り下げた本文gonemarker", "理由", "題"),
        ).lastrowid
        si = conn.execute(
            "SELECT id, title FROM search_index WHERE source_type = 'decision' AND source_id = ?", (retracted,)
        ).fetchone()
        conn.execute(
            "INSERT INTO search_index_fts (search_index_fts, rowid, title, body) VALUES ('delete', ?, ?, ?)",
            (si["id"], si["title"], "理由"),
        )
        conn.execute("DELETE FROM search_index WHERE id = ?", (si["id"],))
        conn.execute("UPDATE decisions SET retracted_at = '2026-01-01 00:00:00' WHERE id = ?", (retracted,))
        # search_index に対応行の無い孤立行
        conn.execute(
            "INSERT INTO search_index_fts (rowid, title, body) VALUES (?, ?, ?)",
            (987654, "孤立", "orphanmarker"),
        )
        live = conn.execute(
            "INSERT INTO decisions (decision, reason, title) VALUES (?, ?, ?)",
            ("生きている本文livemarker", "理由", "題2"),
        ).lastrowid
        live_si = conn.execute(
            "SELECT id FROM search_index WHERE source_type = 'decision' AND source_id = ?", (live,)
        ).fetchone()["id"]
        conn.commit()
        assert _hits(conn, "gonemarker") != []
        assert _hits(conn, "orphanmarker") == [987654]
    finally:
        conn.close()

    _apply_migration_0097(db_before_0097)

    conn = get_connection()
    try:
        assert _hits(conn, "gonemarker") == []
        assert _hits(conn, "orphanmarker") == []
        assert _hits(conn, "livemarker") == [live_si]
    finally:
        conn.close()


def test_rebuild_skips_search_index_rows_without_source_row(db_before_0097):
    """元の行が無い search_index の行は FTS5 に入れ直さない（title/body が NULL の行を作らない）"""
    conn = get_connection()
    try:
        live = conn.execute(
            "INSERT INTO decisions (decision, reason, title) VALUES (?, ?, ?)",
            ("生きている本文livemarker", "理由", "題"),
        ).lastrowid
        live_si = conn.execute(
            "SELECT id FROM search_index WHERE source_type = 'decision' AND source_id = ?", (live,)
        ).fetchone()["id"]
        conn.execute(
            "INSERT INTO search_index (id, source_type, source_id, title) VALUES (?, 'material', ?, ?)",
            (987655, 987655, "ghost"),
        )
        conn.execute(
            "INSERT INTO search_index_fts (rowid, title, body) VALUES (?, ?, ?)",
            (987655, "ghost", "ghostmarker"),
        )
        conn.commit()
    finally:
        conn.close()

    _apply_migration_0097(db_before_0097)

    conn = get_connection()
    try:
        assert conn.execute("SELECT COUNT(*) FROM search_index_fts WHERE rowid = 987655").fetchone()[0] == 0
        assert _hits(conn, "ghostmarker") == []
        assert _hits(conn, "livemarker") == [live_si]
        # search_index の行は残す（vec_index と一緒に消す必要があるため）
        assert conn.execute("SELECT COUNT(*) FROM search_index WHERE id = 987655").fetchone()[0] == 1
    finally:
        conn.close()
