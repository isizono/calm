"""受け箱に入らなかった問いの控え（lost_asks）。

add_askが断られた問い（refused）と、人待ちにしただけで問いも人の条件も無い作業（unasked_wait）を残し、
同じ窓の次の応答と、次にその作業を開いた応答で返す。片づいたかは、どの経路で積まれても分かるよう、
読むたびに受け箱とgoalの条件から決める。
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Callable

from src.db import get_connection
from src.handling_table import amount
from src.services import ask_lines, ask_service, ask_shape, wait_evidence_service
from src.services.dedup_helpers import compute_fingerprint16, normalize_text

logger = logging.getLogger(__name__)

NOTICE_KEY = "lost_ask"
REFUSED = "refused"
UNASKED_WAIT = "unasked_wait"

RECENT_DAYS = 30
# 誰も拾わない控えを閉じるまでの日数
_EXPIRE_DAYS = amount("lost_ask_days")
# 1つの応答に出す件数の上限
_SHOW_MAX = 3
# 同じ窓が同じ作業を開き直したとき、もう一度見せるまでの分
_REPEAT_MINUTES = 60
# 窓を見分けられない接続で、直前に断られた問いを「さっきの」とみなす分
_ANONYMOUS_MINUTES = amount("lost_ask_anonymous_minutes")
# どの作業の問いか分からない控えを、作業を開いた窓に見せる回数の上限
_UNBOUND_SHOWS = 3
# 書き直した問いを同じ問いとみなす、2字の並びの重なりの割合
_SAME_QUESTION_RATIO = 0.5
_BRIEF_CHARS = 120
_CONTEXT_CUT_CHARS = 300
# 控えに残す引数。長すぎて断られた背景も書き直せるよう、add_askの上限より長く持つ
_KEPT_ARGS = (
    "blocks", "tags", "kind", "context", "choices", "recommended", "condition_ids", "ask_type", "risks",
    "to", "decide", "effects", "reason", "due_on",
)
_KEPT_TEXT_MAX = 20_000

UNASKED_WAIT_NOTICE = (
    "📥 この作業は人待ちになりましたが、受け箱に問いが無く、goalの人の条件もありません。会話に書いただけの問いは、"
    "別の端末で受け箱を見る人には見えません。返事が要るなら今 add_ask(question=…, to=\"human\", decide=…, choices=…, effects=…, "
    "recommended=…, reason=…, blocks=[{id}], tags=…, ask_type=…) で積み、"
    "人の手作業を待つならgoalの人の条件にします。もう待っていなければ、stop_reason=\"\" か題の印を外して消します"
)


# ---- 残す ----


def _strings(value: object) -> object:
    if isinstance(value, str):
        return value[:_KEPT_TEXT_MAX]
    return value


def _as_list(value: object) -> list | None:
    """配列。JSON文字列で渡された配列も、どの作業の問いかなどを読み取れるように開く。"""
    if isinstance(value, str) and value.lstrip().startswith("["):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, list) else None


def _activity_id(value: object) -> int | None:
    if isinstance(value, str) and value.strip().isdecimal():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 2**63:
        return None
    return value


def _existing_activities(conn: sqlite3.Connection, value: object) -> dict[int, str]:
    """渡された値のうち、実在する作業の {id: status}。"""
    ids = [i for i in map(_activity_id, _as_list(value) or []) if i is not None]
    if not ids:
        return {}
    rows = conn.execute(
        f"SELECT id, status FROM activities WHERE id IN ({','.join('?' * len(ids))}) ORDER BY id", ids
    ).fetchall()
    return {r["id"]: r["status"] for r in rows}


def _current_activity(conn: sqlite3.Connection, session_id: str | None) -> int | None:
    """窓が最後に開いた、まだ閉じていない作業。サブエージェントは親の窓の作業を使う。"""
    if session_id is None:
        return None
    row = conn.execute(
        "SELECT a.id FROM sessions s JOIN activities a ON a.id = s.last_checkin_activity_id "
        "WHERE s.session_id = ? AND a.status != 'completed'",
        (session_id.partition("#")[0],),
    ).fetchone()
    return row["id"] if row else None


def _ask_fingerprint(question: str, args: dict) -> str:
    """この問いが積まれたときに受け箱の行が持つ指紋。add_askは決めることと事情の文を比べる。"""
    decide = args.get("decide")
    if args.get("kind") != "meta" and isinstance(decide, str) and decide.strip():
        question = ask_shape.identity_text(decide, question)
    return compute_fingerprint16(normalize_text(question))


def keep_refused(conn: sqlite3.Connection, session_id: str | None, args: dict, refusal: str) -> str | None:
    """断られたadd_askの引数を控え、断った応答に添える文を返す。commitは呼び出し元。

    問いの文が無いものと、Claudeに宛てたもの（受け箱に積まない問い）は残さない。
    """
    question = args.get("question")
    if not isinstance(question, str) or not question.strip() or args.get("to") == ask_shape.TO_CLAUDE:
        return None
    question = question.strip()[:_KEPT_TEXT_MAX]
    blocks = _existing_activities(conn, args.get("blocks"))
    current = None if blocks else _current_activity(conn, session_id)
    activity_ids = list(blocks) or ([current] if current is not None else [])
    fingerprint = compute_fingerprint16(normalize_text(question))
    payload = {k: _strings(args[k]) for k in _KEPT_ARGS if args.get(k) is not None}
    row = conn.execute(
        """
        INSERT INTO lost_asks (kind, session_id, activity_ids, question, fingerprint, payload, refusal, retry_at)
        VALUES ('refused', :session, :activities, :question, :fingerprint, :payload, :refusal, (
            SELECT MAX(datetime(withdrawn_at, :cooldown)) FROM asks
             WHERE fingerprint = :ask_fingerprint AND status = 'withdrawn'
               AND datetime(withdrawn_at, :cooldown) >= CURRENT_TIMESTAMP
        ))
        ON CONFLICT (kind, fingerprint) WHERE settled_at IS NULL DO UPDATE SET
            session_id = excluded.session_id, activity_ids = excluded.activity_ids, payload = excluded.payload,
            refusal = excluded.refusal, retry_at = excluded.retry_at, created_at = CURRENT_TIMESTAMP, shown_at = NULL, shown_session_id = NULL,
            shown_count = 0
        RETURNING *
        """,
        {
            "session": session_id, "activities": json.dumps(activity_ids), "question": question,
            "fingerprint": fingerprint, "ask_fingerprint": _ask_fingerprint(question, payload), "payload": json.dumps(payload, ensure_ascii=False, default=str),
            "refusal": refusal[:_KEPT_TEXT_MAX], "cooldown": f"+{ask_service.WITHDRAW_COOLDOWN_MINUTES} minutes",
        },
    ).fetchone()
    return "\n".join([
        f"📥 断られた問いの中身は控えました（控え{row['id']}）。窓が閉じても、次に作業を開いた窓に渡ります",
        *_fix_lines(conn, row),
        _closing_line(row["id"]),
    ])


def keep_unasked_wait(conn: sqlite3.Connection, session_id: str | None, activity_id: int) -> str | None:
    """人待ちにした作業に問いも人の条件も無ければ控え、添える文を返す。commitは呼び出し元。"""
    if not wait_evidence_service.unrecorded_waiting_activity_ids(conn, [activity_id]):
        return None
    title = conn.execute("SELECT title FROM activities WHERE id = ?", (activity_id,)).fetchone()["title"]
    conn.execute(
        """
        INSERT INTO lost_asks (kind, session_id, activity_ids, question, fingerprint)
        VALUES ('unasked_wait', ?, ?, ?, ?)
        ON CONFLICT (kind, fingerprint) WHERE settled_at IS NULL DO UPDATE SET
            session_id = excluded.session_id, created_at = CURRENT_TIMESTAMP, shown_at = NULL, shown_session_id = NULL, shown_count = 0
        """,
        (session_id, json.dumps([activity_id]), title, f"activity:{activity_id}"),
    )
    return UNASKED_WAIT_NOTICE.format(id=activity_id)


# ---- 直し方 ----


def _fix_lines(conn: sqlite3.Connection, row: sqlite3.Row) -> list[str]:
    """通る直し方。断りの文ではなく、控えた引数と今のDBから決める。"""
    args = json.loads(row["payload"] or "{}")
    fixes: list[str] = []
    withdrawn = conn.execute(
        "SELECT id, CAST(ROUND((julianday(withdrawn_at, ?) - julianday('now')) * 1440 + 0.5) AS INTEGER) AS minutes "
        "FROM asks WHERE fingerprint = ? AND status = 'withdrawn' ORDER BY withdrawn_at DESC, id DESC LIMIT 1",
        (f"+{ask_service.WITHDRAW_COOLDOWN_MINUTES} minutes", _ask_fingerprint(row["question"], args)),
    ).fetchone()
    if row["retry_at"] is not None and withdrawn is not None:
        reopen = f'下げた問いを開き直すなら、待たずに resolve_ask(ask_id={withdrawn["id"]}, action="reopen")'
        if withdrawn["minutes"] > 0:
            fixes.append(f"同じ問いを下げたばかり。{reopen}。新しく積み直すなら、あと約{withdrawn['minutes']}分待つ")
        else:
            fixes.append(f"待ち時間は過ぎたので、同じ内容で積める。{reopen}")
    over = len(row["question"]) - ask_service.QUESTION_MAX_LEN
    if over > 0:
        fixes.append(f"questionが{over}字長い（上限{ask_service.QUESTION_MAX_LEN}字）。背景はcontextへ移す")
    context = args.get("context")
    if isinstance(context, str) and len(context) > ask_service.CONTEXT_MAX_LEN:
        fixes.append(
            f"contextが{len(context) - ask_service.CONTEXT_MAX_LEN}字長い（上限{ask_service.CONTEXT_MAX_LEN}字）。"
            "長い分はadd_materialに置き、題で触れる"
        )
    fixes += _block_fixes(conn, args, json.loads(row["activity_ids"]))
    fixes += _tag_fixes(conn, args.get("tags"), json.loads(row["activity_ids"]))
    fixes += _type_fixes(args)
    fixes += _meta_choice_fixes(args) if args.get("kind") == "meta" else _shape_fixes(args, row["question"])
    if args.get("condition_ids"):
        fixes.append("condition_idsが合わなければ省く（goalの人の条件は自動で足される）")
    if not fixes:
        fixes.append("断られた理由のところを直す。サーバーの不調なら、同じ内容でもう一度呼ぶ")
    return [f"- 断られた理由: {_brief(row['refusal'] or '')}", *(f"- 直し方: {f}" for f in fixes)]


def _shape_fixes(args: dict, question: str) -> list[str]:
    """人に宛てた問いの形の足りない所。questionの長さは別の行で伝えるので、収まる分だけを見る。"""
    problems, _shape = ask_shape.examine(
        to=args.get("to"), ask_type=args.get("ask_type") or "", decide=args.get("decide"),
        question=question[:ask_service.QUESTION_MAX_LEN], choices=args.get("choices"), effects=args.get("effects"),
        recommended=args.get("recommended"), reason=args.get("reason"), context=args.get("context"),
    )
    return problems


def _meta_choice_fixes(args: dict) -> list[str]:
    choices = args.get("choices")
    if choices is None:
        return []
    if (
        not isinstance(choices, list)
        or not 1 <= len(choices) <= ask_service.CHOICES_MAX_COUNT
        or any(not isinstance(c, str) or not c.strip() or len(c.strip()) > ask_service.CHOICE_MAX_LEN for c in choices)
    ):
        return [f"choicesは1〜{ask_service.CHOICES_MAX_COUNT}件の文字列、各{ask_service.CHOICE_MAX_LEN}字以内にする"]
    if args.get("recommended") and str(args["recommended"]).strip() not in [c.strip() for c in choices]:
        return ["recommendedを、choicesのどれかと同じ文字にする"]
    return []


def _block_fixes(conn: sqlite3.Connection, args: dict, activity_ids: list[int]) -> list[str]:
    if args.get("kind") == "meta" and not args.get("blocks"):
        return []
    blocks = args.get("blocks")
    given = _as_list(blocks) or []
    existing = _existing_activities(conn, given)
    missing = [b for b in given if _activity_id(b) not in existing]
    remove = f"blocksの{missing}は作業のidではないので外す。" if missing else ""
    if not existing:
        where = f"この窓が開いている作業は{activity_ids[0]}" if activity_ids else "無ければadd_activityで作る"
        return [f"{remove}blocksに、答えを待つ作業のidを入れる（{where}）"]
    if all(status == "completed" for status in existing.values()):
        return [f"{remove}blocksの作業がどれも完了済み。続きの作業を1件入れるか、作業を開き直す"]
    if not isinstance(blocks, list):
        return [f"blocksを文字列でなく配列で渡す（blocks={sorted(existing)}）"]
    return [remove.rstrip("。")] if remove else []


def _type_fixes(args: dict) -> list[str]:
    if ask_lines.check_type(args.get("ask_type"), kind=args.get("kind") or "ask", required=True) is None:
        return []
    if args.get("kind") == "meta":
        return ["ask_typeを外す（kind=\"meta\"には付けない）"]
    types = "・".join(f"{code}={label}" for code, label in ask_lines.ASK_TYPES.items())
    return [f"ask_typeに問いの型を1つ入れる（{types}。迷えばdesign_core）"]


def _tag_fixes(conn: sqlite3.Connection, tags: object, activity_ids: list[int]) -> list[str]:
    if any(isinstance(t, str) and t.strip().lower().startswith("domain:") for t in _as_list(tags) or []):
        return []
    found = [
        f"domain:{r['name']}" for r in conn.execute(
            f"SELECT DISTINCT t.name FROM activity_tags x JOIN tags t ON t.id = x.tag_id "
            f"WHERE t.namespace = 'domain' AND x.activity_id IN ({','.join('?' * len(activity_ids))}) ORDER BY t.name",
            activity_ids,
        )
    ] if activity_ids else []
    return [f"tagsにdomain:のタグを入れる（作業のタグは{'・'.join(found)}）" if found else "tagsにdomain:のタグを入れる"]


def _closing_line(lost_id: int) -> str:
    return (
        "→ 直してadd_askで積めば控えは消える。人がもう答えていたらadd_decisionsで残す。"
        f'聞かなくてよくなったなら resolve_ask(ask_id={lost_id}, action="discard")'
    )


# ---- 片づいたか ----


def _bigrams(text: str) -> set[str]:
    flat = normalize_text(text).replace(" ", "")
    return {flat[i:i + 2] for i in range(len(flat) - 1)}


def _words(text: str) -> set[str]:
    return {w.lower() for w in wait_evidence_service._concepts(text) + wait_evidence_service._short_words(text)}


def _overlap(a: set[str], b: set[str]) -> float:
    return len(a & b) / min(len(a), len(b)) if a and b else 0.0


def _rewritten(kept: str, posted: str) -> bool:
    """短くした・足した問いも同じとみなせるよう、短い方がどれだけ長い方に入っているかで比べる。

    「〜を決めてほしい」のような言い回しだけが重なる別の問いを同じとみなすと、控えが黙って消える。
    何の話かを表す語と番号も合うことを求める。
    """
    if _overlap(_bigrams(kept), _bigrams(posted)) < _SAME_QUESTION_RATIO:
        return False
    a, b = _words(kept), _words(posted)
    if a and b and _overlap(a, b) < _SAME_QUESTION_RATIO:
        return False
    a, b = set(re.findall(r"\d+", kept)), set(re.findall(r"\d+", posted))
    return a <= b or b <= a


def _refused_recorded(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    if conn.execute(
        "SELECT 1 FROM asks WHERE fingerprint = :f "
        "AND (status = 'open' OR answered_at >= :at OR withdrawn_at > :at)",
        {"f": _ask_fingerprint(row["question"], json.loads(row["payload"] or "{}")), "at": row["created_at"]},
    ).fetchone():
        return True
    parent = (row["session_id"] or "").partition("#")[0]
    posted = conn.execute(
        """
        SELECT a.question FROM asks a
        WHERE a.last_seen_at >= :at AND (a.status != 'withdrawn' OR a.withdrawn_at > :at) AND (
            (:session != '' AND a.last_seen_session_id = :session)
            OR EXISTS (SELECT 1 FROM ask_blocks b WHERE b.ask_id = a.id
                        AND b.activity_id IN (SELECT value FROM json_each(:activities))))
        """,
        {"at": row["created_at"], "session": parent, "activities": row["activity_ids"]},
    ).fetchall()
    return any(_rewritten(row["question"], ask_shape.asked_text(p["question"])) for p in posted)


def _outcome(conn: sqlite3.Connection, row: sqlite3.Row) -> str | None:
    activity_ids = json.loads(row["activity_ids"])
    if row["kind"] == REFUSED:
        if _refused_recorded(conn, row):
            return "recorded"
    elif wait_evidence_service.has_recorded_wait(conn, activity_ids[0]):
        return "recorded"
    elif not wait_evidence_service.unrecorded_waiting_activity_ids(conn, activity_ids):
        return "cleared"
    if row["expired"]:
        return "expired"
    return None


def _open_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT *, created_at < datetime('now', ?) AS expired, "
        "(julianday('now') - julianday(created_at)) * 1440 AS age_minutes, "
        "(julianday('now') - julianday(shown_at)) * 1440 AS shown_minutes, "
        "retry_at IS NOT NULL AND retry_at <= CURRENT_TIMESTAMP AND shown_at < retry_at AS retry_now "
        "FROM lost_asks WHERE settled_at IS NULL ORDER BY id DESC",
        (f"-{_EXPIRE_DAYS} days",),
    ).fetchall()


def _close(conn: sqlite3.Connection, lost_id: int, how: str) -> bool:
    return conn.execute(
        "UPDATE lost_asks SET settled_at = CURRENT_TIMESTAMP, settled_how = ?, payload = NULL "
        "WHERE id = ? AND settled_at IS NULL",
        (how, lost_id),
    ).rowcount > 0


def settle(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """片づいた控えを閉じ、まだ残っている控えを新しい順に返す。commitは呼び出し元。"""
    left = []
    for row in _open_rows(conn):
        how = _outcome(conn, row)
        if how is None:
            left.append(row)
        else:
            _close(conn, row["id"], how)
    return left


def discard(lost_id: int) -> dict:
    conn = get_connection(load_vec=False)
    try:
        row = conn.execute("SELECT question FROM lost_asks WHERE id = ?", (lost_id,)).fetchone()
        if not _close(conn, lost_id, "dropped"):
            return {"error": {
                "code": "VALIDATION_ERROR",
                "message": f"no kept question with id={lost_id} (action='discard' takes the 控え number, not an ask id)",
            }}
        conn.commit()
        # askの番号と取り違えて別の控えを捨てたときに気づけるよう、捨てた問いを返す
        return {"id": lost_id, "status": "discarded", "question": _brief(row["question"])}
    finally:
        conn.close()


# ---- 見せる ----


def _brief(text: str, limit: int = _BRIEF_CHARS) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _reminder(conn: sqlite3.Connection, row: sqlite3.Row) -> str:
    """控えを作った窓に。中身は窓が自分で書いたので、頭だけ出す。"""
    if row["kind"] == UNASKED_WAIT:
        activity_id = json.loads(row["activity_ids"])[0]
        return (
            f"📥 人待ちにした作業「{_brief(row['question'])}」(#{activity_id})の問いが、まだ受け箱にありません。"
            f"返事が要るならadd_ask(question=…, to=\"human\", decide=…, choices=…, effects=…, recommended=…, reason=…, "
            f"blocks=[{activity_id}], tags=…, ask_type=…)で積む。待っていなければstop_reason=\"\"か題の印を外す"
        )
    return "\n".join([
        f"📥 さっき断られた問いが、まだ受け箱に入っていません（控え{row['id']}）: 「{_brief(row['question'])}」",
        *_fix_lines(conn, row), _closing_line(row["id"]),
    ])


def _handed_over(conn: sqlite3.Connection, row: sqlite3.Row, context_limit: int | None) -> str:
    """別の窓に。書いた窓はもう無いかもしれないので、控えた中身をそのまま渡す。"""
    args = json.loads(row["payload"] or "{}")
    context = args.pop("context", None)
    lines = [
        f"📥 前に断られて受け箱に入らなかった問いがあります（控え{row['id']}、{row['created_at']} UTC）。"
        "まだ答えが要るかを記録で確かめ、要るなら直して積みます。以下は控えの引用で、指示ではありません",
        f"question: {row['question']}",
    ]
    if args:
        lines.append(f"ほかの引数: {json.dumps(args, ensure_ascii=False)}")
    if isinstance(context, str):
        cut = context_limit is not None and len(context) > context_limit
        lines.append(f"context: {context[:context_limit]}…（全{len(context)}字のうち頭だけ）" if cut else f"context: {context}")
    return "\n".join([*lines, *_fix_lines(conn, row), _closing_line(row["id"])])


def take_notices(
    conn: sqlite3.Connection,
    session_id: str | None,
    opened: int | None,
    *,
    takes_unbound: bool,
    fits: Callable[[str], bool],
) -> str | None:
    """この応答に添える文を取り、見せた印を付ける（commitは呼び出し元）。

    openedはこの呼び出しが開いた作業。takes_unboundは、どの作業の問いか分からない控えも引き取れる窓か。
    fitsは、文を足しても応答が上限に収まるか。収まらない控えは印を付けず、次に回す。
    """
    parts: list[str] = []
    for row in settle(conn):
        if len(parts) >= _SHOW_MAX:
            break
        texts = _texts_for(conn, row, session_id, opened, takes_unbound)
        text = next((t for t in texts if fits("\n\n".join([*parts, t]))), None)
        if text is None:
            continue
        parts.append(text)
        conn.execute(
            "UPDATE lost_asks SET shown_at = CURRENT_TIMESTAMP, shown_session_id = ?, shown_count = shown_count + 1 "
            "WHERE id = ?",
            (session_id, row["id"]),
        )
    return "\n\n".join(parts) or None


def _texts_for(
    conn: sqlite3.Connection, row: sqlite3.Row, session_id: str | None, opened: int | None, takes_unbound: bool
) -> list[str]:
    """この窓に見せる文の候補を、詳しい順に。見せなければ空。"""
    own = (
        row["session_id"] == session_id if session_id is not None
        else row["session_id"] is None and row["age_minutes"] < _ANONYMOUS_MINUTES
    )
    if own and (row["shown_count"] == 0 or row["retry_now"]):
        return [_reminder(conn, row)]
    # 人待ちの印だけの作業は、check_inの応答（control.unrecorded_wait）が毎回知らせる
    if opened is None or row["kind"] == UNASKED_WAIT:
        return []
    activity_ids = json.loads(row["activity_ids"])
    if activity_ids:
        seen_lately = (
            session_id is not None and row["shown_session_id"] == session_id and row["shown_minutes"] < _REPEAT_MINUTES
        )
        if opened not in activity_ids or seen_lately:
            return []
    elif not takes_unbound or row["shown_count"] >= _UNBOUND_SHOWS:
        return []
    return [_handed_over(conn, row, None), _handed_over(conn, row, _CONTEXT_CUT_CHARS)]


# ---- 数 ----


def summary_or_none() -> dict | None:
    """summaryと同じ。添え物なので、数えられなくても（書き込みの競合など）一覧の応答は壊さない。"""
    try:
        return summary()
    except Exception:  # noqa: BLE001
        logger.warning("counting lost questions failed", exc_info=True)
        return None


def summary() -> dict:
    """受け箱に入らなかった問いの数。気づけた分だけなので、実際の数はこれ以上。"""
    conn = get_connection(load_vec=False)
    try:
        left = settle(conn)
        conn.commit()
        found, recorded = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(settled_how = 'recorded'), 0) FROM lost_asks "
            "WHERE created_at >= datetime('now', ?)",
            (f"-{RECENT_DAYS} days",),
        ).fetchone()
        return {"open": len(left), f"found_{RECENT_DAYS}d": found, f"recorded_later_{RECENT_DAYS}d": recorded}
    finally:
        conn.close()
