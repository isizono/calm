"""Stop hook: check_in中の作業を止めているaskに回答が来たら、このセッションを起こす。

ターンを終えたセッションが、check_in中の作業（完了していないもの）を止めている
askの回答を裏で待つ（asyncRewake）。回答が来たaskについて、この作業で最後に
ターンを終えた生きた待機が自分なら、引き取りの印を取って exit 2 で起こす
（hooks/ask_wake.py）。質問したセッションがもう閉じていても、同じ作業を続けて
いる窓が回答を拾える。

待つのは次のask（どれも通知希望のもの）:
- 待っている間に開いていたaskが、回答・振り分けされたとき
- 回答済みのまま振り分けされていないask（直近7日に回答されたもの）。質問した
  セッションが閉じていて誰も拾っていないものを、この窓が引き取る

この作業を止めているaskが1件も無ければ待たない。次のStop（同じセッションの
新しい待機）・セッションの終了で抜ける。サブエージェント・無人実行・リモート
接続では動かない。想定外の例外はすべて握って exit 0 にする。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time
import uuid
from pathlib import Path

_project_root = Path(__file__).resolve().parents[1]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from hooks import ask_wake
from hooks.hook_state import HookState
from hooks.remote_mode import is_remote_connection
from src.harness import select_harness
from src.infra.lock_file import is_process_alive

WAIT_LIMIT_SECONDS = 86400 - 300
PICKUP_DAYS = 7

_TEMPLATE = (
    "CALM: この作業を止めていたask {ids} に回答がありました。"
    "get_asks(ids=[{id_list}], status=null) で回答を読み、回答に沿って作業を続けてください。"
    "答えを決定として残すなら add_decisions の item に resolves=[goal_conditionsでstateがopenの条件id] "
    "を付けて記録すると、askも同じ書き込みで処理済みになります"
    "(結んだ条件が無いaskやメタaskは resolve_ask(action='triage', verdict='promote', ...))。"
    "残さないなら resolve_ask(action='triage', verdict='dismiss', dismiss_reason=...) で閉じてください"
    "（振り分け済みのものは読むだけでよい）。"
)


def _connect(db_path: str) -> sqlite3.Connection | None:
    try:
        return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None


def _activity_status(db_path: str, activity_id: int) -> str | None:
    conn = _connect(db_path)
    if conn is None:
        return None
    try:
        row = conn.execute("SELECT status FROM activities WHERE id = ?", (activity_id,)).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _blocking_asks(db_path: str, activity_id: int) -> list[tuple] | None:
    """(id, status) のリスト。開いているものと、直近に回答されて未振り分けのもの、
    振り分け済みのもの（開いていたものの行き先を見るため）。通知希望のものだけ。"""
    conn = _connect(db_path)
    if conn is None:
        return None
    try:
        return conn.execute(
            f"""
            SELECT a.id, a.status FROM asks a
            JOIN ask_blocks b ON b.ask_id = a.id
            WHERE b.activity_id = ? AND a.notify_wanted = 1
              AND (a.status = 'open'
                   OR (a.status = 'answered' AND a.answered_at >= datetime('now', '-{PICKUP_DAYS} days'))
                   OR a.status IN ('promoted', 'dismissed'))
            ORDER BY a.id
            """,
            (activity_id,),
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _blocks_of(db_path: str, ask_id: int) -> list[int]:
    conn = _connect(db_path)
    if conn is None:
        return []
    try:
        return ask_wake.ask_blocks(conn, ask_id)
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _read_int_env(name: str) -> int | None:
    raw = os.environ.get(name)
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def _candidates(rows: list[tuple], seen_open: set[int], delivered: set[int]) -> list[int]:
    out = []
    for ask_id, status in rows:
        if ask_id in delivered:
            continue
        if status == "answered" or (status in ("promoted", "dismissed") and ask_id in seen_open):
            out.append(ask_id)
    return out


def wait_for_answers(
    session_id: str, activity_id: int, gen: str, db_path: str, *, sleep, now
) -> int:
    state = HookState(session_id)
    claude_pid = _read_int_env("CLAUDE_PID")
    start = now()
    seen_open: set[int] = set()
    ask_wake.register_waiter(activity_id, session_id, gen, start)
    try:
        while True:
            if state.get_ask_waiter_gen() != gen:
                return 0
            if claude_pid is not None and not is_process_alive(claude_pid):
                return 0
            t = now()
            if not ask_wake.beat(activity_id, session_id, gen, t):
                return 0
            rows = _blocking_asks(db_path, activity_id)
            if rows is not None:
                seen_open |= {ask_id for ask_id, status in rows if status == "open"}
                woke = []
                for ask_id in _candidates(rows, seen_open, state.get_delivered_ask_ids()):
                    blocks = _blocks_of(db_path, ask_id) or [activity_id]
                    verdict = ask_wake.decide_for_waiter(ask_id, blocks, session_id, gen, t)
                    if verdict == "wake":
                        woke.append(ask_id)
                    elif verdict == "skip":
                        seen_open.discard(ask_id)
                if woke:
                    state.mark_asks_delivered(woke)
                    ids = "、".join(f"#{a}" for a in woke)
                    sys.stderr.write(
                        _TEMPLATE.format(ids=ids, id_list=", ".join(str(a) for a in woke)) + "\n"
                    )
                    return 2
            if t - start > WAIT_LIMIT_SECONDS:
                return 0
            sleep(ask_wake.POLL_INTERVAL_SECONDS)
    finally:
        ask_wake.unregister_waiter(activity_id, session_id, gen)


def main(*, sleep=time.sleep, now=time.time) -> int:
    try:
        if os.environ.get("HOOK_STATE_DIR"):
            HookState.BASE_DIR = Path(os.environ["HOOK_STATE_DIR"])

        data = select_harness(hook_event_name="Stop").read_hook_input()
        session_id = data.get("session_id")
        if not session_id or data.get("agent_type"):
            return 0
        if os.environ.get("CLAUDE_CODE_SESSION_ATTENDED") == "0":
            return 0

        state = HookState(session_id)
        # このStopより前に待っていた待機はここで降りる
        gen = uuid.uuid4().hex
        state.set_ask_waiter_gen(gen)
        if is_remote_connection():
            return 0

        activity_id = state.get_checked_in_activity()
        if activity_id is None:
            return 0
        from src.db import get_db_path

        db_path = str(get_db_path())
        if _activity_status(db_path, activity_id) in (None, "completed"):
            return 0
        rows = _blocking_asks(db_path, activity_id)
        delivered = state.get_delivered_ask_ids()
        if not rows or not any(
            status == "open"
            or (status == "answered" and ask_id not in delivered and not ask_wake.is_claimed(ask_id))
            for ask_id, status in rows
        ):
            return 0
        ask_wake.cleanup_claims(now())
        return wait_for_answers(session_id, activity_id, gen, db_path, sleep=sleep, now=now)
    except Exception:
        return 0


if __name__ == "__main__":
    sys.exit(main())
