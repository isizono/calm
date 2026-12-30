"""動いているサーバーの版が、check_inの応答に出て、切り替わりが記録に残る。"""
import contextlib
import subprocess

import pytest

import src.main as main
from src.db import get_connection
from src.infra.server_version import running_version
from src.services import checkin_notices_service, habit_projection, validity_service
from src.services.activity_service import add_activity


def test_check_in_shows_the_running_server_version(temp_db, disable_embedding, monkeypatch):
    monkeypatch.setattr(checkin_notices_service, "server_version", "9.9.9")
    activity = add_activity(
        title="棚卸し", description="d", tags=["domain:fruit", "intent:investigate"], check_in=False)["activity_id"]
    assert main.check_in(activity)["env"]["server_version"] == "9.9.9"


def _recorded_versions() -> list[str]:
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        return [r["version"] for r in conn.execute("SELECT version FROM server_versions ORDER BY id")]


def test_a_version_is_recorded_only_when_it_changes(temp_db):
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        for version in ("v1", "v1", "v2", "v1"):
            validity_service.record_startup_version(conn, version)
    assert _recorded_versions() == ["v1", "v2", "v1"]


def test_startup_records_the_running_version(temp_db, disable_embedding, monkeypatch):
    # 起動処理が書き換える案内文と受け手を、後のテストに残さない
    monkeypatch.setattr(main.mcp, "instructions", main.mcp.instructions)
    monkeypatch.setattr(main, "_always_habits", [])
    monkeypatch.setattr(habit_projection, "_commit_listeners", [])
    monkeypatch.setattr(checkin_notices_service, "heal_habit_projection", False)
    main.run_startup_tasks(heal_habit_projection=False)
    assert _recorded_versions() == [checkin_notices_service.server_version]


def _git(root, *args) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
        capture_output=True, text=True, check=True, cwd=root,
    ).stdout.strip()


def test_plugin_install_is_named_by_its_directory(tmp_path):
    plugin = tmp_path / "1.2.3"
    plugin.mkdir()
    assert running_version(plugin) == "1.2.3"


def test_git_checkout_is_named_by_its_commit(tmp_path):
    _git(tmp_path, "init")
    _git(tmp_path, "commit", "--allow-empty", "-m", "first")
    name, commit = running_version(tmp_path).split()
    assert name == "git"
    assert len(commit) >= 4 and _git(tmp_path, "rev-parse", "HEAD").startswith(commit)


@pytest.mark.parametrize("error", [
    subprocess.CalledProcessError(128, "git"),
    subprocess.TimeoutExpired("git", 5),
    FileNotFoundError("git"),
])
def test_git_checkout_whose_commit_cannot_be_read_says_so(tmp_path, monkeypatch, error):
    (tmp_path / ".git").mkdir()

    def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(subprocess, "run", fail)
    assert running_version(tmp_path) == "git（番号は不明）"
