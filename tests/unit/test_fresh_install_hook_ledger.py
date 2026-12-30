"""入れたばかりでDBがまだ無い・表がまだ無いとき、発話フックの台帳の書き込みとはじめの一言が落ちず、空のDBファイルも作らないことを見る。"""
import sqlite3

import pytest

from hooks.breach_cue import unreturned_breach_line
from src.services import session_ledger_service


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "discussion.db"
    monkeypatch.delenv("CALM_DB_PATH", raising=False)
    monkeypatch.setenv("DISCUSSION_DB_PATH", str(path))
    return path


def test_no_db_file_is_left_untouched(db_path):
    session_ledger_service.record_human_prompt("cli-a", "todo.py に --pending を足して")
    session_ledger_service.clear_human_prompt("cli-a")
    assert unreturned_breach_line(None) is None
    assert not db_path.exists()


def test_db_without_sessions_table_passes_silently(db_path):
    sqlite3.connect(db_path).close()
    session_ledger_service.record_human_prompt("cli-a", "todo.py に --pending を足して")
    session_ledger_service.clear_human_prompt("cli-a")


def test_db_before_the_column_is_added_passes_silently(db_path):
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE sessions (session_id TEXT, cli_session_id TEXT, ended_at TIMESTAMP)")
    session_ledger_service.record_human_prompt("cli-a", "todo.py に --pending を足して")
    session_ledger_service.clear_human_prompt("cli-a")
