"""TUIから作業の題を付け直す・作業のセッションへ一言送るHTTP API、ボードのセッション欄の統合テスト。"""
import asyncio
import json
import time

from starlette.requests import Request

from src.db import get_connection, get_db_path
from src.main import (
    http_get_board_snapshot,
    http_rename_activity,
    http_send_session_message,
)
from src.services import ask_service, session_registry_service
from src.services.activity_service import add_activity, update_activity
from src.services.title_validation import TITLE_MAX_LEN


def _activity(title: str = "a1", status: str | None = None) -> int:
    aid = add_activity(title=title, description="d", tags=["domain:test"], check_in=False)["activity_id"]
    if status:
        update_activity(aid, status=status)
    return aid


def _sql(sql: str, params: tuple = ()) -> None:
    conn = get_connection()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _row(sql: str, params: tuple = ()) -> dict:
    conn = get_connection()
    try:
        return dict(conn.execute(sql, params).fetchone())
    finally:
        conn.close()


def _post(path: str, payload, path_params: dict, origin: str | None = None) -> Request:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    headers = [(b"content-type", b"application/json")]
    if origin is not None:
        headers.append((b"origin", origin.encode()))
    scope = {"type": "http", "method": "POST", "path": path, "query_string": b"",
             "headers": headers, "path_params": path_params}
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    return Request(scope, receive)


def _call(handler, request):
    response = asyncio.run(handler(request))
    return response.status_code, json.loads(response.body)


def _rename(aid, payload, origin=None):
    return _call(http_rename_activity, _post(f"/api/activities/{aid}/title", payload, {"activity_id": str(aid)}, origin))


def _message(aid, payload, origin=None):
    return _call(http_send_session_message, _post(f"/api/activities/{aid}/message", payload, {"activity_id": str(aid)}, origin))


def _board() -> dict:
    scope = {"type": "http", "method": "GET", "path": "/api/board", "headers": [], "query_string": b"", "path_params": {}}
    return _call(http_get_board_snapshot, Request(scope))[1]


# ---- 題を付け直す ----


def test_rename_changes_only_the_title(temp_db):
    aid = _activity("レシピ投稿の仕組みを作り直す", status="in_progress")

    status, body = _rename(aid, {"title": "  設計思想の見直し  "})

    assert status == 200 and body["title"] == "設計思想の見直し"
    row = _row("SELECT title, status FROM activities WHERE id = ?", (aid,))
    assert row == {"title": "設計思想の見直し", "status": "in_progress"}


def test_rename_uses_the_same_validation_as_the_tools(temp_db):
    aid = _activity("元の題")

    assert _rename(aid, {"title": "あ" * (TITLE_MAX_LEN + 1)})[0] == 400
    assert _rename(aid, {"title": "   "})[0] == 400
    assert _rename(aid, {"title": 3})[0] == 400
    assert _rename(aid, b"not json")[0] == 400
    assert _rename(99999, {"title": "どこにも無い"})[0] == 404
    assert _rename(aid, {"title": "外から"}, origin="http://evil.example")[0] == 403
    assert _row("SELECT title FROM activities WHERE id = ?", (aid,))["title"] == "元の題"


def test_renaming_a_snoozed_activity_keeps_it_snoozed(temp_db):
    aid = _activity("寝かせた作業", status="snoozed")

    assert _rename(aid, {"title": "寝かせた作業（題だけ変えた）"})[0] == 200

    assert _row("SELECT status FROM activities WHERE id = ?", (aid,))["status"] == "snoozed"


# ---- セッションの欄 ----


def _session(sid: str, aid: int, *, harness: str, host: str, cli: str | None = None, ended: bool = False, minutes: int = 5) -> None:
    _sql(
        "INSERT INTO sessions (session_id, id_kind, harness, host, cwd, cli_session_id, last_heartbeat_at, "
        "last_checkin_activity_id, last_checkin_at, ended_at, ended_reason) VALUES "
        f"(?, 'bridge', ?, ?, '/w', ?, datetime('now'), ?, datetime('now', '-{minutes} minutes'), "
        + ("datetime('now'), 'ttl')" if ended else "NULL, NULL)"),
        (sid, harness, host, cli, aid),
    )


def test_board_lists_the_sessions_behind_each_work_with_harness_and_alias(temp_db):
    aid = _activity("単発の調べもの", status="in_progress")
    _session("bridge-codex", aid, harness="codex", host="Linux", cli="019abcde-1111", minutes=30)
    _session("bridge-claude", aid, harness="claude_code", host="build-box", cli="5f3a9c2e-2222", minutes=3)
    _session("bridge-old", aid, harness="claude_code", host="old-box", cli="aaaa0000-3333", ended=True)
    path = session_registry_service.registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "sessions": {"5f3a9c2e-2222": {"alias": "investigate-42"}}}), encoding="utf-8")

    item = next(a for a in _board()["activities"] if a["id"] == aid)

    sessions = item["sessions"]
    assert [s["host"] for s in sessions] == ["build-box", "Linux", "old-box"]
    assert sessions[0]["harness"] == "claude_code"
    assert sessions[0]["alias"] == "investigate-42" and sessions[0]["short_id"] == "5f3a9c2e"
    assert sessions[1]["harness"] == "codex" and sessions[1]["alias"] is None
    assert [s["alive"] for s in sessions] == [True, True, False]


# ---- メッセージ ----


def test_message_is_stored_as_an_answered_meta_ask_on_the_activity(temp_db):
    aid = _activity("単発の調べもの", status="in_progress")
    _session("bridge-claude", aid, harness="claude_code", host="build-box", cli="5f3a9c2e-2222")

    status, body = _message(aid, {"text": "**急がなくていい**。終わったら教えて", "session_id": "bridge-claude", "alias": "investigate-42"})

    assert status == 200 and body["delivery"] == "ask_waiter"
    assert body["target"]["host"] == "build-box" and body["target"]["alias"] == "investigate-42"
    ask = ask_service.get_asks(ids=[body["ask_id"]], status=None)["asks"][0]
    assert ask["status"] == "answered" and ask["kind"] == "meta"
    assert ask["answer_body"] == "**急がなくていい**。終わったら教えて"
    assert [b["id_raw"] for b in ask["blocks"]] == [aid]
    assert "investigate-42" in ask["context"]
    # 回答待ちのaskとしては残らない（作業も止めていない）
    assert ask_service.get_asks(status="open")["asks"] == []
    item = next(a for a in _board()["activities"] if a["id"] == aid)
    assert item["stop"]["kind"] != "ask"


def test_message_reaches_the_stop_hook_that_waits_on_the_activity(temp_db):
    from hooks import ask_waiter_hook

    aid = _activity("単発の調べもの", status="in_progress")
    started = time.time() - 60

    _, body = _message(aid, {"text": "このまま進めて"})

    rows = ask_waiter_hook._blocking_asks(str(get_db_path()), aid, started, started)
    assert (body["ask_id"], "answered", 1) in [tuple(r) for r in rows]


def test_message_validates_its_body_target_and_origin(temp_db):
    aid = _activity("単発の調べもの", status="in_progress")
    other = _activity("別の作業", status="in_progress")
    _session("bridge-other", other, harness="codex", host="Linux")
    done = _activity("終わった作業", status="completed")

    assert _message(aid, {"text": "   "})[0] == 400
    assert _message(aid, {"text": 3})[0] == 400
    assert _message(aid, {"text": "x", "session_id": 3})[0] == 400
    assert _message(aid, {"text": "x", "session_id": "nobody"})[0] == 404
    assert _message(aid, {"text": "x", "session_id": "bridge-other"})[0] == 400
    assert _message(done, {"text": "x"})[0] == 400
    assert _message(99999, {"text": "x"})[0] == 404
    assert _message(aid, {"text": "x"}, origin="http://evil.example")[0] == 403
    assert ask_service.get_asks(status=None)["asks"] == []
