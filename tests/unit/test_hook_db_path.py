"""hookのDBパス解決が src.db.get_db_path と一致することのテスト

hookとサーバーが別のDBを見ると、hookの記録・通知がサーバー側に届かない
（DISCUSSION_DB_PATHだけを設定した環境、CALM_DB_PATHが空文字の環境など）。
環境変数の組み合わせごとに、各hookの解決結果がサーバーと同じパスになることを確かめる。
"""
import pytest

from hooks import (
    ask_answer_rewake_hook,
    feedback_hook,
    message_display_id_titles,
    recorder_watch,
    sanitize_backfill_hook,
    sanitize_tool_result_hook,
)
from hooks.hook_db_path import resolve_db_path
from src.db import get_db_path

_DB_ENV_NAMES = ("CALM_DB_PATH", "CCM_DB_PATH", "CC_MEMORY_DB_PATH", "DISCUSSION_DB_PATH")

_RESOLVERS = {
    "hook_db_path": resolve_db_path,
    "ask_answer_rewake_hook": ask_answer_rewake_hook._resolve_db_path,
    "feedback_hook": feedback_hook._resolve_db_path,
    "message_display_id_titles": message_display_id_titles._db_path,
    "recorder_watch": recorder_watch._resolve_db_path,
    "sanitize_backfill_hook": sanitize_backfill_hook._resolve_db_path,
    "sanitize_tool_result_hook": sanitize_tool_result_hook._resolve_db_path,
}


@pytest.mark.parametrize("resolver", list(_RESOLVERS.values()), ids=list(_RESOLVERS))
@pytest.mark.parametrize(
    "env",
    [
        {"CALM_DB_PATH": "/tmp/calm.db"},
        {"DISCUSSION_DB_PATH": "/tmp/discussion.db"},
        {"CALM_DB_PATH": "/tmp/calm.db", "DISCUSSION_DB_PATH": "/tmp/discussion.db"},
        {"CALM_DB_PATH": "", "DISCUSSION_DB_PATH": "/tmp/discussion.db"},
        {"CCM_DB_PATH": "/tmp/legacy.db"},
        {},
    ],
    ids=["calm", "discussion", "calm_wins", "empty_calm_falls_back", "legacy_name", "default"],
)
def test_hook_db_path_matches_server(env, resolver, tmp_path, monkeypatch):
    for name in _DB_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    # 既定パスのときget_db_pathは親ディレクトリを作るので、実ホームに作らせない
    monkeypatch.setenv("HOME", str(tmp_path))

    assert resolver() == get_db_path()
