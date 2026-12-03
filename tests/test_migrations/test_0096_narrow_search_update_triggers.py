"""migration 0096_narrow_search_update_triggers のテスト

0096は検索同期のUPDATEトリガーを本文の列だけで、search_indexに行があるときだけ
発火するよう作り直す。適用前は取り下げ済み（search_indexの行が無い）記録の本文を
UPDATEするとFTS5に孤立行ができ、適用後はできないことを確認する。
"""
import pytest
from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend, get_connection
from src.services.tag_service import _injected_tags
from test_migrations.conftest import db_before_migration


@pytest.fixture
def db_before_0096():
    with db_before_migration("0096") as db_path:
        _injected_tags.clear()
        yield db_path


def _apply_migration_0096(db_path: str) -> None:
    parsed = parse_uri(f"sqlite:///{db_path}")
    backend = _VecSQLiteBackend(parsed, default_migration_table)
    all_migs = read_migrations(str(MIGRATIONS_DIR))
    only_0096 = MigrationList([m for m in all_migs if m.id.startswith("0096")])
    with backend.lock():
        backend.apply_migrations(only_0096)


def _orphan_fts_rowids(conn) -> set[int]:
    rows = conn.execute(
        "SELECT f.rowid FROM search_index_fts f "
        "WHERE NOT EXISTS (SELECT 1 FROM search_index s WHERE s.id = f.rowid)"
    ).fetchall()
    return {r[0] for r in rows}


def _drop_from_index_like_retract(conn, source_type: str, source_id: int, title: str, body: str) -> None:
    si_id = conn.execute(
        "SELECT id FROM search_index WHERE source_type = ? AND source_id = ?", (source_type, source_id)
    ).fetchone()["id"]
    conn.execute(
        "INSERT INTO search_index_fts (search_index_fts, rowid, title, body) VALUES ('delete', ?, ?, ?)",
        (si_id, title, body),
    )
    conn.execute("DELETE FROM search_index WHERE id = ?", (si_id,))


def _update_unindexed_material(conn) -> None:
    mid = conn.execute(
        "INSERT INTO materials (title, content) VALUES (?, ?)", ("資材", "本文")
    ).lastrowid
    conn.execute("UPDATE materials SET retracted_at = '2026-01-01 00:00:00' WHERE id = ?", (mid,))
    _drop_from_index_like_retract(conn, "material", mid, "資材", "本文")
    conn.execute("UPDATE materials SET content = ? WHERE id = ?", ("取り下げ後の本文", mid))
    conn.commit()


def test_before_0096_update_of_unindexed_row_creates_orphan(db_before_0096):
    """前提の確認: 古いトリガーでは孤立行ができる（直す対象が実在する）"""
    conn = get_connection()
    try:
        _update_unindexed_material(conn)
        assert _orphan_fts_rowids(conn) != set()
    finally:
        conn.close()


def test_after_0096_update_of_unindexed_row_creates_no_orphan(db_before_0096):
    _apply_migration_0096(db_before_0096)
    conn = get_connection()
    try:
        _update_unindexed_material(conn)
        assert _orphan_fts_rowids(conn) == set()
    finally:
        conn.close()


def test_after_0096_body_update_still_resyncs_fts_and_display_title(db_before_0096):
    _apply_migration_0096(db_before_0096)
    conn = get_connection()
    try:
        did = conn.execute(
            "INSERT INTO decisions (decision, reason) VALUES (?, ?)", ("旧本文oldmarker", "理由")
        ).lastrowid
        si_id = conn.execute(
            "SELECT id FROM search_index WHERE source_type = 'decision' AND source_id = ?", (did,)
        ).fetchone()["id"]
        conn.execute(
            "UPDATE decisions SET decision = ?, title = ? WHERE id = ?", ("新本文newmarker", "題", did)
        )
        conn.commit()

        def hits(term):
            return [r[0] for r in conn.execute(
                "SELECT rowid FROM search_index_fts WHERE search_index_fts MATCH ?", (term,)
            ).fetchall()]

        assert hits("oldmarker") == []
        assert hits("newmarker") == [si_id]
        assert conn.execute("SELECT title FROM search_index WHERE id = ?", (si_id,)).fetchone()["title"] == "題"
    finally:
        conn.close()
