"""add_ask通知（notify_wanted）のhook側二重網。

add_ask後の回答待ちhookが無いハーネス（Codex）や、待機が途切れた場合でも、毎ターン
確実に発火するUserPromptSubmit hookが拾えるようにするための
共有ロジック。追跡対象ask_id一覧（HookState.tracked_ask_ids）は、そのセッション
自身がadd_ask/resolve_ask(unsubscribe)を呼んだ事実からStop hook（hooks/hook_transcript.py
extract_ask_registrations）が書き足したものであり、本モジュールはそれを
get_asksで直接照会するだけで、identity解決（resolve_identity_by_ancestry等）
には一切触れない。
"""
from __future__ import annotations

import sqlite3

from hooks.hook_state import HookState
from hooks.remote_mode import is_remote_connection
from src.services.ask_constants import strip_auto_head


def build_ask_notify_lines(session_id: str | None) -> list[str]:
    """追跡中askのうちopen以外（answered/dismissed/promoted/withdrawn等、
    何らかの形で解決済み）になっているものの表示行リストを返す。

    返り値に含めたask_idは、この呼び出し時点でHookStateの追跡対象から外す
    （消費済みマーク。同じaskを再表示しない）。still-open（未回答）のask_idは
    追跡対象に残す。

    session_idが空/None、追跡対象が空、get_asksが失敗、該当が0件のいずれかも
    空リストを返す（呼び出し元は「注入すべき内容なし」として扱えばよい）。
    """
    if not session_id or is_remote_connection():
        # リモート接続ではask_idがリモートのDBの番号なので、ローカルDBを引かない
        return []

    state = HookState(session_id)
    tracked_ids = state.get_tracked_ask_ids()
    if not tracked_ids:
        return []

    from src.services import ask_service

    result = ask_service.get_asks(ids=tracked_ids, status=None, limit=len(tracked_ids))
    if "error" in result:
        return []

    asks = result.get("asks", [])
    # notify=Falseで積んだask、あとから通知を外したask（unsubscribe）は知らせず、追跡から
    # 外す。ただし同じ問いを複数のセッションが積んだaskは、通知希望がask単位の1つの
    # 値で最初に積んだ側の値のままなので、ほかの要求元のために知らせを残す。
    muted_ids = [
        a["id_raw"] for a in asks
        if not a.get("notify_wanted", True)
        and len(a.get("requesters") or []) <= 1
        and isinstance(a.get("id_raw"), int)
    ]
    if muted_ids:
        state.remove_tracked_ask_ids(muted_ids)
    # 待っていたhookがすでに起こして知らせた回答は重ねて出さない
    delivered = state.get_delivered_ask_ids()
    resolved = [
        a for a in asks
        if a.get("status") != "open"
        and a.get("id_raw") not in muted_ids
        and a.get("id_raw") not in delivered
    ]
    if not resolved:
        return []

    header = f"askの回答が届いています（{len(resolved)}件）:"
    item_lines = [f"- {_format_ask_line(ask)}" for ask in resolved]

    resolved_ids = [a["id_raw"] for a in resolved if isinstance(a.get("id_raw"), int)]
    _deliver(state, session_id, resolved_ids)
    return [header, *item_lines]


def _deliver(state: HookState, session_id: str, ask_ids: list[int]) -> None:
    """一覧で知らせた回答を、このセッションで知らせ済みにし、引き取りの印も取る。

    印を取らないと、同じ作業の別の窓（hooks/ask_waiter_hook.py）が同じ回答で起きてしまう。
    """
    state.mark_asks_delivered(ask_ids)
    state.add_notified_ask_ids(ask_ids)
    try:
        from hooks import ask_wake

        for ask_id in ask_ids:
            ask_wake.claim(ask_id, session_id)
    except Exception:
        pass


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


OPEN_REMINDER_MAX = 5
_OPEN_REMINDER_QUESTION_LEN = 80


KEPT_WAIT_LINES_MAX = 5


def _build_kept_wait_lines(session_id: str) -> list[str]:
    """自動askを受け箱から下げて残した待ちのうち、まだ何にも結ばれていないものの知らせ。

    控えは知らせが出力された後にmark_open_asks_remindedが消す（知らせは一度だけ。
    残った条件はcheck_inのgoalに出続ける）。
    """
    state = HookState(session_id)
    condition_ids = state.get_absent_ask_kept_waits()
    state.set_absent_ask_kept_shown([])
    if not condition_ids:
        return []
    from src.db import get_connection

    placeholders = ",".join("?" * len(condition_ids))
    try:
        conn = get_connection()
        try:
            rows = conn.execute(
                f"SELECT gc.id, gc.statement, g.handle FROM goal_conditions gc "
                f"JOIN goals g ON g.id = gc.goal_id "
                f"WHERE gc.id IN ({placeholders}) AND gc.state = 'open' AND gc.bound_type IS NULL "
                f"AND g.closed = 0 ORDER BY gc.id",
                condition_ids,
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        return []
    if not rows:
        # どれも結ばれた・見送られた・goalが閉じたので、知らせる行が無い。出力を待たずに控えを片付ける
        state.set_absent_ask_kept_shown(condition_ids)
        state.consume_absent_ask_kept_shown()
        return []
    lines = [
        "返事を待って受け箱に積んでいた問いを下げました。答えは確かめていないので、goalの待ちとして"
        "残っています。この会話で答えが出たものは、決定やログを書くときに resolves に条件の番号を"
        "渡して結んでください。出ていないものは残し、要らないものや聞き方が変わるものは"
        "update_goal で見送って（必要なら足して）ください:"
    ]
    lines += [
        f"- 条件{r['id']}（goal {r['handle']}）: {_question_head(strip_auto_head(r['statement']))}"
        for r in rows[:KEPT_WAIT_LINES_MAX]
    ]
    if len(rows) > KEPT_WAIT_LINES_MAX:
        lines.append(f"- ほか{len(rows) - KEPT_WAIT_LINES_MAX}件（get_goalで確かめてください）")
    # 行に出さなかったidも知らせが要らなくなったものなので、まとめて片付ける
    state.set_absent_ask_kept_shown(condition_ids)
    return lines


def build_open_ask_reminder_lines(session_id: str | None) -> tuple[list[str], list[int]]:
    """このセッションが積んだaskのうち、まだ開いているものの表示行と、その行に含めた
    ask_idを返す。人がこのセッションに戻って発話したとき（UserPromptSubmitの人の
    ターン）に呼ぶ。

    askを積んだ後に人が受け箱を通さずこのセッションへ戻ってきて、会話の中で
    答えてしまうことがある。そのままだとaskは受け箱に残り続けるので、セッションに
    「片付いたなら閉じる」よう一度だけ知らせる。依頼欄から自動で作ったaskは
    人が戻った時点でhooks/absent_ask_hook.py on_user_returnedが取り下げるので、
    開いたまま残るのは手で積んだaskだけになる。取り下げて残った待ちは、この関数が
    返す行の先頭に足して知らせる（_build_kept_wait_lines）。

    同じ問いをほかのセッションも積んでいるaskは出さない（閉じるとそちらの待ちも消える）。
    一度知らせたaskは、このセッションの続きでは二度と出さない（印はHookState.reminded_open_ask_ids。
    resumeで開き直したときは印を消し、翌日戻ってきた人のためにもう一度知らせる）。
    通知を外したask（notify=False）も人の受け箱には残るので対象に含める。呼び出し元は
    build_ask_notify_linesより先に呼ぶ（そちらが通知を外したaskを追跡から外すため）。
    この関数は印を付けない。出力が実際に注入されたことを確認した呼び出し元が、
    返り値のask_idを `mark_open_asks_reminded` に渡す。
    """
    if not session_id or is_remote_connection():
        return [], []
    kept_lines = _build_kept_wait_lines(session_id)
    lines, ids = _build_open_lines(session_id)
    return [*kept_lines, *lines], ids


def _build_open_lines(session_id: str) -> tuple[list[str], list[int]]:
    state = HookState(session_id)
    tracked_ids = state.get_tracked_ask_ids()
    if not tracked_ids:
        return [], []
    reminded = state.get_reminded_open_ask_ids()
    candidate_ids = [a for a in tracked_ids if a not in reminded]
    if not candidate_ids:
        return [], []

    from src.services import ask_service

    try:
        result = ask_service.get_asks(ids=candidate_ids, status="open", limit=len(candidate_ids))
    except Exception:
        return [], []
    if "error" in result:
        return [], []
    # 同じ問いをほかのセッションも積んでいるask（重複として合流したもの）は出さない。
    # 閉じるとほかのセッションの待ちまで消してしまう
    asks = [
        a for a in result.get("asks", [])
        if a.get("status") == "open" and isinstance(a.get("id_raw"), int)
        and len(a.get("requesters") or []) <= 1
    ][:OPEN_REMINDER_MAX]
    if not asks:
        return [], []

    lines = [
        "このセッションが積んだaskがまだ人の受け箱に開いたまま残っています。"
        "いまの会話で答えが出たものは resolve_ask(action=\"answer\")（決まった中身を書く）、"
        "要らなくなったものは resolve_ask(action=\"withdraw\") で閉じてください。"
        "まだ要るものはそのままで構いません:"
    ]
    for ask in asks:
        lines.append(f"- (#{ask['id_raw']}) {_question_head(ask.get('question', ''))}")
    return lines, [a["id_raw"] for a in asks]


def mark_open_asks_reminded(session_id: str | None, ask_ids: list[int]) -> None:
    """build_open_ask_reminder_linesの行を出力した後に呼ぶ。"""
    if not session_id:
        return
    state = HookState(session_id)
    state.consume_absent_ask_kept_shown()
    if ask_ids:
        state.add_reminded_open_ask_ids(ask_ids)


def _question_head(question: str) -> str:
    for line in (question or "").splitlines():
        text = line.strip().lstrip("#").strip()
        if text:
            if len(text) > _OPEN_REMINDER_QUESTION_LEN:
                return text[: _OPEN_REMINDER_QUESTION_LEN - 1] + "…"
            return text
    return ""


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
    if not session_id or is_remote_connection():
        # リモート接続ではactivity_idがリモートのDBの番号なので、ローカルDBを引かない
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
