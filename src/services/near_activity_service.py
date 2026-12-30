"""作業を作る・作業に入る応答に、近い作業と、そこにいる窓を載せる。

重なりは始める前なら安く防げるが、作った直後の作業はまだ話題に結ばれていないことが多く、
話題のつながりでは相手が見つからない。題と説明の近さ（書き込みのときに保存した埋め込み）で
探し、最後に動いた時刻と、生きた窓がいればその名前・話しかけ方・どちらが先に入ったかを添える。

形は first_write_service の similar_records と同じ {note, records}。
"""
from __future__ import annotations

import contextlib
import logging
import socket
import sqlite3
from datetime import UTC, datetime

from src import config
from src.db import get_connection
from src.infra import cli_session, session_identity
from src.services import (
    first_write_service,
    search_service,
    session_ledger_service,
    session_roster_service,
)
from src.services.auto_bundle_service import AUTO_BUNDLE_TAG

logger = logging.getLogger(__name__)

KEY = "near_activities"

MAX_ACTIVITIES = 2
MAX_WINDOWS = 2
_CANDIDATES = 20
_OPEN = ("pending", "in_progress", "snoozed")

# 応答の全体予算を測る側が、後から足すこのキーの分を空けておく字数（案内文と、作業2件・窓4つ）
RESERVE_CHARS = 2200

ENTERED_BEFORE = "before_you"
ENTERED_AFTER = "after_you"

_NOTE = (
    "題と説明の近い作業です。同じ用なら新しく進めず、get_by_idsで読んでそちらに続けるか、"
    "済んだ結果を使います。違う用ならこのまま進めます"
)
_OVERLAP_RULE = (
    "windowsはその作業にいる窓です。段取りが重なるときは先に入った窓が続け、"
    "後の窓（相手がbefore_youなら自分）は分かった事実を相手に渡して別の切り口に移ります。"
    "返事が無ければ、相手の作業の話題に事実と自分の進め方を書き残して進みます。"
    "決めた段取りは人に聞かず自分の作業の説明に残し、人の待ちや結果が変わるときだけ1行で知らせます。"
    "人に聞く（add_ask）のは、目指す方向が食い違うときだけです"
)


def lookup(activity_id: int, session_id: str | None, *, include_same: bool = False) -> dict | None:
    """activity_id に近い作業の {note, records}。無ければ、または引けなければ None。

    include_same: 同じ作業にいる別の窓も先頭に載せる（作業に入ったとき。作った直後にはいない）。
    """
    try:
        near = _similar(activity_id)
        with contextlib.closing(get_connection(load_vec=False)) as conn:
            records = _records(conn, activity_id, near, session_id, include_same)
    except Exception:  # noqa: BLE001 添え物。引けなくても作業を作る・入る応答は返す
        logger.warning("near activities lookup failed", exc_info=True)
        return None
    if not records:
        return None
    notes = []
    if "relation" in records[0]:
        notes.append("この作業に別の窓もいます")
    if "relation" not in records[-1]:
        notes.append(_NOTE)
    overlap = any(r.get("windows") and r["status"] in _OPEN for r in records)
    if overlap:
        notes.append(_OVERLAP_RULE)
    return {"note": "。".join(notes), "records": records}


def _similar(activity_id: int) -> list[int]:
    """題と説明の近い作業のid（近い順）。埋め込みが保存されていなければ空。"""
    embedding = first_write_service.stored_embedding("activity", activity_id)
    if embedding is None:
        return []
    found = search_service.find_related_records(
        embedding, ["activity"], {("activity", activity_id)}, limit=_CANDIDATES
    )
    return [r["id"] for r in found if 1.0 - r["distance"] >= config.RELATED_RECORDS_SIMILARITY_THRESHOLD]


def _records(
    conn: sqlite3.Connection, activity_id: int, near: list[int], session_id: str | None, include_same: bool
) -> list[dict]:
    hidden = session_roster_service._orch_family(conn, activity_id, except_tag=AUTO_BUNDLE_TAG)
    hidden |= _tagged(conn, near, AUTO_BUNDLE_TAG)
    near = [i for i in near if i not in hidden]
    wanted = [activity_id, *near] if include_same else near
    if not wanted:
        return []
    session_ledger_service.repair_alive_sessions(wanted)
    windows = _windows(conn, wanted, activity_id, session_id)
    status = {
        r["id"]: r["status"]
        for r in conn.execute(f"SELECT id, status FROM activities WHERE id IN ({_marks(wanted)})", wanted)
    }
    manned = {i for i in near if windows.get(i) and status.get(i) in _OPEN}
    # もう結んである作業は check_in の応答に出ているので、相手の窓がいるときだけ載せる
    linked = _linked(conn, activity_id)
    near = [i for i in near if i in status and (i not in linked or i in manned)]
    picked = near[:MAX_ACTIVITIES]
    first_manned = next((i for i in near if i in manned), None)
    if first_manned is not None and first_manned not in picked:
        # 上から2件に窓が無くても、近い作業に窓がいれば1件はそれにする
        picked[-1] = first_manned
    records = []
    if include_same and windows.get(activity_id):
        records.append(_record(conn, activity_id, windows[activity_id], same=True))
    records.extend(_record(conn, i, windows.get(i, [])) for i in picked)
    return records


def _record(conn: sqlite3.Connection, activity_id: int, windows: list[dict], *, same: bool = False) -> dict:
    row = conn.execute(
        """
        SELECT a.title, a.description, a.status,
               MAX(a.updated_at, COALESCE(a.last_heartbeat_at, ''), COALESCE((
                   SELECT MAX(s.last_tool_call_at) FROM sessions s WHERE s.last_checkin_activity_id = a.id
               ), '')) AS moved
        FROM activities a WHERE a.id = ?
        """,
        (activity_id,),
    ).fetchone()
    record: dict = {
        "type": "activity", "id": activity_id,
        "title": row["title"][: config.RELATED_RECORDS_TITLE_MAX_LEN], "status": row["status"],
    }
    if same:
        record["relation"] = session_roster_service.RELATION_SAME_ACTIVITY
    else:
        record["snippet"] = row["description"][: config.RELATED_RECORDS_SNIPPET_MAX_LEN]
        moved = session_roster_service._parse_ts(row["moved"])
        if moved is not None:
            record["last_moved_at"] = moved.strftime("%Y-%m-%dT%H:%M:%SZ")
            record["last_moved"] = _ago(datetime.now(UTC) - moved)
    if windows:
        record["windows"] = windows[:MAX_WINDOWS]
        if len(windows) > MAX_WINDOWS:
            record["more_windows"] = len(windows) - MAX_WINDOWS
    return record


def _ago(delta) -> str:
    minutes = max(0, int(delta.total_seconds() // 60))
    if minutes < 60:
        return f"{minutes}分前"
    return f"{minutes // 60}時間前" if minutes < 60 * 24 else f"{minutes // (60 * 24)}日前"


def _windows(
    conn: sqlite3.Connection, activity_ids: list[int], self_activity_id: int, session_id: str | None
) -> dict[int, list[dict]]:
    """作業ごとの、呼び出し元を除く生きた窓（先に入った順）。"""
    me = conn.execute(
        "SELECT harness, host, COALESCE(activity_entered_at, last_checkin_at) AS entered "
        "FROM sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone() if session_id else None
    own_reconnect = session_roster_service.own_reconnect_filter(conn, session_id, self_activity_id)
    rows = [
        r for r in conn.execute(
            f"""
            SELECT s.*, COALESCE(s.activity_entered_at, s.last_checkin_at, '') AS entered
            FROM sessions s
            WHERE s.last_checkin_activity_id IN ({_marks(activity_ids)})
              AND {session_ledger_service.live_condition_sql('s')}
            ORDER BY entered, s.session_id
            """,
            activity_ids,
        )
        if r["session_id"] != session_id
        and not own_reconnect(r["id_kind"], r["last_checkin_activity_id"], r["harness"], r["host"])
        and not session_ledger_service._cli_dead_here(r["cli_pid"], r["host"])
    ]
    if not rows:
        return {}
    aliases = session_roster_service.window_aliases(
        conn.execute(session_roster_service._LIVE_ROWS_SQL).fetchall(), session_roster_service.read_alias_entries()
    )
    result: dict[int, list[dict]] = {}
    for r in rows:
        name = _window_name(r)
        alias = aliases.get(r["session_id"], (None,))[0]
        moved = session_roster_service._last_moved(r)
        # 自分の入った時刻が分からない窓（見分けられない接続）は、今入ったものとして後に数える。
        # 同じ時刻なら識別子で決め、両方の窓から見て同じ順にする
        after = me is not None and me["entered"] and (r["entered"], r["session_id"]) > (me["entered"], session_id)
        entry = {
            "name": name, "alias": alias, "harness": r["harness"], "host": r["host"],
            "idle": _ago(datetime.now(UTC) - moved) if moved else None,
            "entered": ENTERED_AFTER if after else ENTERED_BEFORE,
            "talk": _how_to_talk(me, r, name, alias),
        }
        result.setdefault(r["last_checkin_activity_id"], []).append({k: v for k, v in entry.items() if v is not None})
    return result


def _window_name(row: sqlite3.Row) -> str | None:
    """このサーバーと同じ機械の Claude Code の窓なら、今の表示名。"""
    if row["cli_pid"] is None or row["cli_session_id"] is None or row["host"] != socket.gethostname():
        return None
    session = cli_session.read_cli_session(row["cli_pid"])
    return session["name"] if session and session["cli_session_id"] == row["cli_session_id"] else None


def _how_to_talk(me: sqlite3.Row | None, other: sqlite3.Row, name: str | None, alias: str | None) -> str:
    """同じ機械の Claude Code 同士だけが SendMessage で話せる。ほかは掲示板の話題に問いを置く。"""
    claude = session_identity.HARNESS_CLAUDE_CODE
    if (
        me is not None and name and other["mode"] != "headless"
        and me["harness"] == other["harness"] == claude and me["host"] == other["host"]
    ):
        return f"SendMessageで「{name}」へ送る"
    return (
        f"ここからは直接話せない。boardタグの話題にadd_logsで問いを置く（question_to: {alias or 'なし'}。"
        "相手が次にCALMを呼んだときに届く）"
    )


def _linked(conn: sqlite3.Connection, activity_id: int) -> set[int]:
    """関連・依存でもう結んである作業。"""
    return {
        r[0] for r in conn.execute(
            """
            SELECT target_id FROM relations_view
            WHERE source_type = 'activity' AND source_id = :a AND target_type = 'activity'
            UNION SELECT dependency_id FROM activity_dependencies WHERE dependent_id = :a
            UNION SELECT dependent_id FROM activity_dependencies WHERE dependency_id = :a
            """,
            {"a": activity_id},
        )
    }


def _tagged(conn: sqlite3.Connection, activity_ids: list[int], tag: str) -> set[int]:
    if not activity_ids:
        return set()
    return {
        r[0] for r in conn.execute(
            f"SELECT at.activity_id FROM activity_tags at JOIN tags t ON t.id = at.tag_id "
            f"WHERE t.namespace = '' AND t.name = ? AND at.activity_id IN ({_marks(activity_ids)})",
            (tag, *activity_ids),
        )
    }


def _marks(ids: list[int]) -> str:
    return ",".join("?" * len(ids))
