"""askボードの起動口（インストール先の版への切り替え）のテスト。"""
import json

import pytest

from src.ask_board.__main__ import installed_board_root, print_list
from src.ask_board.client import VIEW_OPEN


def _plugin_tree(root, *, with_board=True, with_venv=True):
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text('{"name": "calm"}')
    (root / ".claude-plugin" / "marketplace.json").write_text('{"name": "calm-marketplace"}')
    if with_board:
        (root / "src" / "ask_board").mkdir(parents=True)
        (root / "src" / "ask_board" / "__main__.py").write_text("")
    if with_venv:
        (root / ".venv" / "bin").mkdir(parents=True)
        (root / ".venv" / "bin" / "python").write_text("")
    return root


@pytest.mark.parametrize(
    "with_board, with_venv, expected_installed",
    [(True, True, True), (False, True, False), (True, False, False)],
)
def test_board_switches_to_the_installed_plugin_only_when_it_can_run_there(
    tmp_path, monkeypatch, with_board, with_venv, expected_installed
):
    checkout = _plugin_tree(tmp_path / "checkout")
    installed = _plugin_tree(tmp_path / "cache" / "1.0", with_board=with_board, with_venv=with_venv)
    registry = tmp_path / "installed_plugins.json"
    registry.write_text(
        json.dumps({"plugins": {"calm@calm-marketplace": [{"scope": "user", "installPath": str(installed)}]}})
    )
    monkeypatch.setenv("CALM_INSTALLED_PLUGINS_PATH", str(registry))

    assert installed_board_root(checkout) == (installed if expected_installed else None)
    assert installed_board_root(installed) is None


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"not_in_inbox": {"open": 2}}, "積み漏れ 2件以上"),
        ({"not_in_inbox": {"open": 0}}, None),
        ({}, None),  # 数を返さない古いサーバー
    ],
)
def test_list_says_how_many_questions_never_reached_the_inbox(capsys, reply, expected):
    class Client:
        def list_asks(self, _view):
            return {"asks": [], "total_count": 0, **reply}

    print_list(Client(), VIEW_OPEN)
    assert capsys.readouterr().out.splitlines()[1:] == ([expected] if expected else [])
