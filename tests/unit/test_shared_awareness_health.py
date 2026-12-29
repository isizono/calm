"""共有意識の見回り（src/services/shared_awareness_health.py）のテスト。実DB(temp_db)で確かめる。"""
import pytest

from src.db import get_connection
from src.services import session_marks_service, shared_awareness_health, signal_service


def _execute(sql: str, params=()) -> None:
    conn = get_connection(load_vec=False)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _session(session_id: str, harness: str | None, *, id_kind: str = "bridge", tool_call_hours_ago: float = 1) -> None:
    """台帳の行。心拍は今で、最後のツール呼び出しは tool_call_hours_ago 時間前。"""
    _execute(
        """
        INSERT INTO sessions (session_id, id_kind, harness, mode, last_heartbeat_at, last_tool_call_at)
        VALUES (?, ?, ?, 'interactive', CURRENT_TIMESTAMP, datetime('now', ?))
        """,
        (session_id, id_kind, harness, f"-{int(tool_call_hours_ago * 60)} minutes"),
    )


def _counter(harness: str, name: str, count: int, days_ago: int = 0) -> None:
    _execute(
        "INSERT INTO session_mark_counters (day, harness, name, count) VALUES (date('now', ?), ?, ?, ?)",
        (f"-{days_ago} days", harness, name, count),
    )


def _mark(session_id: str, kind: str = "repo", fingerprint: str = "isizono/calm") -> None:
    _execute(
        "INSERT INTO session_marks (session_id, kind, fingerprint, label) VALUES (?, ?, ?, ?)",
        (session_id, kind, fingerprint, fingerprint),
    )


def _alarms() -> list[tuple]:
    return [(a["harness"], a["kind"]) for a in shared_awareness_health.check()["alarms"]]


@pytest.fixture
def db(temp_db):
    return temp_db


class TestNoMarks:
    def test_launcher_runtime_without_any_marks_is_reported(self, db):
        _session("cc", "claude_code")
        _session("cx", "codex")
        _counter("claude_code", "marks_written", 5)

        assert _alarms() == [("codex", "no_marks")]

    def test_windows_outside_git_are_not_reported_while_headers_arrive(self, db):
        _session("cc", "claude_code")
        _counter("claude_code", "cwd_read", 1)

        assert _alarms() == []

    def test_remote_session_without_launcher_is_not_expected_to_write_marks(self, db):
        _session("remote", None, id_kind="ephemeral")
        _session("remote-cc", "claude_code", id_kind="ephemeral")

        assert _alarms() == []
        runtimes = {r["harness"]: r for r in shared_awareness_health.check()["runtimes"]}
        assert runtimes["unknown"]["remote_sessions"] == 1
        assert runtimes["claude_code"]["remote_sessions"] == 1

    def test_long_session_holding_marks_counts_as_working(self, db):
        """ファイルの変わらない長いセッションは今日の数え上げに出ないが、目印を持っていれば壊れていない。"""
        _session("cx", "codex")
        _mark("cx", "file", "isizono/calm:src/a.py")

        assert _alarms() == []

    def test_log_marks_alone_do_not_count_as_launcher_marks(self, db):
        _session("cx", "codex")
        _mark("cx", "error", "0123456789abcdef")

        assert _alarms() == [("codex", "no_marks")]

    def test_session_that_only_sent_heartbeats_is_not_expected(self, db):
        """目印はツール呼び出しに添えて届くので、24時間ツールを呼んでいないセッションには求めない。"""
        _session("idle", "codex", tool_call_hours_ago=30)

        assert _alarms() == []

    def test_marks_written_yesterday_still_count_but_older_do_not(self, db):
        _session("cc", "claude_code")
        _counter("claude_code", "marks_written", 3, days_ago=1)
        assert _alarms() == []

        _execute("DELETE FROM session_mark_counters")
        _counter("claude_code", "marks_written", 3, days_ago=2)
        assert _alarms() == [("claude_code", "no_marks")]

    def test_unknown_runtime_launcher_ignores_counters_mixed_with_remote_log_marks(self, db):
        """ランタイムの分からない launcher の行は、unknown の数え上げ（リモートのログの目印が混ざる）では救わない。"""
        _session("bridge-without-harness", None)
        _counter("unknown", "marks_written", 7)

        assert _alarms() == [("unknown", "no_marks")]


class TestFailuresAndCwd:
    def test_failure_counters_are_reported_once_each_with_breakdown(self, db):
        _counter("unknown", "jobs_dropped", 2)
        _counter("codex", "write_failed", 1)
        _counter("unknown", "write_failed", 1, days_ago=1)
        _counter("claude_code", "match_failed", 0)
        _counter("unknown", "deliver_failed", 4, days_ago=5)

        alarms = shared_awareness_health.check()["alarms"]

        assert [(a["harness"], a["kind"], a["summary"]) for a in alarms] == [
            (None, "failures", "共有意識: 目印の書き込みの失敗（write_failed）が起きている"),
            (None, "failures", "共有意識: 応答の外の仕事の取りこぼし（jobs_dropped）が起きている"),
        ]
        assert "Codex 1回" in alarms[0]["detail"] and "ランタイム不明 1回" in alarms[0]["detail"]

    @pytest.mark.parametrize(
        ("misses", "reads", "reported"),
        [(3, 2, True), (3, 3, False), (2, 0, False), (10, 0, True)],
    )
    def test_cwd_unreadable_majority(self, db, misses, reads, reported):
        _counter("codex", "cwd_unavailable", misses)
        _counter("codex", "cwd_read", reads)
        _counter("codex", "marks_written", 1)

        assert (("codex", "cwd_unreadable") in _alarms()) is reported

    def test_counts_from_real_launcher_headers(self, db):
        """数え上げの書き手（session_marks_service）の数え方と、見回りの分母・分子が噛み合う。"""
        session_marks_service.apply_launcher_marks(
            "s1", {"v": 1, "harness": "codex", "host": "h", "repo": None, "branch": None, "files": [], "cwd_miss": 4}
        )
        session_marks_service.apply_launcher_marks(
            "s1", {"v": 1, "harness": "codex", "host": "h", "repo": None, "branch": None, "files": [], "cwd_miss": 0}
        )

        assert ("codex", "cwd_unreadable") in _alarms()


class TestReport:
    def _signals(self) -> list[dict]:
        conn = get_connection(load_vec=False)
        try:
            return [
                dict(r) for r in conn.execute(
                    "SELECT id, kind, source, summary, occurrence_count, status FROM signal_events ORDER BY id"
                )
            ]
        finally:
            conn.close()

    def test_alarms_become_machine_error_signals_and_repeat_into_one(self, db):
        _session("cx", "codex")
        alarms = shared_awareness_health.check()["alarms"]

        first = shared_awareness_health.report(alarms)
        second = shared_awareness_health.report(alarms)

        signals = self._signals()
        assert [(s["kind"], s["source"], s["occurrence_count"]) for s in signals] == [
            ("machine_error", "patrol:shared_awareness", 2)
        ]
        assert first[0]["deduped"] is False and second[0]["deduped"] is True

    def test_recently_handled_alarm_is_not_written_again(self, db):
        _session("cx", "codex")
        alarms = shared_awareness_health.check()["alarms"]
        signal_id = shared_awareness_health.report(alarms)[0]["signal_id"]
        signal_service.update_signal(signal_id, status="dismissed")

        result = shared_awareness_health.report(alarms)

        assert result == [{"summary": alarms[0]["summary"], "skipped": "recently_handled"}]
        assert len(self._signals()) == 1

    def test_no_alarms_writes_nothing(self, db):
        assert shared_awareness_health.report([]) == []
        assert self._signals() == []
