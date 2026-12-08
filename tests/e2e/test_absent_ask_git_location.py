"""hooks/absent_ask_hook.py の git_location を、実際のgitリポジトリで確かめる。

URLからowner/nameを取る部分は tests/unit/test_absent_ask_hook.py で見る。
ここでは実プロセスのgitを呼んで、リポジトリ名・ブランチの取り方を確かめる。
"""
import subprocess

import pytest

from hooks import absent_ask_hook as hook


def _repo(tmp_path, branch: str, remote: str | None = None):
    repo = tmp_path / "work"
    repo.mkdir()

    def run(*args: str) -> None:
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    run("init", "-q", "-b", branch)
    if remote:
        run("remote", "add", "origin", remote)
    return repo


@pytest.mark.parametrize(
    "remote",
    ["git@github.com:acme/infra.git", "https://github.com/acme/infra", "https://github.com/acme/infra.git/"],
)
def test_repo_from_origin_and_branch(tmp_path, remote):
    repo = _repo(tmp_path, "feat/x", remote)
    assert hook.git_location(str(repo / ".")) == ("acme/infra", "feat/x")


def test_without_remote_uses_directory_name(tmp_path):
    repo = _repo(tmp_path, "feat/x")
    assert hook.git_location(str(repo)) == ("work", "feat/x")


def test_token_in_remote_url_is_not_used(tmp_path):
    repo = _repo(tmp_path, "main", "https://user:ghp_SECRET@github.com/acme/infra.git")
    assert hook.git_location(str(repo)) == ("acme/infra", "main")


def test_not_a_repository(tmp_path):
    assert hook.git_location(str(tmp_path)) == (None, None)
    assert hook.git_location("/no/such/dir") == (None, None)
    assert hook.git_location(None) == (None, None)


def test_spent_budget_gives_up_without_calling_git(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "main")
    monkeypatch.setattr(hook, "GIT_TOTAL_BUDGET_SECONDS", 0)
    assert hook.git_location(str(repo)) == (None, None)
