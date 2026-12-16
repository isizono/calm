"""人が端末のTUIから、作業の後ろにいるセッションへ一言送る。

新しい表も新しいhookも使わず、askの仕組みに乗せる:

1. 送る先の作業を止める（ask_blocks）メタaskを1件積み、すぐに人の回答として本文を書く
   （メタaskなのでgoalの条件には結ばない。通知希望にする）
2. その作業にcheck-inしてターンを終えたセッションのStop hook（hooks/ask_waiter_hook.py）は、
   止めているaskに回答が来るのを待っているので、回答として届いたメッセージで起きる。
   起きたセッションはget_asksで本文を読み、resolve_ask(action='triage')で閉じる
3. そのとき待っているセッションが居なければ、回答済み・振り分け前のaskとして残り、
   後でその作業で待つセッション（や統合の作業の窓）が拾う

起こすのは「その作業で最後にターンを終えた、待機の生きているセッション」1つで、
TUIで選んだセッションと同じ作業の別のセッションが起きることもある。選んだ宛先は
背景（context）に書いておく。
"""
from __future__ import annotations

from src.db import get_connection
from src.services import ask_service
from src.services.tag_service import get_entity_tags

QUESTION_PREFIX = "TUIから届いたメッセージ"
MESSAGE_MAX_LEN = ask_service.ANSWER_BODY_MAX_LEN


def _error(code: str, message: str) -> dict:
    return {"error": {"code": code, "message": message}}


def _target_label(session: dict | None) -> str:
    if not session:
        return "この作業のセッション"
    parts = [session.get("harness") or "", session.get("host") or "", session.get("alias") or session.get("short_id") or ""]
    return " · ".join(p for p in parts if p) or "この作業のセッション"


def _read_target(activity_id: int, session_id: str | None) -> dict | None:
    """送る先のセッション（その作業にcheck-inしたもの）。指定が無ければNone。"""
    if not session_id:
        return None
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT session_id, cli_session_id, harness, host, ended_at, last_checkin_activity_id "
            "FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return {"missing": True}
    return {
        "session_id": row["session_id"],
        "short_id": (row["cli_session_id"] or row["session_id"] or "")[:8],
        "harness": row["harness"],
        "host": row["host"],
        "ended": row["ended_at"] is not None,
        "activity_id": row["last_checkin_activity_id"],
    }


def send_message(activity_id: int, text: str, session_id: str | None = None, alias: str | None = None) -> dict:
    """作業のセッションへメッセージを送る（askとして積んで、すぐ人の回答にする）。

    Returns:
        成功時: {"ask_id", "activity_id", "delivery": "ask_waiter", "target": {...} | None}
        失敗時: {"error": {"code", "message"}}（NOT_FOUND / VALIDATION_ERROR / DATABASE_ERROR）
    """
    if not isinstance(text, str) or not text.strip():
        return _error("VALIDATION_ERROR", "text must not be empty")
    text = text.strip()
    if len(text) > MESSAGE_MAX_LEN:
        return _error("VALIDATION_ERROR", f"text must not exceed {MESSAGE_MAX_LEN} characters")
    conn = get_connection()
    try:
        row = conn.execute("SELECT id, title, status FROM activities WHERE id = ?", (activity_id,)).fetchone()
        if row is None:
            return _error("NOT_FOUND", f"activity {activity_id} not found")
        if row["status"] == "completed":
            return _error("VALIDATION_ERROR", "the activity is completed; no session waits on it")
        tags = [t for t in get_entity_tags(conn, "activity_tags", "activity_id", activity_id) if t.startswith("domain:")]
    finally:
        conn.close()
    if not tags:
        return _error("VALIDATION_ERROR", "the activity has no domain: tag")

    target = _read_target(activity_id, session_id)
    if target is not None and target.get("missing"):
        return _error("NOT_FOUND", f"session {session_id} not found")
    if target is not None and target.get("activity_id") != activity_id:
        return _error("VALIDATION_ERROR", "the session is not checked in to this activity")
    if target is not None and alias:
        target["alias"] = alias

    label = _target_label(target)
    question = f"{QUESTION_PREFIX}（{row['title']}）"[: ask_service.QUESTION_MAX_LEN]
    context = (
        f"人がTUIから、作業「{row['title']}」のセッション（{label}）に宛てて送ったメッセージ。"
        "回答の本文がメッセージそのもの。読んで作業に反映したら、"
        "resolve_ask(action='triage', verdict='dismiss', dismiss_reason=...) で閉じる"
        "（決定として残すなら verdict='promote'）。"
    )
    added = ask_service.add_ask(
        question=question,
        blocks=[activity_id],
        tags=tags[:1],
        kind="meta",
        context=context,
        notify=True,
    )
    if "error" in added:
        if added.get("id"):
            ask_service.withdraw_ask(int(added["id"]), "TUIからのメッセージを書けなかったので取り下げる", session_id="dashboard")
        return {"error": added["error"]}
    ask_id = int(added["id"])
    answered = ask_service.answer_ask(ask_id, text, session_id="dashboard", decided_by="human")
    if "error" in answered:
        # 回答として書けなかった問いを、受け箱に残さない
        ask_service.withdraw_ask(ask_id, "TUIからのメッセージを書けなかったので取り下げる", session_id="dashboard")
        return answered
    return {"ask_id": ask_id, "activity_id": activity_id, "delivery": "ask_waiter", "target": target}
