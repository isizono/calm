"""教訓をツール名で絞る検索が、重い正規表現でサーバーを止めないことのテスト。"""
import time

from src.services import feedback_service as fs
from src.services import feedback_tool_match


def _add(name: str, tool: str) -> None:
    assert fs.write_feedback_entry(
        name=name, action="create", body="実行の前に確かめる", strength="block", timing="pre_tool",
        condition={"tool": tool, "all": []},
    )["ok"]


def test_a_tool_pattern_that_never_finishes_does_not_stop_the_server(temp_db, monkeypatch):
    _add("plain", "Bash")
    _add("heavy", r"(\w+)+!")
    assert [e["name"] for e in fs.get_feedback_entries(tool="a!")["entries"]] == ["heavy"]
    monkeypatch.setattr(feedback_tool_match, "TIMEOUT_SEC", 1)
    started = time.monotonic()
    assert fs.get_feedback_entries(tool="mcp__claude_ai_calm__write_feedback_entry")["entries"] == []
    assert time.monotonic() - started < 10
