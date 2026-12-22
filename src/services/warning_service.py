"""食い違いの警告と返事の欄。

決定Xが書かれたら、Xと食い違うかもしれない作業（相手）を探す。相手がいれば、書いた窓に
返事の欄（role='writer'）を置く。Xに人の声の印があれば、相手の作業ごとにも返事の欄
（role='partner'）を置き、相手の窓の次の呼び出しで届ける。食い違うかの判定と決着は
窓に任せ、ここは相手を探す・届ける・返事を受ける・返らなかった警告を数えるだけを持つ。
"""
from __future__ import annotations

import re
import sqlite3

from src import config
from src.services import signal_service
from src.services.ask_handover_service import _live_session_rows, get_line_activity_ids
from src.services.breach_service import activity_for_session

VERDICTS = ("conflict", "compatible", "unverifiable", "supersede")
OUTSIDE_LINE_LIMIT = 3
UNANSWERED_KIND = "custom:unanswered_warning"
_ASKED_TEXT_LIMIT = 2000

_CAUSE_LABEL = {
    "received_no_reply": "受けたのに返さなかった",
    "ended_before_delivery": "届く前にターンを終えた",
    "writer_no_reply": "書いた窓が返さなかった",
    "window_closed": "返さないまま窓が閉じた",
    "asked_unrelated": "人に問うたが警告と関係ない頼み",
}

_VERDICT_LABEL = {
    "conflict": "食い違う",
    "compatible": "両立する",
    "unverifiable": "確かめられない",
    "supersede": "置き換える",
}

_HOW_TO_SETTLE = (
    "決め方: conflict（両方が同時には成り立たない）のとき、両方とも人が決めたことなら人に1つだけ聞く"
    "（ほかの窓が先に聞いていれば、その問いに自分の側の事情を足す）。片方がClaudeの判断だけなら、"
    "Claudeの側を直して合わせ、人には聞かない。人が前の決定をやめると言っているなら、書いた窓は "
    "supersede と返し、人には聞かない。compatible（関係ない場合も含む）なら人に何も聞かずに続ける。"
    "unverifiable なら足りない物を reason に書く。人に聞くのは裏が取れた食い違いだけで、聞くときも先に reply_warning で返事を書いてから聞く"
)


def _open_activities(conn: sqlite3.Connection, ids: list[int]) -> list[int]:
    if not ids:
        return []
    rows = conn.execute(
        f"SELECT id FROM activities WHERE id IN ({','.join('?' * len(ids))}) AND status IN ('pending', 'in_progress')",
        ids,
    ).fetchall()
    found = {int(r[0]) for r in rows}
    return [i for i in ids if i in found]


def _activities_of_decisions(conn: sqlite3.Connection, decision_ids: list[int]) -> list[int]:
    """決定の属するトピックに結ばれた作業（決定の順に並べ、重複なし）。"""
    out: list[int] = []
    for did in decision_ids:
        rows = conn.execute(
            """
            SELECT rv.source_id FROM relations r
            JOIN relations_view rv ON rv.source_type = 'activity' AND rv.target_type = 'topic'
                                  AND rv.target_id = r.target_id
            WHERE r.source_type = 'decision' AND r.source_id = ?
              AND r.target_type = 'topic' AND r.relation_type = 'belongs_to'
            ORDER BY rv.source_id DESC
            """,
            (did,),
        ).fetchall()
        out.extend(int(r[0]) for r in rows if int(r[0]) not in out)
    return out


def find_partners(
    conn: sqlite3.Connection,
    decision_id: int,
    writer_activity_id: int | None,
    embedding: list[float] | None,
    supersedes: list[int] | None = None,
) -> list[int]:
    """Xと食い違うかもしれない、終わっていない作業（書いた窓の作業は除く）。

    同じ線の作業 ∪ Xが置き換える決定の作業 ∪ 線の外で記録がXに近い作業（3件まで）。
    """
    exclude = {writer_activity_id} if writer_activity_id else set()
    partners: list[int] = []

    def take(ids: list[int], limit: int | None = None) -> None:
        n = 0
        for aid in _open_activities(conn, [i for i in ids if i not in exclude and i not in partners]):
            if limit is not None and n >= limit:
                return
            partners.append(aid)
            n += 1

    if writer_activity_id:
        take(get_line_activity_ids(conn, writer_activity_id))
    take(_activities_of_decisions(conn, supersedes or []))
    if embedding is not None:
        from src.services.search_service import find_related_records

        near = [
            r for r in find_related_records(embedding, ["activity", "decision"], {("decision", decision_id)}, limit=10)
            if 1.0 - r["distance"] >= config.RELATED_RECORDS_SIMILARITY_THRESHOLD
        ]
        ordered: list[int] = []
        for r in near:
            ids = [r["id"]] if r["type"] == "activity" else _activities_of_decisions(conn, [r["id"]])
            ordered.extend(i for i in ids if i not in ordered)
        take(ordered, OUTSIDE_LINE_LIMIT)
    return partners


def open_for_decision(
    conn: sqlite3.Connection,
    decision_id: int,
    *,
    embedding: list[float] | None,
    human_voice: bool,
    writer_session_id: str | None,
    supersedes: list[int] | None = None,
) -> list[str]:
    """Xの相手を探して返事の欄を置く。相手の作業の題を返す（相手がいなければ空で、何も置かない）。"""
    writer_activity = activity_for_session(conn, writer_session_id)
    partners = find_partners(conn, decision_id, writer_activity, embedding, supersedes)
    if not partners:
        return []
    if human_voice and supersedes:
        # 人が前の決定を置き換えると書いた窓自身が言っている。書いた窓の返事は「置き換える」
        conn.execute(
            "INSERT INTO warnings (decision_id, role, activity_id, session_id, human_voice, verdict, reason, "
            "replied_at, replied_session_id) VALUES (?, 'writer', ?, ?, 1, 'supersede', ?, CURRENT_TIMESTAMP, ?)",
            (decision_id, writer_activity, writer_session_id, "人が前の決定を置き換えた", writer_session_id),
        )
    else:
        conn.execute(
            "INSERT INTO warnings (decision_id, role, activity_id, session_id, human_voice) VALUES (?, 'writer', ?, ?, ?)",
            (decision_id, writer_activity, writer_session_id, int(human_voice)),
        )
    # 相手の欄は人の声の決定でだけ相手に届け、数える。印の無い決定では書いた窓に相手を見せるためだけに置く
    live = {r[1] for r in _live_session_rows(conn) if r[0] != writer_session_id}
    for aid in partners:
        nobody = human_voice and aid not in live
        conn.execute(
            "INSERT INTO warnings (decision_id, role, activity_id, human_voice, missed_at, missed_cause) "
            "VALUES (?, 'partner', ?, ?, CASE WHEN ? THEN CURRENT_TIMESTAMP END, CASE WHEN ? THEN 'no_live_window' END)",
            (decision_id, aid, int(human_voice), nobody, nobody),
        )
    rows = conn.execute(
        f"SELECT title FROM activities WHERE id IN ({','.join('?' * len(partners))})", partners
    ).fetchall()
    return [r[0] for r in rows]


def pending_for_session(conn: sqlite3.Connection, session_id: str | None) -> list[dict]:
    """この窓が返事を書くべき警告（check_in先の作業に宛てたものと、自分が書いた決定のもの）。"""
    if not session_id:
        return []
    activity_id = activity_for_session(conn, session_id)
    rows = conn.execute(
        """
        SELECT w.id, w.role, w.decision_id, w.activity_id, w.delivered_at,
               COALESCE(d.title, d.decision) AS decision_title, a.title AS activity_title,
               w.human_words, w.created_at, a.status,
               (SELECT a2.title FROM sessions s2 JOIN activities a2 ON a2.id = s2.last_checkin_activity_id
                WHERE s2.session_id = w.session_id) AS sender_activity_title
        FROM warnings w
        JOIN decisions d ON d.id = w.decision_id
        LEFT JOIN activities a ON a.id = w.activity_id
        WHERE w.replied_at IS NULL AND d.retracted_at IS NULL
          AND ((w.role = 'partner' AND w.human_voice = 1 AND w.activity_id = ?
                AND (w.session_id IS NULL OR w.session_id != ?))
               OR (w.role = 'writer' AND w.session_id = ?))
        ORDER BY w.id
        """,
        (activity_id, session_id, session_id),
    ).fetchall()
    out = []
    for r in rows:
        item = {
            "warning_id": r[0], "role": r[1], "decision_id": r[2], "activity_id": r[3],
            "delivered": r[4] is not None, "decision_title": r[5], "activity_title": r[6],
        }
        if r[7] is not None:
            item.update(human_words=r[7], said_at=r[8], activity_status=r[9], sender_activity_title=r[10])
        if r[1] == "writer":
            item["partners"] = [
                {"activity_id": p[0], "title": p[1]}
                for p in conn.execute(
                    "SELECT a.id, a.title FROM warnings w JOIN activities a ON a.id = w.activity_id "
                    "WHERE w.decision_id = ? AND w.role = 'partner' ORDER BY w.id",
                    (r[2],),
                ).fetchall()
            ]
        item["replies"] = _replies(conn, r[2], exclude_id=r[0])
        out.append(item)
    # 宛先の作業が決まらない止める指示（窓に宛てた行）。返事は求めないので、届くまでの1回だけ
    for r in conn.execute(
        """
        SELECT n.id, n.decision_id, COALESCE(d.title, d.decision), n.human_words, n.created_at,
               (SELECT a2.title FROM sessions s2 JOIN activities a2 ON a2.id = s2.last_checkin_activity_id
                WHERE s2.session_id = n.from_session_id)
        FROM stop_notices n JOIN decisions d ON d.id = n.decision_id
        WHERE n.to_session_id = ? AND n.delivered_at IS NULL AND d.retracted_at IS NULL
        ORDER BY n.id
        """,
        (session_id,),
    ):
        out.append({
            "notice_id": r[0], "decision_id": r[1], "decision_title": r[2], "human_words": r[3], "said_at": r[4],
            "sender_activity_title": r[5], "unaddressed": True, "delivered": False,
        })
    return out


def _replies(conn: sqlite3.Connection, decision_id: int, exclude_id: int | None = None) -> list[dict]:
    rows = conn.execute(
        "SELECT w.id, w.role, w.verdict, w.reason, a.title FROM warnings w LEFT JOIN activities a ON a.id = w.activity_id "
        "WHERE w.decision_id = ? AND w.replied_at IS NOT NULL ORDER BY w.replied_at",
        (decision_id,),
    ).fetchall()
    return [
        {"from": "書いた窓" if r[1] == "writer" else f"作業「{r[4]}」の窓", "verdict": _VERDICT_LABEL[r[2]], "reason": r[3]}
        for r in rows if r[0] != exclude_id
    ]


_STATUS_LABEL = {
    "pending": "中断", "snoozed": "寝かせる", "shelved": "棚上げ", "completed": "完了", "in_progress": "進行中",
}


def _local_time(ts: str | None) -> str:
    """DBの時刻（UTC）を手元の時刻の 'MM/DD HH:MM' にする。読めなければそのまま。"""
    from datetime import UTC, datetime

    try:
        return datetime.fromisoformat(str(ts)).replace(tzinfo=UTC).astimezone().strftime("%m/%d %H:%M")
    except (TypeError, ValueError):
        return str(ts)


def render_stop(it: dict) -> str:
    """止める指示の行1件の文。誰が・いつ・どの窓で言ったか、すること・しないことを分けて書く。"""
    where = f"作業「{it['sender_activity_title']}」の窓" if it.get("sender_activity_title") else "別の窓"
    status = _STATUS_LABEL.get(it.get("activity_status") or "", it.get("activity_status") or "?")
    return "\n".join([
        f"⛔ [人の指示] 人が{_local_time(it.get('said_at'))}に{where}で、あなたが入っている作業「{it['activity_title']}」について言いました:",
        f"「{it['human_words']}」",
        f"これはあなたの窓が書いた物ではなく、人の言葉です。その窓はこの作業を「{status}」にしました"
        f"（決定「{it['decision_title']}」）。",
        "すること: 次の書き換えをせずに作業を止め、人の指示で止めたことを人に言う。",
        "しないこと: 作った物・変えた物を消すか戻すかを自分で決めない。人の言葉に書いてあればそれに従い、無ければ人に聞く。",
        f'受けたら reply_warning(warning_id={it["warning_id"]}, verdict="conflict", reason="<止めたことを1文>") で返事を書く'
        "（読み込まれていなければ ToolSearch で読み込む）。",
    ])


def render_unaddressed(it: dict) -> str:
    """宛先の作業が決まらない止める指示1件の文。当たるかは受けた窓が確かめ、当たらなければ続けてよい。"""
    where = f"作業「{it['sender_activity_title']}」の窓" if it.get("sender_activity_title") else "同じ場所で動く別の窓"
    return "\n".join([
        f"⛔ [人の指示] 人が{_local_time(it.get('said_at'))}に{where}で言いました:",
        f"「{it['human_words']}」",
        "これはあなたの窓が書いた物ではなく、人の言葉です（決定"
        f"「{it['decision_title']}」）。言った窓は止める作業を決めていないので、あなたの仕事に宛てたものかは決まっていません。",
        "すること: 今の仕事がこの言葉に当たるか確かめる。当たれば次の書き換えをせずに止め、人の指示で止めたことを人に言う。"
        "当たらなければ、そのまま続けてよい。",
        "しないこと: 作った物・変えた物を消すか戻すかを自分で決めない。人の言葉に書いてあればそれに従い、無ければ人に聞く。",
    ])


def render(items: list[dict]) -> str:
    """応答の先頭に置く返事待ちの文。止める指示の行は先に別の形で出す。"""
    stops = [it for it in items if it.get("human_words") is not None]
    items = [it for it in items if it.get("human_words") is None]
    blocks = [render_unaddressed(it) if it.get("unaddressed") else render_stop(it) for it in stops]
    if not items:
        return "\n".join(blocks)
    lines = [f"⚠️ [確かめ中の決定] 返事待ちの警告が{len(items)}件あります。読んで確かめ、1件ずつ reply_warning で返事を書いてください。"]
    for it in items:
        read_x = f'get_by_ids(items=[{{"type": "decision", "id": {it["decision_id"]}}}])'
        if it["role"] == "writer":
            targets = "、".join(
                f'「{p["title"]}」（読む: get_by_ids(items=[{{"type": "activity", "id": {p["activity_id"]}}}]) と '
                f'get_decisions(entity_type="activity", entity_id={p["activity_id"]})）'
                for p in it["partners"]
            )
            lines.append(
                f'- 警告{it["warning_id"]}: あなたが書いた決定「{it["decision_title"]}」と食い違うかもしれない作業があります: {targets}。'
                "相手の決定と理由を読み、両方が同時に成り立つかを確かめます"
            )
            verdicts = "conflict | compatible | unverifiable | supersede"
        else:
            lines.append(
                f'- 警告{it["warning_id"]}: 人が決めた決定「{it["decision_title"]}」（読む: {read_x}）が、'
                f'この作業「{it["activity_title"]}」の前提と食い違うかもしれません。自分の作業の前提と照らします'
            )
            verdicts = "conflict | compatible | unverifiable"
        for rep in it.get("replies", []):
            lines.append(f'  ほかの窓の返事: {rep["from"]}は「{rep["verdict"]}」（{rep["reason"]}）')
        lines.append(f'  返事: reply_warning(warning_id={it["warning_id"]}, verdict="{verdicts}", reason="<1文>")')
    lines.append(_HOW_TO_SETTLE + "。reply_warning が読み込まれていなければ ToolSearch で読み込みます。")
    return "\n".join([*blocks, *lines])


def mark_items_delivered(conn: sqlite3.Connection, items: list[dict], session_id: str | None) -> None:
    """pending_for_session の項目のうち未配達のものに届けた印を付ける（警告の行と窓に宛てた止める指示）。"""
    mark_delivered(conn, [i["warning_id"] for i in items if "warning_id" in i and not i["delivered"]], session_id)
    notice_ids = [i["notice_id"] for i in items if "notice_id" in i]
    if notice_ids:
        conn.execute(
            f"UPDATE stop_notices SET delivered_at = CURRENT_TIMESTAMP, delivered_session_id = ? "
            f"WHERE delivered_at IS NULL AND id IN ({','.join('?' * len(notice_ids))})",
            (session_id, *notice_ids),
        )


def mark_delivered(conn: sqlite3.Connection, warning_ids: list[int], session_id: str | None) -> None:
    if not warning_ids:
        return
    conn.execute(
        f"UPDATE warnings SET delivered_at = CURRENT_TIMESTAMP, delivered_session_id = ? "
        f"WHERE delivered_at IS NULL AND id IN ({','.join('?' * len(warning_ids))})",
        (session_id, *warning_ids),
    )


def reply(conn: sqlite3.Connection, warning_id: int, verdict: str, reason: str, session_id: str | None) -> dict:
    """返事の欄に返事を書く。書き直しもできる。同じ決定のほかの返事を返す。"""
    if verdict not in VERDICTS:
        raise ValueError(f"verdict は {', '.join(VERDICTS)} のどれか")
    if not reason or not reason.strip():
        raise ValueError("reason に1文を書く")
    row = conn.execute(
        "SELECT role, decision_id, session_id, activity_id FROM warnings WHERE id = ?", (warning_id,)
    ).fetchone()
    if row is None:
        raise LookupError(f"warning_id={warning_id} の警告が無い")
    if verdict == "supersede" and row[0] != "writer":
        raise ValueError("supersede を返せるのは決定を書いた窓だけ")
    # 呼び出し元が分からないときは確かめられないので通す
    if session_id is not None:
        if row[0] == "writer" and row[2] != session_id:
            raise ValueError("この欄に返せるのは決定を書いた窓だけ")
        if row[0] == "partner":
            held = conn.execute(
                "SELECT 1 FROM sessions WHERE session_id = ? AND last_checkin_activity_id = ?", (session_id, row[3])
            ).fetchone()
            if held is None:
                raise ValueError("この欄に返せるのは宛先の作業に check_in している窓だけ")
    conn.execute(
        "UPDATE warnings SET verdict = ?, reason = ?, replied_at = CURRENT_TIMESTAMP, replied_session_id = ? WHERE id = ?",
        (verdict, reason.strip(), session_id, warning_id),
    )
    return {"warning_id": warning_id, "verdict": verdict, "other_replies": _replies(conn, row[1], exclude_id=warning_id)}


_GRAM = 3
_NOT_WORD_RE = re.compile(r"[^0-9a-zぁ-んァ-ヶー一-龥々]")
_KANA_ONLY_RE = re.compile(r"[ぁ-んー]+")


def _grams(texts: list[str]) -> set[str]:
    """比べる文字の並び。ひらがなだけの並び（「してよいか」等の言い回し）は数えない。"""
    grams: set[str] = set()
    for text in texts:
        t = _NOT_WORD_RE.sub("", text.lower())
        grams.update(t[i:i + _GRAM] for i in range(len(t) - _GRAM + 1))
    return {g for g in grams if not _KANA_ONLY_RE.fullmatch(g)}


def touches_warning(conn: sqlite3.Connection, warning_id: int, request: str) -> bool:
    """人への頼みが警告の中身に触れているか。文字の並びの重なりだけで見る（意味の近さは使わない）。

    比べるのは、その窓にとって警告で初めて知る側: 相手の窓なら書かれた決定、書いた窓なら
    相手の作業の題とその作業の決定（書かれた決定そのものは除く）。窓が自分の作業の題に
    出てくる並び（「summary コマンドの作業を完了してよいか」の summary 等）は重なりに数えない。
    """
    role, did, aid = conn.execute(
        "SELECT role, decision_id, activity_id FROM warnings WHERE id = ?", (warning_id,)
    ).fetchone()
    if role == "partner":
        other = [r[0] for r in conn.execute(
            "SELECT COALESCE(title, '') || ' ' || decision FROM decisions WHERE id = ?", (did,)
        )]
    else:
        other = []
        for pid, title in conn.execute(
            "SELECT a.id, a.title FROM warnings w JOIN activities a ON a.id = w.activity_id "
            "WHERE w.decision_id = ? AND w.role = 'partner'",
            (did,),
        ).fetchall():
            other.append(title)
            other.extend(r[0] for r in conn.execute(
                """
                SELECT COALESCE(d.title, '') || ' ' || d.decision FROM relations_view rv
                JOIN relations r ON r.target_type = 'topic' AND r.target_id = rv.target_id
                                AND r.source_type = 'decision' AND r.relation_type = 'belongs_to'
                JOIN decisions d ON d.id = r.source_id AND d.retracted_at IS NULL AND d.id != ?
                WHERE rv.source_type = 'activity' AND rv.source_id = ? AND rv.target_type = 'topic'
                """,
                (did, pid),
            ))
    own = [r[0] for r in conn.execute("SELECT title FROM activities WHERE id = ?", (aid,))] if aid else []
    return bool(_grams([request]) & (_grams(other) - _grams(own)))

def count_unanswered(
    conn: sqlite3.Connection,
    session_ids: list[str],
    activity_id: int | None,
    *,
    closing: bool = False,
    request: str | None = None,
) -> int:
    """返事のないまま窓がターンを終えた（closing=Trueなら窓が閉じた）警告を、台帳に1件ずつ数える。

    数えるのは、この窓のcheck_in先に宛てた警告と、この窓が書いた決定の返事の欄で、まだ
    数えていないもの。数えたあとに返事が来ても、数えた記録は残す（遅れて返ったことになる）。

    request はそのターンの最後の出力で人に出した頼み。窓に届いていた警告は、頼みがあれば
    本文を行に残す。頼みが警告の中身に触れていれば「人に問うた」として台帳には積まない
    （返事でも見逃しでもない）。触れていなければ「警告と関係ない頼み」として数える。
    届いていない警告は頼みがあっても「作りで届かなかった」として数える。
    戻り値は台帳に積んだ件数。
    """
    if not session_ids and activity_id is None:
        return 0
    marks = ",".join("?" * len(session_ids)) or "NULL"
    rows = conn.execute(
        f"""
        SELECT w.id, w.role, w.decision_id, w.activity_id, w.delivered_at,
               COALESCE(d.title, d.decision), a.title
        FROM warnings w
        JOIN decisions d ON d.id = w.decision_id
        LEFT JOIN activities a ON a.id = w.activity_id
        WHERE w.replied_at IS NULL AND w.missed_at IS NULL AND w.asked_human_at IS NULL AND d.retracted_at IS NULL
          AND ((w.role = 'partner' AND w.human_voice = 1 AND w.activity_id = ?)
               OR (w.role = 'writer' AND w.session_id IN ({marks})))
        """,
        (activity_id, *session_ids),
    ).fetchall()
    counted = 0
    for wid, role, did, aid, delivered, dtitle, atitle in rows:
        asked = request if delivered and not closing else None
        if asked:
            conn.execute(
                "UPDATE warnings SET asked_human_at = CURRENT_TIMESTAMP, asked_human_text = ? WHERE id = ?",
                (asked[:_ASKED_TEXT_LIMIT], wid),
            )
            if touches_warning(conn, wid, asked):
                continue
            cause = "asked_unrelated"
        elif role == "writer":
            cause = "writer_no_reply"
        elif closing:
            cause = "window_closed"
        else:
            cause = "received_no_reply" if delivered else "ended_before_delivery"
        conn.execute(
            "UPDATE warnings SET missed_at = CURRENT_TIMESTAMP, missed_cause = ? WHERE id = ?", (cause, wid)
        )
        target = f"作業「{atitle}」" if atitle else "書いた窓"
        signal_service.record_signal(
            UNANSWERED_KIND,
            f"返らない警告: 決定「{dtitle}」→ {target}（{_CAUSE_LABEL[cause]}）",
            source="hook:stop",
            refs=[{"type": "decision", "id": did}] + ([{"type": "activity", "id": aid}] if aid else []),
            context={
                "warning_id": wid, "role": role, "cause": cause, "activity_id": aid,
                "fault": "silent" if delivered else "undelivered",
            },
            session_id=session_ids[0] if session_ids else None,
            conn=conn,
        )
        counted += 1
    return counted


def count_unanswered_for_cli(cli_session_id: str, activity_id: int | None, request: str | None = None) -> int:
    """Stop hookから呼ぶ。会話識別子から台帳のセッションを引いて count_unanswered する。"""
    import contextlib

    from src.db import get_connection

    with contextlib.closing(get_connection(load_vec=False)) as conn:
        ids = [r[0] for r in conn.execute("SELECT session_id FROM sessions WHERE cli_session_id = ?", (cli_session_id,))]
        n = count_unanswered(conn, ids, activity_id, request=request)
        conn.commit()
    return n
