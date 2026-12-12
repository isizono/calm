"""hooks/stop_hook.py がcheck-in中のactivity（checked_in_activity）を直近のcheck-inで更新することのテスト

add_activityは作成と同時にcheck_inする。check_in(A)の後にadd_activity(B)で作業を
切り替えたら、以降のheartbeatや自動askの紐づけ先はBでなければならない。
stdinにStopイベントを流してmain()をin-processで実行し、HookStateに残った値を見る。
"""
import io
import json
import sys

import pytest

from hooks import stop_hook
from hooks.hook_state import HookState

_TOOL = "mcp__plugin_calm_calm__"


@pytest.fixture
def state_dir(tmp_path, monkeypatch, temp_db):
    d = tmp_path / "state"
    d.mkdir()
    monkeypatch.setattr(HookState, "BASE_DIR", d)
    monkeypatch.delenv("HOOK_STATE_DIR", raising=False)
    return d


def _append(path, *objs):
    with path.open("a", encoding="utf-8") as f:
        for obj in objs:
            f.write(json.dumps(obj) + "\n")


def _check_in(use_id: str, activity_id: int) -> list[dict]:
    return [
        {"type": "assistant", "timestamp": "2026-12-01T00:00:00Z", "message": {"content": [
            {"type": "tool_use", "id": use_id, "name": _TOOL + "check_in",
             "input": {"activity_id": activity_id}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": use_id,
             "content": json.dumps({"activity": {"id": activity_id}})}]}},
    ]


def _add_activity(use_id: str, activity_id: int) -> list[dict]:
    return [
        {"type": "assistant", "timestamp": "2026-12-01T01:00:00Z", "message": {"content": [
            {"type": "tool_use", "id": use_id, "name": _TOOL + "add_activity",
             "input": {"title": "other", "description": "d", "tags": ["domain:x", "intent:y"]}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": use_id,
             "content": json.dumps({"activity_id": activity_id,
                                    "check_in_result": {"activity": {"id": activity_id}}})}]}},
    ]


def _run_stop(monkeypatch, capsys, transcript, session_id: str) -> None:
    event = {"session_id": session_id, "transcript_path": str(transcript), "hook_event_name": "Stop"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    stop_hook.main()
    capsys.readouterr()


def test_add_activity_after_check_in_switches_checked_in_activity(state_dir, tmp_path, monkeypatch, capsys):
    """check_in(5)の後のターンでadd_activity(9)すると、checked_in_activityは9になる。"""
    transcript = tmp_path / "t.jsonl"
    _append(transcript, {"type": "user", "message": {"content": "start"}}, *_check_in("c1", 5))
    _run_stop(monkeypatch, capsys, transcript, "sid-x")
    assert HookState("sid-x").get_checked_in_activity() == 5

    _append(transcript, {"type": "user", "message": {"content": "now do something else"}}, *_add_activity("a1", 9))
    _run_stop(monkeypatch, capsys, transcript, "sid-x")

    assert HookState("sid-x").get_checked_in_activity() == 9


def test_check_in_after_add_activity_switches_back(state_dir, tmp_path, monkeypatch, capsys):
    """add_activity(9)の後にcheck_in(5)し直せば、checked_in_activityは5に戻る。"""
    transcript = tmp_path / "t.jsonl"
    _append(
        transcript,
        {"type": "user", "message": {"content": "start"}},
        *_add_activity("a1", 9),
        *_check_in("c1", 5),
    )
    _run_stop(monkeypatch, capsys, transcript, "sid-y")

    assert HookState("sid-y").get_checked_in_activity() == 5
