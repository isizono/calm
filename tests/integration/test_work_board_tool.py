"""get_work_board MCPツールの配線テスト。

止まり方の判定・並び・絞り込みの本体は tests/unit/test_work_board_service.py が持つ。
ここではツール層が引数をサービスへ渡して結果をそのまま返すことと、リモート（コネクタ）の
サーバーからも同じツールとして呼べることを検証する。
"""
import pytest

from src.db import get_connection
from src.main import get_work_board
from src.services import ask_service
from src.services.activity_service import add_activity, update_activity
from src.services.overview_service import STALLED_AFTER_HOURS


def _act(title: str) -> int:
    return add_activity(title=title, description="d", tags=["domain:test"], check_in=False)["activity_id"]


def _make_stale(activity_id: int) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE activities SET updated_at = datetime('now', ?), last_heartbeat_at = NULL WHERE id = ?",
            (f"-{STALLED_AFTER_HOURS + 1} hours", activity_id),
        )
        conn.commit()
    finally:
        conn.close()


def test_get_work_board_passes_arguments_through(temp_db):
    asked = _act("人に聞いている")
    ask_service.add_ask("どうする？", blocks=[asked], tags=["domain:test"])
    stalled = _act("止まっている")
    update_activity(stalled, status="in_progress")
    _make_stale(stalled)
    _act("手付かず")

    default = get_work_board()
    with_all = get_work_board(include_all=True, limit=1)
    claude_only = get_work_board(holder="claude")

    assert [a["id"] for a in default["activities"]] == [asked, stalled]
    assert with_all["total_count"] == 3
    assert [a["id"] for a in with_all["activities"]] == [asked]
    assert [a["id"] for a in claude_only["activities"]] == [stalled]


def test_get_work_board_surfaces_validation_error(temp_db):
    assert get_work_board(holder="someone")["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.asyncio
async def test_remote_server_serves_the_work_board(temp_db, monkeypatch):
    from src.remote import create_remote_server

    monkeypatch.setenv("CALM_ALLOWED_USERS", "alice")
    monkeypatch.setenv("CALM_BASE_URL", "https://calm.example.invalid")
    monkeypatch.setenv("GITHUB_CLIENT_ID", "dummy-id")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "dummy-secret")
    asked = _act("人に聞いている")
    ask_service.add_ask("どうする？", blocks=[asked], tags=["domain:test"])

    result = await create_remote_server().call_tool("get_work_board", {"holder": "human"})

    assert [a["id"] for a in result.structured_content["activities"]] == [asked]
