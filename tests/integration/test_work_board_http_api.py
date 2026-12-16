"""作業ボード向けHTTP API（/api/activities/board, /progress, /status, /stop-reason, /api/goal-conditions/{id}/resolve）と、
見回りが呼ぶ /api/shared-awareness/health の統合テスト。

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
    http_shared_awareness_health,
)
from src.services import goal_service, work_board_service
from src.services.activity_service import add_activity, set_stop_reason, update_activity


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


def _touch_and_reason(aid: int) -> tuple:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT updated_at, MAX(updated_at, COALESCE(last_heartbeat_at, '')) AS touch, stop_reason_source "
            "FROM activities WHERE id = ?",
            (aid,),
        ).fetchone()
        return row["updated_at"], row["touch"], row["stop_reason_source"]
    finally:
        conn.close()


def _set(aid: int, payload: dict) -> tuple[int, dict]:
    return _call(http_set_stop_reason, _post("/r", json.dumps(payload).encode(), {"activity_id": str(aid)}))


def test_patrol_write_keeps_updated_at_and_ignores_a_source_in_the_body(temp_db):
    aid = _activity(status="in_progress")
    before, touch, _ = _touch_and_reason(aid)

    status, body = _set(aid, {"reason": "x", "holder": "human", "source": "worker", "seen_touch_at": touch})

    assert status == 200 and body["stop_reason"]["source"] == "patrol"
    assert _touch_and_reason(aid)[0] == before


def test_patrol_does_not_write_over_a_current_worker_reason_or_a_moved_activity(temp_db):
    aid = _activity(status="in_progress")
    assert "error" not in update_activity(aid, stop_reason="鍵の発行待ち", stop_holder="human")
    _, touch, _ = _touch_and_reason(aid)

    status, body = _set(aid, {"reason": "理由不明", "holder": "claude"})
    assert status == 409 and "worker" in body["error"]["message"]
    assert _touch_and_reason(aid)[2] == "worker"

    # 作業者の理由が古くなった（書いた後に触られた）なら書ける。ただし読んだ後に動いていたら断る
    conn = get_connection()
    try:
        conn.execute("UPDATE activities SET stop_reason_at = datetime('now', '-2 days') WHERE id = ?", (aid,))
        conn.commit()
    finally:
        conn.close()
    status, _ = _set(aid, {"reason": "理由不明", "holder": "claude", "seen_touch_at": "2000-01-01 00:00:00"})
    assert status == 409
    status, body = _set(aid, {"reason": "理由不明", "holder": "claude", "seen_touch_at": touch})
    assert status == 200 and body["stop_reason"]["source"] == "patrol"


def test_patrol_picks_targets_from_the_real_board(temp_db):
    from src.work_board import patrol

    stalled = _activity("止まった", status="in_progress")
    written = _activity("理由あり", status="in_progress")
    backlog = _activity("積み残し")
    orch = _activity("[統合] まとめ", status="in_progress")
    child = _activity("振られる子")
    goal_service.set_goal(orch, {"new": {"handle": "pt", "statement": "s", "conditions": [
        {"statement": "子", "actor": "claude", "bound": {"type": "activity", "id": child}}]}})
    conn = get_connection()
    try:
        conn.execute("UPDATE activities SET updated_at = datetime('now', '-2 days'), last_heartbeat_at = NULL "
                     "WHERE id IN (?, ?)", (stalled, written))
        conn.commit()
    finally:
        conn.close()
    set_stop_reason(written, "人のレビュー待ち", "human", source="patrol")

    targets, total = patrol.pick_targets(work_board_service.get_work_board())
    ids = [t["id"] for t in targets]

    assert stalled in ids and child in ids
    assert written not in ids and backlog not in ids and orch not in ids
    assert all(t.get("last_touch_at") for t in targets)
    assert total == len(ids)


def test_shared_awareness_health_reads_on_get_and_writes_signals_on_post(temp_db):
    """launcherのセッションが目印を書いていないランタイムを、GETは挙げるだけ、POSTはシグナルにも書く。"""
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO sessions (session_id, id_kind, harness, mode, last_tool_call_at) "
            "VALUES ('cx', 'bridge', 'codex', 'interactive', CURRENT_TIMESTAMP)"
        )
        conn.commit()
    finally:
        conn.close()

    def _signal_count() -> int:
        c = get_connection()
        try:
            return c.execute("SELECT COUNT(*) FROM signal_events WHERE source = 'patrol:shared_awareness'").fetchone()[0]
        finally:
            c.close()

    status, body = _call(http_shared_awareness_health, _get("/api/shared-awareness/health"))
    assert status == 200
    assert [(a["harness"], a["kind"]) for a in body["alarms"]] == [("codex", "no_marks")]
    assert "signals" not in body and _signal_count() == 0

    status, body = _call(http_shared_awareness_health, _post("/api/shared-awareness/health", b"{}", {}))
    assert status == 200
    assert [s["deduped"] for s in body["signals"]] == [False] and _signal_count() == 1

    evil = _get("/api/shared-awareness/health", origin="https://evil.example")
    assert _call(http_shared_awareness_health, evil)[0] == 403
