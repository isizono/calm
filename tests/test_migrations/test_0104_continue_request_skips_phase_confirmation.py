"""migration 0104_continue_request_skips_phase_confirmation のテスト

- 配布時のままの文は書き換わる
- 利用者が直した文は変わらない
- always habitの合計が天井近くでも、migrationが失敗しない
"""
import sqlite3
from contextlib import closing

from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend
from test_migrations.conftest import db_before_migration

_MIGRATION_SQL = next(MIGRATIONS_DIR.glob("0104_*.sql")).read_text(encoding="utf-8")

_HABIT = "SELECT id, content FROM habits WHERE content LIKE 'フェーズを混ぜ%'"
_NOTES = "SELECT notes FROM tags WHERE namespace = 'intent' AND name = 'implement'"
_POOL = (
    "SELECT SUM(LENGTH(content)) FROM habits "
    "WHERE active = 1 AND status = 'active' AND trigger_mode = 'always'"
)


def _apply_migration_0104(db_path: str) -> None:
    backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{db_path}"), default_migration_table)
    only = MigrationList([m for m in read_migrations(str(MIGRATIONS_DIR)) if m.id.startswith("0104")])
    with backend.lock():
        backend.apply_migrations(only)
    backend.connection.close()


def _one(db_path: str, sql: str):
    with closing(sqlite3.connect(db_path)) as conn:
        return conn.execute(sql).fetchone()


def _write(db_path: str, sql: str, params: tuple) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(sql, params)


def test_rewrites_the_distributed_texts():
    with db_before_migration("0104") as db_path:
        habit_before, notes_before = _one(db_path, _HABIT), _one(db_path, _NOTES)

        _apply_migration_0104(db_path)

        habit_after, notes_after = _one(db_path, _HABIT), _one(db_path, _NOTES)
        assert habit_after[0] == habit_before[0]
        assert habit_after[1] != habit_before[1]
        assert f"SET content = '{habit_after[1]}'" in _MIGRATION_SQL
        # update_habitがalwaysのcontentに課す上限（100字未満）に収まり、あとから編集できる
        assert len(habit_after[1]) < 100
        assert notes_after[0].startswith(notes_before[0])
        assert len(notes_after[0]) > len(notes_before[0])
        assert f"SET notes = '{notes_after[0]}'" in _MIGRATION_SQL


def test_leaves_texts_edited_by_the_user():
    with db_before_migration("0104") as db_path:
        habit_id, _ = _one(db_path, _HABIT)
        _write(db_path, "UPDATE habits SET content = ? WHERE id = ?", ("フェーズを混ぜない。私の決まり", habit_id))
        _write(
            db_path,
            "UPDATE tags SET notes = notes || ? WHERE namespace = 'intent' AND name = 'implement'",
            ("\n- 私の決まり",),
        )
        before = _one(db_path, _HABIT), _one(db_path, _NOTES)

        _apply_migration_0104(db_path)

        assert (_one(db_path, _HABIT), _one(db_path, _NOTES)) == before


def test_full_habit_pool_does_not_break_the_migration():
    with db_before_migration("0104") as db_path:
        # 増える字数より1字だけ空きが足りない状態にする
        room = 2000 - _one(db_path, _POOL)[0] - 35
        _write(db_path, "INSERT INTO habits (content) VALUES (?)", ("あ" * room,))
        habit_before, notes_before = _one(db_path, _HABIT), _one(db_path, _NOTES)

        _apply_migration_0104(db_path)

        assert _one(db_path, _HABIT) == habit_before
        notes_after = _one(db_path, _NOTES)
        assert notes_after != notes_before
        assert f"SET notes = '{notes_after[0]}'" in _MIGRATION_SQL
