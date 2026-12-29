"""作業を開いた応答に出る前の窓の様子（control.previous_windows）と、記録の無い書き換えの数え方。

書き換えは手元の hook を実際の入力で動かして数え、記録はMCPの道具を呼んで閉じる。
"""
import asyncio
import contextlib
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time

import pytest
from fastmcp import Client

import src.middleware.unrecorded_write_middleware as unrecorded_write_middleware
from hooks import stop_notice_hook, write_tally
from hooks.hook_state import HookState
from src.db import get_connection
from src.main import mcp
from src.services import (
    previous_window_service,
    session_ledger_service,
    session_registry_service,
    session_roster_service,
)
from src.services.activity_service import add_activity
from src.services.checkin_tier_service import collect_and_assemble
from src.services.topic_service import add_topic


@pytest.fixture(autouse=True)
def _setup(disable_embedding, tmp_path, monkeypatch):
    monkeypatch.setenv("HOOK_STATE_DIR", str(tmp_path / "hook-state"))
    monkeypatch.setattr(HookState, "BASE_DIR", tmp_path / "hook-state")
    monkeypatch.setattr(session_registry_service, "live_alias_entries", lambda: {})


def _sql(query: str, *params):
    with contextlib.closing(get_connection()) as conn:
        rows = [dict(r) for r in conn.execute(query, params).fetchall()]
        conn.commit()
        return rows


@pytest.fixture
def activity(temp_db):
    return add_activity("大きい書き換え", "d", ["domain:test"], check_in=False)["activity_id"]


def _window(name: str, activity_id: int | None = None, *, minutes_ago: int = 0, kind="bridge", harness="claude_code", cwd="/repo", **cols):
    """台帳に窓を置く。会話の識別子は cli-<名前>。"""
    ago = f"-{minutes_ago} minutes"
    row = {"host": "mac", "cli_session_id": f"cli-{name}" if kind == "bridge" else None, **cols}
    _sql(
        "INSERT INTO sessions (session_id, id_kind, harness, cwd, last_checkin_activity_id, last_checkin_at, last_heartbeat_at,"
        f" {', '.join(row)}) VALUES (?, ?, ?, ?, ?, CASE WHEN ? IS NULL THEN NULL ELSE datetime('now', ?) END, datetime('now', ?),"
        f" {', '.join('?' * len(row))})",
        name, kind, harness, cwd, activity_id, activity_id, ago, ago, *row.values(),
    )


def _end(name: str, reason: str = "ttl"):
    _sql("UPDATE sessions SET ended_at = CURRENT_TIMESTAMP, ended_reason = ? WHERE session_id = ?", reason, name)


def _edit(monkeypatch, name: str, path: str = "/repo/a.py", tool: str = "Edit", **extra) -> str:
    """窓の書き換えの道具の前に動く hook を1回動かし、出力を返す。"""
    data = {"session_id": f"cli-{name}", "tool_name": tool, "tool_input": {"file_path": path}, **extra}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(data)))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    stop_notice_hook.main()
    return out.getvalue()


def _spans():
    return _sql("SELECT cli_session_id, activity_id, write_count, files, closed_by FROM unrecorded_writes ORDER BY id")


def _call(monkeypatch, name: str, tool: str, args: dict):
    async def run():
        async with Client(mcp) as client:
            return await client.call_tool(tool, args, raise_on_error=False)

    monkeypatch.setattr(unrecorded_write_middleware, "get_caller_session_id", lambda: name)
    return asyncio.run(run())


def _log_args() -> dict:
    topic = add_topic(title="経緯", description="d", tags=["domain:test"])["topic_id"]
    return {"items": [{"topic_id": topic, "title": "済んだ所", "content": "aまで直した"}]}


def _previous(activity_id: int, name: str) -> dict | None:
    result = collect_and_assemble(activity_id, session_id=name)
    assert "error" not in result, result
    session_ledger_service.record_checkin(name, activity_id)
    return result["control"].get("previous_windows")


# ---- 手元の hook が数える ----


def test_hook_counts_writes_silently_and_copies_in_batches(activity, monkeypatch):
    _window("a", activity)

    for i in range(4):
        assert _edit(monkeypatch, "a", f"/repo/{i}.py").strip() in ("", "{}")
    assert [s["write_count"] for s in _spans()] == [1]  # 最初の1回だけ写している

    write_tally.flush("cli-a")
    [span] = _spans()
    assert (span["activity_id"], span["write_count"]) == (activity, 4)
    assert json.loads(span["files"]) == ["/repo/3.py", "/repo/2.py", "/repo/1.py", "/repo/0.py"]

    for _ in range(5):
        _edit(monkeypatch, "a")
    assert _spans()[0]["write_count"] == 9


def test_hook_counts_only_file_writes_of_a_checked_in_local_window(activity, monkeypatch):
    _window("a", activity)
    _window("free")

    _edit(monkeypatch, "free")
    _edit(monkeypatch, "a", tool="Bash")
    _edit(monkeypatch, "a", "/home/u/.claude/projects/x/memory/m.md")
    monkeypatch.setenv("CALM_URL", "https://calm.example.invalid/mcp")
    _edit(monkeypatch, "a")
    assert _spans() == []

    monkeypatch.delenv("CALM_URL")
    _edit(monkeypatch, "a", agent_type="general-purpose")  # サブエージェントの分は親の会話に入る
    assert [s["write_count"] for s in _spans()] == [1]


def test_denied_write_is_not_counted(activity, monkeypatch):
    _window("a", activity)
    monkeypatch.setattr(stop_notice_hook, "_notify", lambda harness, data: True)

    _edit(monkeypatch, "a")

    assert _spans() == []


def test_broken_database_does_not_break_the_hook(activity, monkeypatch):
    _window("a", activity)
    _sql("DROP TABLE unrecorded_writes")

    assert _edit(monkeypatch, "a").strip() in ("", "{}")


def test_unwritable_database_keeps_the_count_for_the_next_write(activity, monkeypatch, temp_db):
    _window("a", activity)
    with contextlib.closing(sqlite3.connect(temp_db)) as blocker:
        blocker.execute("BEGIN IMMEDIATE")
        monkeypatch.setattr(write_tally, "_BUSY_TIMEOUT_SEC", 0.01)
        _edit(monkeypatch, "a")
        blocker.rollback()
    assert _spans() == []

    _edit(monkeypatch, "a")
    assert [s["write_count"] for s in _spans()] == [2]


def test_parallel_hooks_lose_no_write(activity, monkeypatch, tmp_path):
    """1つの応答に並んだ書き換えの hook は同時に走る。"""
    _window("a", activity)
    data = json.dumps({"session_id": "cli-a", "tool_name": "Write", "tool_input": {"file_path": "/repo/a.py"}})
    procs = [
        subprocess.Popen([sys.executable, stop_notice_hook.__file__], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True)
        for _ in range(6)
    ]
    for p in procs:
        p.stdin.write(data)
        p.stdin.close()
    assert [p.wait(timeout=60) for p in procs] == [0] * 6

    write_tally.flush("cli-a")
    assert [s["write_count"] for s in _spans()] == [6]


def test_busy_database_delays_a_write_only_briefly(activity, monkeypatch, temp_db):
    _window("a", activity)
    with contextlib.closing(sqlite3.connect(temp_db)) as blocker:
        blocker.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        for _ in range(3):
            assert _edit(monkeypatch, "a").strip() in ("", "{}")
        elapsed = time.monotonic() - started
        blocker.rollback()
    assert elapsed < 2


def test_row_made_by_a_parallel_hook_is_reused(activity, monkeypatch):
    _window("a", activity)
    _edit(monkeypatch, "a")
    HookState("cli-a").set_write_tally({"activity_id": activity, "row_id": None, "pending": 4, "files": [], "copied_at": 0})

    _edit(monkeypatch, "a")
    assert [s["write_count"] for s in _spans()] == [6]


# ---- 記録したら数え直す ----


def test_record_closes_the_span_and_counting_restarts(activity, monkeypatch):
    _window("a", activity)
    for _ in range(3):
        _edit(monkeypatch, "a")

    _call(monkeypatch, "a", "add_logs", _log_args())
    _edit(monkeypatch, "a", "/repo/b.py")

    # 閉じた行には、記録の時に写していなかった分も後から足す
    assert [(s["write_count"], s["closed_by"]) for s in _spans()] == [(3, "self"), (1, None)]


def test_reading_or_failed_record_does_not_close(activity, monkeypatch):
    _window("a", activity)
    _edit(monkeypatch, "a")

    _call(monkeypatch, "a", "get_topics", {})
    _call(monkeypatch, "a", "add_logs", {"items": [{"topic_id": 999999, "title": "t", "content": "c"}]})
    _call(monkeypatch, "a", "update_activity", {"activity_id": activity, "status": "in_progress"})
    assert [s["closed_by"] for s in _spans()] == [None]

    _call(monkeypatch, "a", "update_activity", {"activity_id": activity, "description": "aまで済んだ"})
    assert [s["closed_by"] for s in _spans()] == ["self"]


# ---- 作業を開いた応答 ----


def test_successor_sees_the_dead_window_and_its_unrecorded_writes_until_it_records(activity, monkeypatch):
    _window("a", activity, minutes_ago=10)
    _edit(monkeypatch, "a", "/repo/src/a.py")
    _edit(monkeypatch, "a", "/other/b.py")
    write_tally.flush("cli-a")
    _end("a")
    _window("b")

    for _ in range(2):  # 確かめて記録するまで、入り直しても出す
        shown = _previous(activity, "b")
        assert "live" not in shown
        [entry] = shown["ended"]
        assert (entry["ended_how"], entry["host"], entry["last_active_min"]) == ("lost", "mac", 10)
        assert entry["unrecorded"] == {"writes": 2, "last_write_min": 0, "files": ["/other/b.py", "src/a.py"]}
        assert "生きていることもある" in shown["guide"] and "gitの差分" in shown["guide"]

    _call(monkeypatch, "b", "add_logs", _log_args())
    assert [s["closed_by"] for s in _spans()] == ["successor"]
    assert _previous(activity, "b") is None


def test_window_closed_normally_is_shown_once(activity):
    _window("a", activity, minutes_ago=5)
    _end("a", "unregister")
    _window("b")

    shown = _previous(activity, "b")
    assert [e["ended_how"] for e in shown["ended"]] == ["closed"]
    assert "数えるのは手元のClaude Codeだけ" in shown["guide"]
    assert _previous(activity, "b") is None


def test_live_window_is_named_with_how_to_talk(activity, monkeypatch):
    monkeypatch.setattr(
        session_registry_service, "live_alias_entries", lambda: {"cli-a": {"name": "calm-a2", "alias": "[作業] 大きい書き換え"}}
    )
    _window("a", activity)
    _edit(monkeypatch, "a")
    _window("b")

    shown = _previous(activity, "b")
    [entry] = shown["live"]
    assert (entry["name"], entry["alias"], entry["unrecorded"]["writes"]) == ("calm-a2", "[作業] 大きい書き換え", 1)
    assert "SendMessage" in shown["guide"] and "ended" not in shown
    assert _previous(activity, "b") is None  # 入り直しでは繰り返さない


def test_live_window_that_cannot_be_messaged_points_to_the_board(activity):
    _window("a", activity)
    _window("remote", kind="ephemeral", harness=None, host=None)

    guide = _previous(activity, "remote")["guide"]
    assert "「board」" in guide and "SendMessage" not in guide


def test_live_codex_window_shows_the_alias_that_the_board_accepts(activity):
    """Codexの窓はSendMessageの宛先に無いので、連絡板の問いの宛先に使える別名を出す。"""
    _window("codex", activity, harness="codex", cli_session_id=None)
    _window("b")

    shown = _previous(activity, "b")
    [entry] = shown["live"]
    assert entry["alias"].endswith("@codex") and "name" not in entry
    assert "question_to" in shown["guide"] and "SendMessage" not in shown["guide"]
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        assert session_roster_service.board_window(conn, entry["alias"]) == ("codex", activity)


def test_heartbeat_alone_does_not_make_a_window_look_active(activity):
    """開いたまま使っていない窓にも起動器の心拍は届くので、最後に動いた時刻には数えない。"""
    _window("a", activity)
    _sql("UPDATE sessions SET last_checkin_at = datetime('now', '-3 days') WHERE session_id = 'a'")
    _window("b")

    [entry] = _previous(activity, "b")["live"]
    assert entry["last_active_min"] >= 3 * 24 * 60


def test_killed_cli_on_this_machine_is_ended_before_the_heartbeat_expires(activity):
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    _window("a", activity, host=socket.gethostname(), cli_pid=gone.pid)
    _window("b")

    assert [e["ended_how"] for e in _previous(activity, "b")["ended"]] == ["closed"]


def test_own_conversation_is_not_a_previous_window(activity, monkeypatch):
    """再開で起動器だけが替わった窓には、自分の前の行も自分の書き換えも出さない。"""
    _window("old", activity, cli_session_id="cli-me")
    _edit(monkeypatch, "me")
    _end("old", "superseded")
    _window("me")

    assert _previous(activity, "me") is None


def test_remote_reconnect_is_marked_as_possibly_self(activity):
    _window("conn-1", activity, kind="ephemeral", harness=None)
    _window("conn-2", kind="ephemeral", harness=None)

    shown = _previous(activity, "conn-2")
    assert shown["live"][0]["maybe_self"] is True and "maybe_self" in shown["guide"]


def test_unrecorded_writes_of_a_window_that_moved_on_are_shown(activity, monkeypatch):
    other = add_activity("別の作業", "d", ["domain:test"], check_in=False)["activity_id"]
    _window("a", activity)
    _edit(monkeypatch, "a")
    session_ledger_service.record_checkin("a", other)
    _window("b")

    [entry] = _previous(activity, "b")["live"]
    assert entry["moved_on"] is True and entry["unrecorded"]["writes"] == 1


def test_record_does_not_close_writes_of_live_or_later_dead_windows(activity, monkeypatch):
    _window("b", activity, minutes_ago=30)
    _window("a", activity)
    _edit(monkeypatch, "a")

    _call(monkeypatch, "b", "add_logs", _log_args())  # aは生きている
    _end("a")
    _call(monkeypatch, "b", "add_logs", _log_args())  # bはaの書き換えを知らされていない

    assert [s["closed_by"] for s in _spans()] == [None]


def test_failure_does_not_break_check_in(activity, monkeypatch):
    def boom(*a):
        raise RuntimeError

    monkeypatch.setattr(previous_window_service, "build", boom)
    _window("b")
    assert _previous(activity, "b") is None


def _reconnect(name: str, new: str):
    """/mcp の再接続や起動器の入れ替わり。同じ会話に、作業をまだ持たない新しい行が立つ。"""
    _end(name, "superseded")
    _window(new, cli_session_id=f"cli-{name}")


def test_reconnected_live_window_is_not_shown_as_ended(activity):
    _window("a", activity)
    _reconnect("a", "a2")
    _window("b")

    shown = _previous(activity, "b")
    assert len(shown["live"]) == 1 and "ended" not in shown


def test_reconnected_window_that_moved_on_is_not_a_previous_window(activity):
    other = add_activity("別の作業", "d", ["domain:test"], check_in=False)["activity_id"]
    _window("a", activity, minutes_ago=5)
    _reconnect("a", "a2")
    session_ledger_service.record_checkin("a2", other)
    _window("b")

    assert _previous(activity, "b") is None


def test_reconnected_window_keeps_counting_and_its_record_closes_the_count(activity, monkeypatch):
    _window("a", activity)
    _reconnect("a", "a2")

    _edit(monkeypatch, "a")
    assert [(s["activity_id"], s["write_count"]) for s in _spans()] == [(activity, 1)]
    _call(monkeypatch, "a2", "add_logs", _log_args())
    assert [s["closed_by"] for s in _spans()] == ["self"]


def test_closed_connection_of_a_running_cli_is_not_declared_over(activity):
    """起動器だけが落ちてCLIが動いている窓は、閉じたと言い切らない。"""
    _window("a", activity, host=socket.gethostname(), cli_pid=os.getpid())
    _end("a", "unregister")
    _window("b")

    shown = _previous(activity, "b")
    assert shown["ended"][0]["ended_how"] == "lost"
    assert "生きていることもある" in shown["guide"] and "closed" not in shown["guide"]


def test_only_moved_on_live_window_does_not_ask_to_split_the_work(activity, monkeypatch):
    other = add_activity("別の作業", "d", ["domain:test"], check_in=False)["activity_id"]
    _window("a", activity)
    _edit(monkeypatch, "a")
    session_ledger_service.record_checkin("a", other)
    _window("b")

    assert "どちらがどこまで" not in _previous(activity, "b")["guide"]
