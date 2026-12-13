"""migration 0095_goal_conditions_bound_records_checked のテスト

0095はgoal_conditionsを再構築し、bound_typeのCHECKにlog/materialを足し、
checked_at / checked_byを追加する。既存行（idを含む）と索引が保たれること、
新旧のCHECKが効くこと、新規DBにそのまま適用できることを確認する。
"""
import sqlite3

import pytest
from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend, get_connection
from test_migrations.conftest import db_before_migration, get_column_names

NEW_COLUMNS = {"checked_at", "checked_by"}


@pytest.fixture
def db_before_0095():
    """0095未満のmigrationを適用したDBを提供する。"""
    with db_before_migration("0095") as db_path:
        yield db_path


def _apply_migration_0095(db_path: str) -> None:
    parsed = parse_uri(f"sqlite:///{db_path}")
    backend = _VecSQLiteBackend(parsed, default_migration_table)
    all_migs = read_migrations(str(MIGRATIONS_DIR))
    only_0095 = MigrationList([m for m in all_migs if m.id.startswith("0095")])
    with backend.lock():
        backend.apply_migrations(only_0095)


def _insert_goal(conn: sqlite3.Connection, handle: str = "g-0095") -> int:
    return conn.execute(
        "INSERT INTO goals (handle, statement) VALUES (?, '終わり')", (handle,)
    ).lastrowid


def _insert_condition(conn: sqlite3.Connection, goal_id: int, **cols) -> int:
    base = {"statement": "人が答える", "actor": "human", "state": "open"}
    base.update(cols)
    keys = ", ".join(["goal_id", *base])
    marks = ", ".join("?" * (len(base) + 1))
    return conn.execute(
        f"INSERT INTO goal_conditions ({keys}) VALUES ({marks})", (goal_id, *base.values())
    ).lastrowid


class TestFreshDb:
    def test_fresh_db_has_new_columns_and_index(self, temp_db):
        conn = get_connection()
        try:
            assert NEW_COLUMNS <= get_column_names(conn, "goal_conditions")
            indexes = {
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'goal_conditions'"
                ).fetchall()
            }
            assert "idx_goal_conditions_goal" in indexes
        finally:
            conn.close()

    def test_columns_absent_before_0095(self, db_before_0095):
        conn = get_connection()
        try:
            assert not (NEW_COLUMNS & get_column_names(conn, "goal_conditions"))
        finally:
            conn.close()


class TestRebuildKeepsRows:
    def test_existing_rows_and_ids_survive(self, db_before_0095):
        conn = get_connection()
        try:
            goal_id = _insert_goal(conn)
            open_id = _insert_condition(conn, goal_id)
            done_id = _insert_condition(
                conn, goal_id, state="satisfied", last_satisfied_at="2026-01-01 00:00:00",
                bound_type="decision", bound_id=7, note="済",
            )
            conn.commit()
        finally:
            conn.close()

        _apply_migration_0095(db_before_0095)

        conn = get_connection()
        try:
            rows = {
                r["id"]: r
                for r in conn.execute("SELECT * FROM goal_conditions ORDER BY id").fetchall()
            }
            assert set(rows) == {open_id, done_id}
            done = rows[done_id]
            assert (done["state"], done["bound_type"], done["bound_id"], done["note"]) == (
                "satisfied", "decision", 7, "済"
            )
            assert done["last_satisfied_at"] == "2026-01-01 00:00:00"
            assert done["checked_at"] is None and done["checked_by"] is None
            # 新しい行は既存idの続きから採番される
            new_id = _insert_condition(conn, goal_id)
            assert new_id > done_id
        finally:
            conn.close()


class TestChecks:
    def test_bound_type_accepts_log_and_material(self, temp_db):
        conn = get_connection()
        try:
            goal_id = _insert_goal(conn)
            _insert_condition(conn, goal_id, bound_type="log", bound_id=1)
            _insert_condition(conn, goal_id, bound_type="material", bound_id=1)
            with pytest.raises(sqlite3.IntegrityError):
                _insert_condition(conn, goal_id, bound_type="topic", bound_id=1)
        finally:
            conn.close()

    def test_checked_by_check(self, temp_db):
        conn = get_connection()
        try:
            goal_id = _insert_goal(conn)
            _insert_condition(conn, goal_id, checked_at="2026-01-01 00:00:00", checked_by="human")
            with pytest.raises(sqlite3.IntegrityError):
                _insert_condition(conn, goal_id, checked_by="external")
        finally:
            conn.close()

    def test_existing_checks_still_hold(self, temp_db):
        conn = get_connection()
        try:
            goal_id = _insert_goal(conn)
            with pytest.raises(sqlite3.IntegrityError):
                _insert_condition(conn, goal_id, state="waived")
            with pytest.raises(sqlite3.IntegrityError):
                _insert_condition(conn, goal_id, state="satisfied")
            with pytest.raises(sqlite3.IntegrityError):
                _insert_condition(conn, goal_id, bound_type="log")
        finally:
            conn.close()
