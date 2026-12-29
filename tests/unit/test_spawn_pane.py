"""scripts/spawn_pane.py の単体テスト。tmuxは呼ばず、呼び出しの中身だけを見る。"""
from __future__ import annotations

import shlex
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from scripts import spawn_pane  # noqa: E402


@pytest.fixture
def calls(monkeypatch):
    recorded: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        recorded.append(cmd)
        return SimpleNamespace(stdout="%7\n", returncode=0)

    monkeypatch.setattr(spawn_pane.subprocess, "run", fake_run)
    return recorded


@pytest.fixture
def ready(monkeypatch, tmp_path):
    """panesが有効で、tmuxの中にいて、依頼文がある状態。"""
    for name in ("CALM_BETA", "CCM_BETA", "CC_MEMORY_BETA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CALM_BETA", "panes")
    monkeypatch.setenv("TMUX", "/tmp/tmux-0/default,1,0")
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("活動 'x' を進めて。終えたら報告する", encoding="utf-8")
    return ["--name", "child-a", "--cwd", str(tmp_path), "--prompt-file", str(prompt)]


def test_opens_a_detached_window_running_claude_with_the_prompt(ready, calls, capsys):
    assert spawn_pane.main(ready) == 0
    (cmd,) = calls
    assert cmd[:3] == ["tmux", "new-window", "-d"]
    assert cmd[cmd.index("-n") + 1] == "child-a"
    assert shlex.split(cmd[-1]) == ["exec", "env", "CALM_ORDERED_WINDOW=1", "claude", "活動 'x' を進めて。終えたら報告する"]
    assert '"pane_id": "%7"' in capsys.readouterr().out


def test_model_is_passed_to_claude(ready, calls):
    assert spawn_pane.main([*ready, "--model", "opus"]) == 0
    assert shlex.split(calls[0][-1])[:6] == ["exec", "env", "CALM_ORDERED_WINDOW=1", "claude", "--model", "opus"]


def test_refused_while_panes_beta_is_off(ready, calls, monkeypatch):
    monkeypatch.setenv("CALM_BETA", "recorder")
    assert spawn_pane.main(ready) == 1
    assert calls == []


def test_refused_outside_tmux(ready, calls, monkeypatch):
    monkeypatch.delenv("TMUX")
    assert spawn_pane.main(ready) == 1
    assert calls == []


def test_refused_for_empty_prompt(ready, calls, tmp_path):
    empty = tmp_path / "empty.txt"
    empty.write_text("  \n", encoding="utf-8")
    args = [*ready[:-1], str(empty)]
    assert spawn_pane.main(args) == 1
    assert calls == []


def test_tmux_failure_is_reported_not_raised(ready, monkeypatch):
    def failing_run(cmd, **kwargs):
        raise spawn_pane.subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(spawn_pane.subprocess, "run", failing_run)
    assert spawn_pane.main(ready) == 1
