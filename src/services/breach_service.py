"""人とのやりとりの破れ（二度聞き・黙って決めた・人が先に見つけた食い違い）の台帳を読む。

破れは signal_events に積む。数えるのは人の発話を受けた窓で、hook は言い回しで合図を
渡すだけ（hooks/breach_cue.py）。ここは、積まれた破れを同じ作業に次に立つ窓へ返すための
読み出しを持つ。
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from src.infra import session_identity
from src.infra.git_repo import resolve_main_repo_root

# 二度聞き・黙って決めた（人にしか決められないことを黙って片付けた）・人が先に見つけた食い違い
BREACH_KINDS = ("precedent_miss", "custom:silent_decision", "custom:human_found_conflict")

BREACH_NOTE = (
    "この作業で数えた破れ（人に同じことを二度言わせた聞き返し・二度聞き、黙って決めた、"
    "人が先に見つけた食い違い）。同じことを人に聞き直さない。中身は記録を引いて確かめる"
)

_KIND_LABEL = {
    "precedent_miss": "二度聞き",
    "custom:silent_decision": "黙って決めた",
    "custom:human_found_conflict": "人が先に見つけた食い違い",
}

# 起動役を通らない接続（リモートなど）で積んだ破れの印。hookが人の言い回しを拾えず、窓が自分から
# 申し出た分しか積まれないので、数は下限にとどまる。手元の窓も積んだ件からは外す
WITHOUT_LAUNCHER = "without_launcher"
# signal_eventsの行が遠隔の窓だけの申し出か（1か0。contextがNULLなら0）
FROM_REMOTE_SQL = (
    f"(CASE WHEN json_valid(context) THEN COALESCE(json_extract(context, '$.{WITHOUT_LAUNCHER}'), 0) ELSE 0 END)"
)

_PLACEHOLDERS = ",".join("?" * len(BREACH_KINDS))


def activity_for_session(conn: sqlite3.Connection, session_id: str | None) -> int | None:
    """セッション台帳から、そのセッションが最後にcheck_inした作業。分からなければNone。"""
    if not session_id:
        return None
    row = conn.execute(
        "SELECT last_checkin_activity_id FROM sessions WHERE session_id = ?", (session_id,)
    ).fetchone()
    return row[0] if row and row[0] is not None else None


def fill_activity_id(conn: sqlite3.Connection, kind: str, context: dict | None, session_id: str | None) -> dict | None:
    """破れの種類で context に activity_id が無ければ、セッション台帳から補う。"""
    if kind not in BREACH_KINDS:
        return context
    if isinstance(context, dict) and context.get("activity_id") is not None:
        return context
    activity_id = activity_for_session(conn, session_id)
    if activity_id is None:
        return context
    return {**(context or {}), "activity_id": activity_id}


def mark_connection(context: dict | None) -> dict | None:
    """起動役を通らない接続からの破れなら印を付ける。印は接続から決め、渡された値は使わない。"""
    if session_identity.is_unidentified_http_caller():
        return {**(context or {}), WITHOUT_LAUNCHER: True}
    if isinstance(context, dict) and WITHOUT_LAUNCHER in context:
        return {k: v for k, v in context.items() if k != WITHOUT_LAUNCHER}
    return context


def keep_local(conn: sqlite3.Connection, fingerprint: str, context: dict | None) -> dict | None:
    """手元の窓が既に積んだ同じ件へ遠隔の窓も積むとき、遠隔だけの印を付けずに返す。"""
    if not (context and context.get(WITHOUT_LAUNCHER)):
        return context
    row = conn.execute(
        f"SELECT {FROM_REMOTE_SQL} AS remote FROM signal_events WHERE fingerprint = ? AND status = 'new'", (fingerprint,)
    ).fetchone()
    if row is None or row["remote"]:
        return context
    return {k: v for k, v in context.items() if k != WITHOUT_LAUNCHER}


def stats(conn: sqlite3.Connection, days: int) -> dict | None:
    """直近days日に積んだ破れの件数を、手元と遠隔に分けて種類ごとに返す。1件も無ければNone。"""
    kinds = {
        r["kind"]: {"local": r["local"], "remote_at_least": r["remote"]}
        for r in conn.execute(
            f"SELECT kind, SUM(1 - {FROM_REMOTE_SQL}) AS local, SUM({FROM_REMOTE_SQL}) AS remote FROM signal_events "
            f"WHERE kind IN ({_PLACEHOLDERS}) AND first_seen_at >= datetime('now', ?) GROUP BY kind",
            (*BREACH_KINDS, f"-{int(days)} days"),
        )
    }
    if not kinds:
        return None
    return {
        "days": days,
        "by_kind": kinds,
        "note": "remote_at_least は、hookの無い窓が自分から申し出た件数。申し出なかった分は分からないので下限で、local と足したり比べたりしない",
    }


# 行に作業の番号が無ければ、積んだ窓が最後に check_in した作業で読む（窓が作業を作る前に積んだ破れ）
_ACTIVITY_OF = "COALESCE(json_extract(s.context, '$.activity_id'), ss.last_checkin_activity_id)"
_FROM = "FROM signal_events s LEFT JOIN sessions ss ON ss.session_id = s.session_id"
_IS_BREACH = f"s.kind IN ({_PLACEHOLDERS}) AND (s.context IS NULL OR json_valid(s.context))"


def breaches_for_activity(
    conn: sqlite3.Connection, activity_id: int, viewer_session_id: str | None = None, limit: int = 5
) -> list[dict]:
    """その作業に結ばれた破れを新しい順に返す。

    viewer_session_id が積んだ窓と別なら、次の窓へ返したという印（context.returned_at）を付ける。
    印は、まだ check_in していない窓への知らせ（recent_unreturned）から外すのに使う。
    """
    rows = conn.execute(
        f"""
        SELECT s.id, s.kind, s.summary, s.context, s.session_id, s.first_seen_at, s.occurrence_count
        {_FROM}
        WHERE {_IS_BREACH} AND {_ACTIVITY_OF} = ?
        ORDER BY s.id DESC LIMIT ?
        """,
        (*BREACH_KINDS, activity_id, limit),
    ).fetchall()
    out = []
    for r in rows:
        ctx = json.loads(r["context"]) if r["context"] else {}
        item = {
            "kind": _KIND_LABEL.get(r["kind"], r["kind"]),
            "summary": r["summary"],
            "route": ctx.get("route"),
            "at": r["first_seen_at"],
        }
        if r["occurrence_count"] > 1:
            item["count"] = r["occurrence_count"]
        out.append({k: v for k, v in item.items() if v is not None})
        if viewer_session_id and r["session_id"] != viewer_session_id and "returned_at" not in ctx:
            _mark_returned(conn, r["id"])
    return out


def _mark_returned(conn: sqlite3.Connection, signal_id: int) -> None:
    conn.execute(
        "UPDATE signal_events SET context = json_set(COALESCE(context, '{}'), '$.returned_at', CURRENT_TIMESTAMP) "
        "WHERE id = ?",
        (signal_id,),
    )


def _same_dir(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    return os.path.realpath(a) == os.path.realpath(b)


def recent_unreturned(
    conn: sqlite3.Connection, cwd: str | None, viewer_cli_session_id: str | None = None, hours: int = 24, limit: int = 3
) -> list[dict]:
    """同じ cwd（か同じリポジトリの別の worktree）の窓が直近に積み、まだ別の窓へ返していない破れ。新しい順に1件ずつ。

    作業が分かれば activity_id・title を付ける。積んだ窓が作業を作らなかった破れは要約だけ。
    cwd が分からなければ何も返さない（別の場所の破れを出さない）。viewer_cli_session_id（見る窓の
    Claude Code の会話id）が積んだ窓の会話と同じ破れは出さない。作業の分からない破れは check_in で
    返せないので、積んだ窓の会話が分かっていて見る窓と違えば、出した時点で返した印を付ける。
    """
    if not cwd:
        return []
    rows = conn.execute(
        f"""
        SELECT s.id, s.kind, s.summary, json_extract(s.context, '$.repo') AS repo, ss.cli_session_id AS cli, ss.cwd AS cwd, a.id AS activity_id, a.title AS title
        {_FROM}
        LEFT JOIN activities a ON a.id = {_ACTIVITY_OF}
        WHERE {_IS_BREACH}
          AND json_extract(s.context, '$.returned_at') IS NULL
          AND s.first_seen_at >= datetime('now', ?)
        ORDER BY s.id DESC
        """,
        (*BREACH_KINDS, f"-{int(hours)} hours"),
    ).fetchall()
    # 同じリポジトリの別の worktree も同じ場所とみなす。git は積んだ窓のリポジトリが分かる行があるときだけ引く
    here = str(resolve_main_repo_root(Path(cwd))) if any(r["repo"] for r in rows) and Path(cwd).is_dir() else None
    out = []
    for r in rows:
        if not _same_dir(r["cwd"], cwd) and not (here and _same_dir(r["repo"], here)):
            continue
        if viewer_cli_session_id and r["cli"] == viewer_cli_session_id:
            continue
        label = _KIND_LABEL.get(r["kind"], r["kind"])
        summary = r["summary"] or ""
        item = {"summary": summary if summary.startswith(label) else f"{label}: {summary}"}
        if r["activity_id"] is not None:
            item.update(activity_id=r["activity_id"], title=r["title"])
        elif viewer_cli_session_id and r["cli"]:
            _mark_returned(conn, r["id"])
        out.append(item)
        if len(out) >= limit:
            break
    return out
