"""SessionMarksMiddleware / MarksHeaderTracker のユニットテスト。

HTTPリクエストのヘッダー（外部境界）を差し替えて呼び、書き込みは実DB(temp_db)で確かめる。
別スレッドは使わず、recorder の flush() で書き込みを走らせる。
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.infra import session_identity
from src.infra.marks_protocol import MARKS_HEADER_LOWER, MAX_HEADER_CHARS, encode_header
from src.middleware.session_marks_middleware import (
    MarksHeaderTracker,
    SessionMarksMiddleware,
)
from src.middleware.session_touch_middleware import ToolCallTouchRecorder
from src.services import session_marks_service


def _value(**over) -> str:
    payload = {"v": 1, "harness": "claude_code", "host": "devbox", "repo": "isizono/calm",
               "branch": "main", "files": ["src/a.py"], "cwd_miss": 0}
    payload.update(over)
    return encode_header(payload)


def _request(monkeypatch, headers: dict[str, str]) -> None:
    lowered = {k.lower(): v for k, v in headers.items()}
    monkeypatch.setattr(
        "fastmcp.server.dependencies.get_http_request", lambda: SimpleNamespace(headers=lowered)
    )
    monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)
    monkeypatch.setattr(
        "fastmcp.server.dependencies.get_http_headers",
        lambda include_all=False, include=None: lowered,
    )


def _call(middleware, name="roll_dice", arguments=None, result="result"):
    context = MagicMock()
    context.message.name = name
    context.message.arguments = arguments or {}

    async def call_next(_ctx):
        return result

    return asyncio.run(middleware.on_call_tool(context, call_next))


def _labels(session_id: str) -> list[tuple[str, str]]:
    return [(m["kind"], m["label"]) for m in session_marks_service.get_session_marks(session_id)]


@pytest.fixture
def recorder():
    return ToolCallTouchRecorder(background=False)


@pytest.fixture
def spy_submit(recorder, monkeypatch):
    calls = []
    real = recorder.submit

    def spy(job):
        calls.append(job)
        return real(job)

    monkeypatch.setattr(recorder, "submit", spy)
    return calls


class TestHeader:
    def test_header_is_written_off_the_call_path(self, temp_db, monkeypatch, recorder):
        _request(monkeypatch, {"x-calm-bridge-session-id": "b1", MARKS_HEADER_LOWER: _value()})
        assert _call(SessionMarksMiddleware(recorder)) == "result"
        assert _labels("b1") == []
        recorder.flush()
        assert _labels("b1") == [("branch", "main"), ("file", "src/a.py"), ("repo", "isizono/calm")]

    def test_same_header_is_not_queued_again(self, temp_db, monkeypatch, recorder, spy_submit):
        middleware = SessionMarksMiddleware(recorder, MarksHeaderTracker(recorder, min_interval_sec=0))
        _request(monkeypatch, {"x-calm-bridge-session-id": "b1", MARKS_HEADER_LOWER: _value()})
        _call(middleware)
        _call(middleware)
        assert len(spy_submit) == 1
        _request(monkeypatch, {"x-calm-bridge-session-id": "b1", MARKS_HEADER_LOWER: _value(files=["src/b.py"])})
        _call(middleware)
        assert len(spy_submit) == 2
        recorder.flush()
        assert ("file", "src/b.py") in _labels("b1")
        assert ("file", "src/a.py") not in _labels("b1")

    def test_calls_without_header_or_bridge_id_queue_nothing(self, temp_db, monkeypatch, recorder, spy_submit):
        middleware = SessionMarksMiddleware(recorder)
        _request(monkeypatch, {"x-calm-bridge-session-id": "b1"})
        _call(middleware)
        _request(monkeypatch, {"mcp-session-id": "remote-1", MARKS_HEADER_LOWER: _value()})
        _call(middleware)
        assert spy_submit == []

    def test_oversized_and_broken_headers_are_counted_not_written(self, temp_db, monkeypatch, recorder):
        middleware = SessionMarksMiddleware(recorder)
        _request(monkeypatch, {"x-calm-bridge-session-id": "b1", MARKS_HEADER_LOWER: "A" * (MAX_HEADER_CHARS + 1)})
        _call(middleware)
        _request(monkeypatch, {"x-calm-bridge-session-id": "b2", MARKS_HEADER_LOWER: "%%%not-base64%%%"})
        _call(middleware)
        recorder.flush()
        assert _labels("b1") == [] and _labels("b2") == []
        assert [(c["harness"], c["name"], c["count"]) for c in session_marks_service.get_counters()] == [
            ("unknown", "header_rejected", 2)
        ]

    def test_failed_write_is_retried_when_the_same_header_comes_again(self, temp_db, monkeypatch, recorder):
        tracker = MarksHeaderTracker(recorder)
        real = session_marks_service.replace_launcher_marks
        attempts = []

        def flaky(session_id, payload):
            attempts.append(session_id)
            if len(attempts) == 1:
                raise RuntimeError("database is locked")
            return real(session_id, payload)

        monkeypatch.setattr(session_marks_service, "replace_launcher_marks", flaky)
        tracker.note("b1", _value())
        recorder.flush()
        tracker.note("b1", _value())
        recorder.flush()
        assert attempts == ["b1", "b1"]
        assert ("repo", "isizono/calm") in _labels("b1")

    def test_changes_are_written_at_most_once_per_interval_and_the_latest_wins(
        self, temp_db, monkeypatch, recorder, spy_submit
    ):
        now = [100.0]
        tracker = MarksHeaderTracker(recorder, min_interval_sec=10.0, clock=lambda: now[0])
        tracker.note("b1", _value(files=["src/a.py"]))
        now[0] += 3
        tracker.note("b1", _value(files=["src/b.py"]))
        tracker.note("b1", _value(files=["src/c.py"]))
        assert len(spy_submit) == 1
        recorder.flush()
        assert ("file", "src/a.py") in _labels("b1")
        # 間隔が空いた後の呼び出しで、その時に届いている最新の値を書く
        now[0] += 8
        tracker.note("b1", _value(files=["src/c.py"]))
        assert len(spy_submit) == 2
        recorder.flush()
        assert ("file", "src/c.py") in _labels("b1")
        assert ("file", "src/a.py") not in _labels("b1")
        # 別のセッションは間隔を共有しない
        tracker.note("b2", _value())
        assert len(spy_submit) == 3

    def test_unchanged_resend_does_not_rematch(self, temp_db, monkeypatch, recorder):
        from src.services import session_notes_service

        matched = []
        monkeypatch.setattr(session_notes_service, "match_and_queue", lambda sid, *a: matched.append(sid) or 0)
        tracker = MarksHeaderTracker(recorder, min_interval_sec=0)
        tracker.note("b1", _value(files=["src/a.py"]))
        recorder.flush()
        # launcherの定期の送り直し（中身は同じでも、cwd_missなどで値が違うことがある）
        tracker.note("b1", _value(files=["src/a.py"], cwd_miss=1))
        recorder.flush()
        tracker.note("b1", _value(files=["src/b.py"]))
        recorder.flush()
        assert matched == ["b1", "b1"]

    def test_header_failure_does_not_break_the_tool_call(self, temp_db, monkeypatch, recorder):
        def boom():
            raise RuntimeError("no request")

        monkeypatch.setattr("fastmcp.server.dependencies.get_http_request", boom)
        assert _call(SessionMarksMiddleware(recorder)) == "result"


def _logs_result(created, errors=()):
    return SimpleNamespace(structured_content={"created": list(created), "errors": list(errors)})


class TestAddLogs:
    def test_marks_from_created_logs_only(self, temp_db, monkeypatch, recorder):
        _request(monkeypatch, {"x-calm-bridge-session-id": "b1"})
        items = [
            {"topic_id": 1, "content": "KeyError: 'token'"},
            {"topic_id": 999, "content": "TypeError: should be skipped (this item failed)"},
            {"topic_id": 1, "content": "isizono/calm#12 を見た", "tags": ["res:prod-db"]},
        ]
        result = _logs_result(
            [{"log_id": 1, "tags": ["domain:calm"]}, {"log_id": 2, "tags": ["domain:calm", "res:prod-db"]}],
            [{"index": 1, "error": {"code": "CONSTRAINT_VIOLATION"}}],
        )
        assert _call(SessionMarksMiddleware(recorder), "add_logs", {"items": items}, result) is result
        assert _labels("b1") == []
        recorder.flush()
        assert sorted(_labels("b1")) == [
            ("error", "KeyError: <str>"),
            ("resource", "isizono/calm#12"),
            ("resource", "prod-db"),
        ]

    def test_remote_connection_gets_log_marks_on_its_session(self, temp_db, monkeypatch, recorder):
        _request(monkeypatch, {"mcp-session-id": "remote-1"})
        result = _logs_result([{"log_id": 1, "tags": []}])
        _call(SessionMarksMiddleware(recorder), "add_logs", {"items": [{"topic_id": 1, "content": "OSError: x"}]}, result)
        recorder.flush()
        assert _labels("remote-1") == [("error", "OSError: x")]

    def test_error_response_and_other_tools_queue_nothing(self, temp_db, monkeypatch, recorder, spy_submit):
        _request(monkeypatch, {"x-calm-bridge-session-id": "b1"})
        middleware = SessionMarksMiddleware(recorder)
        items = {"items": [{"topic_id": 1, "content": "KeyError: x"}]}
        _call(middleware, "add_logs", items, SimpleNamespace(structured_content={"error": {"code": "VALIDATION_ERROR"}}))
        _call(middleware, "add_decisions", items, _logs_result([{"log_id": 1, "tags": []}]))
        assert spy_submit == []

    def test_caller_without_identity_is_skipped(self, temp_db, monkeypatch, recorder, spy_submit):
        _request(monkeypatch, {})
        _call(SessionMarksMiddleware(recorder), "add_logs", {"items": [{"topic_id": 1, "content": "KeyError: x"}]},
              _logs_result([{"log_id": 1, "tags": []}]))
        assert spy_submit == []
