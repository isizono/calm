"""launcherの目印を、実際のgitのリポジトリから集める（src/infra/workspace_marks.collect_git_marks）。

一時ディレクトリに origin 役の裸のリポジトリと作業用のクローンを作り、未コミットの変更・
未追跡のファイル・origin/main との merge-base 以降のコミットが、リポジトリからの相対
パスで集まること、秘密らしい名前とロックファイルが除かれることを確かめる。
"""
import shutil
import subprocess
from pathlib import Path

import pytest

from src.infra.workspace_marks import collect_git_marks

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
        env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
             "HOME": str(cwd), "PATH": "/usr/bin:/bin:/usr/local/bin"},
    ).stdout


def _write(path: Path, text: str = "x\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    _write(seed / "src" / "app.py")
    _write(seed / "README.md")
    _git(seed, "add", ".")
    _git(seed, "commit", "-q", "-m", "init")
    bare = tmp_path / "origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))

    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(bare), str(work))
    # origin の URL を GitHub の形にする（owner/name を取り出す確認のため。取得はしない）
    _git(work, "remote", "set-url", "origin", "git@github.com:isizono/calm.git")
    return work


def test_collects_uncommitted_untracked_and_committed_since_merge_base(clone: Path):
    _git(clone, "checkout", "-q", "-b", "feature/marks")
    _write(clone / "src" / "committed.py")
    _write(clone / "uv.lock")
    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "work")
    _write(clone / "src" / "app.py", "changed\n")
    _write(clone / "notes" / "new.md")
    _write(clone / ".env.local", "TOKEN=1\n")
    _write(clone / "config" / "secrets.yaml")

    marks = collect_git_marks(str(clone / "src"))

    assert marks["repo"] == "isizono/calm"
    assert marks["branch"] == "feature/marks"
    assert sorted(marks["files"]) == ["notes/new.md", "src/app.py", "src/committed.py"]


def test_clean_checkout_has_no_files(clone: Path):
    assert collect_git_marks(str(clone)) == {"repo": "isizono/calm", "branch": "main", "files": []}


def test_outside_a_repository_is_none(tmp_path: Path):
    assert collect_git_marks(str(tmp_path)) is None
