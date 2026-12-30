"""食い違う決定の組を、決着するまで持つ。

警告（warning_service）に「食い違う」か「置き換える」と返った時に、その警告の決定と、返事に添えた相手の決定の
組を1行置く。両方とも人が決めた印のある組は、人の受け箱に問いを1件だけ積み、後からの返事は事情として足す。
それ以外の組は、直す側の作業の窓に、直し終えるまで次の呼び出しで促す。だれが決めたかの印が無い決定は
「分からない」で、Claudeの判断とは扱わない（印を付ける前の決定には人の決定が混じる）。後から書いた側が返した時は、先に書いた
側の作業へ結果を1行届ける。人への問いは受け箱にだけ置き、窓の応答には並べない。

決着したか（どちらかの決定が置き換えか取り下げになった・問いに答えが付いた）は列に持たず、その場で決定と問いから導く。
"""
from __future__ import annotations

import logging
import sqlite3

from src.handling_table import amount
from src.services import (
    instruction_scope_service,
    premise_service,
    warning_service,
)
from src.services.breach_service import activity_for_session
from src.services.near_decision_service import decided_by, may_replace
from src.services.tag_service import get_effective_tags_batch_by_ids

logger = logging.getLogger(__name__)

NEEDS_AGAINST = ("conflict", "supersede")
# ターンの終わりが分からない窓（hookの無いつなぎ方）と、長いターンの途中の窓には、この間隔で促す
NUDGE_SECONDS = amount("conflict_nudge_minutes") * 60
_TITLE = 60
_BODY = 600
_REASON = 300
_STORY_HEAD = "■ それぞれの作業の事情"
_FOR_RECORDER = (
    "（記録する側へ: 答えを決定に残すときは ask の scope に効く範囲を、answers_asks にこの問いを、supersedes に合わせない方の決定を入れる）"
)

_COLUMNS = (
    "p.id, p.earlier_decision_id, p.later_decision_id, p.earlier_activity_id, p.later_activity_id, p.ask_id, "
    "p.aligned_at, p.created_at, p.notice_verdict, p.notice_reason, p.notice_at, p.notice_delivered_at, "
    "p.turn_ended_at, p.nudged_at"
)


def _short(text: str | None, limit: int = _TITLE) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _title(conn: sqlite3.Connection, decision_id: int) -> str:
    return _short(conn.execute("SELECT COALESCE(title, decision) FROM decisions WHERE id = ?", (decision_id,)).fetchone()[0])


def is_human(conn: sqlite3.Connection, decision_id: int) -> bool:
    """人が決めた印（add_decisions の ask の decided_by）のある決定か。印が無ければ False だが、Claudeの判断とは限らない。"""
    return decided_by(conn, decision_id) == "human"


def _replaced_by(conn: sqlite3.Connection, decision_id: int) -> list[int]:
    return [
        r[0] for r in conn.execute(
            "SELECT ds.source_id FROM decision_supersedes ds JOIN decisions n ON n.id = ds.source_id "
            "WHERE ds.target_id = ? AND ds.kind = 'replaces' AND n.retracted_at IS NULL ORDER BY ds.source_id DESC",
            (decision_id,),
        )
    ]


def _retracted(conn: sqlite3.Connection, decision_id: int) -> bool:
    row = conn.execute("SELECT retracted_at FROM decisions WHERE id = ?", (decision_id,)).fetchone()
    return row is None or row[0] is not None


def _gone(conn: sqlite3.Connection, decision_id: int) -> bool:
    return _retracted(conn, decision_id) or bool(_replaced_by(conn, decision_id))


def _ask(conn: sqlite3.Connection, ask_id: int | None) -> sqlite3.Row | None:
    if ask_id is None:
        return None
    return conn.execute(
        "SELECT id, status, answer_body, promoted_decision_id, context FROM asks WHERE id = ?", (ask_id,)
    ).fetchone()


def _both_human(conn: sqlite3.Connection, pair: sqlite3.Row) -> bool:
    return is_human(conn, pair["earlier_decision_id"]) and is_human(conn, pair["later_decision_id"])


# 食い違ったときに譲る順。印の無い決定は人が決めたものかもしれないので、Claudeの判断が先に譲る
_YIELDS = {"claude": 0, None: 1, "human": 2}


def _fixing_side(conn: sqlite3.Connection, pair: sqlite3.Row) -> str | None:
    """決着させる側（"earlier" / "later"）。両方とも人が決めた組は人が決めるので None。"""
    earlier, later = decided_by(conn, pair["earlier_decision_id"]), decided_by(conn, pair["later_decision_id"])
    if earlier == later == "human":
        return None
    return "earlier" if _YIELDS[earlier] < _YIELDS[later] else "later"


def _is_open(conn: sqlite3.Connection, pair: sqlite3.Row) -> bool:
    if pair["aligned_at"] is not None:
        return False
    if _gone(conn, pair["earlier_decision_id"]) or _gone(conn, pair["later_decision_id"]):
        return False
    ask = _ask(conn, pair["ask_id"])
    if ask is not None and ask["status"] in ("answered", "promoted", "dismissed"):
        return False
    return conn.execute(
        "SELECT 1 FROM conflict_replies WHERE pair_id = ? AND verdict = 'conflict'", (pair["id"],)
    ).fetchone() is not None


def _pair(conn: sqlite3.Connection, one: int, other: int) -> sqlite3.Row | None:
    return conn.execute(
        f"SELECT {_COLUMNS} FROM conflict_pairs p WHERE p.earlier_decision_id = ? AND p.later_decision_id = ?",
        (min(one, other), max(one, other)),
    ).fetchone()


# ---- 返事 ----


def check_against(
    conn: sqlite3.Connection, decision_id: int, verdict: str, against: int | None, *, human_voice: bool
) -> list[int]:
    """返事に添えた相手の決定を確かめて返す。食い違い・置き換えなのに無ければ ValueError。

    0 は「相手の前提が決定に残っていない」。置き換えでは、書いた時の supersedes で張った印があればそれを相手にする。
    """
    if against is None:
        if verdict not in NEEDS_AGAINST:
            return []
        if verdict == "supersede" and (replaced := [
            r[0] for r in conn.execute(
                "SELECT target_id FROM decision_supersedes WHERE source_id = ? AND kind = 'replaces' ORDER BY target_id",
                (decision_id,),
            )
        ]):
            return replaced
        raise ValueError(
            "against に、食い違う（置き換える）相手の決定の番号を入れて返す。相手の前提が決定に残っていなければ 0"
        )
    if against == 0:
        return []
    if against == decision_id:
        raise ValueError("against には、この警告の決定ではなく、相手の決定の番号を入れる")
    row = conn.execute("SELECT retracted_at FROM decisions WHERE id = ?", (against,)).fetchone()
    if row is None:
        raise ValueError(f"against の決定 {against} が無い")
    if row[0] is not None:
        raise ValueError(f"against の決定 {against} は取り下げ済み。今の決定を引き直して返す")
    newer = [i for i in _replaced_by(conn, against) if i != decision_id]
    if newer and verdict in NEEDS_AGAINST:
        raise ValueError(
            f"against の決定 {against} はもう決定 {newer[0]}「{_title(conn, newer[0])}」に置き換わっている。"
            "それを読んで返し直す"
        )
    if (
        verdict == "supersede" and decision_id not in _replaced_by(conn, against)
        and not may_replace(conn, decision_id, against, human_voice=human_voice)
    ):
        rewrite = '人が変えると言ったのなら、ask={"decided_by": "human", "scope": "<効く範囲>", ...} を付けて決定を書き直す'
        if is_human(conn, against):
            raise ValueError(
                "相手は人が決めた決定で、この決定には人が決めた印が無いので置き換えられない。"
                f"conflict で返し、この決定を直して合わせる。{rewrite}"
            )
        raise ValueError(
            "相手はだれが決めたかの印が無く、人が決めたものかもしれないので、この返事では置き換えられない。"
            f"conflict で返し、出てくる直し方に従う。{rewrite}"
        )
    return [against]


def record_reply(
    conn: sqlite3.Connection,
    warning_id: int,
    verdict: str,
    reason: str,
    against: list[int],
    session_id: str | None,
    *,
    unrecorded: bool = False,
) -> dict | None:
    """返事を組に書き、問い・結果の1行・置き換えの印に反映する。応答に足す中身を返す（commit は呼び出し元）。

    "_notify" は commit の後に答えを知らせる問いで、応答には出さない。
    unrecorded: 食い違うが、相手の前提が決定に残っていないと返した。
    """
    role, decision_id, activity_id = conn.execute(
        "SELECT role, decision_id, activity_id FROM warnings WHERE id = ?", (warning_id,)
    ).fetchone()
    _forget_changed(conn, warning_id, verdict, against)
    out: dict | None = None
    for other in against:
        got = _record_one(conn, warning_id, role, decision_id, activity_id, other, verdict, reason, session_id)
        out = got or out
    if out is None and unrecorded:
        maybe_human = decided_by(conn, decision_id) != "claude"
        return {"next": (
            f"{'相手' if role == 'writer' else 'この作業'}の前提が決定に残っていないので、食い違いを追えません。"
            + ("前提も人が決めたことなら、add_decisions で人が決めた印を付けて残し、その番号を against に入れて返し直します。"
               "Claudeの判断なら、決まったことに合わせて直します。" if maybe_human
               else "段取りの話なら後から書いた側が直して合わせます。")
            + "人には会話で聞きません"
        )}
    return out


def _forget_changed(conn: sqlite3.Connection, warning_id: int, verdict: str, against: list[int]) -> None:
    """返事を書き直したとき、前の返事で決着させた・開いたものを戻す。"""
    from src.services import relation_service

    rows = conn.execute(
        "SELECT r.pair_id, r.verdict, r.linked, p.earlier_decision_id, p.later_decision_id, w.decision_id AS written "
        "FROM conflict_replies r JOIN conflict_pairs p ON p.id = r.pair_id JOIN warnings w ON w.id = r.warning_id "
        "WHERE r.warning_id = ?",
        (warning_id,),
    ).fetchall()
    for r in rows:
        other = r["earlier_decision_id"] if r["written"] == r["later_decision_id"] else r["later_decision_id"]
        if r["linked"] and not (verdict == "supersede" and other in against):
            relation_service.unsupersede_decisions_with_conn(conn, r["written"], [other])
            forget_settled(conn, r["written"], other)
            conn.execute(
                "UPDATE conflict_replies SET linked = 0 WHERE pair_id = ? AND warning_id = ?", (r["pair_id"], warning_id)
            )
        if verdict == "conflict" or other in against:
            continue  # 食い違う相手がもう1つ見つかっただけなら、前の組は開いたまま残す
        conn.execute(
            "UPDATE conflict_replies SET verdict = ?, replied_at = CURRENT_TIMESTAMP WHERE pair_id = ? AND warning_id = ?",
            (verdict, r["pair_id"], warning_id),
        )
        _align_if_done(conn, r["pair_id"], warning_id)


def forget_settled(conn: sqlite3.Connection, decision_id: int, other: int) -> None:
    """「置き換える」の返事を取り消したとき、その置き換えを答えとして閉じた問いを組から外す（commit は呼び出し元）。

    人が問いに答えたわけではないので、「もう答えている」と返さず、まだ食い違うなら積み直せるようにする。
    """
    conn.execute(
        "UPDATE conflict_pairs SET ask_id = NULL WHERE earlier_decision_id = ? AND later_decision_id = ? AND ask_id IN ("
        "SELECT id FROM asks WHERE status = 'promoted' AND promoted_decision_id = ? AND answer_body LIKE '答えは決定「%')",
        (min(decision_id, other), max(decision_id, other), decision_id),
    )


def _record_one(
    conn: sqlite3.Connection, warning_id: int, role: str, decision_id: int, activity_id: int | None, other: int,
    verdict: str, reason: str, session_id: str | None,
) -> dict | None:
    pair = _pair(conn, decision_id, other)
    if pair is None and verdict not in NEEDS_AGAINST:
        return None
    mine = decision_id if role == "writer" else other
    if pair is None:
        sides = {
            decision_id: activity_id if role == "writer" else _writer_activity(conn, decision_id),
            other: activity_id if role == "partner" else _side_activity(conn, decision_id, other),
        }
        early, late = min(decision_id, other), max(decision_id, other)
        conn.execute(
            "INSERT INTO conflict_pairs (earlier_decision_id, later_decision_id, earlier_activity_id, later_activity_id) "
            "VALUES (?, ?, ?, ?)",
            (early, late, sides[early], sides[late]),
        )
        pair = _pair(conn, decision_id, other)
        assert pair is not None
    earlier_replies = [
        {"from": f"作業「{r[0]}」の窓" if r[0] else "別の窓", "verdict": warning_service._VERDICT_LABEL.get(r[1], r[1]), "reason": r[2]}
        for r in conn.execute(
            "SELECT a.title, r.verdict, r.reason FROM conflict_replies r LEFT JOIN activities a ON a.id = r.activity_id "
            "WHERE r.pair_id = ? AND r.warning_id != ? ORDER BY r.replied_at, r.warning_id",
            (pair["id"], warning_id),
        )
    ]
    linked = 0
    if verdict == "supersede":
        from src.services import relation_service

        linked = relation_service.supersede_decisions_with_conn(conn, decision_id, [other])[0]
    conn.execute(
        "INSERT INTO conflict_replies (pair_id, warning_id, decision_id, activity_id, session_id, verdict, reason, linked) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (pair_id, warning_id) DO UPDATE SET verdict = excluded.verdict, "
        "reason = excluded.reason, session_id = excluded.session_id, linked = MAX(linked, excluded.linked), "
        "replied_at = CURRENT_TIMESTAMP",
        (pair["id"], warning_id, mine, activity_id, session_id, verdict, reason, linked),
    )
    out: dict = {"with": f"決定 {other}「{_title(conn, other)}」"}
    if earlier_replies:
        out["earlier_replies"] = earlier_replies
    if verdict == "conflict":
        conn.execute("UPDATE conflict_pairs SET aligned_at = NULL WHERE id = ?", (pair["id"],))
        if _both_human(conn, pair):
            out.update(_ask_human(conn, pair, warning_id, activity_id, reason, session_id))
        else:
            out["next"] = _how_to_fix(conn, pair, mine)
    elif verdict == "supersede":
        out["next"] = "置き換えの印を張りました。後の窓には新しい決定だけが渡ります"
        if note := instruction_scope_service.replaced_unscoped_note(conn, decision_id, [other]):
            out["supersedes_note"] = note
        out["_notify"] = close_questions(conn, [other])
    else:
        _align_if_done(conn, pair["id"], warning_id)
    if verdict in NEEDS_AGAINST and mine == pair["later_decision_id"]:
        conn.execute(
            "UPDATE conflict_pairs SET notice_verdict = ?, notice_reason = ?, notice_at = CURRENT_TIMESTAMP, "
            "notice_delivered_at = NULL, notice_session_id = NULL "
            "WHERE id = ? AND earlier_activity_id IS NOT NULL AND earlier_activity_id IS NOT later_activity_id "
            "AND notice_verdict IS NOT ?",
            (verdict, reason, pair["id"], verdict),
        )
    return out


def _writer_activity(conn: sqlite3.Connection, decision_id: int) -> int | None:
    row = conn.execute(
        "SELECT activity_id FROM warnings WHERE decision_id = ? AND role = 'writer' AND near_decision_id IS NULL "
        "ORDER BY id LIMIT 1",
        (decision_id,),
    ).fetchone()
    return row[0] if row else None


def _side_activity(conn: sqlite3.Connection, decision_id: int, other: int) -> int | None:
    """相手の決定 other の側の作業。other を書いた窓の作業が分かればそれ、無ければ警告の相手のうち other の話題の作業。"""
    if (written := _writer_activity(conn, other)) is not None:
        return written
    partners = [p["activity_id"] for p in warning_service._partners(conn, decision_id)]
    owners = warning_service._activities_of_decisions(conn, [other])
    return next((a for a in owners if a in partners), None) or (partners[0] if len(partners) == 1 else None)


def _align_if_done(conn: sqlite3.Connection, pair_id: int, warning_id: int) -> None:
    """食い違いではない、と返った。食い違うと返したままの窓がいないか、直す側が返したのなら組を閉じる。"""
    pair = conn.execute(f"SELECT {_COLUMNS} FROM conflict_pairs p WHERE p.id = ?", (pair_id,)).fetchone()
    mine = conn.execute(
        "SELECT decision_id FROM conflict_replies WHERE pair_id = ? AND warning_id = ?", (pair_id, warning_id)
    ).fetchone()[0]
    side = _fixing_side(conn, pair)
    fixed = side is not None and mine == pair[f"{side}_decision_id"]
    left = conn.execute("SELECT 1 FROM conflict_replies WHERE pair_id = ? AND verdict = 'conflict'", (pair_id,)).fetchone()
    if left is not None and not fixed:
        return
    conn.execute("UPDATE conflict_pairs SET aligned_at = CURRENT_TIMESTAMP WHERE id = ?", (pair_id,))
    _withdraw(conn, pair["ask_id"], "食い違うと返した窓が、食い違わないと返し直した")


# ---- 人への問い ----


def _ask_human(
    conn: sqlite3.Connection, pair: sqlite3.Row, warning_id: int, activity_id: int | None, reason: str, session_id: str | None
) -> dict:
    """人どうしの組の問いを受け箱に1件だけ積む。積んであれば事情を足し、答えが出ていれば答えを返す。"""
    from src.services import ask_service

    ask = _ask(conn, pair["ask_id"])
    if ask is not None and ask["status"] in ("answered", "promoted", "dismissed"):
        out = {"ask_id": ask["id"], "state": "answered", "answer": ask["answer_body"]}
        if ask["promoted_decision_id"]:
            out["decision"] = f"決定 {ask['promoted_decision_id']}「{_title(conn, ask['promoted_decision_id'])}」"
        return {"ask": out, "next": "人はもう答えています。聞き直さず、答えに合わせて自分の側を直します"}

    titles = {k: _title(conn, pair[f"{k}_decision_id"]) for k in ("earlier", "later")}
    question = f"前に決めた「{titles['earlier']}」と、後で決めた「{titles['later']}」が食い違っています。どちらに合わせますか？"
    choices = ["後で決めた方に合わせる", "前に決めた方に合わせる", "両方を生かす（分け方を書く）"]
    title = conn.execute("SELECT title FROM activities WHERE id = ?", (activity_id,)).fetchone() if activity_id else None
    story = f"- {f'作業「{_short(title[0])}」' if title else '別の窓'}: {_short(reason, _REASON)}"
    context = ask["context"] if ask is not None else _background(conn, pair)
    for told in [*(_seen_otherwise(conn, warning_id) if ask is None else []), story]:
        context = _add_story(context, told, ask_service.CONTEXT_MAX_LEN)
    tags = list(dict.fromkeys(
        t for ts in get_effective_tags_batch_by_ids(
            conn, "decision", [pair["later_decision_id"], pair["earlier_decision_id"]]
        ).values() for t in ts
    ))
    blocks = [r[0] for r in conn.execute(
        "SELECT id FROM activities WHERE id IN (?, ?, ?) AND status != 'completed'",
        (activity_id, pair["earlier_activity_id"], pair["later_activity_id"]),
    )]

    conn.execute("SAVEPOINT conflict_ask")
    try:
        if ask is not None and ask["status"] == "withdrawn":
            if "error" in (back := ask_service.reopen_ask_with_conn(conn, ask["id"], session_id=session_id)):
                raise ValueError(back["error"]["message"])
        filed = ask_service.add_ask_with_conn(
            conn, question, blocks, tags, context=context, choices=choices, session_id=session_id,
        )
        if "error" in filed:
            raise ValueError(filed["error"]["message"])
        conn.execute("UPDATE conflict_pairs SET ask_id = ? WHERE id = ?", (filed["id"], pair["id"]))
        conn.execute(
            "INSERT OR IGNORE INTO ask_tags (ask_id, tag_id) SELECT ?, id FROM tags WHERE "
            f"CASE WHEN namespace = '' THEN name ELSE namespace || ':' || name END IN ({','.join('?' * len(tags))})",
            (filed["id"], *tags),
        )
        conn.execute("RELEASE conflict_ask")
    except Exception as e:  # noqa: BLE001 返事は残す。積めなかったことは応答と次の促しで伝える
        conn.execute("ROLLBACK TO conflict_ask")
        conn.execute("RELEASE conflict_ask")
        logger.warning("filing a conflict question failed", exc_info=True)
        return {"ask": {"state": "not_filed", "why": str(e)}, "next": "問いを受け箱に積めませんでした。同じ返事をもう一度書くと積み直します"}
    added = ask is not None
    return {
        "ask": {"ask_id": filed["id"], "state": "added" if added else "filed"},
        "next": (
            f"人への問いは受け箱に1件{'あり、この作業の事情を足しました' if added else '積みました'}。会話では聞かず、"
            "決まるまで食い違う所の書き換えを進めません"
        ),
    }


def _seen_otherwise(conn: sqlite3.Connection, warning_id: int) -> list[str]:
    """同じ決定の警告に、先に別の見方（両立する等）を返していた窓の言い分。人が両方の見方を読めるように添える。"""
    decision_id = conn.execute("SELECT decision_id FROM warnings WHERE id = ?", (warning_id,)).fetchone()[0]
    return [
        f"- {r['from']}は「{r['verdict']}」と見ている: {_short(r['reason'], _REASON)}"
        for r in warning_service._replies(conn, decision_id, exclude_id=warning_id) if r["verdict"] != "食い違う"
    ]


def _background(conn: sqlite3.Connection, pair: sqlite3.Row) -> str:
    parts = []
    for label, key in (("前に決めたこと", "earlier_decision_id"), ("後で決めたこと", "later_decision_id")):
        text, reason, at = conn.execute("SELECT decision, reason, created_at FROM decisions WHERE id = ?", (pair[key],)).fetchone()
        parts.append(f"■ {label}（{warning_service._local_time(at)}）\n{_short(text, _BODY)}\n理由: {_short(reason, _REASON)}")
    return "\n\n".join([*parts, _STORY_HEAD])


def _add_story(context: str, story: str, limit: int) -> str:
    body = context.removesuffix(_FOR_RECORDER).rstrip()
    if story not in body.splitlines():
        body = f"{body}\n{story}"
    full = f"{body}\n\n{_FOR_RECORDER}"
    return full if len(full) <= limit else context


def _withdraw(conn: sqlite3.Connection, ask_id: int | None, reason: str) -> None:
    from src.services import ask_service

    ask = _ask(conn, ask_id)
    if ask is not None and ask["status"] == "open":
        ask_service.withdraw_ask_with_conn(conn, ask["id"], reason, obsolete=True)


def embed_question(ask_id: int) -> None:
    """積んだ問いを意味でも引けるようにする（commit の後に呼ぶ。失敗しても問いは残る）。"""
    import contextlib

    from src.db import get_connection
    from src.services import ask_service

    with contextlib.suppress(Exception), contextlib.closing(get_connection()) as conn:
        ask_service.add_judgment_embeddings(conn, [ask_id])


def question_lines(conn: sqlite3.Connection, decision_id: int) -> list[str]:
    """この決定との食い違いで、もう積んだ問いと出た答え。返事待ちの文に添え、窓が会話で聞き直さないようにする。"""
    lines = []
    for r in conn.execute(
        "SELECT k.status, k.answer_body, COALESCE(d.title, d.decision) FROM conflict_pairs p JOIN asks k ON k.id = p.ask_id "
        "JOIN decisions d ON d.id = CASE WHEN p.earlier_decision_id = ? THEN p.later_decision_id ELSE p.earlier_decision_id END "
        "WHERE ? IN (p.earlier_decision_id, p.later_decision_id) AND k.status != 'withdrawn' ORDER BY k.id",
        (decision_id, decision_id),
    ):
        if r[0] == "open":
            lines.append(f"「{_short(r[2])}」との食い違いは、もう人の受け箱に1件ある。聞き直さず、この作業の事情を返事に書けば足される")
        else:
            lines.append(f"「{_short(r[2])}」との食い違いに、人はもう答えている: {_short(r[1], _REASON)}")
    return lines


def close_questions(conn: sqlite3.Connection, decision_ids: list[int]) -> list[int]:
    """決定が置き換え・取り下げになった組の、開いた問いを片づける。答えを知らせるべき問いの番号を返す（commit は呼び出し元）。

    人の決定で置き換わったなら、その決定を答えとして閉じる。人の印の無い決定で置き換わっただけなら、人の問いは残す。
    """
    from src.services import ask_service

    marks = ",".join("?" * len(decision_ids))
    notify = []
    for pair_id, ask_id, early, late in conn.execute(
        "SELECT p.id, p.ask_id, p.earlier_decision_id, p.later_decision_id FROM conflict_pairs p JOIN asks k ON k.id = p.ask_id "
        f"WHERE (p.earlier_decision_id IN ({marks}) OR p.later_decision_id IN ({marks})) "
        "AND (k.status = 'open' OR (k.status = 'answered' AND k.triage IS NULL))",
        (*decision_ids, *decision_ids),
    ).fetchall():
        conn.execute("SAVEPOINT conflict_close")
        try:
            settler = next((s for d in (late, early) for s in _replaced_by(conn, d) if is_human(conn, s)), None)
            if settler is not None:
                done = ask_service.settle_by_record_with_conn(conn, ask_id, "decision", settler, decided_by="human")
                if "error" in done:
                    raise ValueError(done["error"]["message"])
                if done["_notify_wanted"]:
                    notify.append(ask_id)
            elif _retracted(conn, early) or _retracted(conn, late):
                _withdraw(conn, ask_id, "食い違っていた決定の片方が取り下げられた")
        except Exception:  # noqa: BLE001 添え物。決定の書き込みを巻き添えにしない
            conn.execute("ROLLBACK TO conflict_close")
            logger.warning("closing the question of conflict pair %s failed", pair_id, exc_info=True)
        finally:
            conn.execute("RELEASE conflict_close")
    return notify


def leftover_note(conn: sqlite3.Connection, decision_id: int) -> str | None:
    """食い違いの問いに答えた決定なのに、合わせない方の決定がまだ有効なら、置き換えの印を頼む文。"""
    for r in conn.execute(
        "SELECT p.earlier_decision_id, p.later_decision_id FROM conflict_pairs p JOIN asks k ON k.id = p.ask_id "
        "WHERE k.promoted_decision_id = ?",
        (decision_id,),
    ).fetchall():
        pair = [d for d in r if d != decision_id]
        if pair and not any(_gone(conn, d) for d in pair):
            # 答えの範囲の外にも効く決定は置き換えられず、並べて残す
            pair = [d for d in pair if instruction_scope_service.supersede_refusal(conn, decision_id, d) is None]
            if not pair:
                continue
            names = "、".join(f"決定 {d}「{_title(conn, d)}」" for d in pair)
            return (
                f"食い違っていた{names}がまだ有効です。合わせない方を "
                f'add_relation("decision", {decision_id}, [{{"type": "decision", "ids": [<番号>]}}], relation_type="supersedes") '
                "で置き換えます（両方を生かす答えならそのまま）"
            )
    return None


# ---- 窓に届ける行 ----


def _how_to_fix(conn: sqlite3.Connection, pair: sqlite3.Row, mine: int) -> str:
    side = _fixing_side(conn, pair)
    fixing = pair[f"{side}_decision_id"]
    other = pair["later_decision_id"] if side == "earlier" else pair["earlier_decision_id"]
    if fixing != mine:
        return f"直すのは決定 {fixing}「{_title(conn, fixing)}」の側です。その作業の窓に促しが届きます。この窓からは人に聞きません"
    if decided_by(conn, fixing) is None:
        return (
            f"決定 {fixing}「{_title(conn, fixing)}」は決定 {other}「{_title(conn, other)}」と食い違いますが、"
            "だれが決めたかの印が無く、人が決めたものかもしれません。get_by_ids で理由を読み、Claudeが決めたと分かったときだけ、"
            f"直した決定を add_decisions で supersedes=[{fixing}] を付けて書きます。人が決めたか分からなければ、無効にせず "
            "add_ask でどちらに合わせるかを人に1つ聞き、答えを人が決めた印を付けて残します"
        )
    text = (
        f"決定 {fixing}「{_title(conn, fixing)}」を直して、決定 {other}「{_title(conn, other)}」に合わせます。"
        f"直した決定を add_decisions で supersedes=[{fixing}] を付けて書くか、要らなくなったなら retract で取り下げます"
    )
    if decided_by(conn, other) == "claude":
        text += "。どちらもClaudeの判断なので段取りの話は聞かずに決め、進む方向や本人の望みに関わる話だけ add_ask で人に1つ聞きます"
    return text


def _notice_line(conn: sqlite3.Connection, pair: sqlite3.Row) -> str:
    early, late = _title(conn, pair["earlier_decision_id"]), _title(conn, pair["later_decision_id"])
    early_by = decided_by(conn, pair["earlier_decision_id"])
    head = f"📌 [食い違いの確かめの結果] 後から決めた「{late}」の窓が、この作業の決定「{early}」"
    if pair["notice_verdict"] == "supersede":
        body = f"{head}を「置き換える」と返しました（{_short(pair['notice_reason'], _REASON)}）。今の決定は「{late}」です"
    else:
        body = f"{head}と「食い違う」と返しました（{_short(pair['notice_reason'], _REASON)}）。" + {
            None: "人が決めることなので、ここでは聞きません",
            "later": "直すのは後から書いた側です",
            "earlier": f"「{early}」はClaudeの判断なので、この作業の側を合わせます" if early_by == "claude"
            else f"「{early}」にはだれが決めたかの印が無いので、人が決めたものかをこの作業の側で確かめます",
        }[_fixing_side(conn, pair)]
    return f"{body}（読む: get_by_ids で決定 {pair['later_decision_id']}）。返事は要りません。"


def _own_warning(conn: sqlite3.Connection, pair: sqlite3.Row, session_id: str, activity_id: int | None) -> tuple[int, int] | None:
    """この窓が返せる、この組の警告と、返す時の against。"""
    for did, other in (
        (pair["later_decision_id"], pair["earlier_decision_id"]), (pair["earlier_decision_id"], pair["later_decision_id"])
    ):
        row = conn.execute(
            "SELECT id FROM warnings WHERE decision_id = ? AND near_decision_id IS NULL AND human_words IS NULL AND ((role = 'writer' AND session_id = ?) "
            "OR (role = 'partner' AND human_voice = 1 AND activity_id = ?)) ORDER BY id DESC LIMIT 1",
            (did, session_id, activity_id),
        ).fetchone()
        if row:
            return row[0], other
    return None


def _nudge_line(conn: sqlite3.Connection, pair: sqlite3.Row, session_id: str, activity_id: int | None) -> str:
    own = _own_warning(conn, pair, session_id, activity_id)
    back = (
        f'。食い違わないと分かったなら reply_warning(warning_id={own[0]}, verdict="compatible", reason="<1文>", against={own[1]})'
        if own else ""
    )
    side = _fixing_side(conn, pair)
    if side is None:
        text = (
            f"「{_title(conn, pair['earlier_decision_id'])}」と「{_title(conn, pair['later_decision_id'])}」は食い違うと返ったままで、"
            "人への問いが受け箱にありません。まだ食い違うなら conflict で返し直すと積まれます"
        )
    else:
        text = f"食い違うと返ったまま、まだ直していません。{_how_to_fix(conn, pair, pair[f'{side}_decision_id'])}"
    return f"↪️ [食い違いの決着待ち] {text}{back}。"


def _nudge_target(conn: sqlite3.Connection, pair: sqlite3.Row, session_id: str, activity_id: int | None) -> bool:
    """この窓が、組を決着させる側か。"""
    side = _fixing_side(conn, pair)
    if side is None:
        ask = _ask(conn, pair["ask_id"])
        if ask is not None and ask["status"] == "open":
            return False  # 人の番
        return conn.execute(
            "SELECT 1 FROM conflict_replies WHERE pair_id = ? AND verdict = 'conflict' AND session_id = ?", (pair["id"], session_id)
        ).fetchone() is not None
    owner = pair[f"{side}_activity_id"]
    if owner is not None:
        if owner != activity_id:
            return False
    elif conn.execute(
        "SELECT 1 FROM conflict_replies WHERE pair_id = ? AND decision_id = ? AND session_id = ?",
        (pair["id"], pair[f"{side}_decision_id"], session_id),
    ).fetchone() is None:
        return False
    # 直す代わりに人に聞いているなら、答えを待つ
    return conn.execute(
        "SELECT 1 FROM asks k JOIN ask_blocks b ON b.ask_id = k.id WHERE k.status = 'open' AND b.activity_id = ? "
        "AND k.first_seen_at >= ?",
        (activity_id, pair["created_at"]),
    ).fetchone() is None


def _pairs_of(conn: sqlite3.Connection, session_id: str, activity_id: int | None) -> list[sqlite3.Row]:
    return conn.execute(
        f"SELECT {_COLUMNS} FROM conflict_pairs p WHERE p.id IN ("
        "SELECT id FROM conflict_pairs WHERE earlier_activity_id = ? UNION SELECT id FROM conflict_pairs WHERE later_activity_id = ? "
        "UNION SELECT pair_id FROM conflict_replies WHERE session_id = ?) "
        "AND (p.aligned_at IS NULL OR (p.notice_at IS NOT NULL AND p.notice_delivered_at IS NULL)) ORDER BY p.id",
        (activity_id, activity_id, session_id),
    ).fetchall()


def take_lines(conn: sqlite3.Connection, session_id: str) -> list[str]:
    """この窓の応答の先頭に置く行（相手の結果と、直していない分の促し）を取り、見せた印を付ける（commit は呼び出し元）。"""
    activity_id = activity_for_session(conn, session_id)
    lines = []
    for pair in _pairs_of(conn, session_id, activity_id):
        if pair["notice_at"] is not None and pair["notice_delivered_at"] is None and activity_id == pair["earlier_activity_id"]:
            conn.execute(
                "UPDATE conflict_pairs SET notice_delivered_at = CURRENT_TIMESTAMP, notice_session_id = ? WHERE id = ?",
                (session_id, pair["id"]),
            )
            # 届く前に決定が置き換わったか、返事が変わっていれば、古い結果は見せない
            if pair["notice_verdict"] == "supersede":
                # 読んだ決定の変化として、もうこの窓に知らせた置き換えは重ねない
                shown = premise_service.knows_replacement(session_id, pair["earlier_decision_id"], pair["later_decision_id"])
            else:
                shown = not _is_open(conn, pair)
            if not shown:
                lines.append(_notice_line(conn, pair))
            continue
        due = conn.execute(
            "SELECT ? IS NOT NULL OR COALESCE(?, ?) <= datetime('now', ?)",
            (pair["turn_ended_at"], pair["nudged_at"], pair["created_at"], f"-{NUDGE_SECONDS} seconds"),
        ).fetchone()[0]
        if due and _is_open(conn, pair) and _nudge_target(conn, pair, session_id, activity_id):
            conn.execute(
                "UPDATE conflict_pairs SET nudged_at = CURRENT_TIMESTAMP, nudged_session_id = ?, turn_ended_at = NULL WHERE id = ?",
                (session_id, pair["id"]),
            )
            lines.append(_nudge_line(conn, pair, session_id, activity_id))
    return lines


def mark_turn_end(conn: sqlite3.Connection, session_ids: list[str]) -> None:
    """ターンを終えた窓が直す側なのに決着していない組に印を付ける。次の呼び出しで促す（commit は呼び出し元）。"""
    for sid in session_ids:
        activity_id = activity_for_session(conn, sid)
        for pair in _pairs_of(conn, sid, activity_id):
            if pair["turn_ended_at"] is None and _is_open(conn, pair) and _nudge_target(conn, pair, sid, activity_id):
                conn.execute("UPDATE conflict_pairs SET turn_ended_at = CURRENT_TIMESTAMP WHERE id = ?", (pair["id"],))
