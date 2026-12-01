"""add_ask通知（notify_wanted）のhook側二重網。

add_ask後の回答待ちhookが無いハーネス（Codex）や、待機が途切れた場合でも、毎ターン
確実に発火するUserPromptSubmit hookが拾えるようにするための
共有ロジック。追跡対象ask_id一覧（HookState.tracked_ask_ids）は、そのセッション
自身がadd_ask/unsubscribe_askを呼んだ事実からStop hook（hooks/hook_transcript.py
extract_ask_registrations）が書き足したものであり、本モジュールはそれを
get_asksで直接照会するだけで、identity解決（resolve_identity_by_ancestry等）
には一切触れない。
"""
from __future__ import annotations

import sqlite3

from hooks.hook_state import HookState


def build_ask_notify_lines(session_id: str | None) -> list[str]:
    """追跡中askのうちopen以外（answered/dismissed/promoted/withdrawn等、
    何らかの形で解決済み）になっているものの表示行リストを返す。

    返り値に含めたask_idは、この呼び出し時点でHookStateの追跡対象から外す
    （消費済みマーク。同じaskを再表示しない）。still-open（未回答）のask_idは
    追跡対象に残す。

    session_idが空/None、追跡対象が空、get_asksが失敗、該当が0件のいずれかも
    空リストを返す（呼び出し元は「注入すべき内容なし」として扱えばよい）。
    """
    if not session_id:
        return []

    state = HookState(session_id)
    tracked_ids = state.get_tracked_ask_ids()
    if not tracked_ids:
        return []

    from src.services import ask_service

    result = ask_service.get_asks(ids=tracked_ids, status=None, limit=len(tracked_ids))
    if "error" in result:
        return []

    resolved = [a for a in result.get("asks", []) if a.get("status") != "open"]
    if not resolved:
        return []

    header = f"askの回答が届いています（{len(resolved)}件）:"
    item_lines = [f"- {_format_ask_line(ask)}" for ask in resolved]

    resolved_ids = [a["id_raw"] for a in resolved if isinstance(a.get("id_raw"), int)]
    state.remove_tracked_ask_ids(resolved_ids)
    state.add_notified_ask_ids(resolved_ids)
    return [header, *item_lines]


def _format_ask_line(ask: dict) -> str:
    aid = ask.get("id_raw")
    question = ask.get("question", "")
    status = ask.get("status")
    if status == "answered":
        detail = "回答あり（get_asksで本文を確認）"
    elif status == "dismissed":
        detail = f"却下: {ask.get('triage_reason') or ''}"
    elif status == "promoted":
        detail = f"promote済み（#{ask.get('promoted_decision_id_raw')}）"
    elif status == "withdrawn":
        detail = f"取り下げ済み: {ask.get('withdraw_reason') or ''}"
    else:
        detail = status or ""
    return f"(#{aid}) {question} → {detail}"


NEIGHBOR_LINES_MAX = 5


def build_neighbor_ask_lines(
    session_id: str | None, conn: sqlite3.Connection | None = None
) -> tuple[list[str], list[int]]:
    """check_in先と隣の作業を止めていたaskのうち、check_inの後に回答されたものの表示行と、
    その行に含めたask_idを返す。回答本文は含めない。

    check_in先とcheck_in時刻はStop hookがHookStateへ書き足したもの
    （checked_in_activity / checked_in_at）を使う。どちらかが無い、該当が0件、
    問い合わせに失敗した場合は空を返す。既に知らせたask（自分のaskの通知として
    消費済みのものを含む）は除く。

    この関数は知らせたask_idを消費済みにしない。出力が実際に注入されたことを
    確認した呼び出し元が、返り値のask_idを `mark_neighbor_asks_notified` に渡す。
    """
    if not session_id:
        return [], []
    state = HookState(session_id)
    activity_id = state.get_checked_in_activity()
    since = state.get_checked_in_at()
    if activity_id is None or since is None:
        return [], []

    from src.services import ask_handover_service

    owns_conn = conn is None
    try:
        if owns_conn:
            from src.db import get_connection

            conn = get_connection()
        asks = ask_handover_service.get_asks_answered_since(conn, activity_id, since)
    except Exception as e:
        from hooks.signal_capture import try_capture_signal

        try_capture_signal(
            kind="machine_error", source="hook:ask_notify_section", summary=str(e)[:200]
        )
        return [], []
    finally:
        if owns_conn and conn is not None:
            conn.close()

    notified = state.get_notified_ask_ids()
    fresh = [a for a in asks if a["id_raw"] not in notified]
    if not fresh:
        return [], []

    shown = fresh[:NEIGHBOR_LINES_MAX]
    lines = [
        f"関連する作業のaskに回答が付いています（{len(fresh)}件。自分のaskでなければ読み流してよい）:"
    ]
    for a in shown:
        lines.append(
            f"- (#{a['id_raw']}) {a['question']} ［作業: {a['activity']}］ → 回答あり（get_asksで本文を確認）"
        )
    if len(fresh) > len(shown):
        lines.append(f"他{len(fresh) - len(shown)}件（get_asksで確認）")
    return lines, [a["id_raw"] for a in shown]


def mark_neighbor_asks_notified(session_id: str, ask_ids: list[int]) -> None:
    HookState(session_id).add_notified_ask_ids(ask_ids)
