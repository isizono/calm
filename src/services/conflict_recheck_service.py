"""食い違いの相手を探し切れなかった決定を覚えておき、次に決定が書かれた時に照らし直す。

覚えるのは、相手を探せなかった分（unsearched。埋め込みが作れない・探す途中で失敗した）と、件数の上限で見なかった
作業が残る分（cut）。時刻で回る見回りは持たず、add_decisions の中だけで動く。
"""
from __future__ import annotations

import logging
import sqlite3
import struct

from src.services import warning_service
from src.services.ask_handover_service import live_session_rows
from src.services.breach_service import activity_for_session

logger = logging.getLogger(__name__)

# 1回の add_decisions で照らし直す件数・1件を試す回数・覚えておく日数
BATCH = 3
MAX_TRIES = 5
KEEP_DAYS = 14

FOUND, NONE, UNSEARCHED = "いた", "いなかった", "照らせなかった"
_LATER = {
    "unsearched": "記録の近さでは相手を探せていない。次に決定を書いた時に照らし直す",
    "cut": "近い作業がほかにもあり、上限で見ていない分がある。次に決定を書いた時に照らす",
}


def result_of(
    conn: sqlite3.Connection, decision_id: int, partners: list[str], report: dict, *, writer_session_id: str | None, human_voice: bool
) -> dict:
    """相手探しの結果を3通りで返し、探し切れていなければ照らし直しに覚える。"""
    cause = "unsearched" if report.get("unsearched", True) else "cut" if report.get("cut") else None
    out: dict = {"result": FOUND if partners else UNSEARCHED if cause == "unsearched" else NONE}
    if partners:
        out.update(state="確かめ中", partners=partners)
    if cause:
        out["later"] = _LATER[cause]
        try:
            conn.execute(
                "INSERT OR IGNORE INTO conflict_rechecks (decision_id, cause, writer_session_id, human_voice) VALUES (?, ?, ?, ?)",
                (decision_id, cause, writer_session_id, int(human_voice)),
            )
            conn.commit()
        except sqlite3.Error:  # 添え物。決定の記録は済んでいる
            conn.rollback()
            logger.warning("queueing decision %s for a recheck failed", decision_id, exc_info=True)
            out.pop("later")
    return out


def _embedding(decision_id: int) -> list[float] | None:
    from src.db import execute_query
    from src.services.embedding_service import regenerate_embedding

    def stored() -> list[float] | None:
        rows = execute_query(
            "SELECT v.embedding FROM search_index si JOIN vec_index v ON v.rowid = si.id "
            "WHERE si.source_type = 'decision' AND si.source_id = ?",
            (decision_id,),
        )
        return list(struct.unpack(f"{len(rows[0]['embedding']) // 4}f", rows[0]["embedding"])) if rows else None

    if (found := stored()) is None:
        regenerate_embedding("decision", decision_id)
        found = stored()
    return found


def run(conn: sqlite3.Connection, *, exclude: list[int], caller_session_id: str | None) -> list[dict]:
    """覚えておいた決定を古い順に照らし直し、見つかった分を返す。1件ごとに commit する。

    埋め込みが作れている時にだけ呼ぶ。exclude はいまの呼び出しで書いた決定。
    """
    conn.execute(
        "DELETE FROM conflict_rechecks WHERE tries >= ? OR created_at <= datetime('now', ?) "
        "OR decision_id IN (SELECT id FROM decisions WHERE retracted_at IS NOT NULL) "
        "OR decision_id IN (SELECT ds.target_id FROM decision_supersedes ds JOIN decisions n ON n.id = ds.source_id "
        "WHERE ds.kind = 'replaces' AND n.retracted_at IS NULL)",
        (MAX_TRIES, f"-{KEEP_DAYS} days"),
    )
    conn.commit()
    rows = conn.execute(
        "SELECT r.decision_id, r.writer_session_id, r.human_voice, COALESCE(d.title, d.decision) FROM conflict_rechecks r "
        f"JOIN decisions d ON d.id = r.decision_id WHERE r.decision_id NOT IN ({','.join('?' * len(exclude))}) "
        "ORDER BY r.tries, r.created_at, r.decision_id LIMIT ?",
        (*exclude, BATCH),
    ).fetchall()
    out = []
    for decision_id, writer, human, title in rows:
        conn.execute("UPDATE conflict_rechecks SET tries = tries + 1 WHERE decision_id = ?", (decision_id,))
        conn.commit()
        try:
            found = _recheck(conn, decision_id, writer, bool(human), caller_session_id)
            conn.commit()
        except Exception:  # noqa: BLE001 添え物。残しておけば次の回でまた試す
            conn.rollback()
            logger.warning("rechecking decision %s failed", decision_id, exc_info=True)
            continue
        if found:
            out.append({"decision": title, "result": FOUND, "partners": found})
    return out


def _recheck(
    conn: sqlite3.Connection, decision_id: int, writer: str | None, human_voice: bool, caller: str | None
) -> list[str]:
    embedding = _embedding(decision_id)
    if embedding is None:
        return []
    own = conn.execute(
        "SELECT id, activity_id, session_id, replied_at, verdict FROM warnings WHERE decision_id = ? AND role = 'writer' "
        "AND near_decision_id IS NULL ORDER BY id DESC LIMIT 1",
        (decision_id,),
    ).fetchone()
    writer_activity = own["activity_id"] if own else activity_for_session(conn, writer)
    known = [r[0] for r in conn.execute(
        "SELECT activity_id FROM warnings WHERE decision_id = ? AND role = 'partner' AND activity_id IS NOT NULL", (decision_id,)
    )]
    report: dict = {}
    partners = warning_service.find_partners(
        conn, decision_id, writer_activity, embedding, known=known, report=report, readers=human_voice
    )
    if report["cut"]:
        conn.execute("UPDATE conflict_rechecks SET cause = 'cut' WHERE decision_id = ?", (decision_id,))
    else:
        conn.execute("DELETE FROM conflict_rechecks WHERE decision_id = ?", (decision_id,))
    if not partners:
        return []
    live = {r[0] for r in live_session_rows(conn)}
    waiting = own is not None and own["replied_at"] is None and own["session_id"] in live
    # 人が前の決定を置き換えると書いた分は、書いた窓に聞くことが無い
    if not waiting and not (own is not None and own["verdict"] == "supersede"):
        target = writer if writer in live else caller
        if target is not None:
            conn.execute(
                "INSERT INTO warnings (decision_id, role, activity_id, session_id, human_voice, window_kind, rechecked) "
                "VALUES (?, 'writer', ?, ?, ?, ?, 1)",
                (decision_id, writer_activity, target, int(human_voice), warning_service.window_kind(conn, target)),
            )
    return warning_service.add_partner_rows(
        conn, decision_id, partners, human_voice=human_voice, writer_session_id=writer
    )
