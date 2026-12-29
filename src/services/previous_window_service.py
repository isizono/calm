"""作業に前に入った窓が、生きているか終わったかと、最後の記録の後に書き換えた分。

生死はセッション台帳（session_ledger_service.live_condition_sql）から導く。同じマシンの行は、CLIの
プロセスが無ければ心拍の期限を待たずに終わったとみなす。書き換えの数は手元の hook（hooks/write_tally.py）が
unrecorded_writes に写したもので、hook の動かない接続（リモート・Codex）の窓の分は無い。
"""
from __future__ import annotations

import contextlib
import json
import logging
import socket
import sqlite3
from datetime import UTC, datetime
from pathlib import PurePath

from src.db import get_connection
from src.infra import session_identity
from src.services import session_ledger_service, session_roster_service

logger = logging.getLogger(__name__)

LIVE_MAX = 3
ENDED_MAX = 3
FILES_SHOWN = 5
_KEEP_DAYS = 30

_LIVE_GUIDE = (
    "liveの窓が先にこの作業に入っている。ファイルを書き換える前に、どちらがどこまでやるかを{talk}決める。"
    "返事を待つ間は、重ならない所を進めてよい。"
)
_TALK_SEND = "SendMessageでnameの窓に聞いて（作法はpeer-nudge skill。同じnameが複数ならget_sessionsで見分ける）"
_TALK_BOARD = (
    "、aliasをquestion_toにした問いを「board」タグの話題に置いて（作法はboard skill。ここからは直接"
    "話しかけられず、届くのは相手が次にCALMを呼んだときになりうる。急ぎなら人に確かめて）"
)
_TALK_MIXED = (
    "、nameのある窓にはSendMessageで聞いて（作法はpeer-nudge skill）、無い窓にはaliasをquestion_toにした問いを"
    "「board」タグの話題に置いて（作法はboard skill）"
)
_MAYBE_SELF_GUIDE = "maybe_selfの行は、自分のつなぎ直しで残った古い接続かもしれない。心当たりがあれば無視する。"
_MOVED_ON_GUIDE = "moved_onの窓は、今は別の作業に入っている。"
_CLOSED_GUIDE = "ended_howがclosedの窓は終わっている。「作業中」の印が残っていても待たずに続けてよい。"
_LOST_GUIDE = (
    "ended_howがlostの窓は、つながりが切れたことから終わったとみなしただけで、生きていることもある。書き換える前に、"
    "そのcwdのファイルが今も変わり続けていないかを見て、変わっていなければ待たずに続けてよい。"
)
_UNRECORDED_GUIDE = (
    "unrecordedは、その窓が最後の記録の後にファイルを書き換えた回数（少なくとも）と触ったファイルで、記録には無い。"
    "endedの窓の分は、続ける前にgitの差分とファイルの中身でどこまで済んだかを確かめ、分かったことをadd_logsで残す"
    "（残すとこの知らせは消える）。"
)
_UNCOUNTED_GUIDE = (
    "書き換えの数が出ていない窓にも、記録の無い書き換えが残っていることがある"
    "（数えるのは手元のClaude Codeだけ）。続ける前に差分を見る。"
)


def _minutes_since(value: str | None) -> int | None:
    if not value:
        return None
    then = datetime.fromisoformat(value).replace(tzinfo=UTC)
    return max(0, int((datetime.now(UTC) - then).total_seconds() // 60))


def _drop_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


def _unrecorded(row: sqlite3.Row | None, cwd: str | None) -> dict | None:
    if row is None:
        return None
    files = json.loads(row["files"])
    shown = []
    for path in files[:FILES_SHOWN]:
        if cwd is not None and PurePath(path).is_relative_to(cwd):
            path = str(PurePath(path).relative_to(cwd))
        shown.append(path)
    return _drop_none({
        "writes": row["write_count"],
        "last_write_min": _minutes_since(row["last_write_at"]),
        "files": shown or None,
        "more_files": len(files) - len(shown) or None,
    })


def _windows(conn: sqlite3.Connection, activity_id: int) -> list[tuple[sqlite3.Row, bool, bool]]:
    """この作業に最後に入った窓と、この作業に記録の無い書き換えを残した窓。(行, 生きているか, 今もこの作業か)。

    生きている窓が先、その中は動いた（ツール呼び出しかcheck_in。窓を使っていなくても届く起動器の心拍は
    数えない）のが新しい順。つなぎ直しや再開では同じ会話に新しい行が立ち、その行は
    check_in し直すまで作業を持たないので、会話ごとに1つにまとめ、生死は生きている行で、作業は最後の
    check_in で見る。
    """
    rows = conn.execute(
        f"""
        SELECT s.session_id, s.id_kind, s.harness, s.host, s.cwd, s.cli_session_id, s.cli_pid, s.ended_reason,
               s.last_checkin_activity_id AS activity_id, s.last_checkin_at,
               {session_ledger_service.live_condition_sql('s')} AS live,
               NULLIF(MAX(COALESCE(s.last_tool_call_at, ''), COALESCE(s.last_checkin_at, '')), '') AS last_active_at
          FROM sessions s
         WHERE s.last_checkin_activity_id = :a
            OR s.cli_session_id IN (
               SELECT cli_session_id FROM sessions WHERE last_checkin_activity_id = :a
               UNION SELECT cli_session_id FROM unrecorded_writes WHERE activity_id = :a AND closed_at IS NULL)
         ORDER BY live DESC, last_active_at DESC, s.session_id
        """,
        {"a": activity_id},
    ).fetchall()
    conversations: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        conversations.setdefault(row["cli_session_id"] or f"row:{row['session_id']}", []).append(row)
    windows = []
    for group in conversations.values():
        latest = max(group, key=lambda r: (r["activity_id"] is not None, r["last_checkin_at"] or ""))
        live = bool(group[0]["live"]) and not session_ledger_service._cli_dead_here(group[0]["cli_pid"], group[0]["host"])
        windows.append((group[0], live, latest["activity_id"] == activity_id))
    return windows


def _ended_how(row: sqlite3.Row) -> str:
    """closed は終わったと分かる窓、lost はつながりが切れただけで、生きていることもある窓。"""
    if session_ledger_service._cli_dead_here(row["cli_pid"], row["host"]):
        return "closed"
    # 起動器だけが終わり、同じマシンのCLIがまだ動いていることがある
    cli_running = isinstance(row["cli_pid"], int) and row["host"] == socket.gethostname()
    return "closed" if row["ended_reason"] == "unregister" and not cli_running else "lost"


def _open_writes(conn: sqlite3.Connection, activity_id: int) -> dict[str, sqlite3.Row]:
    return {
        r["cli_session_id"]: r
        for r in conn.execute(
            "SELECT * FROM unrecorded_writes WHERE activity_id = ? AND closed_at IS NULL ORDER BY last_write_at DESC",
            (activity_id,),
        )
    }


def build(conn: sqlite3.Connection, activity_id: int, session_id: str | None) -> dict | None:
    """check_in の応答の control.previous_windows。出すものが無ければ None。

    呼び出し元がこの作業に新しく入ったときは、生きている窓と、最後に終わった窓を出す。入り直しでは、終わった窓が
    残した記録の無い書き換えだけを、記録が書かれるまで出す。台帳に check_in を書く前に呼ぶ。
    """
    me = None
    if session_id is not None:
        me = conn.execute(
            "SELECT cli_session_id, harness, id_kind, last_checkin_activity_id FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    my_cli = me["cli_session_id"] if me else None
    entering = me is None or me["last_checkin_activity_id"] != activity_id
    identity = session_identity.get_caller_ledger_identity()
    ephemeral = me["id_kind"] == "ephemeral" if me else identity is not None and identity[1] == "ephemeral"

    writes = _open_writes(conn, activity_id)
    if my_cli is not None:
        writes.pop(my_cli, None)
    live: list[tuple[sqlite3.Row, dict]] = []
    ended: list[dict] = []
    for row, is_live, here in _windows(conn, activity_id):
        cli = row["cli_session_id"]
        if row["session_id"] == session_id or (cli is not None and cli == my_cli):
            continue
        unrecorded = _unrecorded(writes.pop(cli, None), row["cwd"])
        if not here and unrecorded is None:
            continue
        entry = _drop_none({
            "harness": row["harness"],
            "host": row["host"],
            "cwd": row["cwd"],
            "last_active_min": _minutes_since(row["last_active_at"]),
            "maybe_self": True if ephemeral and row["id_kind"] == "ephemeral" else None,
            "moved_on": None if here else True,
            "unrecorded": unrecorded,
        })
        if is_live:
            if entering:
                live.append((row, entry))
        elif unrecorded or (entering and not ended):
            entry["ended_how"] = _ended_how(row)
            ended.append(entry)
    # /clear した会話など、台帳の行がもう別の会話を指している分
    ended += [{"ended_how": "closed", "unrecorded": _unrecorded(row, None)} for row in writes.values()]
    if any("unrecorded" in e for e in ended):
        ended.sort(key=lambda e: "unrecorded" not in e)
    ended = ended[:ENDED_MAX]
    live.sort(key=lambda w: "moved_on" in w[1])
    live = live[:LIVE_MAX]
    if not live and not ended:
        return None

    can_send = me is not None and me["harness"] == session_identity.HARNESS_CLAUDE_CODE
    _add_names(conn, live, with_name=can_send)
    entries = [e for _, e in live] + ended
    guide = []
    working_here = [e for _, e in live if "moved_on" not in e]
    if working_here:
        named = sum("name" in e for e in working_here)
        talk = _TALK_BOARD if not named else _TALK_SEND if named == len(working_here) else _TALK_MIXED
        guide.append(_LIVE_GUIDE.format(talk=talk))
    if any(e.get("ended_how") == "closed" for e in ended):
        guide.append(_CLOSED_GUIDE)
    if any(e.get("ended_how") == "lost" for e in ended):
        guide.append(_LOST_GUIDE)
    if any("moved_on" in e for e in entries):
        guide.append(_MOVED_ON_GUIDE)
    if any("maybe_self" in e for e in entries):
        guide.append(_MAYBE_SELF_GUIDE)
    if any("unrecorded" in e for e in entries):
        guide.append(_UNRECORDED_GUIDE)
    if any("unrecorded" not in e for e in ended):
        guide.append(_UNCOUNTED_GUIDE)
    return _drop_none({"live": [e for _, e in live] or None, "ended": ended or None, "guide": "".join(guide)})


def _add_names(conn: sqlite3.Connection, live: list[tuple[sqlite3.Row, dict]], *, with_name: bool) -> None:
    """相手を呼ぶ別名と、SendMessage の宛先に使える名前を足す（どちらも get_sessions と同じ値）。

    名前は同じマシンのClaude Codeの窓にだけあり、使えるのもClaude Codeの窓だけ。
    """
    if not live:
        return
    entries = session_roster_service.read_alias_entries()
    rows = conn.execute(session_roster_service._LIVE_ROWS_SQL).fetchall()
    aliases = session_roster_service.window_aliases(rows, entries)
    for row, entry in live:
        name = entries.get(row["cli_session_id"], {}).get("name") if with_name else None
        entry.update(_drop_none({"name": name, "alias": aliases.get(row["session_id"], (None,))[0]}))


def close_unrecorded(session_id: str | None, until: float | None = None) -> None:
    """記録を書いた窓の作業の「まだ記録の無い書き換え」を閉じる。

    自分の分に加え、終わった窓が残した分のうち、自分が入る前に書かれたものも閉じる（check_in の応答で受け取り、
    確かめてから記録したとみなす）。生きている窓の分は、その窓の記録を待つ。

    until: 記録が書かれた時刻（epoch秒）。後から送り直した記録では、それより後の書き換えを閉じない。
    """
    if session_id is None:
        return
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        me = conn.execute(
            "SELECT cli_session_id, last_checkin_activity_id AS activity_id, last_checkin_at FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if me is not None and me["activity_id"] is None and me["cli_session_id"] is not None:
            # つなぎ直した窓の行は、check_in し直すまで作業を持たない。同じ会話の最後の check_in で見る
            me = conn.execute(
                "SELECT cli_session_id, last_checkin_activity_id AS activity_id, last_checkin_at FROM sessions "
                "WHERE cli_session_id = ? AND last_checkin_activity_id IS NOT NULL ORDER BY last_checkin_at DESC LIMIT 1",
                (me["cli_session_id"],),
            ).fetchone()
        if me is None or me["activity_id"] is None:
            return
        writes = _open_writes(conn, me["activity_id"])
        if not writes:
            return
        alive = {r["cli_session_id"] for r, is_live, _ in _windows(conn, me["activity_id"]) if is_live}
        closing = [
            ("self" if cli == me["cli_session_id"] else "successor", row["id"])
            for cli, row in writes.items()
            if cli == me["cli_session_id"] or (cli not in alive and row["last_write_at"] <= (me["last_checkin_at"] or ""))
        ]
        if until is not None:
            cutoff = conn.execute("SELECT datetime(?, 'unixepoch')", (until,)).fetchone()[0]
            late = {row["id"] for row in writes.values() if row["last_write_at"] > cutoff}
            closing = [c for c in closing if c[1] not in late]
        if not closing:
            return
        conn.executemany(
            "UPDATE unrecorded_writes SET closed_at = CURRENT_TIMESTAMP, closed_by = ? WHERE id = ? AND closed_at IS NULL",
            closing,
        )
        conn.execute("DELETE FROM unrecorded_writes WHERE last_write_at < datetime('now', ?)", (f"-{_KEEP_DAYS} days",))
        conn.commit()
