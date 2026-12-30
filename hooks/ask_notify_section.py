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
from src.services.ask_constants import USER_RETURNED_REASON, strip_auto_head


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


NEAR_QUESTIONS_MAX = 3
_OPEN_REMINDER_QUESTION_LEN = 80
# これより短い発言は、直前の応答で頼んだことへの返事とみなし、頼んだ文も合わせて近い問いを探す
_SHORT_REPLY_LEN = 60


def _kept_wait_lines(state: HookState, conn: sqlite3.Connection) -> list[str]:
    """新しい依頼で置き換えた自動askの、まだ何にも結ばれていない待ちの行。

    控えは知らせが出力された後にmark_open_asks_remindedが消す（知らせは一度だけ。
    残った条件はcheck_inのgoalに出続ける）。
    """
    condition_ids = state.get_absent_ask_kept_waits()
    state.set_absent_ask_kept_shown([])
    if not condition_ids:
        return []
    placeholders = ",".join("?" * len(condition_ids))
    rows = conn.execute(
        f"SELECT gc.id, gc.statement, g.handle FROM goal_conditions gc "
        f"JOIN goals g ON g.id = gc.goal_id "
        f"WHERE gc.id IN ({placeholders}) AND gc.state = 'open' AND gc.bound_type IS NULL "
        f"AND g.closed = 0 ORDER BY gc.id",
        condition_ids,
    ).fetchall()
    # 件数だけ出した分も、もう知らせの要らなくなった分も、まとめて片付ける
    state.set_absent_ask_kept_shown(condition_ids)
    if not rows:
        state.consume_absent_ask_kept_shown()
    return [
        f"- 条件{r['id']}（goal {r['handle']}）: {_question_head(strip_auto_head(r['statement']))}" for r in rows
    ]


def build_open_ask_reminder_lines(
    session_id: str | None, prompt: str | None = None
) -> tuple[list[str], list[int]]:
    """人の発言が答えになっていそうな問いの表示行（NEAR_QUESTIONS_MAX件まで、残りは件数だけ）と、
    その行に含めたask_idを返す。人がこのセッションで発話したとき（UserPromptSubmitの人の
    ターン）に呼ぶ。

    人は受け箱を通さず、窓の会話で答えてしまうことがある。別の窓が聞いた問いに、ここで答える
    こともある。結ばないと問いは開いたまま残り、同じことをまた聞く。どの発言がどの問いの答えかは
    機械では決めず、近い問いを見せて、この窓に読ませて結ばせる。並べる順は次のとおり。

    1. 人が戻ったので受け箱から下げたばかりの自動ask（hooks/absent_ask_hook.py。直前に聞いた問い）
    2. 発言と珍しい語を2つ以上共有する開いた問い（どの窓が積んだものでも）。見せるのは1問につき一度
    3. このセッションが積んだaskのうち、まだ知らせていないもの（印はHookState.reminded_open_ask_ids。
       resumeで開き直したときは印を消し、もう一度知らせる）。同じ問いをほかのセッションも積んで
       いるものは出さない
    4. 新しい依頼で置き換えた自動askの、残った待ち

    通知を外したask（notify=False）も人の受け箱には残るので対象に含める。呼び出し元は
    build_ask_notify_linesより先に呼ぶ（そちらが通知を外したaskを追跡から外すため）。
    この関数は印を付けない。出力が実際に注入されたことを確認した呼び出し元が、
    返り値のask_idを `mark_open_asks_reminded` に渡す。
    """
    if not session_id or is_remote_connection():
        return [], []
    from src.db import get_connection
    from src.services import wait_evidence_service

    state = HookState(session_id)
    tracked = state.get_tracked_ask_ids()
    returned = list(state.get_returned_asks())
    text = prompt or ""
    if text and len(text) <= _SHORT_REPLY_LEN:
        text += "\n" + (state.get_last_request() or "")
    try:
        conn = get_connection(load_vec=False)
        try:
            seen = state.get_near_ask_ids()
            near = [a for a in wait_evidence_service.waiting_asks_near(conn, text) if a not in seen] if text else []
            reminded = state.get_reminded_open_ask_ids()
            own = [a for a in tracked if a not in reminded and a not in near]
            candidates = list(dict.fromkeys([*returned, *near, *own]))
            asks = _waiting_asks(conn, candidates)
            kept = _kept_wait_lines(state, conn)
        finally:
            conn.close()
    except Exception:
        return [], []

    items: list[tuple[int | None, str]] = []
    for ask_id in candidates:
        ask = asks.get(ask_id)
        if ask is None or (ask_id in own and ask["requesters"] > 1):
            continue
        mark = "" if ask_id in returned or ask_id in tracked else "［別の窓の問い］"
        items.append((ask_id, f"- (#{ask_id}) {mark}{_question_head(strip_auto_head(ask['question']))}"))
    items += [(None, line) for line in kept]
    if not items:
        return [], []

    shown = items[:NEAR_QUESTIONS_MAX]
    lines = [
        "答えを待っている問いです。人の今の発言で答えが出たものは、add_decisionsのanswers_asksに番号を"
        "渡して結んでください（「条件」はresolvesに番号を渡す）。この窓の問いで要らなくなったものは"
        "resolve_ask(action=\"withdraw\")で閉じます。答えが出ていないものは受け箱に残るので、"
        "そのままにして聞き直さないでください:"
    ]
    lines += [line for _, line in shown]
    if len(items) > len(shown):
        lines.append(f"- ほか{len(items) - len(shown)}件（問いはget_asks、条件はget_goalで確かめられます）")
    return lines, [ask_id for ask_id, _ in shown if ask_id is not None]


def _waiting_asks(conn: sqlite3.Connection, ask_ids: list[int]) -> dict[int, sqlite3.Row]:
    """まだ答えの出ていないask（開いているものと、人が戻ったので下げただけのもの）。"""
    if not ask_ids:
        return {}
    marks = ",".join("?" * len(ask_ids))
    return {
        r["id"]: r
        for r in conn.execute(
            f"SELECT a.id, a.question, "
            f"(SELECT COUNT(*) FROM ask_requesters q WHERE q.ask_id = a.id) AS requesters "
            f"FROM asks a WHERE a.id IN ({marks}) "
            f"AND (a.status = 'open' OR (a.status = 'withdrawn' AND a.withdraw_reason = ?))",
            (*ask_ids, USER_RETURNED_REASON),
        )
    }


def mark_open_asks_reminded(session_id: str | None, ask_ids: list[int]) -> None:
    """build_open_ask_reminder_linesの行を出力した後に呼ぶ。"""
    if not session_id:
        return
    state = HookState(session_id)
    state.consume_absent_ask_kept_shown()
    # 下げた自動askは、答えに結ばれず受け箱に戻ったら次の発話でもう一度知らせるので、印を付けない
    returned = state.get_returned_asks()
    fresh = [a for a in ask_ids if a not in returned]
    if fresh:
        state.add_near_ask_ids(fresh)
        state.add_reminded_open_ask_ids(fresh)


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
        if conn is None:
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
