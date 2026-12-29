"""セッション台帳(sessions)から「今いるセッション」の名簿を引く読み取り専用サービス。

生きている判定は台帳の列だけで決める（session_ledger_service.live_condition_sql:
終わっておらず、heartbeatと最後のツール呼び出しの新しい方がIDLE_TIMEOUT_SEC以内）。
CLIのセッションファイルやプロセスの生死には頼らないので、Codexやリモートの
セッションも同じ扱いで載る。

- nearby_sessions: check_inの応答に添える「近くにいるセッション」
- list_sessions: get_sessionsの返り値
- board_window: 掲示板の問い（question_to）でだけ呼べるセッションを、別名から引く

Claude Codeの別名は別名ファイルから引く。別名ファイルに載らないセッション（Codex・リモート）には、
check_inしている作業の題とランタイムから別名を作る（window_aliases）。
"""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime

from src.db import get_connection
from src.services.session_ledger_service import live_condition_sql

logger = logging.getLogger(__name__)

NEARBY_MAX = 5

RELATION_SAME_ACTIVITY = "same_activity"
RELATION_NEAR_TOPIC = "near_topic"

_LIVE_ROWS_SQL = f"""
    SELECT s.session_id, s.id_kind, s.harness, s.host, s.cwd, s.cli_session_id, s.cli_pid, s.mode,
           s.last_heartbeat_at, s.last_tool_call_at, s.last_checkin_at,
           s.last_checkin_activity_id AS activity_id,
           a.title AS activity_title, a.status AS activity_status
    FROM sessions s LEFT JOIN activities a ON a.id = s.last_checkin_activity_id
    WHERE {live_condition_sql('s')}
    ORDER BY s.rowid
"""


def _parse_ts(value: str | None) -> datetime | None:
    """台帳の時刻（CURRENT_TIMESTAMPの形式、UTC）を読む。読めなければNone。"""
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def _iso(value: str | None) -> str | None:
    ts = _parse_ts(value)
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ") if ts else None


def _last_moved(row: sqlite3.Row) -> datetime | None:
    """最後に動いた時刻（ツール呼び出しかcheck_in。launcherの心拍は動きに数えない）。"""
    times = [t for t in (_parse_ts(row["last_tool_call_at"]), _parse_ts(row["last_checkin_at"])) if t]
    return max(times) if times else None


def _alias_entry(row: sqlite3.Row, alias_entries: dict[str, dict]) -> dict:
    entry = alias_entries.get(row["cli_session_id"]) if row["cli_session_id"] else None
    return entry if isinstance(entry, dict) and entry.get("alias") else {}


def window_aliases(rows: list[sqlite3.Row], alias_entries: dict[str, dict]) -> dict[str, tuple[str, str | None]]:
    """生きている行（_LIVE_ROWS_SQL、台帳に載った順）の別名と、その付き方。session_id → (alias, source)。

    別名ファイルに行があればそれ。無ければ、check_inしている作業の題の後ろに@ランタイムを付けて作る
    （同じ作業のClaude Codeの別名と重ならないように）。無人実行は問いを受け取らないので付けない。
    """
    from src.services.session_registry_service import derive_alias

    result: dict[str, tuple[str, str | None]] = {}
    taken = set()
    for row in rows:
        entry = _alias_entry(row, alias_entries)
        if entry:
            result[row["session_id"]] = (entry["alias"], entry.get("alias_source"))
            taken.add(entry["alias"])
    for row in rows:
        if row["session_id"] in result or row["activity_title"] is None or row["mode"] == "headless":
            continue
        base = f"{derive_alias(row['activity_title'], row['activity_id'])}@{row['harness'] or 'remote'}"
        alias, n = base, 2
        while alias in taken:
            alias, n = f"{base}-{n}", n + 1
        taken.add(alias)
        result[row["session_id"]] = (alias, "derived")
    return result


def read_alias_entries() -> dict[str, dict]:
    """別名ファイルの生きている行。読めなければ空（台帳だけで名簿を出す）。"""
    try:
        from src.services import session_registry_service

        return session_registry_service.live_alias_entries()
    except Exception:
        logger.debug("session alias registry unreadable", exc_info=True)
        return {}


def board_window(conn: sqlite3.Connection, asked_to: str) -> tuple[str, int] | None:
    """別名で呼ばれた、別名ファイルに載らない生きたセッションの (session_id, 入っている作業)。

    SendMessageでも待機でも起こせず、次にCALMを呼んだときにしか届かない相手。Claude Codeの
    別名と、もういないセッションの別名はNone。
    """
    if "@" not in asked_to:
        return None
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row  # hookの接続は列名で引けない
    rows = cursor.execute(_LIVE_ROWS_SQL).fetchall()
    entries = read_alias_entries()
    aliases = window_aliases(rows, entries)
    for row in rows:
        if aliases.get(row["session_id"], ("",))[0] == asked_to and not _alias_entry(row, entries):
            return row["session_id"], row["activity_id"]
    return None


def _ids_sql(ids: set[int]) -> str:
    return ",".join(str(int(i)) for i in ids)


def _topics_of(conn: sqlite3.Connection, activity_ids: set[int]) -> dict[int, set[int]]:
    """アクティビティid → 帰属トピックid（belongs_to）。"""
    result: dict[int, set[int]] = {}
    if not activity_ids:
        return result
    for row in conn.execute(
        f"""
        SELECT source_id, target_id FROM relations
        WHERE source_type = 'activity' AND source_id IN ({_ids_sql(activity_ids)})
          AND target_type = 'topic' AND relation_type = 'belongs_to'
        """
    ):
        result.setdefault(row["source_id"], set()).add(row["target_id"])
    return result


def _with_related_topics(conn: sqlite3.Connection, topic_ids: set[int]) -> set[int]:
    """topic_idsと、そこからトピック同士でrelatedな（1段の）トピック。"""
    if not topic_ids:
        return set()
    related = {
        row["target_id"]
        for row in conn.execute(
            f"""
            SELECT target_id FROM relations_view
            WHERE source_type = 'topic' AND source_id IN ({_ids_sql(topic_ids)})
              AND target_type = 'topic' AND relation_type = 'related'
            """
        )
    }
    return set(topic_ids) | related


def _children_of(conn: sqlite3.Connection, activity_ids: set[int]) -> set[int]:
    """goalの条件がアクティビティに束縛されている先（orchの子）。"""
    if not activity_ids:
        return set()
    return {
        row["bound_id"]
        for row in conn.execute(
            f"""
            SELECT gc.bound_id FROM goal_activities ga
            JOIN goal_conditions gc ON gc.goal_id = ga.goal_id AND gc.bound_type = 'activity'
            WHERE ga.activity_id IN ({_ids_sql(activity_ids)})
            """
        )
    }


def _parents_of(conn: sqlite3.Connection, activity_id: int) -> set[int]:
    """goalの条件でこのアクティビティを束縛している親（orch）。"""
    return {
        row["activity_id"]
        for row in conn.execute(
            """
            SELECT ga.activity_id FROM goal_conditions gc
            JOIN goal_activities ga ON ga.goal_id = gc.goal_id
            WHERE gc.bound_type = 'activity' AND gc.bound_id = ?
            """,
            (activity_id,),
        )
    }


def _orch_family(conn: sqlite3.Connection, activity_id: int, *, except_tag: str | None = None) -> set[int]:
    """名簿に出さない作業: 自分のorch（親）とその子（兄弟）、自分の子。自分の作業は含めない。

    except_tag: この素タグの付いた親は数えない（自動の束は手分けではないので、その子同士は隠さない）。
    """
    parents = _parents_of(conn, activity_id)
    if except_tag and parents:
        parents -= {
            row["activity_id"] for row in conn.execute(
                f"SELECT at.activity_id FROM activity_tags at JOIN tags t ON t.id = at.tag_id "
                f"WHERE t.namespace = '' AND t.name = ? AND at.activity_id IN ({_ids_sql(parents)})",
                (except_tag,),
            )
        }
    family = parents | _children_of(conn, parents) | _children_of(conn, {activity_id})
    family.discard(activity_id)
    return family


def own_reconnect_filter(
    conn: sqlite3.Connection, self_session_id: str | None, self_activity_id: int
) -> Callable[[str | None, int | None, str | None, str | None], bool]:
    """リモートのつなぎ直しで残った自分の古い行かを判定する関数を返す。

    接続IDのある（ephemeral の）行はつなぎ直すと別の行になり、古い行は1時間まで生きて
    見える。自分も相手も ephemeral で、同じ作業・同じランタイム・同じ機械なら、同じ
    セッションのつなぎ直しとみなす（launcherの行はつなぎ直しても識別子が変わらない）。
    判定は (id_kind, activity_id, harness, host) を受け取る。
    """
    me = None
    if self_session_id is not None:
        me = conn.execute(
            "SELECT id_kind, harness, host FROM sessions WHERE session_id = ?", (self_session_id,)
        ).fetchone()
    if me is None or me["id_kind"] != "ephemeral":
        return lambda id_kind, activity_id, harness, host: False
    return lambda id_kind, activity_id, harness, host: (
        id_kind == "ephemeral" and activity_id == self_activity_id
        and harness == me["harness"] and host == me["host"]
    )


def _mark_reasons(
    conn: sqlite3.Connection, activity_id: int, self_session_id: str | None
) -> dict[str, list[str]]:
    """相手のセッション → 目印の一致（強・中）の理由の文。同じ作業・近いトピックは
    relation で出すので除く。日の上限で届けなかった強い一致もここに出る。"""
    if self_session_id is None:
        return {}
    from src.services import peer_matching

    try:
        peers = peer_matching.match_peers(
            conn, self_session_id=self_session_id, self_activity_id=activity_id
        )
    except Exception:
        logger.debug("nearby mark reasons failed", exc_info=True)
        return {}
    result = {}
    for peer in peers:
        texts = [
            peer_matching.reason_text(m) for m in peer.matches if m.kind not in ("activity", "topic")
        ]
        if texts:
            result[peer.session_id] = texts
    return result


def nearby_sessions(
    conn: sqlite3.Connection,
    activity_id: int,
    self_session_id: str | None,
    limit: int = NEARBY_MAX,
    alias_entries: dict[str, dict] | None = None,
) -> list[dict]:
    """activity_idへcheck_inした呼び出し元から見た「近くにいるセッション」（最大limit件）。

    候補は生きている他のセッション。並びは「同じ作業にcheck_inしている」→
    「同じトピックか1段relatedなトピックの作業」か目印の一致がある → その他、同じ段の中は最後に
    動いた（ツール呼び出し・check_in）のが新しい順。orchの親子（goalの条件の束縛で
    つながる作業）にいるセッションと、リモートのつなぎ直しで残った自分の古い行は出さない。各件は内部の識別子を出さず、
    ランタイム・機械・作業のタイトル・最後に動いてからの分・別名（get_sessionsと同じ値）を返す。
    目印の一致（強・中。同じブランチ・ファイルの重なり・同じエラー・同じ外部リソース）が
    あれば reasons に短い文で出す（peer_matching）。
    """
    all_rows = conn.execute(_LIVE_ROWS_SQL).fetchall()
    rows = [row for row in all_rows if row["session_id"] != self_session_id]
    if not rows:
        return []
    family = _orch_family(conn, activity_id)
    own_reconnect = own_reconnect_filter(conn, self_session_id, activity_id)
    rows = [
        row for row in rows
        if row["activity_id"] not in family
        and not own_reconnect(row["id_kind"], row["activity_id"], row["harness"], row["host"])
    ]
    if not rows:
        return []

    other_ids = {row["activity_id"] for row in rows if row["activity_id"] is not None}
    topics = _topics_of(conn, other_ids | {activity_id})
    near_topics = _with_related_topics(conn, topics.get(activity_id, set()))
    reasons = _mark_reasons(conn, activity_id, self_session_id)
    now = datetime.now(UTC)
    aliases = window_aliases(all_rows, alias_entries or {})

    entries = []
    for row in rows:
        other = row["activity_id"]
        row_reasons = reasons.get(row["session_id"], [])
        if other is not None and other == activity_id:
            rank, relation = 0, RELATION_SAME_ACTIVITY
        elif other is not None and topics.get(other, set()) & near_topics:
            rank, relation = 1, RELATION_NEAR_TOPIC
        elif row_reasons:
            rank, relation = 1, None
        else:
            rank, relation = 2, None
        moved = _last_moved(row)
        entry = {
            "harness": row["harness"],
            "host": row["host"],
            "activity_title": row["activity_title"],
            "idle_min": max(0, int((now - moved).total_seconds() // 60)) if moved else None,
        }
        if row["session_id"] in aliases:
            entry["alias"] = aliases[row["session_id"]][0]
        if relation is not None:
            entry["relation"] = relation
        if row_reasons:
            entry["reasons"] = row_reasons
        if other is not None and row["activity_title"] is not None:
            entry["activity_id_raw"] = other
        moved_key = moved.timestamp() if moved else float("-inf")
        entries.append(((rank, -moved_key), entry))
    entries.sort(key=lambda item: item[0])
    return [entry for _, entry in entries[:limit]]


def list_sessions(
    conn: sqlite3.Connection,
    self_session_id: str | None,
    alias_entries: dict[str, dict] | None = None,
) -> list[dict]:
    """get_sessionsの行: 台帳の生きているセッション全部（Codex・リモートも含む）。

    nameは、Claude Codeの別名ファイル（alias_entries、cli_session_id → 行）に引ける行が
    あるときだけ埋める（SendMessageの宛先）。aliasはwindow_aliases。
    last_active_at（ツール呼び出しかcheck_in）の新しい順。launcherの心拍は、窓を使って
    いなくても60秒ごとに届くので含めない。
    """
    alias_entries = alias_entries or {}
    items = []
    rows = conn.execute(_LIVE_ROWS_SQL).fetchall()
    aliases = window_aliases(rows, alias_entries)
    for row in rows:
        entry = _alias_entry(row, alias_entries)
        alias, alias_source = aliases.get(row["session_id"], (None, None))
        moved = _last_moved(row)
        items.append(
            {
                "name": entry.get("name"),
                "alias": alias,
                "alias_source": alias_source,
                "activity_id": row["activity_id"],
                "activity_title": row["activity_title"],
                "activity_status": row["activity_status"],
                "cwd": row["cwd"] or entry.get("cwd"),
                "cli_session_id": row["cli_session_id"],
                "cli_pid": row["cli_pid"],
                "is_self": self_session_id is not None and row["session_id"] == self_session_id,
                "updated_at": _iso(row["last_checkin_at"]),
                "harness": row["harness"],
                "host": row["host"],
                "last_active_at": moved.strftime("%Y-%m-%dT%H:%M:%SZ") if moved else None,
                "id_kind": row["id_kind"],
            }
        )
    items.sort(key=lambda item: (item["last_active_at"] or "", item["updated_at"] or ""), reverse=True)
    return items


def get_sessions_result(self_session_id: str | None) -> dict:
    """get_sessionsツールの返り値 {sessions, count}。別名ファイルが読めなくても台帳の行は返す。"""
    alias_entries = read_alias_entries()
    conn = get_connection(load_vec=False)
    try:
        sessions = list_sessions(conn, self_session_id, alias_entries)
    finally:
        conn.close()
    return {"sessions": sessions, "count": len(sessions)}
