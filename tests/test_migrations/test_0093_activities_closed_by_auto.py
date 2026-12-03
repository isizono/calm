"""migration 0093_activities_closed_by_auto のテスト

- 適用前: closed_by='auto' はCHECKで拒否される
- 適用後: 'auto' が入り、知らない値・closed_atの無い値は拒否される
- activitiesの全列の値（closed_by・updated_at含む）、全テーブルの行数、
  トリガー・インデックス・ビューの定義、検索インデックスが前後で同じ
"""
import sqlite3

import pytest
from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend, get_connection
from test_migrations.conftest import db_before_migration, get_column_names

_COLUMNS = (
    "id, title, description, status, created_at, updated_at, last_heartbeat_at, "
    "last_heartbeat_session_id, closed_at, closed_by, closed_reason"
)
_PAST = "2026-01-02 03:04:05"


@pytest.fixture
def db_before_0093():
    with db_before_migration("0093") as db_path:
        yield db_path


def _seed(conn: sqlite3.Connection) -> None:
    """closed_byの全種類とNULLの行、子テーブルの行を入れる。"""
    values = [None, "goal_judge", "user", "claude", "external"]
    for i, closed_by in enumerate(values, start=1):
        conn.execute(
            f"INSERT INTO activities ({_COLUMNS}) VALUES (?, ?, 'd', ?, ?, ?, ?, 's', ?, ?, ?)",
            (
                i,
                f"植物の相談{i}",
                "completed" if closed_by else "in_progress",
                _PAST,
                _PAST,
                _PAST,
                _PAST if closed_by else None,
                closed_by,
                f"理由{i}" if closed_by else None,
            ),
        )
    conn.execute("INSERT INTO tags (id, namespace, name) VALUES (9001, 'domain', 'mig')")
    conn.execute("INSERT INTO activity_tags (activity_id, tag_id) VALUES (2, 9001)")
    conn.execute("INSERT INTO activity_dependencies (dependent_id, dependency_id) VALUES (2, 3)")
    conn.execute("INSERT INTO goals (id, handle, statement) VALUES (1, 'g', 's')")
    conn.execute("INSERT INTO goal_activities (activity_id, goal_id) VALUES (4, 1)")
    conn.execute(
        "INSERT INTO goal_conditions (goal_id, statement, actor, bound_type, bound_id) "
        "VALUES (1, 'c', 'claude', 'activity', 5)"
    )
    conn.execute("INSERT INTO asks (id, question, fingerprint) VALUES (1, 'q', 'f')")
    conn.execute("INSERT INTO ask_blocks (ask_id, activity_id) VALUES (1, 5)")
    conn.execute(
        "INSERT INTO relations (source_type, source_id, target_type, target_id) "
        "VALUES ('activity', 2, 'activity', 3)"
    )
    conn.execute(
        "INSERT INTO pins (source_type, source_id, target_type, target_id) "
        "VALUES ('activity', 2, 'activity', 4)"
    )
    conn.commit()


_SEEDED_CHILDREN = (
    "activity_tags",
    "activity_dependencies",
    "goal_activities",
    "goal_conditions",
    "ask_blocks",
    "relations",
    "pins",
    "search_index",
)


def _apply_migration_0093(db_path: str) -> None:
    # 後続のmigrationがスキーマを変えても比較が崩れないよう、0093だけを当てる
    backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
    only_0093 = MigrationList(
        [m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0093")]
    )
    with backend.lock():
        backend.apply_migrations(only_0093)
    backend.connection.close()


def _snapshot(conn: sqlite3.Connection) -> dict:
    # FTSの影のテーブル（_data/_idx等）は、行を書き直すと区切り方だけが変わるので比べない。
    # 版管理の台帳（yoyo・migration_ledger）は適用した分だけ増える
    tables = [
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        )
        if not r["name"].startswith(("_yoyo", "yoyo", "migration_ledger", "search_index_fts_"))
    ]
    return {
        "rows": [
            tuple(r) for r in conn.execute(f"SELECT {_COLUMNS} FROM activities ORDER BY id")
        ],
        "counts": {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables},
        "objects": [
            tuple(r)
            for r in conn.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master "
                "WHERE type IN ('trigger', 'index', 'view') ORDER BY type, name"
            )
        ],
        "search_hits": sorted(
            r[0]
            for r in conn.execute(
                "SELECT s.source_id FROM search_index_fts f JOIN search_index s ON s.id = f.rowid "
                "WHERE search_index_fts MATCH '植物の相談'"
            )
        ),
    }


def _insert_closed(conn: sqlite3.Connection, closed_by, closed_at=_PAST) -> None:
    conn.execute(
        "INSERT INTO activities (title, description, closed_by, closed_at) VALUES ('t', 'd', ?, ?)",
        (closed_by, closed_at),
    )


def test_auto_rejected_before_migration(db_before_0093):
    conn = get_connection()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert_closed(conn, "auto")
    finally:
        conn.close()


def test_rows_children_triggers_and_search_are_unchanged(db_before_0093):
    conn = get_connection()
    try:
        _seed(conn)
        before = _snapshot(conn)
    finally:
        conn.close()
    assert [before["counts"][t] for t in _SEEDED_CHILDREN] == [1, 1, 1, 1, 1, 1, 1, 5]
    assert before["search_hits"] == [1, 2, 3, 4, 5]

    _apply_migration_0093(db_before_0093)

    conn = get_connection()
    try:
        assert _snapshot(conn) == before
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        conn.execute("INSERT INTO search_index_fts(search_index_fts, rank) VALUES ('integrity-check', 0)")
        assert "closed_by_new" not in get_column_names(conn, "activities")
        # 子テーブルのFKが今のactivitiesを指している
        conn.execute("DELETE FROM activities WHERE id = 5")
        assert conn.execute("SELECT COUNT(*) FROM ask_blocks").fetchone()[0] == 0
    finally:
        conn.rollback()
        conn.close()


@pytest.mark.parametrize("closed_by", [None, "goal_judge", "user", "claude", "external", "auto"])
def test_known_values_accepted_after_migration(temp_db, closed_by):
    conn = get_connection()
    try:
        _insert_closed(conn, closed_by)
        row = conn.execute("SELECT closed_by FROM activities ORDER BY id DESC LIMIT 1").fetchone()
        assert row["closed_by"] == closed_by
    finally:
        conn.rollback()
        conn.close()


@pytest.mark.parametrize(
    ("closed_by", "closed_at"), [("server", _PAST), ("", _PAST), ("AUTO", _PAST), ("auto", None)]
)
def test_unknown_value_or_missing_closed_at_rejected(temp_db, closed_by, closed_at):
    conn = get_connection()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert_closed(conn, closed_by, closed_at)
    finally:
        conn.rollback()
        conn.close()
