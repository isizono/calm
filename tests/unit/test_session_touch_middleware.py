"""SessionTouchMiddleware / ToolCallTouchRecorder のユニットテスト。

呼び出し元の識別はHTTPヘッダ（外部境界）を差し替えて作り、台帳への書き込みは
実DB(temp_db)で確かめる。時刻は注入した時計で進める。
"""
import asyncio
import threading
import time
from unittest.mock import MagicMock

import pytest

from src.db import get_connection
from src.infra import session_identity
from src.middleware import session_touch_middleware
from src.middleware.session_touch_middleware import (
    SessionTouchMiddleware,
    ToolCallTouchRecorder,
)
from src.services import session_ledger_service


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _headers(monkeypatch, headers: dict[str, str]) -> None:
    monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)

    def fake_get_http_headers(include_all=False, include=None):
        hidden = set() if include_all else {"mcp-session-id"} - {h.lower() for h in include or ()}
        return {k: v for k, v in headers.items() if k not in hidden}

    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers", fake_get_http_headers)


def _rows() -> list[tuple]:
    conn = get_connection()
    try:
        return [
            tuple(r)
            for r in conn.execute(
                "SELECT session_id, id_kind, last_tool_call_at IS NOT NULL FROM sessions ORDER BY session_id"
            )
        ]
    finally:
        conn.close()


def _tool_call_at(session_id: str) -> str | None:
    conn = get_connection()
    try:
        row = conn.execute("SELECT last_tool_call_at FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _backdate_tool_call(session_id: str) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE sessions SET last_tool_call_at = '2000-01-01 00:00:00' WHERE session_id = ?", (session_id,)
        )
        conn.commit()
    finally:
        conn.close()


def _wait_until(condition) -> bool:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def _call(middleware: SessionTouchMiddleware) -> str:
    context = MagicMock()
    context.message.name = "roll_dice"

    async def call_next(_ctx):
        return "result"

    return asyncio.run(middleware.on_call_tool(context, call_next))


@pytest.fixture
def recorder():
    return ToolCallTouchRecorder(background=False, clock=_Clock())


class TestRecorderThrottle:
    def test_note_does_not_write_until_flushed(self, temp_db, recorder):
        """呼び出しの経路（note）ではDBに書かず、書き込みは別の経路（flush）で行う。"""
        recorder.note("s1", "bridge")
        assert _rows() == []
        recorder.flush()
        assert _rows() == [("s1", "bridge", 1)]

    def test_writes_at_most_once_per_interval_per_session(self, temp_db):
        clock = _Clock()
        recorder = ToolCallTouchRecorder(background=False, clock=clock)
        recorder.note("s1", "bridge")
        recorder.flush()
        _backdate_tool_call("s1")

        clock.now += 59
        recorder.note("s1", "bridge")
        recorder.note("s2", "ephemeral")
        recorder.flush()
        assert _tool_call_at("s1") == "2000-01-01 00:00:00"
        assert _tool_call_at("s2") is not None

        clock.now += 2
        recorder.note("s1", "bridge")
        recorder.flush()
        assert _tool_call_at("s1") != "2000-01-01 00:00:00"

    def test_failed_write_is_retried_on_next_call(self, temp_db, monkeypatch):
        clock = _Clock()
        recorder = ToolCallTouchRecorder(background=False, clock=clock)
        real = session_ledger_service.touch_tool_calls
        attempts = []

        def flaky(entries):
            attempts.append(list(entries))
            if len(attempts) == 1:
                raise RuntimeError("database is locked")
            return real(entries)

        monkeypatch.setattr(session_ledger_service, "touch_tool_calls", flaky)
        recorder.note("s1", "bridge")
        recorder.flush()
        assert _rows() == []

        clock.now += 1
        recorder.note("s1", "bridge")
        recorder.flush()
        assert _rows() == [("s1", "bridge", 1)]

    def test_idle_sweep_runs_at_most_once_per_sweep_interval(self, temp_db, monkeypatch):
        clock = _Clock()
        recorder = ToolCallTouchRecorder(background=False, clock=clock, sweep_interval_sec=300)
        real = session_ledger_service.close_idle_sessions
        sweeps = []

        def spy(*args, **kwargs):
            sweeps.append(clock.now)
            return real(*args, **kwargs)

        monkeypatch.setattr(session_ledger_service, "close_idle_sessions", spy)
        for i in range(5):
            recorder.note(f"s{i}", "bridge")
            recorder.flush()
            clock.now += 100
        assert sweeps == [1000.0, 1300.0]


class TestSubmittedJobs:
    def test_jobs_run_after_the_touch_in_submit_order(self, temp_db, recorder):
        """積んだ仕事は flush で台帳の書き込みの後に、積んだ順に走る（行がある状態で動ける）。"""
        seen = []
        recorder.note("s1", "bridge")
        recorder.submit(lambda: seen.append(("first", _rows())))
        recorder.submit(lambda: seen.append(("second", None)))
        assert seen == []
        recorder.flush()
        assert seen == [("first", [("s1", "bridge", 1)]), ("second", None)]

    def test_failing_job_does_not_stop_the_rest(self, temp_db, recorder):
        seen = []

        def boom():
            raise RuntimeError("write failed")

        recorder.submit(boom)
        recorder.submit(lambda: seen.append("after"))
        recorder.flush()
        assert seen == ["after"]

    def test_submit_refuses_beyond_the_pending_limit(self, temp_db, recorder, monkeypatch):
        monkeypatch.setattr(session_touch_middleware, "_MAX_PENDING_JOBS", 2)
        seen = []
        assert recorder.submit(lambda: seen.append(1)) is True
        assert recorder.submit(lambda: seen.append(2)) is True
        assert recorder.submit(lambda: seen.append(3)) is False
        recorder.flush()
        assert seen == [1, 2]
        # 捨てた仕事は数え上げに残る（黙って止まらない）
        from src.services import session_marks_service

        assert [(c["harness"], c["name"], c["count"]) for c in session_marks_service.get_counters()] == [
            ("unknown", "jobs_dropped", 1)
        ]

    def test_failed_touch_is_counted(self, temp_db, recorder, monkeypatch):
        def boom(entries):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(session_ledger_service, "touch_tool_calls", boom)
        recorder.note("s1", "bridge")
        recorder.flush()
        from src.services import session_marks_service

        assert [(c["name"], c["count"]) for c in session_marks_service.get_counters()] == [("write_failed", 1)]


class TestBackgroundWriter:
    def test_background_thread_writes_without_flush(self, temp_db):
        recorder = ToolCallTouchRecorder()
        recorder.note("bg-1", "ephemeral")
        for _ in range(100):
            if _rows():
                break
            asyncio.run(asyncio.sleep(0.02))
        assert _rows() == [("bg-1", "ephemeral", 1)]

    def test_loop_survives_an_unexpected_failure(self, temp_db, monkeypatch):
        """掃除が想定外の例外で落ちても、別スレッドは生きていて次の書き込みを済ませる。"""
        recorder = ToolCallTouchRecorder()
        failures = []

        def sweep_once_broken():
            if not failures:
                failures.append(1)
                raise RuntimeError("unexpected")

        monkeypatch.setattr(recorder, "_maybe_sweep", sweep_once_broken)
        recorder.note("first", "bridge")
        assert _wait_until(lambda: failures)
        recorder.note("second", "bridge")
        assert _wait_until(lambda: len(_rows()) == 2)

    def test_dead_thread_is_restarted_on_next_write(self, temp_db):
        recorder = ToolCallTouchRecorder()
        dead = threading.Thread(target=lambda: None)
        dead.start()
        dead.join()
        recorder._thread = dead
        recorder.note("s1", "bridge")
        assert _wait_until(_rows)
        assert recorder._thread is not dead

    def test_dead_thread_is_restarted_on_next_submit(self, temp_db):
        recorder = ToolCallTouchRecorder()
        dead = threading.Thread(target=lambda: None)
        dead.start()
        dead.join()
        recorder._thread = dead
        done = threading.Event()
        recorder.submit(done.set)
        assert done.wait(5)
        assert recorder._thread is not dead


class TestMiddleware:
    def test_bridge_caller_gets_bridge_row(self, temp_db, monkeypatch, recorder):
        _headers(monkeypatch, {session_identity.BRIDGE_SESSION_HEADER: "bridge-1"})
        assert _call(SessionTouchMiddleware(recorder)) == "result"
        recorder.flush()
        assert _rows() == [("bridge-1", "bridge", 1)]

    def test_remote_caller_with_mcp_session_id_gets_ephemeral_row(self, temp_db, monkeypatch, recorder):
        _headers(monkeypatch, {"mcp-session-id": "mcp-abc"})
        _call(SessionTouchMiddleware(recorder))
        recorder.flush()
        assert _rows() == [("mcp-abc", "ephemeral", 1)]

    def test_caller_without_identity_is_not_recorded(self, temp_db, monkeypatch, recorder):
        _headers(monkeypatch, {})
        assert _call(SessionTouchMiddleware(recorder)) == "result"
        recorder.flush()
        assert _rows() == []

    def test_subagent_call_touches_parent_row_only(self, temp_db, monkeypatch, recorder):
        _headers(monkeypatch, {session_identity.BRIDGE_SESSION_HEADER: "parent-1"})
        token = session_identity.set_current_agent_id("agent-7")
        try:
            _call(SessionTouchMiddleware(recorder))
        finally:
            session_identity.reset_current_agent_id(token)
        recorder.flush()
        assert _rows() == [("parent-1", "bridge", 1)]

    def test_identity_failure_does_not_break_tool_call(self, temp_db, monkeypatch, recorder):
        def boom():
            raise RuntimeError("header parse failed")

        monkeypatch.setattr(session_identity, "get_caller_ledger_identity", boom)
        assert _call(SessionTouchMiddleware(recorder)) == "result"

    def test_default_recorder_is_module_singleton(self, temp_db, monkeypatch):
        fresh = ToolCallTouchRecorder(background=False, clock=_Clock())
        monkeypatch.setattr(session_touch_middleware, "_recorder", fresh)
        _headers(monkeypatch, {session_identity.BRIDGE_SESSION_HEADER: "bridge-9"})
        _call(SessionTouchMiddleware())
        fresh.flush()
        assert _rows() == [("bridge-9", "bridge", 1)]
