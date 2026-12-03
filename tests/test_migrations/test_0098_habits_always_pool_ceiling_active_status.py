"""migration 0098_habits_always_pool_ceiling_active_status のテスト

0065 の天井トリガー2本は status を見ずに always プールの合計を数えていた。0098 は
同じ名前・同じラチェットのまま、合計とNEW/OLDの判定を `status = 'active'` に絞り、
UPDATE トリガーの対象列に status を加える。アプリ層のゲート・配信と同じ集合を数える
ことと、archived から戻す status だけの更新も見張ることを確認する。
"""
import sqlite3

import pytest
from yoyo import default_migration_table, read_migrations
from yoyo.connections import parse_uri
from yoyo.migrations import MigrationList

from src.db import MIGRATIONS_DIR, _VecSQLiteBackend, get_connection
from test_migrations.conftest import db_before_migration


@pytest.fixture
def db_before_0098():
    with db_before_migration("0098") as db_path:
        yield db_path


def _apply_migration_0098(db_path: str) -> None:
    parsed = parse_uri(f"sqlite:///{db_path}")
    backend = _VecSQLiteBackend(parsed, default_migration_table)
    all_migs = read_migrations(str(MIGRATIONS_DIR))
    only_0098 = MigrationList([m for m in all_migs if m.id.startswith("0098")])
    with backend.lock():
        backend.apply_migrations(only_0098)


def _seed_pool(conn, *, active_chars: int, archived_chars: int) -> None:
    """初期habitをintelligently化し、有効・archived の always habit を1件ずつ置く。"""
    conn.execute("UPDATE habits SET trigger_mode = 'intelligently' WHERE trigger_mode = 'always'")
    conn.execute(
        "INSERT INTO habits (content, trigger_mode, active, status) VALUES (?, 'always', 1, 'active')",
        ("a" * active_chars,),
    )
    conn.execute(
        "INSERT INTO habits (content, trigger_mode, active, status) VALUES (?, 'always', 1, 'archived')",
        ("b" * archived_chars,),
    )
    conn.commit()


def _promote_sql(conn, chars: int) -> None:
    habit_id = conn.execute(
        "INSERT INTO habits (content, trigger_mode, active) VALUES (?, 'intelligently', 1)",
        ("c" * chars,),
    ).lastrowid
    conn.execute("UPDATE habits SET trigger_mode = 'always' WHERE id = ?", (habit_id,))


def test_before_0098_archived_counts_toward_ceiling(db_before_0098):
    """0065 のままだと archived も数え、有効1300・archived 700 で90字の昇格を拒否する"""
    conn = get_connection()
    try:
        _seed_pool(conn, active_chars=1300, archived_chars=700)
        with pytest.raises(sqlite3.IntegrityError):
            _promote_sql(conn, 90)
    finally:
        conn.rollback()
        conn.close()


def test_after_0098_archived_is_excluded_from_ceiling(db_before_0098):
    """0098 の後は archived を数えないので、同じ昇格が通る"""
    conn = get_connection()
    try:
        _seed_pool(conn, active_chars=1300, archived_chars=700)
    finally:
        conn.close()

    _apply_migration_0098(db_before_0098)

    conn = get_connection()
    try:
        _promote_sql(conn, 90)
        conn.commit()
        total = conn.execute(
            "SELECT SUM(LENGTH(content)) FROM habits "
            "WHERE active = 1 AND status = 'active' AND trigger_mode = 'always'"
        ).fetchone()[0]
        assert total == 1390
    finally:
        conn.close()


def test_after_0098_insert_ceiling_counts_only_active(db_before_0098):
    """INSERT の天井も有効なものだけを数え、2000字を超えるなら拒否する"""
    _apply_migration_0098(db_before_0098)

    conn = get_connection()
    try:
        _seed_pool(conn, active_chars=1900, archived_chars=1000)
        conn.execute(
            "INSERT INTO habits (content, trigger_mode, active) VALUES (?, 'always', 1)",
            ("d" * 100,),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO habits (content, trigger_mode, active) VALUES (?, 'always', 1)",
                ("e",),
            )
        # archived で入れるものは天井の対象外
        conn.execute(
            "INSERT INTO habits (content, trigger_mode, active, status) VALUES (?, 'always', 1, 'archived')",
            ("f" * 500,),
        )
    finally:
        conn.rollback()
        conn.close()


def test_after_0098_unarchive_is_guarded_and_archiving_always_allowed(db_before_0098):
    """archived→active の status だけの更新も天井を見る。archived にする更新は天井に掛からない"""
    _apply_migration_0098(db_before_0098)

    conn = get_connection()
    try:
        _seed_pool(conn, active_chars=1900, archived_chars=200)
        archived_id = conn.execute(
            "SELECT id FROM habits WHERE status = 'archived' AND trigger_mode = 'always'"
        ).fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE habits SET status = 'active' WHERE id = ?", (archived_id,))
        conn.rollback()

        active_id = conn.execute(
            "SELECT id FROM habits WHERE status = 'active' AND trigger_mode = 'always'"
        ).fetchone()[0]
        conn.execute("UPDATE habits SET status = 'archived' WHERE id = ?", (active_id,))
        conn.commit()
    finally:
        conn.close()
