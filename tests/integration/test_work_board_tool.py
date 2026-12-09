"""get_work_board MCPツールの配線テスト。

止まり方の判定・並び・絞り込みの本体は tests/unit/test_work_board_service.py が持つ。
ここではツール層が引数をサービスへ渡して結果をそのまま返すことと、リモート（コネクタ）の
サーバーからも同じツールとして呼べることを検証する。
"""
import pytest

from src.main import get_work_board
from src.services import ask_service
from src.services.activity_service import add_activity


def _act(title: str) -> int:
    return add_activity(title=title, description="d", tags=["domain:test"], check_in=False)["activity_id"]


def test_get_work_board_passes_arguments_through(temp_db):
    asked = _act("人に聞いている")
    ask_service.add_ask("どうする？", blocks=[asked], tags=["domain:test"])
    idle = _act("手付かず")

    default = get_work_board()
    with_all = get_work_board(include_all=True, limit=1)
    claude_only = get_work_board(holder="claude")

    assert [a["id"] for a in default["activities"]] == [asked]
    assert with_all["total_count"] == 2
    assert [a["id"] for a in with_all["activities"]] == [asked]
    assert claude_only["activities"] == []
    assert idle not in [a["id"] for a in default["activities"]]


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
