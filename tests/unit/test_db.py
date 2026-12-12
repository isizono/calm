"""データベース機能のテスト"""
import os
import sqlite3
from pathlib import Path

import pytest

from src.db import (
    _check_fts5_available,
    execute_insert,
    execute_query,
    get_connection,
    get_db_path,
    inserted_row_id,
)


def test_get_db_path_with_env():
    """環境変数が設定されている場合、その値を返す"""
    test_path = "/tmp/test.db"
    os.environ["DISCUSSION_DB_PATH"] = test_path
    try:
        assert get_db_path() == test_path
    finally:
        del os.environ["DISCUSSION_DB_PATH"]


def test_get_db_path_default(tmp_path, monkeypatch):
    """環境変数が未設定の場合、デフォルトパスを返す"""
    monkeypatch.delenv("DISCUSSION_DB_PATH", raising=False)
    # get_db_path()は既定パスの親ディレクトリを作るので、実ホームに作らせない。
    # WindowsのPath.home()はHOMEでなくUSERPROFILEを見るため、Path.homeごと差し替える
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    path = get_db_path()
    assert Path(path) == tmp_path / ".claude" / ".claude-code-memory" / "discussion.db"


def test_get_db_path_ignores_stale_config_db_path(monkeypatch):
    """src.config.DB_PATHが別の値でも、get_db_path()は現在の環境変数を返す

    src.config.DB_PATHはモジュール初回import時に一度だけ解決される定数。
    get_db_path()がこれをキャッシュとして優先していた旧実装では、
    DB_PATHが一度でも非空値で固定されると、以後の環境変数の変更が
    無視され続けた。
    """
    import src.config as config

    monkeypatch.setattr(config, "DB_PATH", "/tmp/stale-cached-path.db")
    monkeypatch.setenv("DISCUSSION_DB_PATH", "/tmp/current-path.db")

    assert get_db_path() == "/tmp/current-path.db"


def test_init_database(temp_db):
    """データベース初期化が成功する"""
    conn = get_connection()
    try:
        # テーブルが作成されていることを確認
        cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
        tables = [row[0] for row in cursor.fetchall()]

        assert "discussion_topics" in tables
        assert "discussion_logs" in tables
        assert "decisions" in tables
        assert "tags" in tables
        assert "topic_tags" in tables
        assert "activity_tags" in tables
        assert "decision_tags" in tables
        assert "log_tags" in tables
    finally:
        conn.close()


def test_execute_insert_and_query(temp_db):
    """INSERT と SELECT が正しく動作する"""
    # トピックを追加（subjects廃止後）
    topic_id = execute_insert(
        "INSERT INTO discussion_topics (title, description) VALUES (?, ?)",
        ("test-topic", "テストトピック"),
    )
    assert topic_id > 0

    # 追加したトピックを取得
    rows = execute_query("SELECT * FROM discussion_topics WHERE id = ?", (topic_id,))
    assert len(rows) == 1
    assert rows[0]["title"] == "test-topic"
    assert rows[0]["description"] == "テストトピック"


def test_get_connection_returns_row_factory(temp_db):
    """接続が Row factory を使用している"""
    conn = get_connection()
    try:
        # トピックを追加
        conn.execute(
            "INSERT INTO discussion_topics (title, description) VALUES (?, ?)",
            ("test-topic", "Test description"),
        )
        conn.commit()

        # Row として取得できることを確認
        cursor = conn.execute("SELECT * FROM discussion_topics WHERE title = 'test-topic'")
        row = cursor.fetchone()
        assert row["title"] == "test-topic"  # 辞書ライクなアクセス
    finally:
        conn.close()


def test_check_fts5_available_returns_true_when_supported():
    """FTS5拡張が使える環境ではTrueを返す"""
    assert _check_fts5_available() is True


def test_check_fts5_available_leaves_no_tables_in_main_db(temp_db):
    """FTS5可否チェックの後に、本体DBへチェック用テーブルが残らない"""
    assert _check_fts5_available() is True

    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE '_fts5_check%'"
        ).fetchall()
    finally:
        conn.close()
    assert rows == []


def test_check_fts5_available_returns_false_when_fts5_missing(monkeypatch):
    """FTS5拡張が無い環境ではFalseを返す

    sqlite3.connectを差し替え、CREATE VIRTUAL TABLEが失敗したときの例外分岐のみを確認する。
    """
    import src.db as db_module

    class _FakeConnWithoutFts5:
        def execute(self, *args, **kwargs):
            raise sqlite3.OperationalError("no such module: fts5")

        def close(self):
            pass

    monkeypatch.setattr(
        db_module.sqlite3, "connect", lambda *a, **k: _FakeConnWithoutFts5()
    )
    assert db_module._check_fts5_available() is False


def test_inserted_row_id_returns_new_row_id():
    """INSERT直後のcursorから、挿入した行のidを返す"""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    conn.execute("INSERT INTO t (v) VALUES ('a')")
    cursor = conn.execute("INSERT INTO t (v) VALUES ('b')")
    assert inserted_row_id(cursor) == 2


def test_inserted_row_id_raises_when_nothing_inserted():
    """何もINSERTしていないcursorでは、Noneを返さず例外にする"""
    conn = sqlite3.connect(":memory:")
    with pytest.raises(RuntimeError, match="row id"):
        inserted_row_id(conn.cursor())


def test_vec_sqlite_backend_is_still_importable_and_loads_sqlite_vec(temp_db):
    """yoyoを遅延読み込みにしても、`from src.db import _VecSQLiteBackend` で得たbackendはsqlite-vecを読む"""
    from yoyo import default_migration_table
    from yoyo.backends import SQLiteBackend
    from yoyo.connections import parse_uri

    from src.db import _VecSQLiteBackend

    assert issubclass(_VecSQLiteBackend, SQLiteBackend)
    backend = _VecSQLiteBackend(parse_uri(f"sqlite:///{temp_db}"), default_migration_table)
    try:
        assert backend.connection.execute("SELECT vec_version()").fetchone()[0].startswith("v")
    finally:
        backend.connection.close()
