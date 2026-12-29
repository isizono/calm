"""人の発話で始まったターンで窓が作業を止めたら、その作業と下の作業を進めている窓・手伝い役へ人の言葉を届ける。

拾った指示は、人の言葉そのままを人の決定（ask.decided_by=human）として残し、その決定に
宛先の作業ごとの返事の欄（warnings の role='partner'、human_words に人の言葉）と、止めた窓の欄
（role='writer'）を置く。知らせは待たずに届ける。止めた窓は後から update_activity の stop_quote・stop_scope で
人の発言の一節と範囲を返し、サーバーは一節を人の発言の控えと照らして、範囲を絞るか取り下げる。

宛先は、止めた作業と、その下の作業（goalの条件で結んだ子・孫）に入っている窓。台帳で終わり扱いでも
動いている窓（心拍の期限で閉じた・起動器だけ入れ替わった）にも届ける。止めた窓自身がその作業に
入っていれば、その窓の手伝い役にも届く。意味の近さは使わない。

届けるのは、書き換えの道具と読む道具の前（hooks/stop_notice_hook.py）・Stop hook・人の次の発話と、
hookの無い窓では CALM の呼び出しの応答の先頭。絞った・取り下げた・再開した知らせと、相手の返事
（済んだ所・まだの所）は、同じ場所と、hookのある窓でも CALM の応答の先頭で運ぶ。

届け先がいなければ何も残さず、止めた窓に言う。人が止めた時点でまだ作業を作っていない窓には
届かない（同じ場所の窓へ広く配ると、止める語を含むだけの人の言葉まで人の決定として残ってしまうため）。

人の発言の控えが無い窓（リモート接続）が止めたときは、人の指示だったかも分からないので、その場では届けず
一節と範囲を求める。返ってきた一節は、控えと照らせない「遠隔の窓が伝えた人の言葉」として届ける。
"""
from __future__ import annotations

import contextlib
import os
import sqlite3
import time
from pathlib import Path

from hooks.breach_cue import STOP_WORDS
from src.db import get_connection
from src.handling_table import amount
from src.infra.session_identity import delivery_key

STOP_STATUSES = frozenset({"pending", "snoozed", "shelved", "completed"})

# stop_scope の決まった値。ほかの値は、止める範囲の説明として扱う
SCOPE_ALL = "全部"
SCOPE_WITHDRAW = "取り下げ"
SCOPE_RESUME = "再開"

# これより古い知らせは、絞る・再開する・返事を運ぶ相手にしない
ACTIVE_DAYS = amount("stop_followup_days")
# 手伝い役が最後に道具を使ってからこの間は、まだ動いているとみなす（終わればhookが印を消す）
AGENT_LIVE_SEC = 1800
_AGENT_STOP_DAYS = amount("stop_agent_days")
_TITLE_LIMIT = 35
_NAMES = 3


def _decision_title(activity_title: str, stopped: bool) -> str:
    tail = "」を止める（人の指示）" if stopped else "」への人の指示"
    room = _TITLE_LIMIT - len("作業「") - len(tail)
    name = activity_title if len(activity_title) <= room else activity_title[: room - 1] + "…"
    return f"作業「{name}{tail}"


def _marks(values: list) -> str:
    return ",".join("?" * len(values))


def _squash(text: str) -> str:
    return "".join(text.split())


def _names(titles: list[str]) -> str:
    more = f" ほか{len(titles) - _NAMES}件" if len(titles) > _NAMES else ""
    return "、".join(f"「{t}」" for t in titles[:_NAMES]) + more


# ---- 窓 ----


def own_session_ids(conn: sqlite3.Connection, session_id: str | None) -> list[str]:
    """この窓の台帳の行すべて。起動器が入れ替わると、同じ会話に別の行ができる。"""
    if session_id is None:
        return []
    rows = conn.execute(
        "SELECT session_id FROM sessions WHERE cli_session_id = "
        "(SELECT cli_session_id FROM sessions WHERE session_id = ?)",
        (session_id,),
    )
    return list(dict.fromkeys([session_id, *(r[0] for r in rows)]))


def _still_running(cli_session_id: str | None, cli_pid: int | None, host: str | None) -> bool:
    """台帳で閉じた行の会話が、このマシンでまだ動いているか。分からなければ False。"""
    import socket

    from src.infra.cli_session import read_cli_session

    if not cli_session_id or not isinstance(cli_pid, int) or host != socket.gethostname():
        return False
    entry = read_cli_session(cli_pid)
    return entry is not None and entry["cli_session_id"] == cli_session_id


def _activities_with_windows(conn: sqlite3.Connection, activity_ids: list[int], own: list[str]) -> set[int]:
    """own のほかに、動いている窓が入っている作業。"""
    from src.services.session_ledger_service import _cli_dead_here

    if not activity_ids:
        return set()
    found: set[int] = set()
    for sid, aid, cli, pid, host, ended in conn.execute(
        f"SELECT session_id, last_checkin_activity_id, cli_session_id, cli_pid, host, ended_at FROM sessions "
        f"WHERE last_checkin_activity_id IN ({_marks(activity_ids)})",
        activity_ids,
    ).fetchall():
        if aid in found or sid in own:
            continue
        if ended is None:
            alive = not _cli_dead_here(pid, host)
        else:
            # 会話ごとに今の作業を持つ行は1つ（current_window）。同じ会話が別の作業へ移っていれば数えない
            now = current_window(conn, cli) if cli else None
            alive = now is not None and now[0] == sid and (now[2] or _still_running(cli, pid, host))
        if alive:
            found.add(int(aid))
    return found


def current_window(conn: sqlite3.Connection, cli_session_id: str) -> tuple[str, int, bool] | None:
    """この会話が今入っている作業の (台帳の行, 作業, 開いている行があるか)。作業に入っていなければ None。

    開いている行の作業を先に見て、無ければ最後に check_in した行の作業を使う。台帳で閉じた後も動いている窓と、
    起動器が入れ替わってまだ check_in していない窓のため。
    """
    row = conn.execute(
        "SELECT session_id, last_checkin_activity_id FROM sessions "
        "WHERE cli_session_id = ? AND last_checkin_activity_id IS NOT NULL "
        "ORDER BY ended_at IS NULL DESC, last_checkin_at DESC LIMIT 1",
        (cli_session_id,),
    ).fetchone()
    if row is None:
        return None
    is_open = conn.execute(
        "SELECT 1 FROM sessions WHERE cli_session_id = ? AND ended_at IS NULL", (cli_session_id,)
    ).fetchone()
    return row[0], int(row[1]), is_open is not None


def _has_live_agents(conn: sqlite3.Connection, session_id: str | None, activity_ids: list[int]) -> bool:
    """この窓がこれらの作業のどれかに入っていて、手伝い役が動いているか。"""
    from hooks.hook_state import HookState

    row = conn.execute("SELECT cli_session_id FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    window = current_window(conn, row[0]) if row and row[0] else None
    if window is None or window[1] not in activity_ids:
        return False
    if os.environ.get("HOOK_STATE_DIR"):
        HookState.BASE_DIR = Path(os.environ["HOOK_STATE_DIR"])
    return bool(HookState(row[0]).live_agents(time.time() - AGENT_LIVE_SEC))


# ---- 止めた窓の側 ----


def _sent(conn: sqlite3.Connection, activity_id: int, own: list[str]) -> list[dict]:
    """この窓がこの作業に出して、まだ効いている止める知らせ（新しい順）。窓を見分けられない呼び出しなら、同じく見分けられない窓の分。"""
    mine = f"w.session_id IN ({_marks(own)})" if own else "w.session_id IS NULL"
    return [
        {"decision_id": r[0], "words": r[1], "remote": bool(r[2]), "scope": r[3], "spread": bool(r[4])}
        for r in conn.execute(
            f"""
            SELECT w.decision_id, w.human_words, n.remote, n.scope, n.spread FROM warnings w
            JOIN stop_notices n ON n.warning_id = w.id
            JOIN decisions d ON d.id = w.decision_id AND d.retracted_at IS NULL
            WHERE w.role = 'writer' AND w.activity_id = ? AND {mine}
              AND n.update_kind IS NOT 'withdrawn' AND n.update_kind IS NOT 'resumed'
              AND w.created_at >= datetime('now', '-{ACTIVE_DAYS} days')
            ORDER BY w.id DESC
            """,
            (activity_id, *own),
        )
    ]


def _words_now(conn: sqlite3.Connection, session_id: str | None) -> str | None:
    row = conn.execute("SELECT last_human_prompt FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    return row[0] if row else None


def _holds(notice: dict, quote: str) -> bool:
    """この一節が指す知らせか。遠隔の窓の知らせは発言の全文を持たないので、前に返した一節と重なるかで見る。"""
    a, b = _squash(quote), _squash(notice["words"])
    return a in b or (notice["remote"] and b in a)


def _notice_for(sent: list[dict], quote: str, words: str | None) -> dict | None:
    """この一節で範囲を当てる知らせ。今の発言で出した物、範囲がまだ返っていない物の順に選ぶ。

    どちらも無く、一節が今の発言にあれば、人が新しく言った指示なので None（新しく出す）。前の知らせの言葉に
    たまたま含まれる短い一節（「止めて」等）で、前の知らせを書き換えないため。
    """
    held = [n for n in sent if _holds(n, quote)]
    for n in held:
        if n["words"] == words:
            return n
    for n in held:
        if n["scope"] is None:
            return n
    if words and _squash(quote) in _squash(words):
        return None
    return held[0] if held else None


def is_limited(scope: str | None) -> bool:
    """作業の一部だけを止める範囲か。まだ返っていない（None）なら全部が止まる。"""
    return bool(scope) and scope != SCOPE_ALL


def check_scope(session_id: str | None, activity_id: int, quote: str | None, scope: str | None, *, hookless: bool) -> str | None:
    """stop_quote・stop_scope を受けられない理由。受けられるなら None。何も書かない。"""
    quote, scope = (quote or "").strip(), (scope or "").strip()
    if not scope or not (quote or scope == SCOPE_WITHDRAW):
        return "stop_quote（人の発言の一節をそのまま）と stop_scope（止める範囲）を両方渡す。取り下げるときだけ stop_quote は要らない"
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        if conn.execute("SELECT 1 FROM activities WHERE id = ?", (activity_id,)).fetchone() is None:
            return f"activity_id={activity_id} の作業が無い"
        sent = _sent(conn, activity_id, own_session_ids(conn, session_id))
        words = _words_now(conn, session_id)
    if scope in (SCOPE_WITHDRAW, SCOPE_RESUME):
        if not sent:
            return "この作業に、あなたが出してまだ効いている止める知らせは無い"
        if scope == SCOPE_WITHDRAW or hookless and not words:
            return None
        return None if words and _squash(quote) in _squash(words) else "stop_quote の一節が、人の今の発言に無い。言い換えず、そのまま写す"
    if any(_holds(n, quote) for n in sent) or words and _squash(quote) in _squash(words) or hookless and not words:
        return None
    return "stop_quote の一節が、人の発言の控えに無い。言い換えず、そのまま写す（人の発言で始まったターンでだけ止められる）"


def _end(conn: sqlite3.Connection, decision_ids: list[int], kind: str, words: str) -> list[str]:
    """知らせを終わらせる（取り下げ・再開）。まだ誰も読んでいない欄は消し、読んだ窓にはその後の知らせを置く。
    知らせる相手の作業の題を返す（commit は呼び出し元）。"""
    if not decision_ids:
        return []
    marks = _marks(decision_ids)
    conn.execute(
        f"DELETE FROM warnings WHERE decision_id IN ({marks}) AND role = 'partner' AND human_words IS NOT NULL "
        "AND delivered_at IS NULL AND replied_at IS NULL",
        decision_ids,
    )
    ids = f"SELECT id FROM warnings WHERE decision_id IN ({marks}) AND human_words IS NOT NULL"
    conn.execute(
        "UPDATE stop_notices SET update_kind = ?, update_words = ?, update_at = CURRENT_TIMESTAMP, update_seen_at = NULL "
        f"WHERE warning_id IN ({ids})",
        (kind, words, *decision_ids),
    )
    # もう返事は要らない。返さなかったとも数えない
    conn.execute(
        "UPDATE warnings SET answered_in_conversation_at = CURRENT_TIMESTAMP, reason = ? "
        f"WHERE id IN ({ids}) AND replied_at IS NULL AND answered_in_conversation_at IS NULL",
        ("止める指示が取り下げられた" if kind == "withdrawn" else "人が再開した", *decision_ids),
    )
    return [
        r[0] for r in conn.execute(
            f"SELECT DISTINCT a.title FROM warnings w JOIN activities a ON a.id = w.activity_id "
            f"WHERE w.decision_id IN ({marks}) AND w.role = 'partner' AND w.human_words IS NOT NULL",
            decision_ids,
        )
    ]


def _amend_decision(conn: sqlite3.Connection, decision_id: int, text: str) -> None:
    """サーバーが書いた「止める」決定に、その後どうなったかを書き足す。"""
    conn.execute("UPDATE decisions SET decision = decision || ? WHERE id = ?", (f"（{text}）", decision_id))


_WAITING_NOTE = "止まったまま待っている窓には、その窓が次に動くか人が話しかけたときに届きます"


def _resume(conn: sqlite3.Connection, sent: list[dict], words: str) -> dict | None:
    ids = [n["decision_id"] for n in sent]
    told = _end(conn, ids, "resumed", words)
    for did in ids:
        _amend_decision(conn, did, f"その後、人の指示で再開した。人の言葉: 「{words}」")
    conn.commit()
    return {"note": f"再開を、止める知らせを読んだ窓（作業{_names(told)}）にも届けます。{_WAITING_NOTE}"} if told else None


def _narrow(conn: sqlite3.Connection, notice: dict, quote: str, scope: str) -> dict:
    did, before = notice["decision_id"], notice.get("scope")
    ids = "SELECT id FROM warnings WHERE decision_id = ? AND human_words IS NOT NULL"
    conn.execute(f"UPDATE stop_notices SET quote = ?, scope = ? WHERE warning_id IN ({ids})", (quote, scope, did))
    # 「範囲の外は続けて」と読んだ窓には、別の範囲や全部に変わったことを、止める指示として知らせる
    changed = is_limited(before) and scope != before
    if changed or is_limited(scope) and scope != before:
        conn.execute(
            "UPDATE stop_notices SET update_kind = CASE WHEN ? OR update_kind = 'changed' AND update_seen_at IS NULL "
            "THEN 'changed' ELSE 'narrowed' END, update_at = CURRENT_TIMESTAMP, update_seen_at = NULL "
            f"WHERE warning_id IN ({ids} AND role = 'partner' AND delivered_at IS NOT NULL)",
            (int(changed), did),
        )
    conn.execute(
        "UPDATE warnings SET verdict = 'conflict', reason = ?, replied_at = CURRENT_TIMESTAMP, "
        "replied_session_id = session_id WHERE decision_id = ? AND role = 'writer' AND human_words IS NOT NULL",
        (f"止める範囲: {scope}", did),
    )
    _amend_decision(conn, did, f"止める範囲: {scope}。人の言葉の一節: 「{quote}」")
    conn.commit()
    if scope == SCOPE_ALL:
        return {"note": "止める範囲は全部として残しました" + ("。前の範囲を読んだ窓にも知らせます" if changed else "")}
    if changed:
        return {"note": f"止める範囲を「{scope}」に変えて届けます。前の範囲を読んだ窓にも知らせます"}
    return {"note": f"止める範囲を「{scope}」に絞って届けます。もう読んで止まった窓には、範囲の外は続けてよいと知らせます"}


def _apply_scope(session_id: str | None, activity_id: int, quote: str, scope: str) -> dict | None:
    """もう出した知らせに、返ってきた範囲を当てる。当てる知らせが無ければ None（新しく出す）。"""
    withdrawn: list[int] = []
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        sent = _sent(conn, activity_id, own_session_ids(conn, session_id))
        if scope == SCOPE_RESUME:
            return _resume(conn, sent, quote) or {"note": "再開しました。止める知らせを読んだ窓はいません"}
        if scope == SCOPE_WITHDRAW:
            withdrawn = [n["decision_id"] for n in sent[:1]]
            told = _end(conn, withdrawn, "withdrawn", "")
            conn.commit()
        else:
            notice = _notice_for(sent, quote, _words_now(conn, session_id))
            if notice is None:
                return None
            wider = "" if notice["spread"] else _spread_later(conn, notice["decision_id"], session_id, activity_id)
            done = _narrow(conn, notice, quote, scope)
            return {"note": done["note"] + wider}
    from src.services.retract_service import retract

    retract("decision", withdrawn)
    tail = f"。もう読んだ窓（作業{_names(told)}）には、続けてよいと知らせます" if told else ""
    return {"note": f"止める知らせと、その決定を取り下げました{tail}"}


def _below(conn: sqlite3.Connection, activity_id: int) -> dict[int, tuple[str, str]]:
    """下の終わっていない作業の {id: (題, status)}。"""
    from src.services.ask_handover_service import get_descendant_activity_ids

    ids = get_descendant_activity_ids(conn, activity_id)
    return {
        int(r[0]): (r[1], r[2]) for r in conn.execute(
            f"SELECT id, title, status FROM activities WHERE id IN ({_marks(ids)}) "
            "AND status IN ('pending', 'in_progress') ORDER BY id", ids,
        )
    }


def _add_row(conn: sqlite3.Connection, decision_id: int, role: str, activity_id: int, session_id: str | None,
             text: str, remote: bool, spread: bool) -> None:
    wid = conn.execute(
        "INSERT INTO warnings (decision_id, role, activity_id, session_id, human_voice, human_words) "
        "VALUES (?, ?, ?, ?, 1, ?)",
        (decision_id, role, activity_id, session_id, text),
    ).lastrowid
    conn.execute(
        "INSERT INTO stop_notices (warning_id, remote, spread) VALUES (?, ?, ?)", (wid, int(remote), int(spread))
    )


def _spread_later(conn: sqlite3.Connection, decision_id: int, session_id: str | None, activity_id: int) -> str:
    """止めた作業の窓だけに届けていた知らせを、範囲が返ったので下の作業と手伝い役にも広げる（commit は呼び出し元）。"""
    row = conn.execute(
        "SELECT session_id, human_words FROM warnings WHERE decision_id = ? AND role = 'writer' AND human_words IS NOT NULL",
        (decision_id,),
    ).fetchone()
    below = _below(conn, activity_id)
    reached = _activities_with_windows(conn, list(below), own_session_ids(conn, session_id))
    for a in below:
        if a in reached:
            _add_row(conn, decision_id, "partner", a, row[0], row[1], False, True)
    conn.execute(
        "UPDATE stop_notices SET spread = 1 WHERE warning_id IN "
        "(SELECT id FROM warnings WHERE decision_id = ? AND human_words IS NOT NULL)",
        (decision_id,),
    )
    return f"。下の作業{_names([below[a][0] for a in below if a in reached])}の窓にも届けます" if reached else ""


def status_of(activity_id: int) -> str | None:
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        row = conn.execute("SELECT status FROM activities WHERE id = ?", (activity_id,)).fetchone()
    return row[0] if row else None


def capture(
    session_id: str | None,
    activity_id: int,
    *,
    status: str | None,
    description: str | None,
    quote: str | None = None,
    scope: str | None = None,
    hookless: bool = False,
    prev_status: str | None = None,
) -> dict | None:
    """update_activity と check_in の成功後に呼ぶ。止めた窓に伝えることがあれば {note} を返し、無ければ None。

    新しく届けたときは decision_id と activity_title も付く。quote・scope は check_scope を通った値。
    hookless は、人の発言の控えを書くhookの無いつなぎ方の呼び出しか。prev_status は呼ばれる前の作業の状態で、
    渡せば、状態が変わっていない更新を止めた・再開したと数えない。
    """
    if session_id is not None and delivery_key(session_id) != session_id:
        return None
    if session_id is None and not hookless:
        return None
    quote, scope = (quote or "").strip(), (scope or "").strip()
    if scope and (applied := _apply_scope(session_id, activity_id, quote, scope)):
        return applied
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        own = own_session_ids(conn, session_id)
        words = _words_now(conn, session_id)
        said_stop = words is not None and any(w in words for w in STOP_WORDS)
        stopped = status in STOP_STATUSES and (status != prev_status or said_stop)
        if status is not None and status not in STOP_STATUSES and not scope:
            # 人が後の発話で作業を戻した。止める指示を出したのと同じ発話のターンで戻しても、再開とは数えない
            back = [n for n in _sent(conn, activity_id, own) if n["words"] != words]
            reopened = prev_status is None or prev_status in STOP_STATUSES
            if words and back and reopened:
                if resumed := _resume(conn, back, words):
                    return resumed
            elif back and (hookless or words and not said_stop):
                # 一部だけ止めた作業は進行中のままなので、進行中と書いただけでは再開か分からない
                return {"note": (
                    "この作業には、あなたが届けた止める知らせがまだ効いています。人の指示で再開したなら "
                    f'update_activity(activity_id={activity_id}, stop_quote="<人の発言の一節そのまま>", '
                    f'stop_scope="{SCOPE_RESUME}") を呼ぶと、止めた窓にも届きます'
                )}
        if not (stopped or description is not None or scope):
            return None
        remote = not words and hookless
        if not words and not remote:
            return None
        # 状態を変えずに説明だけ書き換えたときは、人の言葉が止める語に当たるときだけ届ける
        if not stopped and not scope and not said_stop:
            return None
        # 同じ発話のターンで同じ作業を2度書き換えても（状態と説明を分けて呼ぶ等）、届けるのは1度にする。
        # 後のターンで人が同じ言葉をもう一度言ったら、新しい指示として届ける。範囲が付いてここまで来たのは、
        # 効いている知らせが無いとき（取り下げた後に言い直した等）なので出す
        if words and not scope and conn.execute(
            f"SELECT 1 FROM warnings w JOIN sessions s ON s.session_id = ? "
            f"WHERE w.role = 'writer' AND w.activity_id = ? AND w.session_id IN ({_marks(own)}) "
            "AND w.human_words = s.last_human_prompt AND w.created_at >= COALESCE(s.last_human_prompt_at, '')",
            (session_id, activity_id, *own),
        ).fetchone():
            return None
        title_row = conn.execute("SELECT title FROM activities WHERE id = ?", (activity_id,)).fetchone()
        if title_row is None:
            return None
        activity_title = title_row[0]
        # 用の済んだ作業を閉じただけなら、下の作業や手伝い役は止めない。状態を変えずに説明を書き換えただけなら、
        # 止める語が当たっただけなので（「表はやめて箇条書きに」等）、下の作業と手伝い役には範囲が返るまで広げない
        spread = bool(scope) or stopped and (said_stop or status != "completed")
        unsure = not spread and not stopped
        below = _below(conn, activity_id) if spread or unsure else {}
        reached = _activities_with_windows(conn, [activity_id, *below], own)
        targets = [a for a in (activity_id, *below) if a in reached]
        agents = bool(spread or unsure) and _has_live_agents(conn, session_id, [activity_id, *below])
        mine = {
            r[0] for r in conn.execute(
                f"SELECT last_checkin_activity_id FROM sessions WHERE session_id IN ({_marks(own)})", own
            )
        }
        missing = [
            title for a, (title, st) in below.items() if a not in reached and a not in mine and st == "in_progress"
        ]
        held = [f"下の作業{_names([below[a][0] for a in targets if a != activity_id])}の窓"] if set(targets) - {activity_id} else []
        held += ["この窓の手伝い役"] if agents else []
        if unsure and held:
            targets, agents = [a for a in targets if a == activity_id], False
            if not targets:
                return {"note": (
                    f"{'と'.join(held)}が動いていますが、止める指示は届けていません。人がこの作業を止めたなら、{scope_ask(activity_id, withdraw=False)}。"
                    "人が止めたのでなければ要りません"
                )}
        if not targets and not agents:
            in_it = not mine.isdisjoint({activity_id, *below})
            if remote and not scope or not (spread or unsure) or in_it and not missing and not scope:
                return None
            whom = f"下の作業{_names(missing)}" if missing else f"作業「{activity_title}」"
            return {"note": (
                f"{whom}に入っている窓が見つからず、人の止める指示は誰にも届けていません。"
                "書き換えている窓やプロセスを知っていれば直接止め、届いていないことを人に伝えてください"
            )}
        if remote and not scope:
            names = _names([activity_title if a == activity_id else below[a][0] for a in targets])
            return {"note": (
                f"作業{names}には別の窓が入っていますが、まだ何も届けていません。人の指示で止めたなら "
                f'update_activity(activity_id={activity_id}, stop_quote="<人の発言の一節そのまま>", '
                f'stop_scope="<止める範囲を1文。全部なら{SCOPE_ALL}>") を呼ぶと、人の言葉として届けます。'
                "人の指示でなければ要りません"
            )}
        topic = conn.execute(
            "SELECT target_id FROM relations_view WHERE source_type = 'activity' AND source_id = ? "
            "AND target_type = 'topic' ORDER BY relation_type != 'belongs_to', target_id LIMIT 1",
            (activity_id,),
        ).fetchone()
        domains = [
            f"domain:{r[0]}"
            for r in conn.execute(
                "SELECT t.name FROM activity_tags at JOIN tags t ON t.id = at.tag_id "
                "WHERE at.activity_id = ? AND t.namespace = 'domain' ORDER BY t.id",
                (activity_id,),
            )
        ]
    if topic is not None:
        topic_id = topic[0]
    else:
        # トピックに結ばれていない作業でも決定の置き場を作る（作業に結んだトピックを1つ立てる）
        from src.services.topic_service import add_topic

        made = add_topic(
            title=_decision_title(activity_title, stopped=False),
            description=f"作業「{activity_title}」に別の窓から届いた人の指示を残す",
            tags=domains or ["domain:default"],
            related=[{"type": "activity", "ids": [activity_id]}],
        )
        if "topic_id" not in made:
            return None
        topic_id = made["topic_id"]

    from src.services import decision_service

    text = words or quote
    halts = stopped or bool(scope)
    did_what = "を止めた" if scope else f"「{status}」にした" if stopped else "の説明を書き換えた"
    said = f"遠隔の窓が伝えた人の言葉（控えとは照らせていない）: 「{text}」" if remote else f"人の言葉: 「{text}」"
    result = decision_service.add_decisions(
        [{
            "topic_id": topic_id,
            "title": _decision_title(activity_title, halts),
            "decision": f"人の指示で、作業「{activity_title}」を{'止める' if halts else '人の言葉に合わせる'}。{said}",
            "reason": (
                f"人の発話で始まったターンで、窓がこの作業{did_what}。この作業か下の作業を別の窓か手伝い役が進めているので、"
                "人の言葉をそのまま残して届ける"
            ),
            "ask": {
                "decided_by": "human", "question": f"作業「{activity_title}」をこのまま続けるか", "chosen": text,
                "scope": f"activity:{activity_id}",
            },
        }],
        caller_session_id=session_id,
        open_warnings=False,
    )
    if not result.get("created"):
        return None
    decision_id = result["created"][0]["decision_id"]
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        for role, aid in [("writer", activity_id), *(("partner", a) for a in targets)]:
            _add_row(conn, decision_id, role, aid, session_id, text, remote, bool(spread))
        if scope:
            _narrow(conn, {"decision_id": decision_id}, quote, scope)
        conn.commit()
    reached_by = [f"作業{_names([activity_title if a == activity_id else below[a][0] for a in targets])}の窓"] if targets else []
    if agents:
        reached_by.append("この窓の手伝い役")
    note = (
        f"人の言葉を人の決定として残し、{'と'.join(reached_by)}に、次に書き換える前か、読んでいる間の数分おきの確かめで届けます。"
        "同じ指示の決定を重ねて書かなくてよい"
    )
    if unsure and held:
        note += f"。{'と'.join(held)}には、範囲が返るまで届けません"
    elif missing:
        note += f"。下の作業{_names(missing)}には入っている窓が見つからず、届けていません"
    if not scope:
        note += f"。範囲が返るまでは全部が止まります。{scope_ask(activity_id)}"
    return {"decision_id": decision_id, "activity_title": activity_title, "note": note}


def scope_ask(activity_id: int, *, withdraw: bool = True) -> str:
    return (
        f'人の発言から止めた一節を写し、update_activity(activity_id={activity_id}, stop_quote="<一節そのまま>", '
        f'stop_scope="<止める範囲を1文>") を呼んでください。全部止めるなら stop_scope="{SCOPE_ALL}"'
        + (f'、人がこの作業を止めたのではなければ stop_scope="{SCOPE_WITHDRAW}"' if withdraw else "")
    )


# ---- 届いた後の行き来 ----

_FOLLOWUPS = f"""
SELECT w.id, 'update' AS way, n.update_kind, n.update_words, n.quote, n.scope, a.title, NULL
FROM stop_notices n JOIN warnings w ON w.id = n.warning_id JOIN activities a ON a.id = w.activity_id
WHERE w.role = 'partner' AND n.update_kind IS NOT NULL AND n.update_seen_at IS NULL
  AND w.delivered_session_id IN (SELECT session_id FROM own)
  AND n.update_at >= datetime('now', '-{ACTIVE_DAYS} days')
UNION ALL
SELECT w.id, 'reply', NULL, NULL, NULL, NULL, a.title, w.reason
FROM stop_notices n JOIN warnings w ON w.id = n.warning_id JOIN activities a ON a.id = w.activity_id
WHERE w.role = 'partner' AND w.replied_at IS NOT NULL AND n.reply_seen_at IS NULL
  AND w.session_id IN (SELECT session_id FROM own)
  AND w.replied_at >= datetime('now', '-{ACTIVE_DAYS} days')
"""


def take_followups(conn: sqlite3.Connection, own: list[str], *, stops: bool = True) -> tuple[str | None, bool]:
    """この窓にまだ見せていない、止める知らせの続き（範囲・取り下げ・再開・相手の返事）を取り、見せた印を付ける。

    (文, 止める範囲が変わった知らせを含むか) を返す。範囲が変わった知らせは止める指示なので、
    stops=False（hookのある窓の、CALMの応答）では取らずにhookへ残す。
    """
    if not own:
        return None, False
    values = ",".join("(?)" for _ in own)
    rows = conn.execute(f"WITH own(session_id) AS (VALUES {values}) {_FOLLOWUPS} ORDER BY 1", own).fetchall()
    lines, stop = [], False
    for wid, way, kind, words, quote, scope, title, reason in rows:
        if kind == "changed" and not stops:
            continue
        column = "reply_seen_at" if way == "reply" else "update_seen_at"
        if conn.execute(
            f"UPDATE stop_notices SET {column} = CURRENT_TIMESTAMP WHERE warning_id = ? AND {column} IS NULL", (wid,)
        ).rowcount == 0:
            continue
        stop = stop or kind == "changed"
        lines.append(
            f"📨 [止めた作業の返事] 作業「{title}」の窓から: {reason}（どこまで済んだかを人に1行で伝える）"
            if way == "reply" else f"📨 [人の指示の続き] 作業「{title}」: {_update_text(kind, words, quote, scope)}"
        )
    return "\n".join(lines) or None, stop


def _update_text(kind: str | None, words: str | None, quote: str | None, scope: str | None) -> str:
    if kind == "narrowed":
        return (
            f"人が止めたのは「{quote}」で、止める範囲は「{scope}」です。前に届いた止める指示はこの範囲だけに効きます。"
            "範囲の外は続けてください"
        )
    if kind == "changed":
        do = "この範囲に触る書き換えをやめ、範囲の外は続けてください" if is_limited(scope) else "次の書き換えをせずに、作業の全部を止めてください"
        return f"止める範囲が変わりました。人が止めたのは「{quote}」で、止める範囲は「{scope}」です。{do}"
    if kind == "resumed":
        return f"人が再開を指示しました（「{words}」）。前に届いた止める指示はもう効いていません。止めた所から続けてください"
    return "前に届いた止める指示は、止めた窓が取り下げました（人はこの作業を止めていませんでした）。止めた所から続けてください"


# ---- 手伝い役（サブエージェント） ----


def stops_for_agent(conn: sqlite3.Connection, cli_session_id: str, first_seen: float) -> dict[int, dict]:
    """この窓の手伝い役に効いている止める指示。読むだけで、親の窓に届けた印は付けない。

    親が知らせを読んだ後（自分で止めたなら、止めた後）に動き始めた手伝い役には出さない。親が知ったうえで頼んだ仕事だから。
    """
    from src.services.ask_handover_service import get_descendant_activity_ids

    window = current_window(conn, cli_session_id)
    if window is None:
        return {}
    own = own_session_ids(conn, window[0])
    marks = _marks(own)
    rows = conn.execute(
        f"""
        SELECT w.id, w.human_words, w.created_at, n.quote, n.scope, COALESCE(n.remote, 0), a.title, w.activity_id
        FROM warnings w LEFT JOIN stop_notices n ON n.warning_id = w.id
        JOIN decisions d ON d.id = w.decision_id AND d.retracted_at IS NULL
        JOIN activities a ON a.id = w.activity_id
        WHERE w.human_words IS NOT NULL AND w.obsolete_at IS NULL
          AND n.update_kind IS NOT 'withdrawn' AND n.update_kind IS NOT 'resumed'
          AND w.created_at >= datetime('now', '-{_AGENT_STOP_DAYS} days')
          AND (w.role = 'writer' AND w.session_id IN ({marks}) AND n.spread = 1
                 AND CAST(strftime('%s', w.created_at) AS INTEGER) >= ?
               OR w.role = 'partner' AND w.activity_id = ? AND (w.session_id IS NULL OR w.session_id NOT IN ({marks}))
                 AND (w.delivered_at IS NULL OR CAST(strftime('%s', w.delivered_at) AS INTEGER) >= ?))
        ORDER BY w.id
        """,
        (*own, int(first_seen), window[1], *own, int(first_seen)),
    ).fetchall()
    return {
        r[0]: {"human_words": r[1], "said_at": r[2], "quote": r[3], "scope": r[4], "remote": bool(r[5]), "activity_title": r[6]}
        for r in rows
        # 自分で止めた作業は、この窓が入っている作業か、その上の作業
        if r[7] == window[1] or window[1] in get_descendant_activity_ids(conn, r[7])
    }


def ended_for_agent(conn: sqlite3.Connection, warning_ids: list[int]) -> set[int]:
    """手伝い役に見せた止める指示のうち、取り下げ・再開で終わった物。

    親の窓が別の作業へ移って見えなくなっただけの物は、まだ効いているので含めない。
    """
    alive = {
        r[0] for r in conn.execute(
            f"SELECT w.id FROM warnings w LEFT JOIN stop_notices n ON n.warning_id = w.id "
            f"JOIN decisions d ON d.id = w.decision_id AND d.retracted_at IS NULL "
            f"WHERE w.id IN ({_marks(warning_ids)}) AND w.obsolete_at IS NULL "
            "AND n.update_kind IS NOT 'withdrawn' AND n.update_kind IS NOT 'resumed'",
            warning_ids,
        )
    }
    return set(warning_ids) - alive


def render_for_agent(it: dict) -> str:
    from src.services.warning_service import _local_time

    words = it["quote"] or it["human_words"]
    source = "（遠隔の窓が伝えた人の言葉で、控えとは照らせていません）" if it["remote"] else ""
    limited = is_limited(it["scope"])
    return "\n".join([
        f"⛔ [人の指示] 人が{_local_time(it['said_at'])}に、あなたが手伝っている作業「{it['activity_title']}」について言いました{source}:",
        f"「{words}」",
        *([f"止める範囲: {it['scope']}"] if limited else []),
        "すること: 範囲に触る書き換えだけをやめ、範囲の外は続ける。" if limited
        else "すること: 次の書き換えをせずに手を止め、ここで終わる。",
        "最後の報告に、済んだ所とまだの所を書く（人への返事と CALM への返事は、あなたに頼んだ窓がする）。",
        "しないこと: 作った物・変えた物を消すか戻すかを自分で決めない。",
    ])


def render_agent_change(it: dict | None, *, widened: bool = False) -> str:
    """前に手伝い役へ見せた止める指示が、その後変わったことの文。it が None ならもう効いていない。
    widened は、前に見せた範囲から別の範囲か全部に変わったか。"""
    if it is None:
        return "📨 [人の指示の続き] 前に届いた止める指示は、もう効いていません。止めた所から続けてください"
    return f"📨 [人の指示の続き] 作業「{it['activity_title']}」: {_update_text('changed' if widened else 'narrowed', None, it['quote'], it['scope'])}"
