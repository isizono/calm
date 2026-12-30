"""窓の鮮度を確かめる下地のテスト

同じ線（goalの親子でつながる木）の作業のトピックが差分通知の範囲に入ること、
サーバーが起動し直して既読位置が消えた窓に一度だけ読み直しを頼むこと、
窓がCALMに触れた時刻と人の最後の発話の時刻を台帳に書くことを見る。
"""
import contextlib

import pytest
from fastmcp.tools import ToolResult

import src.middleware.delta_middleware as delta_middleware
from src.db import get_connection
from src.middleware.delta_middleware import (
    LOST_WATERMARK_NOTICE,
    DeltaNotificationMiddleware,
    _watermarks,
)
from src.middleware.session_touch_middleware import ToolCallTouchRecorder
from src.services import session_ledger_service
from src.services.activity_service import add_activity
from src.services.ask_handover_service import get_line_activity_ids
from src.services.delta_service import derive_scope
from src.services.goal_service import set_goal
from src.services.topic_service import add_topic
from tests.unit.test_delta_middleware import _call_next_returning, _make_context


@pytest.fixture(autouse=True)
def _auto(disable_embedding):
    _watermarks.clear()
    yield
    _watermarks.clear()


def _sql(query: str, *params):
    with contextlib.closing(get_connection()) as conn:
        rows = conn.execute(query, params).fetchall()
        conn.commit()
        return rows


def _activity(title: str, topic: int | None = None) -> int:
    related = [{"type": "topic", "ids": [topic]}] if topic else None
    return add_activity(title, "d", ["domain:test"], related=related, check_in=False)["activity_id"]


def _bind(parent: int, children: list[int], handle: str) -> None:
    set_goal(parent, {"new": {"handle": handle, "statement": "s", "conditions": [
        {"statement": f"c{c}", "actor": "claude", "bound": {"type": "activity", "id": c}} for c in children
    ]}})


def _session(session_id: str, cli: str | None = None, activity: int | None = None) -> None:
    _sql(
        "INSERT INTO sessions (session_id, id_kind, cli_session_id, last_checkin_activity_id) VALUES (?, 'bridge', ?, ?)",
        session_id, cli, activity,
    )


def test_line_reaches_siblings_and_root_but_not_closed_or_outside(temp_db):
    root, a, b, done, outside = (_activity(t) for t in ("統合", "子A", "子B", "済んだ子", "線の外"))
    _bind(root, [a, b, done], "line-root")
    _sql("UPDATE activities SET status = 'completed' WHERE id = ?", done)

    with contextlib.closing(get_connection()) as conn:
        line = get_line_activity_ids(conn, a)
    assert line == sorted([root, b])
    assert outside not in line


def test_derive_scope_includes_topic_of_sibling_in_same_line(temp_db):
    own = add_topic(title="自分の話", description="d", tags=["domain:test"])["topic_id"]
    sibling_topic = add_topic(title="兄弟の話", description="d", tags=["domain:test"])["topic_id"]
    unrelated = add_topic(title="関係ない話", description="d", tags=["domain:test"])["topic_id"]
    root = _activity("統合")
    a = _activity("子A", own)
    b = _activity("子B", sibling_topic)
    _activity("線の外", unrelated)
    _bind(root, [a, b], "line-scope")

    with contextlib.closing(get_connection()) as conn:
        assert set(derive_scope(conn, a)) == {own, sibling_topic}


@pytest.mark.asyncio
async def test_lost_watermark_asks_window_to_reread_once(temp_db, monkeypatch):
    aid = _activity("作業")
    _session("win-1", activity=aid)
    monkeypatch.setattr(delta_middleware, "get_caller_session_id", lambda: "win-1")
    mw = DeltaNotificationMiddleware()

    first = ToolResult(structured_content={"ok": True})
    await mw.on_call_tool(_make_context("search"), _call_next_returning(first))
    second = ToolResult(structured_content={"ok": True})
    await mw.on_call_tool(_make_context("search"), _call_next_returning(second))

    assert [c.text for c in first.content if c.text == LOST_WATERMARK_NOTICE] == [LOST_WATERMARK_NOTICE]
    assert all(c.text != LOST_WATERMARK_NOTICE for c in second.content)
    assert _watermarks["win-1"]["activity_id"] == aid


@pytest.mark.asyncio
async def test_window_that_never_checked_in_gets_no_reread_notice(temp_db, monkeypatch):
    _session("win-2")
    monkeypatch.setattr(delta_middleware, "get_caller_session_id", lambda: "win-2")
    result = ToolResult(structured_content={"ok": True})
    await DeltaNotificationMiddleware().on_call_tool(_make_context("search"), _call_next_returning(result))

    assert all(c.text != LOST_WATERMARK_NOTICE for c in result.content)
    assert "win-2" not in _watermarks


def test_touch_tool_call_writes_time_and_thins_out(temp_db):
    _session("win-3")
    now = 1000.0
    recorder = ToolCallTouchRecorder(clock=lambda: now, background=False)

    def _touch_and_read():
        recorder.note("win-3", "bridge")
        recorder.flush()
        return _sql("SELECT last_tool_call_at FROM sessions WHERE session_id = 'win-3'")[0][0]

    first = _touch_and_read()
    _sql("UPDATE sessions SET last_tool_call_at = '2000-01-01 00:00:00', last_heartbeat_at = CURRENT_TIMESTAMP "
         "WHERE session_id = 'win-3'")

    now = 1030.0  # 60秒以内は書かない
    held = _touch_and_read()
    now = 1061.0
    again = _touch_and_read()

    assert first is not None
    assert held == "2000-01-01 00:00:00"
    assert again != "2000-01-01 00:00:00"


def test_record_human_prompt_writes_only_live_row_of_that_conversation(temp_db):
    _session("old", cli="conv-1")
    _sql("UPDATE sessions SET ended_at = CURRENT_TIMESTAMP, ended_reason = 'superseded' WHERE session_id = 'old'")
    _session("new", cli="conv-1")
    _session("other", cli="conv-2")

    session_ledger_service.record_human_prompt("conv-1")

    rows = dict(_sql("SELECT session_id, last_human_prompt_at FROM sessions"))
    assert rows["new"] is not None
    assert rows["old"] is None
    assert rows["other"] is None
