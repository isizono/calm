"""作業ボード向けHTTP API（/api/activities/board, /progress, /status, /stop-reason, /api/goal-conditions/{id}/resolve）の統合テスト。

custom_route関数をルーティングを経由せずに直接呼ぶ（test_asks_http_api.py と同じパターン）。
"""
import asyncio
import json

from starlette.requests import Request

from src.db import get_connection
from src.main import (
    http_get_activity_progress,
    http_get_work_board,
    http_resolve_goal_condition,
    http_set_activity_status,
    http_set_stop_reason,
)
from src.services import goal_service, work_board_service
from src.services.activity_service import add_activity, update_activity


def _activity(title: str = "a1", status: str | None = None) -> int:
    aid = add_activity(title=title, description="d", tags=["domain:test"], check_in=False)["activity_id"]
    if status:
        update_activity(aid, status=status)
    return aid


def get_activity(aid: int) -> dict:
    conn = get_connection()
    try:
        return dict(conn.execute("SELECT status, closed_by, closed_reason FROM activities WHERE id = ?", (aid,)).fetchone())
    finally:
        conn.close()


def _conditions(aid: int) -> list[dict]:
    board = work_board_service.get_work_board()
    return next(a for a in board["activities"] if a["id"] == aid)["goal"]["conditions"]


def _get(path: str, query: bytes = b"", path_params: dict | None = None, origin: str | None = None) -> Request:
    headers = [(b"origin", origin.encode())] if origin is not None else []
    return Request({"type": "http", "method": "GET", "path": path, "headers": headers,
                    "query_string": query, "path_params": path_params or {}})


def _post(path: str, body: bytes, path_params: dict, origin: str | None = None) -> Request:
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


def test_board_lists_open_activities_with_their_stop(temp_db):
    aid = _activity("止まってる作業", status="in_progress")

    status, body = _call(http_get_work_board, _get("/api/activities/board"))

    assert status == 200
    item = next(a for a in body["activities"] if a["id"] == aid)
    assert item["stop"]["kind"] == "working"
    # 止まり方の始まり・理由の出どころ・Claudeが手を出せるかの欄は、値が無くても必ず付く
    assert {"since", "reason_source", "can_claude_act"} <= item["stop"].keys()
    assert item["stop"]["reason_source"] == "derived"
    assert body["kind_labels"]["working"] == "進行中"
    assert body["counts"] == {"working": 1}


def test_board_rejects_a_bad_resting_flag_and_foreign_origins(temp_db):
    assert _call(http_get_work_board, _get("/api/activities/board", b"resting=maybe"))[0] == 400
    assert _call(http_get_work_board, _get("/api/activities/board", origin="https://evil.example"))[0] == 403


def test_board_includes_resting_when_asked(temp_db):
    aid = _activity("寝かせ", status="snoozed")
    _, body = _call(http_get_work_board, _get("/api/activities/board", b"resting=true"))
    assert [a["stop"]["kind"] for a in body["activities"] if a["id"] == aid] == ["resting"]


def test_progress_route_returns_logs_or_404(temp_db):
    aid = _activity()
    status, body = _call(http_get_activity_progress, _get(f"/api/activities/{aid}/progress", path_params={"activity_id": str(aid)}))
    assert status == 200 and body["logs"] == [] and body["prs"] == []
    status, body = _call(http_get_activity_progress, _get("/api/activities/999999/progress", path_params={"activity_id": "999999"}))
    assert status == 404 and body["error"]["code"] == "NOT_FOUND"
    assert _call(http_get_activity_progress, _get("/x", path_params={"activity_id": "abc"}))[0] == 400


def test_completing_from_the_board_records_the_user_and_the_reason(temp_db):
    aid = _activity(status="in_progress")
    status, _ = _call(http_set_activity_status, _post("/s", json.dumps({"status": "completed", "reason": "もう要らない"}).encode(), {"activity_id": str(aid)}))
    assert status == 200
    activity = get_activity(aid)
    assert (activity["status"], activity["closed_by"], activity["closed_reason"]) == ("completed", "user", "もう要らない")


def test_status_change_validates_the_status_and_finds_missing_activities(temp_db):
    aid = _activity()
    assert _call(http_set_activity_status, _post("/s", b'{"status": "deleted"}', {"activity_id": str(aid)}))[0] == 400
    assert _call(http_set_activity_status, _post("/s", b"[]", {"activity_id": str(aid)}))[0] == 400
    assert _call(http_set_activity_status, _post("/s", b'{"status": "snoozed"}', {"activity_id": "999999"}))[0] == 404
    assert _call(http_set_activity_status, _post("/s", b'{"status": "snoozed"}', {"activity_id": str(aid)}))[0] == 200
    assert get_activity(aid)["status"] == "snoozed"


def test_resolving_a_condition_needs_a_note(temp_db):
    aid = _activity(status="in_progress")
    goal_service.set_goal(aid, {"new": {"handle": "hw", "statement": "s", "conditions": [{"statement": "見る", "actor": "human"}]}})
    condition_id = _conditions(aid)[0]["id"]

    status, body = _call(http_resolve_goal_condition, _post("/r", b'{"state": "satisfied", "note": ""}', {"condition_id": str(condition_id)}))
    assert status == 400 and body["error"]["code"] == "VALIDATION_ERROR"
    status, _ = _call(http_resolve_goal_condition, _post("/r", json.dumps({"state": "satisfied", "note": "見た"}).encode(), {"condition_id": str(condition_id)}))
    assert status == 200
    assert _conditions(aid)[0]["state"] == "satisfied"


def test_writes_from_foreign_origins_are_refused(temp_db):
    aid = _activity(status="in_progress")
    goal_service.set_goal(aid, {"new": {"handle": "fo", "statement": "s", "conditions": [{"statement": "見る", "actor": "human"}]}})
    condition_id = _conditions(aid)[0]["id"]
    evil = "http://evil.example"

    status, _ = _call(http_set_activity_status, _post("/s", b'{"status": "snoozed"}', {"activity_id": str(aid)}, origin=evil))
    assert status == 403
    status, _ = _call(http_resolve_goal_condition, _post("/r", b'{"state": "waived", "note": "x"}', {"condition_id": str(condition_id)}, origin=evil))
    assert status == 403
    assert get_activity(aid)["status"] == "in_progress"
    assert _conditions(aid)[0]["state"] == "open"


def test_reason_is_only_taken_when_completing(temp_db):
    aid = _activity(status="in_progress")
    body = json.dumps({"status": "snoozed", "reason": "あとで"}).encode()
    assert _call(http_set_activity_status, _post("/s", body, {"activity_id": str(aid)}))[0] == 400
    assert get_activity(aid)["status"] == "in_progress"


def test_claudes_conditions_cannot_be_resolved_from_the_board(temp_db):
    aid = _activity(status="in_progress")
    goal_service.set_goal(aid, {"new": {"handle": "cl", "statement": "s", "conditions": [{"statement": "実装", "actor": "claude"}]}})
    condition_id = _conditions(aid)[0]["id"]

    status, body = _call(http_resolve_goal_condition, _post("/r", json.dumps({"state": "waived", "note": "要らない"}).encode(), {"condition_id": str(condition_id)}))

    assert status == 409 and body["error"]["code"] == "CONFLICT"
    assert _conditions(aid)[0]["state"] == "open"


def test_patrol_writes_a_stop_reason_that_the_board_uses(temp_db):
    aid = _activity("止まってる", status="in_progress")
    conn = get_connection()
    try:
        conn.execute("UPDATE activities SET updated_at = '2026-01-01 00:00:00' WHERE id = ?", (aid,))
        conn.commit()
    finally:
        conn.close()

    status, body = _call(http_set_stop_reason, _post("/r", json.dumps({"reason": "人の返事待ち: レビュー", "holder": "human"}).encode(), {"activity_id": str(aid)}))
    assert status == 200 and body["stop_reason"]["source"] == "patrol"

    stop = next(a for a in work_board_service.get_work_board()["activities"] if a["id"] == aid)["stop"]
    assert (stop["kind"], stop["holder"], stop["reason_source"]) == ("stalled", "human", "patrol")

    status, body = _call(http_set_stop_reason, _post("/r", b'{"reason": ""}', {"activity_id": str(aid)}))
    assert status == 200 and body["stop_reason"] is None


def test_stop_reason_route_validates_and_refuses_foreign_origins(temp_db):
    aid = _activity(status="in_progress")
    assert _call(http_set_stop_reason, _post("/r", b'{"reason": "x", "holder": "nobody"}', {"activity_id": str(aid)}))[0] == 400
    assert _call(http_set_stop_reason, _post("/r", b'{"reason": 1}', {"activity_id": str(aid)}))[0] == 400
    assert _call(http_set_stop_reason, _post("/r", b'{"reason": "x", "holder": "human"}', {"activity_id": "999999"}))[0] == 404
    assert _call(http_set_stop_reason, _post("/r", b'{"reason": "x", "holder": "human"}', {"activity_id": str(aid)}, origin="http://evil.example"))[0] == 403
