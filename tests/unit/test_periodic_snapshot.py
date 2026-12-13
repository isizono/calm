"""サーバー起動時・check_in時の定期スナップショットと異常減少検知。"""
import runpy
import threading
from pathlib import Path

import pytest
from fastmcp import FastMCP

import src.main as main
from src.db import get_connection, init_database
from src.services import backup_service, habit_projection


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    db_path = str(tmp_path / "t.db")
    monkeypatch.setenv("DISCUSSION_DB_PATH", db_path)
    monkeypatch.delenv("CALM_DB_PATH", raising=False)
    monkeypatch.setattr(main, "_remote_servers", [])
    monkeypatch.setattr(main, "_always_habits", [])
    monkeypatch.setattr(habit_projection, "_commit_listeners", [])
    init_database()
    original = main.mcp.instructions
    yield db_path
    main.mcp.instructions = original


def _snapshots(db_path: str) -> list[Path]:
    return sorted((Path(db_path).parent / "snapshots").glob("discussion_*.db"))


def _make_anomaly(db_path: str) -> None:
    conn = get_connection()
    try:
        conn.executemany(
            "INSERT INTO discussion_topics (title, description) VALUES (?, 'd')",
            [(f"t{i}",) for i in range(120)],
        )
        conn.commit()
        backup_service.take_snapshot(db_path)
        conn.execute("DELETE FROM discussion_topics")
        conn.commit()
    finally:
        conn.close()


def test_takes_snapshot_when_none_exists(temp_db):
    assert backup_service.check_health_and_snapshot(temp_db) is None
    assert len(_snapshots(temp_db)) == 1


def test_does_not_retake_within_interval(temp_db):
    backup_service.check_health_and_snapshot(temp_db)
    backup_service.check_health_and_snapshot(temp_db)
    assert len(_snapshots(temp_db)) == 1


def test_anomaly_returns_warning_and_takes_no_snapshot(temp_db, monkeypatch):
    _make_anomaly(temp_db)
    monkeypatch.setattr(backup_service, "should_take_snapshot", lambda *a, **k: True)

    warning = backup_service.check_health_and_snapshot(temp_db)

    assert "DBデータ異常減少" in warning
    assert "- discussion_topics: 121 → 0 (-121件)" in warning
    assert "db-recovery" in warning
    assert len(_snapshots(temp_db)) == 1


def test_missing_db_is_not_created(tmp_path):
    db_path = tmp_path / "absent.db"

    assert backup_service.check_health_and_snapshot(str(db_path)) is None
    assert not db_path.exists()


def test_only_one_snapshot_runs_at_a_time(temp_db, monkeypatch):
    release = threading.Event()
    calls = []

    def slow_take(*args, **kwargs):
        calls.append(1)
        release.wait(5)

    monkeypatch.undo()  # 同期化fixtureを外して実際のスレッドで確かめる
    monkeypatch.setattr(backup_service, "take_snapshot", slow_take)
    snapshot_dir = Path(temp_db).parent / "snapshots"

    first = backup_service.start_snapshot_if_due(temp_db, snapshot_dir)
    second = backup_service.start_snapshot_if_due(temp_db, snapshot_dir)
    release.set()
    first.join(5)

    assert second is None
    assert calls == [1]
    third = backup_service.start_snapshot_if_due(temp_db, snapshot_dir)
    third.join(5)
    assert calls == [1, 1]


def test_snapshot_failure_does_not_propagate_and_releases_lock(temp_db, monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(backup_service, "take_snapshot", boom)

    assert backup_service.check_health_and_snapshot(temp_db) is None
    assert backup_service._snapshot_lock.acquire(blocking=False)
    backup_service._snapshot_lock.release()


def test_startup_takes_snapshot(temp_db):
    main.run_startup_tasks(heal_habit_projection=False)

    assert len(_snapshots(temp_db)) == 1


def test_startup_survives_health_check_failure(temp_db, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(backup_service, "check_health_and_snapshot", boom)

    main.run_startup_tasks(heal_habit_projection=False)


def test_remote_entrypoint_runs_startup_snapshot(temp_db, monkeypatch):
    monkeypatch.setenv("CALM_ALLOWED_USERS", "alice")
    monkeypatch.setenv("GITHUB_CLIENT_ID", "id")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "secret")
    monkeypatch.setenv("CALM_BASE_URL", "http://localhost:9")
    served = []
    monkeypatch.setattr(FastMCP, "run", lambda self, **kwargs: served.append(self.name))

    runpy.run_module("src.remote", run_name="__main__")

    assert served == ["calm-remote"]
    assert len(_snapshots(temp_db)) == 1
