"""最後の記録の後にファイルを書き換えた回数と触ったファイルを、作業ごとに数えてDBに写す。

書き換えの道具の前の hook（hooks/stop_notice_hook.py）が1回ごとに count() を呼ぶ。数えるだけで、
道具は止めず、窓にも何も出さない。写した値は、後から同じ作業に入る窓の check_in の応答に出る
（src/services/previous_window_service.py）。

DBへは、数え始めの1回と、COPY_EVERY 回たまるか COPY_INTERVAL_SEC 秒たったときだけ書く。毎回書くと、
サーバーの書き込みとロックを取り合うため。残りはターンの終わりに Stop hook が flush() で写す。途中で
落ちた窓の数は、写していない分だけ実際より少ない。

「記録したら数え直す」のはサーバーが行を閉じることで行う。ここは毎回、読み取り専用で行が開いているかを
見て、閉じていれば新しい行から数える。
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time

from hooks.hook_db_path import resolve_db_path
from hooks.hook_state import HookState
from hooks.hook_transcript import _is_file_write
from hooks.remote_mode import is_remote_connection

COPY_EVERY = 5
COPY_INTERVAL_SEC = 60
FILES_MAX = 20
# 書き換えの道具は hook が終わるまで待つので、DBが混んでいれば長く待たずに手元へ残す
_BUSY_TIMEOUT_SEC = 0.2
_FLUSH_TIMEOUT_SEC = 1


def count(data: dict) -> None:
    """書き換えの道具の呼び出し1回を数える。サブエージェントの書き換えは、親の会話の分に入る。"""
    session_id = data.get("session_id")
    tool_input = data.get("tool_input")
    if not session_id or is_remote_connection():
        return
    if not _is_file_write({"name": data.get("tool_name"), "input": tool_input}):
        return
    path = tool_input.get("file_path") or tool_input.get("notebook_path") if isinstance(tool_input, dict) else None
    if isinstance(path, str) and not os.path.isabs(path) and data.get("cwd"):
        path = os.path.join(data["cwd"], path)

    state = HookState(session_id)
    with state.write_tally_lock():
        activity_id, open_id = _current(session_id)
        if activity_id is None:
            return
        tally = state.get_write_tally()
        if tally and tally["activity_id"] == activity_id and tally["row_id"] is None:
            tally["row_id"] = open_id  # 並んだ hook が先に行を作っていれば、そこへ足す
        if tally and (tally["activity_id"] != activity_id or tally["row_id"] != open_id):
            # 作業を移った・記録で行が閉じた。写していない分を元の行に足してから、数え直す
            _copy(session_id, tally)
            tally = None
        tally = tally or {"activity_id": activity_id, "row_id": open_id, "pending": 0, "files": [], "copied_at": 0}
        tally["pending"] += 1
        if isinstance(path, str):
            tally["files"] = _merge([path], tally["files"])
        if tally["pending"] >= COPY_EVERY or time.time() - tally["copied_at"] >= COPY_INTERVAL_SEC:
            _copy(session_id, tally)
        state.set_write_tally(tally)


def flush(session_id: str | None) -> None:
    """まだ写していない分を写す（Stop hook がターンの終わりに呼ぶ）。"""
    if not session_id or is_remote_connection():
        return
    state = HookState(session_id)
    if state.get_write_tally() is None:
        return
    with state.write_tally_lock():
        tally = state.get_write_tally()
        if tally and tally["pending"]:
            _copy(session_id, tally, _FLUSH_TIMEOUT_SEC)
            state.set_write_tally(tally)


def _current(session_id: str) -> tuple[int | None, int | None]:
    """(この会話が入っている作業, その作業の開いている行)。分からなければNone。

    つなぎ直した会話の新しい行は check_in し直すまで作業を持たないので、同じ会話の最後の check_in で見る。
    """
    db = resolve_db_path()
    if not os.path.exists(db):
        return None, None
    with contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=_BUSY_TIMEOUT_SEC)) as conn:
        row = conn.execute(
            """
            SELECT s.last_checkin_activity_id, w.id
              FROM sessions s
              LEFT JOIN unrecorded_writes w ON w.cli_session_id = s.cli_session_id
                   AND w.activity_id = s.last_checkin_activity_id AND w.closed_at IS NULL
             WHERE s.cli_session_id = ? AND s.last_checkin_activity_id IS NOT NULL
             ORDER BY s.last_checkin_at DESC LIMIT 1
            """,
            (session_id,),
        ).fetchone()
    return (row[0], row[1]) if row else (None, None)


def _copy(session_id: str, tally: dict, timeout: float | None = None) -> None:
    """たまった分をDBの行に足す。行が無ければ作る。書けなければ手元に残し、次の機会に写す。"""
    if not tally["pending"]:
        return
    timeout = _BUSY_TIMEOUT_SEC if timeout is None else timeout
    try:
        with contextlib.closing(sqlite3.connect(resolve_db_path(), timeout=timeout)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row_id = tally["row_id"]
            if row_id is None:
                row_id = conn.execute(
                    "INSERT INTO unrecorded_writes (cli_session_id, activity_id, write_count, files) VALUES (?, ?, ?, ?)",
                    (session_id, tally["activity_id"], tally["pending"], json.dumps(tally["files"], ensure_ascii=False)),
                ).lastrowid
            else:
                row = conn.execute("SELECT files FROM unrecorded_writes WHERE id = ?", (row_id,)).fetchone()
                known = json.loads(row[0]) if row else []
                conn.execute(
                    "UPDATE unrecorded_writes SET write_count = write_count + ?, files = ?, "
                    "last_write_at = CASE WHEN closed_at IS NULL THEN CURRENT_TIMESTAMP ELSE last_write_at END WHERE id = ?",
                    (tally["pending"], json.dumps(_merge(tally["files"], known), ensure_ascii=False), row_id),
                )
    except sqlite3.Error:
        return
    tally.update(row_id=row_id, pending=0, files=[], copied_at=time.time())


def _merge(newer: list[str], older: list[str]) -> list[str]:
    return list(dict.fromkeys([*newer, *older]))[:FILES_MAX]
