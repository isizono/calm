"""直しの確かめ方の検査のステップを、ワークフローから取り出して実gitリポジトリで実行する。"""
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = "scripts/check_fix_check.py"
_STEP = "Check fixes ship with a way to see them working"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="ワークフローのrunステップはbash専用で、ubuntu-latest限定で実行する"
)


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _commit(repo, files):
    for name, content in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c")


def _run(tmp_path, files, title="fix: 直す", body="", script_in_base=True):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    for key, value in (("user.email", "t@example.com"), ("user.name", "T"), ("commit.gpgsign", "false")):
        _git(repo, "config", key, value)
    script = {_SCRIPT: (_ROOT / _SCRIPT).read_text(encoding="utf-8")}
    _commit(repo, {"src/a.py": "1\n", **(script if script_in_base else {})})
    _git(repo, "checkout", "-q", "-b", "pr")
    _commit(repo, {**({} if script_in_base else script), **files})
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "pr")
    steps = yaml.safe_load((_ROOT / ".github/workflows/test.yml").read_text(encoding="utf-8"))["jobs"]["lint-docs"]["steps"]
    run = next(s["run"] for s in steps if s.get("name") == _STEP)
    return subprocess.run(
        ["bash", "-e", "-c", run], cwd=repo, capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "CALM_PR_TITLE": title, "CALM_PR_BODY": body},
    )


@pytest.mark.parametrize("script_in_base", [True, False])
def test_a_fix_without_a_check_fails_and_says_what_to_add(tmp_path, script_in_base):
    result = _run(tmp_path, {"src/a.py": "2\n"}, script_in_base=script_in_base)
    assert result.returncode == 1
    assert "src/fix_checks/" in result.stderr and "no-fix-check" in result.stderr


def test_a_fix_that_ships_a_check_passes(tmp_path):
    assert _run(tmp_path, {"src/a.py": "2\n", "src/fix_checks/a.yaml": "fixes: a\n"}).returncode == 0


def test_a_waived_fix_passes(tmp_path):
    assert _run(tmp_path, {"src/a.py": "2\n"}, body="[no-fix-check: 起動時のログにしか出ない]").returncode == 0


def test_other_changes_pass(tmp_path):
    assert _run(tmp_path, {"src/a.py": "2\n"}, title="feat: 足す").returncode == 0


def test_the_base_version_of_the_checker_decides(tmp_path):
    assert _run(tmp_path, {"src/a.py": "2\n", _SCRIPT: "print('ok')\n"}).returncode == 1
