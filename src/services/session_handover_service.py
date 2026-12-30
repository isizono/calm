"""会話で最初の呼び出しの応答に添える引き継ぎ（直近の作業・開いた問い・拾い手の無い答え）。

作業を開かず検索だけで答える窓にも、前の窓の続きを渡すために使う。渡したことはDBに残し、サーバーが
替わっても同じ会話に二度は出さない。
"""
from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime
from difflib import SequenceMatcher
from pathlib import Path

from src import config
from src.infra.git_repo import resolve_main_repo_root
from src.services import (
    ask_handover_service,
    ask_service,
    instruction_scope_service,
    unattended_pickup,
)
from src.services.dedup_helpers import normalize_text
from src.services.supersede_service import get_current_heads
from src.services.wait_evidence_service import _question_line, _short, _strip_work_head

NOTICE_KEY = "handover"
WORKS_MAX = 3
DECISIONS_MAX = 3
ASKS_MAX = 3
_KEEP_DAYS = 30
# 直近の作業を探すときに見るセッションの数と、場所を確かめるフォルダの数の上限
_SESSIONS_SCAN = 300
_PLACES_MAX = 30
_GIT_TIMEOUT_SEC = 1.0
# 同じ会話で起動器だけが替わった（つなぎ直し）とみなす時間。これを過ぎた再開では渡し直す
_RECONNECT_HOURS = 6
# 題がこれ以上似ていれば、どちらの作業か迷うとみなす
_CLOSE_TITLE_RATIO = 0.6
_LIVE_WINDOW_MARK = "開いている窓あり"

_STATUS_LABEL = {
    "in_progress": "進行中", "pending": "未完了", "completed": "完了", "snoozed": "寝かせ中", "shelved": "棚上げ",
}


# ---- 渡したかどうか ----


def is_due(conn: sqlite3.Connection, session_id: str, cli_session_id: str | None) -> bool:
    """この会話にまだ渡していないか。/clear は起動器がそのままで会話だけが替わるので、替わっていれば渡し直す。

    渡した会話はすべて覚えておく。会話の識別子の読み取りが揺れて行き来しても、同じ会話には出し直さない。
    """
    given = {
        r[0] for r in conn.execute("SELECT cli_session_id FROM session_handovers WHERE session_id = ?", (session_id,))
    }
    if not given:
        return True
    return cli_session_id is not None and "" not in given and cli_session_id not in given


def is_reconnect(conn: sqlite3.Connection, session_id: str, cli_session_id: str | None) -> bool:
    """同じ会話に、別の起動器を通して少し前に渡しているか。会話の途中のつなぎ直しなので、中身は出さない。"""
    if cli_session_id is None:
        return False
    return conn.execute(
        "SELECT 1 FROM session_handovers WHERE cli_session_id = ? AND session_id != ? AND given_at > datetime('now', ?)",
        (cli_session_id, session_id, f"-{_RECONNECT_HOURS} hours"),
    ).fetchone() is not None


def claim(conn: sqlite3.Connection, session_id: str, cli_session_id: str | None) -> bool:
    """渡した印を付ける。同時に走ったほかの呼び出しが先に渡していればFalse。commitは呼び出し元が行う。"""
    conn.execute("BEGIN IMMEDIATE")
    if not is_due(conn, session_id, cli_session_id):
        return False
    conn.execute(
        "INSERT OR REPLACE INTO session_handovers (session_id, cli_session_id) VALUES (?, ?)",
        (session_id, cli_session_id or ""),
    )
    return True


def prune(conn: sqlite3.Connection) -> None:
    """渡してから30日を過ぎ、台帳で終わって30日たった（または台帳に無い）窓の行を消す。"""
    limit = f"-{_KEEP_DAYS} days"
    conn.execute(
        "DELETE FROM session_handovers WHERE given_at < datetime('now', ?) AND NOT EXISTS ("
        "SELECT 1 FROM sessions s WHERE s.session_id = session_handovers.session_id "
        "AND (s.ended_at IS NULL OR s.ended_at >= datetime('now', ?)))",
        (limit, limit),
    )


# ---- 中身 ----


def _place(cwd: str) -> str:
    """作業場所の属するリポジトリの本体。リポジトリでなければその場所。

    片付けられたworktreeで動いていた窓も同じリポジトリに数えるよう、残っている上のフォルダから引く。
    """
    path = Path(cwd)
    top = next((p for p in (path, *path.parents) if (p / ".git").exists()), None)
    if top is None:
        return cwd
    # .gitがフォルダなら本体。ファイルならworktreeなので、gitに本体を聞く
    root = top if (top / ".git").is_dir() else resolve_main_repo_root(top, timeout_sec=_GIT_TIMEOUT_SEC)
    return str(root.resolve())


def _recent_works(conn: sqlite3.Connection, session_id: str, cwd: str | None) -> tuple[list[sqlite3.Row], str]:
    """(窓が最後に入った順の作業, 見出し)。場所が分からないときだけ、場所を問わず出す。"""
    if cwd is None:
        row = conn.execute("SELECT cwd FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        cwd = row["cwd"] if row else None
    rows = conn.execute(
        """
        SELECT s.cwd, s.last_checkin_at AS entered_at, a.id, a.title, a.status
          FROM sessions s JOIN activities a ON a.id = s.last_checkin_activity_id
         WHERE s.last_checkin_at IS NOT NULL
         ORDER BY s.last_checkin_at DESC, s.session_id LIMIT ?
        """,
        (_SESSIONS_SCAN,),
    ).fetchall()
    if cwd is None:
        return _first_of_each(rows), "直近の作業（この窓の場所が分からないので、どの場所の作業も含む）"
    here = _place(cwd)
    places: dict[str, str] = {}
    near: list[sqlite3.Row] = []
    for row in rows:
        other = row["cwd"]
        if other is None or (other not in places and len(places) >= _PLACES_MAX):
            continue
        if other not in places:
            places[other] = _place(other)
        if places[other] == here:
            near.append(row)
            if len({r["id"] for r in near}) >= WORKS_MAX:
                break
    return _first_of_each(near), "この場所の直近の作業"


def _first_of_each(rows: list[sqlite3.Row]) -> list[sqlite3.Row]:
    works: dict[int, sqlite3.Row] = {}
    for row in rows:
        works.setdefault(row["id"], row)
    return list(works.values())[:WORKS_MAX]


def _human_decisions(
    conn: sqlite3.Connection, activity_id: int, window: instruction_scope_service.Window
) -> list[str]:
    """人が決めたことの決定を新しい順に。作業に直接つないだもの・作業を止めていた問いの答えを先に、
    足りなければ作業の話題の決定で埋める。取り消し・置き換え済みと、範囲が window（その作業をこの場所で
    続ける窓）に及ばないものは除く。範囲を限った決定には範囲を添える。"""
    rows = conn.execute(
        """
        WITH own(id) AS (
            SELECT target_id FROM relations_view
             WHERE source_type = 'activity' AND source_id = :a AND target_type = 'decision'
            UNION
            SELECT k.promoted_decision_id FROM ask_blocks b JOIN asks k ON k.id = b.ask_id WHERE b.activity_id = :a
        ), topical(id) AS (
            SELECT d.target_id FROM relations_view t
              JOIN relations_view d ON d.source_type = 'topic' AND d.source_id = t.target_id AND d.target_type = 'decision'
             WHERE t.source_type = 'activity' AND t.source_id = :a AND t.target_type = 'topic'
        )
        SELECT d.id, COALESCE(d.title, d.decision) AS title
          FROM decisions d
         WHERE d.retracted_at IS NULL AND (d.id IN (SELECT id FROM own) OR d.id IN (SELECT id FROM topical))
           AND EXISTS (SELECT 1 FROM asks h WHERE h.promoted_decision_id = d.id AND h.decided_by = 'human')
         ORDER BY d.id IN (SELECT id FROM own) DESC, d.id DESC LIMIT 30
        """,
        {"a": activity_id},
    ).fetchall()
    replaced = get_current_heads(conn, [r["id"] for r in rows])
    scopes = instruction_scope_service.rows_of(conn, [r["id"] for r in rows])
    kept = [
        r for r in rows
        if r["id"] not in replaced and instruction_scope_service.covers(scopes.get(r["id"]), window) is not False
    ]
    texts = []
    for r in kept[:DECISIONS_MAX]:
        scope = scopes.get(r["id"])
        limit = f"［{instruction_scope_service.label(conn, scope, window)}］" if scope and scope["scope"] != "all" else ""
        texts.append(f"{_short(r['title'])}{limit} (#{r['id']})")
    return texts


def _ago(stamp: str, now: datetime) -> str:
    minutes = max(0, int((now - datetime.fromisoformat(stamp).replace(tzinfo=UTC)).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes}分前"
    return f"{minutes // 60}時間前" if minutes < 48 * 60 else f"{minutes // 1440}日前"


def _close_titles(titles: list[str]) -> list[str]:
    """ほかの題と紛らわしい題。頭の[作業]などの印は比べない。"""
    bare = [normalize_text(re.sub(r"^(\[[^\]]*\]\s*)+", "", t)) for t in titles]
    return [
        title for i, title in enumerate(titles)
        if any(i != j and SequenceMatcher(None, bare[i], bare[j]).ratio() >= _CLOSE_TITLE_RATIO for j in range(len(bare)))
    ]


def _works_lines(conn: sqlite3.Connection, session_id: str, cwd: str | None) -> list[str]:
    works, heading = _recent_works(conn, session_id, cwd)
    if not works:
        return []
    occupied = {r[1] for r in ask_handover_service.live_session_rows(conn) if r[0] != session_id}
    now = datetime.now(UTC)
    lines = [f"■ {heading}"]
    for w in works:
        opened = _LIVE_WINDOW_MARK if w["id"] in occupied else "開いている窓なし"
        status = _STATUS_LABEL.get(w["status"], w["status"])
        lines.append(f"- (#{w['id']}) {_short(w['title'])}［{status}・{_ago(w['entered_at'], now)}に窓が入った・{opened}］")
        window = instruction_scope_service.Window.of(conn, session_id, activity_id=w["id"], cwd=cwd)
        decided = _human_decisions(conn, w["id"], window)
        if decided:
            lines.append("  人が決めたこと: " + " ／ ".join(decided))
    lines.append("→ 頼みの続きがあれば、一番近い作業にcheck_inして進める")
    if any(_LIVE_WINDOW_MARK in line for line in lines):
        lines.append(f"→ ［{_LIVE_WINDOW_MARK}］の作業は、その窓が続けているかもしれない。書き換える前に確かめる")
    close = _close_titles([_short(w["title"]) for w in works])
    if close:
        titles = "".join(f"「{t}」" for t in close)
        lines.append(f"→ {titles}は題が近い。頼みがどれのことか決められないときだけ、この題を並べて人に聞く")
    return lines


def _ask_line(ask_id: int, question: str, blocks: list[str]) -> str:
    line = f"- (#{ask_id}) {_short(_strip_work_head(_question_line(question)))}"
    if not blocks:
        return line
    more = f" 他{len(blocks) - 1}件" if len(blocks) > 1 else ""
    return f"{line}［止めている作業: {_short(blocks[0])}{more}］"


def _open_ask_lines(conn: sqlite3.Connection) -> list[str]:
    # 人に見せる役が別にいる設定では、check_inの一覧と同じく中身を出さない
    limit = 0 if config.ASK_RECEIVER == "orchestrator" else min(ASKS_MAX, config.ASK_SHOW_LIMIT)
    if limit == 0:
        return []
    found = ask_service.get_asks_with_conn(conn, status="open", kind="ask", limit=limit, order="importance", skip_conflicts=True)
    if not found.get("asks"):
        return []
    rest = found["total_count"] - len(found["asks"])
    lines = ["■ 人の答えを待っている問い（重い順）" + (f"。ほか{rest}件" if rest else "")]
    lines += [_ask_line(a["id_raw"], a["question"], [b["title"] for b in a["blocks"]]) for a in found["asks"]]
    lines.append("→ もう積んである問いなので、同じことを積み直さない。人がここで答えたらresolve_askで残す")
    return lines


def _orphan_lines(conn: sqlite3.Connection, session_id: str) -> list[str]:
    ids = [
        i for i in ask_handover_service.get_orphaned_ask_ids(
            conn, config.ASK_ORPHAN_GRACE_SEC, exclude_session_ids=[session_id]
        )
        if not unattended_pickup.is_being_handled(i)
    ]
    if not ids:
        return []
    rows = conn.execute(
        f"SELECT id, question FROM asks WHERE id IN ({','.join('?' * len(ids))}) ORDER BY answered_at DESC, id DESC LIMIT ?",
        (*ids, ASKS_MAX),
    ).fetchall()
    rest = len(ids) - len(rows)
    lines = ["■ 人が答えたのに、拾う窓が無い問い" + (f"。ほか{rest}件" if rest else "")]
    for row in rows:
        blocks = conn.execute(
            "SELECT a.title FROM ask_blocks b JOIN activities a ON a.id = b.activity_id WHERE b.ask_id = ? ORDER BY a.id",
            (row["id"],),
        ).fetchall()
        lines.append(_ask_line(row["id"], row["question"], [b["title"] for b in blocks]))
    lines.append(
        f"→ 人とやり取りしている窓ならこの窓で引き取る: {ask_handover_service.ORPHAN_STEPS}。"
        "範囲の決まった仕事を任された窓は手を出さない"
    )
    return lines


def build(conn: sqlite3.Connection, session_id: str, cwd: str | None) -> str:
    """窓に見せる文。渡すものが無ければ空。cwdは窓の作業場所で、分からなければ台帳の値を使う。"""
    parts = _works_lines(conn, session_id, cwd)
    # 範囲の決まった仕事を任された窓（無人実行）には、別の問いを拾わせない
    if ask_handover_service.caller_takes_orphans(conn, session_id):
        parts += _open_ask_lines(conn) + _orphan_lines(conn, session_id)
    if not parts:
        return ""
    return "\n".join(["📋 前の窓からの引き継ぎ（この会話で最初の応答にだけ付く。今の頼みと関係の無い行は読み流す）", *parts])
