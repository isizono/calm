"""habitsの投影ファイルは、起動では直さず、手元のサーバーの最初のcheck_inで直すことのテスト"""
import asyncio
from pathlib import Path

import pytest
from fastmcp import Client

import src.main as main
from src import config
from src.services import checkin_notices_service, habit_projection
from src.services.activity_service import add_activity
from src.services.signal_service import get_signals

_OLD = "古い投影ファイル\n"


@pytest.fixture
def projection(temp_db, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(checkin_notices_service, "heal_habit_projection", False)
    monkeypatch.setattr(main, "_always_habits", [])
    monkeypatch.setattr(main, "_remote_servers", [])
    monkeypatch.setattr(habit_projection, "_commit_listeners", [])
    monkeypatch.setattr(main.mcp, "instructions", main.mcp.instructions)
    checkin_notices_service._shown_callers.clear()
    path = Path(config.HABITS_RULES_PATH)
    path.write_text(_OLD, encoding="utf-8")
    return path


def _check_in(monkeypatch, bridge_id: str | None) -> dict:
    monkeypatch.setattr(checkin_notices_service.session_identity, "get_bridge_session_id", lambda: bridge_id)
    activity_id = add_activity(title="作業", description="d", tags=["domain:test"], check_in=False)["activity_id"]

    async def _run():
        async with Client(main.mcp) as client:
            return await client.call_tool("check_in", {"activity_id": activity_id})

    return asyncio.run(_run()).structured_content


def test_startup_leaves_the_file_and_the_first_check_in_heals_it(projection, monkeypatch):
    main.run_startup_tasks(heal_habit_projection=True)
    assert projection.read_text(encoding="utf-8") == _OLD

    _check_in(monkeypatch, "bridge-a")
    assert habit_projection.read_file_state(projection).status == "ok"

    projection.write_text(_OLD, encoding="utf-8")
    _check_in(monkeypatch, "bridge-a")
    assert projection.read_text(encoding="utf-8") == _OLD
    _check_in(monkeypatch, "bridge-b")
    assert habit_projection.read_file_state(projection).status == "ok"


@pytest.mark.parametrize(("heal", "bridge_id"), [(True, None), (False, "bridge-a")])
def test_unidentified_caller_and_remote_server_do_not_heal(projection, monkeypatch, heal, bridge_id):
    main.run_startup_tasks(heal_habit_projection=heal)

    _check_in(monkeypatch, bridge_id)

    assert projection.read_text(encoding="utf-8") == _OLD


def test_check_in_succeeds_when_healing_fails(projection, monkeypatch):
    main.run_startup_tasks(heal_habit_projection=True)

    def boom(conn):
        raise RuntimeError("boom")

    monkeypatch.setattr(habit_projection, "verify_and_heal", boom)

    env = _check_in(monkeypatch, "bridge-a")["env"]

    assert env["dashboard"]


@pytest.mark.parametrize("existing", [True, False])
def test_write_failure_is_signaled_and_check_in_succeeds(projection, monkeypatch, existing):
    main.run_startup_tasks(heal_habit_projection=True)
    if not existing:
        projection.unlink()

    def deny(*args):
        raise PermissionError("書き込めない")

    monkeypatch.setattr(habit_projection, "replace_retrying", deny)

    env = _check_in(monkeypatch, "bridge-a")["env"]

    assert env["dashboard"]
    summaries = [s["summary"] for s in get_signals(kind="machine_error")["signals"]]
    assert "habits projection heal failed: 書き込めない" in summaries
