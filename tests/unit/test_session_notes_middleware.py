"""SessionNotesMiddleware のユニットテスト。

HTTPリクエストのヘッダー（外部境界）を差し替えて呼び、知らせは実DB(temp_db)に積んで確かめる。
サブエージェントの呼び出しには載せず、親の呼び出しで届くこと、check_inの後の突き合わせが
応答の外（recorder）に積まれることを確かめる。
"""
import asyncio
import contextlib
from unittest.mock import MagicMock

import pytest
from fastmcp.tools import ToolResult
from mcp.types import TextContent

from src.config import CHECKIN_HARD_MAX_CHARS
from src.db import get_connection
from src.infra import session_identity
from src.middleware.session_notes_middleware import (
    STRUCTURED_KEY,
    SessionNotesMiddleware,
)
from src.middleware.session_touch_middleware import ToolCallTouchRecorder
from src.services import session_ledger_service, session_notes_service
from src.services.activity_service import add_activity
from src.services.session_notes_service import PendingIndex
from src.services.topic_service import add_topic


@pytest.fixture(autouse=True)
def _no_embedding(disable_embedding):
    """embedding呼び出しを無効化する"""


@pytest.fixture
def index(monkeypatch):
    fresh = PendingIndex()
    monkeypatch.setattr(session_notes_service, "_index", fresh)
    return fresh


def _request(monkeypatch, headers: dict[str, str]) -> None:
    lowered = {k.lower(): v for k, v in headers.items()}
    monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)
    monkeypatch.setattr(
        "fastmcp.server.dependencies.get_http_headers",
        lambda include_all=False, include=None: lowered,
    )


def _call(middleware, name="roll_dice", structured=None):
    context = MagicMock()
    context.message.name = name
    context.message.arguments = {}
    result = ToolResult(content=[TextContent(type="text", text="ok")], structured_content=structured or {"ok": 1})

    async def call_next(_ctx):
        return result

    return asyncio.run(middleware.on_call_tool(context, call_next))


def _activity(title: str) -> int:
    topic = add_topic(title=f"topic of {title}", description="d", tags=["domain:test"])["topic_id"]
    return add_activity(
        title=title, description="d", tags=["domain:test"],
        related=[{"type": "topic", "ids": [topic]}], check_in=False,
    )["activity_id"]


def _session(session_id: str, activity_id: int, harness: str) -> None:
    session_ledger_service.touch_tool_calls([(session_id, "bridge")])
    session_ledger_service.record_checkin(session_id, activity_id)
    with contextlib.closing(get_connection()) as conn:
        conn.execute("UPDATE sessions SET harness = ? WHERE session_id = ?", (harness, session_id))
        conn.execute(
            "INSERT INTO session_marks (session_id, kind, fingerprint, label) VALUES (?, 'resource', 'res:db', 'db')",
            (session_id,),
        )
        conn.commit()


def test_subagent_call_carries_no_note_and_parent_call_does(temp_db, monkeypatch, index):
    _session("parent", _activity("A"), "claude_code")
    _session("peer", _activity("B"), "codex")
    assert session_notes_service.match_and_queue("parent") == 1
    _request(monkeypatch, {"x-calm-bridge-session-id": "parent"})
    middleware = SessionNotesMiddleware(ToolCallTouchRecorder(background=False), index)

    token = session_identity.set_current_agent_id("agent-1")
    try:
        sub = _call(middleware)
    finally:
        session_identity.reset_current_agent_id(token)
    assert [c.text for c in sub.content] == ["ok"]
    assert STRUCTURED_KEY not in sub.structured_content

    parent = _call(middleware)
    assert [c.text for c in parent.content] == [
        "ok",
        "共有意識: Codexのセッションが「B」で同じ外部リソース（db）を触っている。1分以内に動いた。中身はその作業の記録へ。",
    ]
    assert parent.structured_content[STRUCTURED_KEY][0]["activity_title"] == "B"
    # 1回だけ
    assert [c.text for c in _call(middleware).content] == ["ok"]


def test_note_waits_when_the_response_has_no_room_for_it(temp_db, monkeypatch, index):
    _session("me", _activity("A"), "claude_code")
    _session("peer", _activity("B"), "codex")
    assert session_notes_service.match_and_queue("me") == 1
    _request(monkeypatch, {"x-calm-bridge-session-id": "me"})
    middleware = SessionNotesMiddleware(ToolCallTouchRecorder(background=False), index)

    big = _call(middleware, structured={"body": "あ" * (CHECKIN_HARD_MAX_CHARS - 100)})
    assert STRUCTURED_KEY not in big.structured_content
    assert STRUCTURED_KEY in _call(middleware).structured_content


def test_checkin_queues_matching_off_the_call_path(temp_db, monkeypatch, index):
    work = _activity("同じ作業")
    _session("peer", work, "codex")
    _session("me", work, "claude_code")
    _request(monkeypatch, {"x-calm-bridge-session-id": "me"})
    recorder = ToolCallTouchRecorder(background=False)
    middleware = SessionNotesMiddleware(recorder, index)

    structured = {"anchor": {"activity": {"id_raw": work}}}
    first = _call(middleware, name="check_in", structured=structured)
    assert [c.text for c in first.content] == ["ok"]  # 応答の経路では突き合わせない
    recorder.flush()
    second = _call(middleware)
    assert len(second.content) == 2
    assert "同じ作業にcheck_inしている" in second.content[1].text


def test_no_identity_and_no_checkin_touches_nothing(temp_db, monkeypatch, index):
    _request(monkeypatch, {})
    result = _call(SessionNotesMiddleware(ToolCallTouchRecorder(background=False), index))
    assert [c.text for c in result.content] == ["ok"]


def test_index_lookup_is_the_only_work_for_a_session_without_notes(temp_db, monkeypatch, index):
    _request(monkeypatch, {"x-calm-bridge-session-id": "quiet"})
    called = []
    monkeypatch.setattr(session_notes_service, "deliver", lambda sid: called.append(sid) or [])
    _call(SessionNotesMiddleware(ToolCallTouchRecorder(background=False), index))
    assert called == []


def test_delivery_reads_the_db_off_the_event_loop_thread(temp_db, monkeypatch, index):
    # DB の待ち（busy_timeout）でイベントループを止めないよう、配達はワーカースレッドで読む
    import threading

    _session("me", _activity("A"), "claude_code")
    _session("peer", _activity("B"), "codex")
    assert session_notes_service.match_and_queue("me") == 1
    _request(monkeypatch, {"x-calm-bridge-session-id": "me"})
    threads = []
    real_deliver = session_notes_service.deliver
    monkeypatch.setattr(
        session_notes_service, "deliver", lambda sid: threads.append(threading.get_ident()) or real_deliver(sid)
    )
    result = _call(SessionNotesMiddleware(ToolCallTouchRecorder(background=False), index))
    assert len(result.content) == 2
    assert threads and threads[0] != threading.get_ident()


def test_delivery_failure_keeps_the_result_and_is_counted(temp_db, monkeypatch, index):
    from src.services import session_marks_service

    _session("me", _activity("A"), "claude_code")
    _session("peer", _activity("B"), "codex")
    assert session_notes_service.match_and_queue("me") == 1
    _request(monkeypatch, {"x-calm-bridge-session-id": "me"})

    def broken(sid):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(session_notes_service, "deliver", broken)
    recorder = ToolCallTouchRecorder(background=False)
    result = _call(SessionNotesMiddleware(recorder, index))
    assert [c.text for c in result.content] == ["ok"]
    recorder.flush()
    counts = {c["name"]: c["count"] for c in session_marks_service.get_counters()}
    assert counts["deliver_failed"] == 1


def test_subagent_checkin_does_not_queue_matching(temp_db, monkeypatch, index):
    work = _activity("同じ作業")
    _session("peer", work, "codex")
    _session("me", work, "claude_code")
    _request(monkeypatch, {"x-calm-bridge-session-id": "me"})
    recorder = ToolCallTouchRecorder(background=False)
    submitted = []
    monkeypatch.setattr(recorder, "submit", lambda job: submitted.append(job) or True)
    middleware = SessionNotesMiddleware(recorder, index)

    token = session_identity.set_current_agent_id("agent-1")
    try:
        _call(middleware, name="check_in", structured={"anchor": {"activity": {"id_raw": work}}})
    finally:
        session_identity.reset_current_agent_id(token)
    assert submitted == []
