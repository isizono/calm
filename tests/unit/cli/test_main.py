"""TUIの起動口（インストール先への切り替え・文字での出力・前の起動口からの転送）のテスト。"""
import json

import pytest

from src.cli import __main__ as cli
from src.cli import forward as fw
from tests.unit.cli.fake import FakeClient


def _plugin_tree(root, *, with_cli=True, with_venv=True):
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text('{"name": "calm"}')
    (root / ".claude-plugin" / "marketplace.json").write_text('{"name": "calm-marketplace"}')
    if with_cli:
        (root / "src" / "cli").mkdir(parents=True)
        (root / "src" / "cli" / "__main__.py").write_text("")
    if with_venv:
        (root / ".venv" / "bin").mkdir(parents=True)
        (root / ".venv" / "bin" / "python").write_text("")
    return root


@pytest.mark.parametrize(
    "with_cli, with_venv, expected_installed",
    [(True, True, True), (False, True, False), (True, False, False)],
)
def test_tui_switches_to_the_installed_plugin_only_when_it_can_run_there(
    tmp_path, monkeypatch, with_cli, with_venv, expected_installed
):
    checkout = _plugin_tree(tmp_path / "checkout")
    installed = _plugin_tree(tmp_path / "cache" / "1.0", with_cli=with_cli, with_venv=with_venv)
    registry = tmp_path / "installed_plugins.json"
    registry.write_text(
        json.dumps({"plugins": {"calm@calm-marketplace": [{"scope": "user", "installPath": str(installed)}]}})
    )
    monkeypatch.setenv("CALM_INSTALLED_PLUGINS_PATH", str(registry))

    assert cli.installed_cli_root(checkout) == (installed if expected_installed else None)
    assert cli.installed_cli_root(installed) is None


def test_url_comes_from_the_new_variable_then_the_old_ones(monkeypatch):
    for name in ("CALM_TUI_URL", "CALM_ASK_BOARD_URL", "CALM_WORK_BOARD_URL"):
        monkeypatch.delenv(name, raising=False)
    assert cli.default_url() == cli.DEFAULT_URL
    monkeypatch.setenv("CALM_WORK_BOARD_URL", "http://work")
    assert cli.default_url() == "http://work"
    monkeypatch.setenv("CALM_ASK_BOARD_URL", "http://ask")
    assert cli.default_url() == "http://ask"
    monkeypatch.setenv("CALM_TUI_URL", "http://tui")
    assert cli.default_url() == "http://tui"


@pytest.mark.parametrize(
    "tab, first_line, expected",
    [
        ("dashboard", "Asks: 3", "Your tasks: 1"),
        ("asks", "Open asks: 3", "#101  E2Eの約束を確かめるテスト、どちらの基準で進める？\n"),
        ("graph", "Orchestrations: 3", "✓◐●●↳✷↳↳↳─◎"),
        ("list", "Stuck:", "自動レビューの鍵"),
    ],
)
def test_list_prints_each_tab_as_plain_text(capsys, tab, first_line, expected):
    assert cli.print_list(FakeClient(), tab) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith(first_line)
    assert expected in out
    assert "\x1b" not in out  # 色の制御文字を出さない
    assert "⇢" not in out  # 答えると動く数は出さない


def test_dashboard_list_shows_standalone_recent_work(capsys):
    assert cli.print_list(FakeClient(), "dashboard") == 0
    out = capsys.readouterr().out
    assert "Standalone: 3" in out and "検索のrecency boostを試す" in out


@pytest.mark.parametrize("given, opened", [("now", "dashboard"), ("ask", "asks"), ("graph", "graph"), ("list", "list")])
def test_old_tab_names_still_open_the_matching_tab(given, opened):
    assert cli.build_parser().parse_args(["--tab", given]).tab == opened


def test_main_refuses_to_open_the_screen_without_a_terminal(monkeypatch, capsys):
    monkeypatch.setattr(cli, "installed_cli_root", lambda root: None)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert cli.main(["--here", "--url", "http://example.invalid:1"]) == 2
    assert "Run this in a terminal" in capsys.readouterr().err


@pytest.mark.parametrize(
    "old, tab",
    [("src.work_board.__main__", "list"), ("src.ask_board.__main__", "ask")],
)
def test_old_entrances_open_their_tab_and_pass_url_list_and_here(monkeypatch, old, tab):
    import importlib

    seen = []
    monkeypatch.setattr(fw.cli, "main", lambda argv: seen.append(argv) or 0)
    module = importlib.import_module(old)
    assert module.main(["--url", "http://x", "--list", "--view", "tree", "--resting", "--here"]) == 0
    assert seen == [["--tab", tab, "--url", "http://x", "--list", "--here"]]


def test_list_for_a_regular_user_shows_recent_work_and_counts_the_old(capsys):
    from tests.unit.cli.fake import regular_world

    client = FakeClient(regular_world(old=300))
    assert cli.print_list(client, "dashboard") == 0
    out = capsys.readouterr().out
    assert "Work: 15" in out and "Your tasks" not in out and "Standalone" not in out
    assert "300 more untouched for 14+ days" in out
    assert cli.print_list(client, "graph") == 0
    out = capsys.readouterr().out
    assert out.startswith("Your turn: 2") and "Not started: 6" in out and "Orchestrations" not in out
    assert cli.print_list(client, "list") == 0
    out = capsys.readouterr().out
    assert out.startswith("Stuck: 6") and "94 more untouched for 14+ days" in out
