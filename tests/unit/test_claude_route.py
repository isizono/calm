"""scripts/claude_route.py の単体テスト。

claudeの起動（os.execvp）は外部境界としてmonkeypatchし、`--print`/`--show`の
出力と、execvpに渡るコマンドを検証する。
"""
import json
import os
import shlex
import sys
from pathlib import Path

import pytest

from scripts import claude_route


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("CALM_MODEL_ROUTES", str(tmp_path / "model-routes.json"))
    monkeypatch.setattr(claude_route, "ROUTE_SETTINGS_DIR", tmp_path / "route-settings")


@pytest.fixture
def execvp_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(claude_route.os, "execvp", lambda file, args: calls.append(list(args)))
    return calls


def _write_routes(tmp_path, routes):
    path = tmp_path / "model-routes.json"
    path.write_text(json.dumps({"routes": routes}), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def test_default_route_execs_claude_with_model_and_passes_args_through(execvp_calls, tmp_path):
    rc = claude_route.main(["simple", "--", "--bg", "依頼文"])

    assert rc == 0
    assert execvp_calls == [["claude", "--model", "haiku", "--bg", "依頼文"]]
    assert not (tmp_path / "route-settings").exists()


def test_normal_route_adds_no_model_flag(execvp_calls):
    claude_route.main(["normal", "--", "--bg", "x"])

    assert execvp_calls == [["claude", "--bg", "x"]]


@pytest.mark.skipif(sys.platform == "win32", reason="権限の検査はPOSIXのみ")
def test_env_goes_through_private_settings_file_not_command_line(execvp_calls, tmp_path):
    _write_routes(
        tmp_path,
        {"simple": {"model": "glm-5.3", "env": {"ANTHROPIC_AUTH_TOKEN": "secret-token"}}},
    )

    claude_route.main(["simple", "--", "--bg", "x"])

    (command,) = execvp_calls
    settings_path = Path(command[command.index("--settings") + 1])
    assert command == ["claude", "--model", "glm-5.3", "--settings", str(settings_path), "--bg", "x"]
    assert "secret-token" not in " ".join(command)
    assert json.loads(settings_path.read_text(encoding="utf-8")) == {"env": {"ANTHROPIC_AUTH_TOKEN": "secret-token"}}
    assert settings_path.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("flag", ["--model", "--model=opus", "--settings"])
def test_conflicting_flags_are_refused(execvp_calls, capsys, flag):
    rc = claude_route.main(["hard", "--", "--bg", flag, "x"])

    assert rc == 2
    assert execvp_calls == []
    assert flag.split("=")[0] in capsys.readouterr().err


def test_flag_after_double_dash_in_claude_args_is_prompt_text(execvp_calls):
    """claude側の `--` 以降はプロンプトなので、`--model` という語があっても拒まない。"""
    rc = claude_route.main(["hard", "--", "--bg", "--", "--modelの話"])

    assert rc == 0
    assert execvp_calls == [["claude", "--model", "fable", "--bg", "--", "--modelの話"]]


def test_print_outputs_command_without_exec(execvp_calls, capsys):
    rc = claude_route.main(["simple", "--print", "--", "--bg", "a b"])

    assert rc == 0
    assert execvp_calls == []
    assert shlex.split(capsys.readouterr().out) == ["claude", "--model", "haiku", "--bg", "a b"]


def test_show_reports_env_keys_but_not_values(execvp_calls, capsys, tmp_path):
    path = _write_routes(tmp_path, {"recorder": {"model": "m", "env": {"ANTHROPIC_AUTH_TOKEN": "secret-token"}}})

    rc = claude_route.main(["recorder", "--show"])

    out = capsys.readouterr().out
    assert rc == 0
    assert json.loads(out) == {
        "route": "recorder",
        "model": "m",
        "env_keys": ["ANTHROPIC_AUTH_TOKEN"],
        "source": str(path),
    }
    assert "secret-token" not in out
    assert execvp_calls == []


def test_unknown_route_exits_2(execvp_calls, capsys):
    rc = claude_route.main(["nope", "--", "--bg", "x"])

    assert rc == 2
    assert "'nope'" in capsys.readouterr().err
    assert execvp_calls == []


@pytest.mark.skipif(sys.platform == "win32", reason="権限の検査はPOSIXのみ")
def test_regenerated_settings_file_replaces_old_one_and_stays_private(execvp_calls, tmp_path):
    """前回の起動で作ったファイルがあっても、新しいenvで置き換わり、本人だけが読める権限のまま。"""
    old = tmp_path / "route-settings" / "simple.settings.json"
    old.parent.mkdir(parents=True)
    old.write_text(json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": "old"}}), encoding="utf-8")
    os.chmod(old, 0o644)
    _write_routes(tmp_path, {"simple": {"model": "m", "env": {"ANTHROPIC_AUTH_TOKEN": "new"}}})

    claude_route.main(["simple", "--", "--bg", "x"])

    assert json.loads(old.read_text(encoding="utf-8")) == {"env": {"ANTHROPIC_AUTH_TOKEN": "new"}}
    assert old.stat().st_mode & 0o077 == 0
