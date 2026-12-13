"""作業ボードの起動口（インストール先の版への切り替え・--list）のテスト。"""
import json

from src.work_board.__main__ import installed_board_root, print_list
from src.work_board.state import VIEW_ALL, VIEW_STUCK


def _plugin_tree(root, *, with_board=True):
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text('{"name": "calm"}')
    (root / ".claude-plugin" / "marketplace.json").write_text('{"name": "calm-marketplace"}')
    if with_board:
        (root / "src" / "work_board").mkdir(parents=True)
        (root / "src" / "work_board" / "__main__.py").write_text("")
    (root / ".venv" / "bin").mkdir(parents=True)
    (root / ".venv" / "bin" / "python").write_text("")
    return root


def test_board_switches_only_to_an_installed_version_that_has_the_work_board(tmp_path, monkeypatch):
    checkout = _plugin_tree(tmp_path / "checkout")
    old = _plugin_tree(tmp_path / "cache" / "0.9", with_board=False)
    registry = tmp_path / "installed_plugins.json"
    registry.write_text(
        json.dumps({"plugins": {"calm@calm-marketplace": [{"scope": "user", "installPath": str(old)}]}})
    )
    monkeypatch.setenv("CALM_INSTALLED_PLUGINS_PATH", str(registry))
    assert installed_board_root(checkout) is None

    new = _plugin_tree(tmp_path / "cache" / "1.0")
    registry.write_text(
        json.dumps({"plugins": {"calm@calm-marketplace": [{"scope": "user", "installPath": str(new)}]}})
    )
    assert installed_board_root(checkout) == new


class _FakeClient:
    def __init__(self, board):
        self._board = board
        self.asked_resting = None

    def board(self, include_resting):
        self.asked_resting = include_resting
        return self._board


def _activity(id_, kind, title):
    return {
        "id": id_, "title": title, "status": "in_progress", "domains": ["calm"], "tags": [],
        "hours_since_touch": 3,
        "stop": {"kind": kind, "holder": "human", "label": "人の回答待ち", "reason": "返事待ち", "root_causes": []},
        "stuck": kind == "ask", "parents": [], "children": [], "goal": None,
    }


def test_list_prints_only_stuck_work_in_the_stuck_view(capsys):
    client = _FakeClient({
        "activities": [_activity(1, "ask", "止まってる作業"), _activity(2, "idle", "手付かずの作業")],
        "counts": {"ask": 1, "idle": 1},
        "kind_labels": {"ask": "人の回答待ち", "idle": "未着手"},
    })

    assert print_list(client, VIEW_STUCK, include_resting=True) == 0

    out = capsys.readouterr().out
    assert client.asked_resting is True
    assert "1件" in out.splitlines()[0]
    assert "止まってる作業" in out
    assert "手付かずの作業" not in out
    assert "\x1b" not in out  # 色の制御文字を出さない


def test_list_in_the_all_view_shows_idle_work_too(capsys):
    client = _FakeClient({
        "activities": [_activity(1, "ask", "止まってる作業"), _activity(2, "idle", "手付かずの作業")],
        "counts": {"ask": 1, "idle": 1},
        "kind_labels": {"ask": "人の回答待ち", "idle": "未着手"},
    })

    print_list(client, VIEW_ALL, include_resting=False)

    assert "手付かずの作業" in capsys.readouterr().out
