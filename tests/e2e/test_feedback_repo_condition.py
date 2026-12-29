"""フィードバック条件の `$repo` を、実際のgitリポジトリに対して検証する。"""
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.services import feedback_rules as rules
from src.services import feedback_service as fs

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "hooks"))

import feedback_hook as hook  # type: ignore  # noqa: E402

pytestmark = pytest.mark.usefixtures("lessons_without_examples")


def _git(*args: str) -> None:
    subprocess.run(["git", *args], check=True, capture_output=True)


def _init_repo(path: Path, origin: str | None) -> Path:
    _git("init", str(path))
    if origin:
        _git("-C", str(path), "remote", "add", "origin", origin)
    return path


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch, tmp_path):
    """ユーザーのグローバル設定（insteadOf等）と、親から継いだGIT_*の影響を断つ。"""
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    rules.origin_repo.cache_clear()
    yield
    rules.origin_repo.cache_clear()


@pytest.fixture
def repos(tmp_path):
    calm = _init_repo(tmp_path / "calm", "git@github.com:isizono/calm.git")
    other = _init_repo(tmp_path / "other dir", "https://github.com/someone/other")
    no_origin = _init_repo(tmp_path / "no-origin", None)
    outside = tmp_path / "outside"
    outside.mkdir()
    return {"calm": calm, "other": other, "no-origin": no_origin, "outside": outside, "root": tmp_path}


def _repo_matches(pattern: str, *, cwd, command: str | None = None) -> bool:
    cond = {"tool": None, "all": [{"field": "$repo", "op": "regex", "value": pattern}]}
    tool_input = {} if command is None else {"command": command}
    return rules.evaluate_condition(
        cond, timing="pre_tool", tool_input=tool_input, cwd=None if cwd is None else str(cwd)
    )


def test_repo_match_and_mismatch(repos):
    assert _repo_matches("^isizono/calm$", cwd=repos["calm"])
    assert not _repo_matches("^isizono/calm$", cwd=repos["other"])


@pytest.mark.parametrize("where", ["no-origin", "outside", "missing"])
def test_unresolvable_location_never_matches(repos, where):
    assert not _repo_matches(".*", cwd=repos["root"] / where)


def test_worktree_resolves_to_origin(repos):
    calm = str(repos["calm"])
    _git("-C", calm, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--allow-empty", "-m", "init")
    tree = repos["root"] / "tree"
    _git("-C", calm, "worktree", "add", str(tree))
    assert (tree / ".git").is_file()
    assert _repo_matches("^isizono/calm$", cwd=tree)


@pytest.mark.parametrize(
    "template",
    [
        "cd {calm} && ls",
        "  cd   {calm}  ; ls",
        "cd {calm}\nls",
        'cd "{calm}" && ls',
        "cd '{calm}'&& ls",
        "cd ../calm && ls",
        "cd ~/calm && ls",
        'cd "~/calm" && ls',
        "cd {calm} || exit 1; ls",
        "cd {calm}",
    ],
)
def test_leading_cd_selects_the_target(repos, template):
    command = template.format(calm=repos["calm"].as_posix())
    assert _repo_matches("^isizono/calm$", cwd=repos["other"], command=command)


def test_leading_cd_with_space_in_path(repos):
    command = f'cd "{repos["other"].as_posix()}" && ls'
    assert _repo_matches("^someone/other$", cwd=repos["calm"], command=command)


@pytest.mark.parametrize(
    "command",
    [
        "cd $HOME/calm && ls",
        'cd "$DIR" && ls',
        "cd `pwd` && ls",
        "cd $(git rev-parse --show-toplevel) && ls",
        'cd "$(dirname "$0")" && ls',
        "cd a\\ b && ls",
        "cd - && ls",
        "cd && ls",
        "cd\nls",
        "cd",
        "cd -P /tmp && ls",
        "cd /tmp 2>/dev/null && ls",
        "cd /tmp | ls",
        "cd /tmp & ls",
    ],
)
def test_unreadable_cd_does_not_fall_back_to_cwd(repos, command):
    assert not _repo_matches(".*", cwd=repos["calm"], command=command)


@pytest.mark.parametrize("command", ["ls", "cdk deploy && ls", "ls && cd /nowhere && ls"])
def test_without_leading_cd_uses_cwd(repos, command):
    assert _repo_matches("^isizono/calm$", cwd=repos["calm"], command=command)


def test_without_cwd_only_an_absolute_cd_resolves(repos, monkeypatch):
    # テストプロセスのcwdがリポジトリの親でも、そこを基準にしない
    monkeypatch.chdir(repos["root"])
    assert not _repo_matches(".*", cwd=None, command="cd calm && ls")
    assert not _repo_matches(".*", cwd=None, command="ls")
    absolute = f"cd {repos['calm'].as_posix()} && ls"
    assert _repo_matches("^isizono/calm$", cwd=None, command=absolute)


@pytest.mark.parametrize(
    "url,expected",
    [
        ("git@github.com:isizono/calm.git", "isizono/calm"),
        ("github.com:isizono/calm", "isizono/calm"),
        ("https://github.com/isizono/calm", "isizono/calm"),
        ("https://github.com/isizono/calm.git", "isizono/calm"),
        ("https://github.com/isizono/calm.git/", "isizono/calm"),
        ("https://user:token@github.com/isizono/calm.git", "isizono/calm"),
        ("ssh://git@github.com/isizono/calm.git", "isizono/calm"),
        ("ssh://git@github.com:22/isizono/calm.git", "isizono/calm"),
        ("https://gitlab.com/group/sub/name.git", None),
        ("https://github.com/only-one", None),
        ("/srv/git/calm.git", None),
        ("../calm", None),
        ("C:/repos/calm", None),
        ("file:///srv/git/calm.git", None),
        ("", None),
    ],
)
def test_normalize_repo_url(url, expected):
    assert rules._normalize_repo_url(url) == expected


@pytest.fixture
def git_calls(monkeypatch, repos):
    """reposの用意が済んでから、subprocess.runの呼び出しを素通しで記録する。"""
    calls: list[list[str]] = []
    real_run = subprocess.run

    def spy(args, **kwargs):
        calls.append(args)
        return real_run(args, **kwargs)

    monkeypatch.setattr(rules.subprocess, "run", spy)
    return calls


def test_git_is_not_called_when_an_earlier_clause_fails(repos, git_calls):
    cond = {
        "tool": "Bash",
        "all": [
            {"field": "command", "op": "regex", "value": "deploy"},
            {"field": "$repo", "op": "regex", "value": "calm"},
        ],
    }
    kwargs = {"timing": "pre_tool", "cwd": str(repos["calm"])}
    assert not rules.evaluate_condition(cond, tool_name="Bash", tool_input={"command": "ls"}, **kwargs)
    assert not rules.evaluate_condition(cond, tool_name="Read", tool_input={"command": "deploy"}, **kwargs)
    assert git_calls == []
    assert rules.evaluate_condition(cond, tool_name="Bash", tool_input={"command": "deploy"}, **kwargs)
    assert len(git_calls) == 1


def test_same_location_calls_git_once(repos, git_calls):
    assert _repo_matches("^isizono/calm$", cwd=repos["calm"])
    assert _repo_matches("^isizono/calm$", cwd=repos["calm"])
    assert len(git_calls) == 1


# ---------------------------------------------------------------------------
# hook を通した結合
# ---------------------------------------------------------------------------


@pytest.fixture
def db(monkeypatch, temp_db):
    monkeypatch.setenv("CALM_DB_PATH", temp_db)
    return temp_db


def _run_hook(event: dict, monkeypatch, capsys) -> dict:
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    hook.main()
    return json.loads(capsys.readouterr().out.strip() or "{}")


def _create_entry(name: str, body: str, strength: str, timing: str, clauses: list[dict]) -> None:
    result = fs.write_feedback_entry(
        name=name,
        action="create",
        body=body,
        strength=strength,
        timing=timing,
        condition={"tool": "Bash", "all": clauses},
    )
    assert result["ok"], result


def _event(name: str, cwd: Path, session_id: str) -> dict:
    return {
        "hook_event_name": name,
        "session_id": session_id,
        "prompt_id": "p1",
        "tool_name": "Bash",
        "tool_input": {"command": "ls"},
        "cwd": str(cwd),
        "error": "boom",
        # サブエージェント扱いにして、当たりが無いときの促し文を出させない
        "agent_type": "builder",
    }


def _decision(out: dict) -> str | None:
    return out.get("hookSpecificOutput", {}).get("permissionDecision")


def test_pre_tool_use_blocks_only_in_the_matching_repo(db, repos, monkeypatch, capsys):
    _create_entry(
        "repo-only", "対象リポジトリの注意", "block", "pre_tool",
        [{"field": "$repo", "op": "regex", "value": "^isizono/calm$"}],
    )
    assert _run_hook(_event("PreToolUse", repos["other"], "s1"), monkeypatch, capsys) == {}
    assert _decision(_run_hook(_event("PreToolUse", repos["calm"], "s2"), monkeypatch, capsys)) == "deny"


def test_post_tool_use_failure_evaluates_cwd(db, repos, monkeypatch, capsys):
    _create_entry(
        "cwd-only", "対象ディレクトリの注意", "notify", "tool_fail",
        [{"field": "$cwd", "op": "regex", "value": r"[/\\]calm$"}],
    )
    assert _run_hook(_event("PostToolUseFailure", repos["other"], "s1"), monkeypatch, capsys) == {}
    out = _run_hook(_event("PostToolUseFailure", repos["calm"], "s2"), monkeypatch, capsys)
    assert "対象ディレクトリの注意" in out["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize(
    "error", [subprocess.TimeoutExpired(cmd="git", timeout=2), FileNotFoundError("git")]
)
def test_git_failure_leaves_the_hook_working(db, repos, monkeypatch, capsys, error):
    _create_entry(
        "repo-only", "対象リポジトリの注意", "block", "pre_tool",
        [{"field": "$repo", "op": "regex", "value": ".*"}],
    )
    _create_entry("always", "常に出る注意", "block", "pre_tool", [])
    timeouts: list[float] = []

    def failing_run(args, **kwargs):
        timeouts.append(kwargs["timeout"])
        raise error

    monkeypatch.setattr(rules.subprocess, "run", failing_run)
    assert not _repo_matches(".*", cwd=repos["calm"])
    out = _run_hook(_event("PreToolUse", repos["calm"], "s1"), monkeypatch, capsys)
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "常に出る注意" in reason
    assert "対象リポジトリの注意" not in reason
    assert timeouts == [rules.GIT_TIMEOUT_SEC]
