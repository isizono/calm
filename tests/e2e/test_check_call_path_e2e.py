"""`.github/workflows/test.yml` の「呼ばれ方」検査のステップを、実gitリポジトリで実行して検証する。

ステップのシェルスクリプトをワークフローから取り出してそのまま実行する(再実装しない)。
リポジトリは、CIのcheckoutと同じくbaseを第一親に持つマージコミットをHEADにする。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.check_call_path import FIELDS

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW_PATH = _PROJECT_ROOT / ".github" / "workflows" / "test.yml"
_SCRIPT = "scripts/check_call_path.py"
_REAL_DETECTOR = (_PROJECT_ROOT / _SCRIPT).read_text(encoding="utf-8")

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="ワークフローのrunステップはbash専用で、ubuntu-latest限定で実行する"
)

TOOL_A = "@mcp.tool()\ndef tool_a():\n    pass\n"
TOOL_B = "\n\n@mcp.tool()\ndef tool_b():\n    pass\n"
FILLED = "## 呼ばれ方\n\n" + "".join(f"- {name}: 書いた\n" for name in FIELDS)


def _hooks(*scripts: str) -> str:
    entries = [{"hooks": [{"command": "uv", "args": ["run", f"hooks/{s}"]}]} for s in scripts]
    return json.dumps({"hooks": {"Stop": entries}})


BASE_FILES = {_SCRIPT: _REAL_DETECTOR, "src/main.py": TOOL_A, "hooks/hooks.json": _hooks("a.py")}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _commit(repo: Path, files: dict[str, str], message: str) -> None:
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def _run_step(
    tmp_path: Path,
    pr_files: dict[str, str],
    body: str,
    base_files: dict[str, str] = BASE_FILES,
    later_base_files: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    for key, value in (("user.email", "t@example.com"), ("user.name", "T"), ("commit.gpgsign", "false")):
        _git(repo, "config", key, value)
    _commit(repo, base_files, "base")
    _git(repo, "checkout", "-q", "-b", "pr")
    _commit(repo, pr_files, "pr")
    _git(repo, "checkout", "-q", "main")
    if later_base_files:
        _commit(repo, later_base_files, "main moved on")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "pr")

    steps = yaml.safe_load(_WORKFLOW_PATH.read_text(encoding="utf-8"))["jobs"]["lint-docs"]["steps"]
    step = next(s for s in steps if _SCRIPT in s.get("run", ""))
    env = dict(os.environ)
    for key, value in step["env"].items():
        env[key] = value.replace("${{ github.event.pull_request.body }}", body)
    return subprocess.run(
        ["bash", "-eo", "pipefail", "-c", step["run"]],
        cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8",
    )


@pytest.mark.parametrize(
    "pr_files, added",
    [
        ({"src/main.py": TOOL_A + TOOL_B}, "ツール tool_b"),
        ({"hooks/hooks.json": _hooks("a.py", "b.py")}, "hook Stop: b.py"),
        ({".codex/hooks.json": _hooks("c.py")}, "hook Stop: c.py"),
    ],
    ids=["tool", "hook", "codex-hook"],
)
def test_addition_fails_until_the_fields_are_filled(tmp_path, pr_files, added):
    (tmp_path / "empty").mkdir()
    (tmp_path / "filled").mkdir()

    failed = _run_step(tmp_path / "empty", pr_files, "## 概要\n\n説明\n")
    passed = _run_step(tmp_path / "filled", pr_files, FILLED)

    assert failed.returncode == 1
    assert f"  - {added}\n" in failed.stderr
    assert f"空の欄: {'、'.join(FIELDS)}\n" in failed.stderr
    assert passed.returncode == 0, passed.stderr


@pytest.mark.parametrize(
    "pr_files",
    [
        {"README.md": "docs only\n"},
        {"src/main.py": TOOL_A.replace("pass", "return 1")},
        {"src/main.py": "", "hooks/hooks.json": _hooks()},
        # 登録済みのhookをCodexにも登録しただけ
        {".codex/hooks.json": _hooks("a.py")},
    ],
    ids=["docs", "tool-body", "removal", "existing-hook-on-codex"],
)
def test_change_that_adds_nothing_passes_with_an_empty_body(tmp_path, pr_files):
    result = _run_step(tmp_path, pr_files, "")
    assert result.returncode == 0, result.stderr


def test_tool_added_on_main_after_branching_is_not_blamed_on_the_pr(tmp_path):
    result = _run_step(
        tmp_path, {"README.md": "docs only\n"}, "", later_base_files={"src/main.py": TOOL_A + TOOL_B}
    )
    assert result.returncode == 0, result.stderr


def test_base_version_judges_even_if_the_pr_rewrites_the_detector(tmp_path):
    result = _run_step(tmp_path, {_SCRIPT: "raise SystemExit(0)\n", "src/main.py": TOOL_A + TOOL_B}, "")
    assert result.returncode == 1
    assert "ツール tool_b" in result.stderr


def test_pr_that_introduces_the_detector_is_judged_by_its_own_version(tmp_path):
    base = {k: v for k, v in BASE_FILES.items() if k != _SCRIPT}
    result = _run_step(tmp_path, {_SCRIPT: _REAL_DETECTOR, "src/main.py": TOOL_A + TOOL_B}, "", base_files=base)
    assert result.returncode == 1
    assert "ツール tool_b" in result.stderr


def test_unreadable_registration_warns_and_passes(tmp_path):
    result = _run_step(tmp_path, {"hooks/hooks.json": "{"}, "")
    assert result.returncode == 0
    assert "WARNING" in result.stderr


def test_unknown_ref_is_an_error_not_a_pass(tmp_path):
    _git(tmp_path, "init", "-q")
    result = subprocess.run(
        [sys.executable, str(_PROJECT_ROOT / _SCRIPT), "--base", "nope", "--head", "nope"],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf-8",
    )
    assert result.returncode == 2
