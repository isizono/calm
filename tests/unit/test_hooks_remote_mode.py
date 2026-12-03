"""リモート接続（CALM_URL）のとき、hookがローカルのDBを触らないことのテスト

hookをサーバー経由にするまでの当座の手当て（hooks/remote_mode.py）。リモート接続では
記録がリモートのDBにあり、activity・askの番号もリモートのもの。ローカルDBの同じ番号の
行を書き換えたり（生存印・自動クローズ）、ローカルの記録を注入したりしないことを見る。
"""
import pytest

import src.services.embedding_service as emb
from hooks import feedback_hook, heartbeat, session_start_hook, signal_capture
from hooks.ask_notify_section import build_ask_notify_lines, build_neighbor_ask_lines
from hooks.remote_mode import is_remote_connection
from src.db import get_connection
from src.services.activity_service import add_activity, update_activity

_REMOTE = "https://calm.example.invalid/mcp"


@pytest.fixture(autouse=True)
def disable_embedding(monkeypatch):
    monkeypatch.setattr(emb, "_server_initialized", False)
    monkeypatch.setattr(emb, "_backfill_done", True)
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: False)


@pytest.fixture
def remote(monkeypatch):
    monkeypatch.setenv("CALM_URL", _REMOTE)


def _row(activity_id: int) -> dict:
    conn = get_connection()
    try:
        return dict(
            conn.execute(
                "SELECT status, last_heartbeat_at FROM activities WHERE id = ?", (activity_id,)
            ).fetchone()
        )
    finally:
        conn.close()


class TestIsRemoteConnection:
    def test_unset_is_local(self, monkeypatch):
        for name in ("CALM_URL", "CCM_URL", "CC_MEMORY_URL"):
            monkeypatch.delenv(name, raising=False)
        assert is_remote_connection() is False

    def test_blank_is_local(self, monkeypatch):
        monkeypatch.setenv("CALM_URL", "  ")
        assert is_remote_connection() is False

    def test_set_is_remote(self, remote):
        assert is_remote_connection() is True


def test_heartbeat_does_not_touch_local_row(temp_db, remote):
    activity_id = add_activity("ローカルの作業", "d", ["domain:test"], check_in=False)["activity_id"]

    heartbeat.update_heartbeat(activity_id, "sess-1")

    assert _row(activity_id)["last_heartbeat_at"] is None


def test_session_start_does_not_open_local_db(temp_db, remote, monkeypatch):
    activity_id = add_activity("ローカルの相談", "d", ["domain:chat", "intent:discuss"], check_in=False)[
        "activity_id"
    ]
    assert "error" not in update_activity(activity_id, status="in_progress")
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE activities SET updated_at = datetime('now', '-30 days') WHERE id = ?", (activity_id,)
        )
        conn.commit()
    finally:
        conn.close()

    def _no_db():
        raise AssertionError("リモート接続でローカルDBを開いた")

    monkeypatch.setattr(session_start_hook, "get_connection", _no_db)

    context = session_start_hook._build_session_context(transcript_path="/tmp/t.jsonl")

    assert "リモート接続" in context
    assert "/tmp/t.jsonl" in context
    assert "ローカルの相談" not in context
    # 一回きりの作業の自動クローズもローカルDBに対して動かない
    assert _row(activity_id)["status"] == "in_progress"


def test_feedback_hook_does_not_connect(remote):
    assert feedback_hook._connect() is None


def test_ask_notify_does_not_read_local_db(remote, monkeypatch):
    import src.db

    def _no_db():
        raise AssertionError("リモート接続でローカルDBを開いた")

    monkeypatch.setattr(src.db, "get_connection", _no_db)

    assert build_ask_notify_lines("sess-1") == []
    assert build_neighbor_ask_lines("sess-1") == ([], [])


def test_signal_capture_does_not_write_local_db(temp_db, remote):
    signal_capture.try_capture_signal(kind="machine_error", summary="boom", source="hook:test")
    signal_capture.try_capture_guard_block("hook:test", ["blocked"])

    conn = get_connection()
    try:
        assert conn.execute("SELECT COUNT(*) FROM signal_events").fetchone()[0] == 0
    finally:
        conn.close()
