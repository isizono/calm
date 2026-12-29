"""二度聞き（人に同じことを二度言わせた）と、人が先に見つけた食い違いを、直すまで持つ列。

積むときに原因（記録に無かった・届いていなかった・見なかった）と前の答えの記録を求め、似たものが
あればそこへまとめる。直していないものは作業を開いた応答に直し方と一緒に出し、開いた窓が直して
閉じる。閉じたあとに似たものがまた積まれたら、前にどう直したかを付けて開き直す。

置き場は signal_events のまま。原因・前の直し方などは context に入れる。
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Iterable
from pathlib import Path

from src.infra.git_repo import resolve_main_repo_root
from src.services import breach_service, signal_service, warning_service
from src.services.alias_words import AliasWords
from src.services.ask_handover_service import caller_takes_orphans
from src.services.dedup_helpers import normalize_text
from src.services.instruction_scope_service import Window, outside
from src.services.supersede_service import get_current_heads
from src.services.tag_service import get_effective_tags_batch_by_ids
from src.services.wait_evidence_service import (
    _concepts,
    _question_line,
    _short_words,
    _strip_work_head,
)

logger = logging.getLogger(__name__)

REPEAT_KINDS = ("precedent_miss", "custom:human_found_conflict")
CAUSES = {
    "A": "記録に無かった",
    "B": "記録はあったが届いていなかった",
    "C": "届く所にあったのに見なかった",
}

_SCAN_MAX = 300
_SHOW_MAX = 3
_ANSWER_CHARS = 200
_QUESTION_CHARS = 100
# 要約の語の重なりで1件にまとめる下限（短い方の6割、かつ2語）
_MERGE_RATIO = 0.6
_MIN_WORDS = 2

_CAUSE_HELP = "context.route に A（記録に無かった）・B（あったが届いていなかった）・C（届く所にあったのに見なかった）のどれかを入れる"


def _load(raw: str | None) -> dict:
    try:
        value = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _ref_keys(value: object) -> list[tuple[str, int]]:
    """refs（または context.missed_ids）から (種別, id) を取り出す。種別の無い整数は決定とみなす。"""
    out: list[tuple[str, int]] = []
    for r in value if isinstance(value, list) else []:
        if isinstance(r, int) and not isinstance(r, bool):
            key = ("decision", r)
        elif isinstance(r, dict) and isinstance(r.get("type"), str) and isinstance(r.get("id"), int):
            key = (r["type"], r["id"])
        else:
            continue
        if key not in out:
            out.append(key)
    return out


def _title(conn: sqlite3.Connection, key: tuple[str, int]) -> str | None:
    """記録の題。無い・取り消された記録なら None。"""
    table = signal_service.PROMOTED_ENTITY_TABLE.get(key[0])
    if table is None:
        return None
    text = {"decision": "COALESCE(title, decision)", "log": "COALESCE(title, content)"}.get(key[0], "title")
    live = "" if key[0] in ("activity", "topic") else " AND retracted_at IS NULL"
    row = conn.execute(f"SELECT {text} FROM {table} WHERE id = ?{live}", (key[1],)).fetchone()
    return " ".join((row[0] or "").split())[:_QUESTION_CHARS] if row else None


def _words(text: str) -> set[str]:
    for label in ("二度聞き", "人が先に見つけた食い違い", "missed"):
        if text.startswith(label):
            text = text[len(label):].lstrip(" :：")
            break
    return {w.lower() for w in _concepts(text) + _short_words(text)}


def main_repo(cwd: str | None) -> str | None:
    """作業場所の属するリポジトリの本体。この機械に無い場所なら None。"""
    return str(resolve_main_repo_root(Path(cwd)).resolve()) if cwd and Path(cwd).is_dir() else None


def _session_repo(conn: sqlite3.Connection, session_id: str | None) -> str | None:
    if not session_id:
        return None
    row = conn.execute("SELECT cwd FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    return main_repo(row[0]) if row else None


def _domains(conn: sqlite3.Connection, activity_id: object, refs: Iterable[tuple[str, int]]) -> list[str]:
    tags: set[str] = set()
    if isinstance(activity_id, int):
        tags.update(
            f"{r[0]}:{r[1]}"
            for r in conn.execute(
                "SELECT t.namespace, t.name FROM activity_tags a JOIN tags t ON t.id = a.tag_id "
                "WHERE a.activity_id = ? AND t.namespace = 'domain'",
                (activity_id,),
            )
        )
    decisions = [i for kind, i in refs if kind == "decision"]
    for names in get_effective_tags_batch_by_ids(conn, "decision", decisions).values():
        tags.update(t for t in names if t.startswith("domain:"))
    return sorted(tags)


def _in_scope(ctx: dict, activity_id: object, repo: str | None, domains: Iterable[str]) -> bool:
    """同じ作業か、同じリポジトリか。場所の分からない接続では、同じ domain タグで見る。"""
    if activity_id is not None and ctx.get("activity_id") == activity_id:
        return True
    if repo and ctx.get("repo"):
        return ctx["repo"] == repo
    return bool(set(ctx.get("domains") or []) & set(domains))


def _heads(conn: sqlite3.Connection, keys: Iterable[tuple[str, int]]) -> dict[tuple[str, int], tuple[str, int]]:
    """置き換えられた決定から、置き換えた先の今の決定へ。どちらも同じ記録とみなす。"""
    heads = get_current_heads(conn, sorted({i for kind, i in keys if kind == "decision"}))
    return {("decision", i): ("decision", h["id"]) for i, h in heads.items()}


def _row_keys(row: sqlite3.Row) -> list[tuple[str, int]]:
    keys = _ref_keys(json.loads(row["refs"])) if row["refs"] else []
    return [*keys, (row["promoted_type"], row["promoted_id"])] if row["promoted_id"] is not None else keys


def _find_similar(
    conn: sqlite3.Connection, kind: str, summary: str, refs: list[tuple[str, int]], ctx: dict
) -> tuple[sqlite3.Row | None, bool]:
    """似た行を (行, 似た行が見送られていたか) で返す。まだ直していない行、次に直して閉じた新しい行を選ぶ。

    似ているとは、要約が同じか、同じ記録を指すか、見る範囲が同じで要約の語が重なること。
    """
    rows = conn.execute(
        "SELECT * FROM signal_events WHERE kind = ? AND (context IS NULL OR json_valid(context)) ORDER BY id DESC LIMIT ?",
        (kind, _SCAN_MAX),
    ).fetchall()
    heads = _heads(conn, [*refs, *(k for r in rows for k in _row_keys(r))])
    words, norm = _words(summary), normalize_text(summary)
    keys = {heads.get(k, k) for k in refs}
    closed: sqlite3.Row | None = None
    dismissed = False
    for row in rows:
        same = normalize_text(row["summary"]) == norm or bool(keys & {heads.get(k, k) for k in _row_keys(row)})
        if not same:
            old_words = _words(row["summary"])
            hit = len(words & old_words)
            same = (
                hit >= _MIN_WORDS
                and hit / min(len(words), len(old_words)) >= _MERGE_RATIO
                and _in_scope(_load(row["context"]), ctx.get("activity_id"), ctx.get("repo"), ctx.get("domains") or [])
            )
        if not same:
            continue
        if row["status"] == "new":
            return row, dismissed
        if row["status"] == "dismissed":
            dismissed = True
        elif closed is None:
            closed = row
    return closed, dismissed


def _wrong_replies(conn: sqlite3.Connection, refs: list[tuple[str, int]], activity_id: object) -> list[dict]:
    """この食い違いを前に警告し、窓が「両立する」と返していた返事。人が食い違いを見つけた以上、誤りだったとみなす。"""
    decisions = [i for kind, i in refs if kind == "decision"]
    direct = {i for kind, i in refs if kind == "activity"} | ({activity_id} if isinstance(activity_id, int) else set())
    out: dict[int, dict] = {}
    for did in decisions:
        others = [d for d in decisions if d != did]
        acts = direct | set(warning_service._activities_of_decisions(conn, others))
        rows = conn.execute(
            "SELECT id, role, activity_id, verdict, reason, near_decision_id FROM warnings "
            "WHERE decision_id = ? ORDER BY id",
            (did,),
        ).fetchall()
        # 近い決定との関係の欄は、その相手の決定が食い違いの当事者のときだけ見る
        hit = [r for r in rows if r["near_decision_id"] in others]
        partners = [r for r in rows if r["role"] == "partner" and r["activity_id"] in acts]
        if partners:
            hit += [r for r in rows if r["role"] == "writer" and r["near_decision_id"] is None] + partners
        for r in hit:
            if r["verdict"] == "compatible":
                out[r["id"]] = {"warning_id": r["id"], "reason": r["reason"]}
    return list(out.values())


def queue(
    conn: sqlite3.Connection,
    kind: str,
    summary: str,
    *,
    detail: str | None = None,
    refs: list[dict] | None = None,
    context: dict | None = None,
    session_id: str | None = None,
    candidate: bool = False,
) -> dict | None:
    """二度聞き・人が先に見つけた食い違いを1件積む。commit は呼び出し側。

    原因（context.route）と前の答えの記録（refs。記録に無かったときは detail に答えの中身）が
    無ければ ValueError。似た行がまだ直っていなければそこへまとめ、直して閉じてあれば前の直し方を
    付けて開き直す。context.signal_id を渡すと、その行の原因・記録を書き直す（回数は増やさない）。
    candidate は、サーバーが答えの記録から見つけた候補。前に見送った候補と似ていれば積まずに None。
    """
    if not summary or not summary.strip():
        raise ValueError("summary must not be empty")
    context = dict(context or {})
    target_id = context.pop("signal_id", None)
    target = None
    if target_id is not None:
        target = conn.execute(
            "SELECT * FROM signal_events WHERE id = ? AND kind = ? AND status = 'new'", (target_id, kind)
        ).fetchone()
        if target is None:
            raise ValueError(f"context.signal_id={target_id} の、まだ直していない {kind} が無い")

    keys = _ref_keys(refs) or _ref_keys(context.get("missed_ids"))
    if target is not None and not keys and target["refs"]:
        keys = _ref_keys(json.loads(target["refs"]))
    route = context.get("route")
    if route not in CAUSES:
        raise ValueError(f"{kind} には原因が要る。{_CAUSE_HELP}")
    if missing := [k for k in keys if _title(conn, k) is None]:
        raise ValueError(f"refs の記録が見つからない: {missing}")
    if route == "A" and not keys and not (detail and detail.strip()):
        raise ValueError("route=A（記録に無かった）では、人の答えの中身を detail に書く")
    if route != "A" and not keys:
        raise ValueError(
            f'route={route} では、前の答えの記録を refs=[{{"type": "decision", "id": N}}] に入れる。'
            "search で引いても見つからなければ route=A にして、答えの中身を detail に書く"
        )

    context = breach_service.fill_activity_id(conn, kind, context, session_id) or context
    context = breach_service.mark_connection(context) or {}
    if repo := _session_repo(conn, session_id):
        context["repo"] = repo
    if domains := _domains(conn, context.get("activity_id"), keys):
        context["domains"] = domains
    if candidate:
        context["candidate"] = True
    if kind == "custom:human_found_conflict":
        if wrong := _wrong_replies(conn, keys, context.get("activity_id")):
            context["wrong_replies"] = wrong

    row, seen_dismissed = (target, False) if target is not None else _find_similar(conn, kind, summary, keys, context)
    if row is None:
        if candidate and seen_dismissed:
            return None
        return signal_service.record_signal(
            kind, summary, detail=detail, refs=_to_refs(keys), context=context, session_id=session_id, conn=conn
        )
    return _merge(conn, row, keys, detail, context, session_id, candidate, corrects=target is not None)


def _to_refs(keys: Iterable[tuple[str, int]]) -> list[dict] | None:
    return [{"type": t, "id": i} for t, i in keys] or None


def _merge(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    keys: list[tuple[str, int]],
    detail: str | None,
    context: dict,
    session_id: str | None,
    candidate: bool,
    corrects: bool,
) -> dict:
    old = _load(row["context"])
    was_candidate = bool(old.get("candidate"))
    reopened = row["status"] != "new"
    if reopened:
        # 同じ文面のまだ直していない行があれば、行を開き直せない（new の行は文面ごとに1つ）
        twin = conn.execute(
            "SELECT * FROM signal_events WHERE fingerprint = ? AND status = 'new'", (row["fingerprint"],)
        ).fetchone()
        if twin is not None:
            return _merge(conn, twin, keys, detail, context, session_id, candidate, corrects)
    if corrects:
        # 書き直しは原因と記録だけ。どの作業・リポジトリの件かは積んだときのまま
        merged = {**context, **old, "route": context["route"]}
    elif candidate and not was_candidate and not reopened:
        # 窓が確かめて積んだ行の原因を、サーバーの見立てで上書きしない
        merged = {k: v for k, v in {**context, **old}.items() if k in old or k not in ("candidate", "route_inferred")}
    else:
        merged = {**old, **context}
    if not candidate:
        for key in ("candidate", "route_inferred"):
            merged.pop(key, None)
    mark = breach_service.WITHOUT_LAUNCHER
    if not (old.get(mark) and (corrects or context.get(mark))):
        # 手元の窓も積んだ件は、遠隔だけの申し出に数えない
        merged.pop(mark, None)
    if reopened:
        fixed = {
            "cause": CAUSES.get(str(old.get("route"))),
            "how": old.get("fix"),
            "record": {"type": row["promoted_type"], "id": row["promoted_id"]} if row["promoted_id"] else None,
            "closed_at": old.get("closed_at"),
        }
        merged["previous_fixes"] = [*(old.get("previous_fixes") or []), {k: v for k, v in fixed.items() if v is not None}]
        for key in ("fix", "closed_at", "returned_at"):
            merged.pop(key, None)

    # 1回の二度聞きを、窓の報告とサーバーの見立てで二重に数えない
    same_event = (candidate or was_candidate) and session_id is not None and row["session_id"] == session_id
    count = row["occurrence_count"] + (0 if corrects or (same_event and not reopened) else 1)
    old_keys = _ref_keys(json.loads(row["refs"])) if row["refs"] else []
    refs = _to_refs(list(dict.fromkeys(keys + old_keys)))
    conn.execute(
        """
        UPDATE signal_events
        SET status = 'new', promoted_type = NULL, promoted_id = NULL, occurrence_count = ?,
            last_seen_at = CURRENT_TIMESTAMP, detail = COALESCE(?, detail), refs = ?, context = ?,
            session_id = COALESCE(?, session_id)
        WHERE id = ?
        """,
        (
            count, detail, json.dumps(refs, ensure_ascii=False) if refs else None,
            json.dumps(merged, ensure_ascii=False), None if corrects else session_id, row["id"],
        ),
    )
    result: dict = {"id": row["id"], "deduped": True, "occurrence_count": count}
    if reopened:
        result["reopened"] = True
        result["previous_fixes"] = merged["previous_fixes"]
    return result


# ---- 直して閉じる ----


def check_close(
    conn: sqlite3.Connection, row: sqlite3.Row, status: str, promoted: tuple[str | None, int | None], fix: str | None
) -> str | None:
    """直したと言って閉じてよければ None、足りないものがあればその文。見送り（dismissed）は止めない。

    原因の無い行（原因を求める前に積まれたもの）は、これまでどおり閉じられる。
    """
    route = _load(row["context"]).get("route")
    if row["kind"] not in REPEAT_KINDS or status not in ("triaged", "promoted") or route not in CAUSES:
        return None
    if route == "A":
        human = promoted[0] == "decision" and conn.execute(
            "SELECT 1 FROM asks WHERE promoted_decision_id = ? AND decided_by = 'human'", (promoted[1],)
        ).fetchone()
        return None if human else (
            "原因が「記録に無かった」なので、人の答えを add_decisions に ask.decided_by=\"human\"・効く範囲（ask.scope）・問いを付けて残し、"
            'status="promoted", promoted_type="decision", promoted_id=<その決定> で閉じる'
        )
    if fix and fix.strip():
        return None
    return f"原因が「{CAUSES[route]}」なので、何をどう直したかを fix に1文で書いて閉じる"


def close_context(row: sqlite3.Row, fix: str | None) -> str:
    """閉じるときに、直し方と閉じた時刻を context に残した JSON。

    閉じ済みの行の状態だけを変えるときは、直した時刻を保つ。新しい直し方があれば時刻も改める。
    """
    from datetime import UTC, datetime

    ctx = _load(row["context"])
    new_fix = fix.strip() if fix else ""
    if new_fix and new_fix != ctx.get("fix"):
        ctx["fix"] = new_fix
    elif row["status"] in ("triaged", "promoted") and ctx.get("closed_at"):
        return json.dumps(ctx, ensure_ascii=False)
    ctx["closed_at"] = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    return json.dumps(ctx, ensure_ascii=False)


# ---- 作業を開いた応答に出す ----

_NOTE = (
    "人に同じことを二度言わせた・人が先に食い違いを見つけた件のうち、まだ原因を直していないもの。"
    "作業を始める前に how_to_fix のとおり直し、close の呼び出しで閉じる。人には聞き直さない。"
    "原因の見立てが違えば report_signal に context.signal_id と正しい route を渡して書き直し、二度聞きでなければ dismissed で閉じる"
)
_HOW = {
    "A": "人の答えを add_decisions に ask={decided_by: \"human\", question, chosen, scope=効く範囲} を付けて残す",
    "B": (
        "earlier の記録が次は届くようにする。人が使った言い方（聞き違い・書き間違いも）を対象の別名に足す（set_subject の aliases）、"
        "同じ意味のタグを寄せる（update_tag の canonical）、今の作業やトピックに結ぶ・留める（add_relation・add_pin）のどれか"
    ),
    "C": (
        "同じ問いを人に聞く前に確かめが入るようにする。write_feedback_entry(timing=\"output\", strength=\"notify\") で、"
        "その問いの語が自分の出力に出たら find_answers を引いて earlier の記録を使う、と知らせる。"
        "examples の hit に実際に聞いた文を入れる"
    ),
}


def _close_call(signal_id: int, route: str | None) -> str:
    if route == "A":
        return f'update_signal({signal_id}, "promoted", promoted_type="decision", promoted_id=<残した決定>)'
    return f'update_signal({signal_id}, "triaged", fix="<何をどう直したか1文>")'


def _item(conn: sqlite3.Connection, row: sqlite3.Row, ctx: dict) -> dict:
    route = ctx.get("route") if ctx.get("route") in CAUSES else None
    earlier = [
        {"type": key[0], "id": key[1], "title": title}
        for key in (_ref_keys(json.loads(row["refs"])) if row["refs"] else [])
        if (title := _title(conn, key))
    ]
    how = _HOW[route] if route else f"先に原因を決める。report_signal に context.signal_id={row['id']} を渡し、{_CAUSE_HELP}"
    if row["kind"] == "custom:human_found_conflict":
        how += "。食い違う記録のうち古い方は、新しい方の add_relation(relation_type=\"supersedes\") で置き換える"
    if ctx.get("wrong_replies"):
        how += "。wrong_replies は食い違いの警告に「両立する」と返した誤り。その理由のどこが違ったかを fix に書く"
    if ctx.get("previous_fixes"):
        how += "。previous_fixes の直し方では止まらなかったので、同じ直し方を繰り返さない"
    item = {
        "summary": row["summary"],
        "cause": (CAUSES[route] + ("（サーバーの見立て）" if ctx.get("route_inferred") else "")) if route else None,
        "answer": (row["detail"] or "")[:_ANSWER_CHARS] or None,
        "earlier": earlier or None,
        "count": row["occurrence_count"] if row["occurrence_count"] > 1 else None,
        "previous_fixes": ctx.get("previous_fixes"),
        "wrong_replies": ctx.get("wrong_replies"),
        "how_to_fix": how,
        "close": _close_call(row["id"], route),
    }
    return {k: v for k, v in item.items() if v is not None}


def unfixed_for_activity(conn: sqlite3.Connection, activity_id: int, session_id: str | None) -> dict | None:
    """作業を開いた窓に渡す、同じリポジトリの直していない二度聞き。無ければ None。

    繰り返したもの・回数の多いものから出す。範囲の決まった仕事を任された呼び出し元には出さない。
    """
    rows = conn.execute(
        f"""
        SELECT * FROM signal_events
        WHERE status = 'new' AND kind IN ({",".join("?" * len(REPEAT_KINDS))})
          AND (context IS NULL OR json_valid(context))
        ORDER BY id DESC LIMIT ?
        """,
        (*REPEAT_KINDS, _SCAN_MAX),
    ).fetchall()
    if not rows or not caller_takes_orphans(conn, session_id):
        return None
    repo, domains = _session_repo(conn, session_id), _domains(conn, activity_id, [])
    hits = [(r, ctx) for r in rows if _in_scope(ctx := _load(r["context"]), activity_id, repo, domains)]
    if not hits:
        return None
    hits.sort(key=lambda h: (not h[1].get("previous_fixes"), bool(h[1].get("candidate")), -h[0]["occurrence_count"]))
    result: dict = {"note": _NOTE, "items": [_item(conn, r, ctx) for r, ctx in hits[:_SHOW_MAX]]}
    if len(hits) > _SHOW_MAX:
        result["more"] = f"ほかに{len(hits) - _SHOW_MAX}件"
    # check_in のほかの枠と同じく、記録の番号は id_raw に置く
    signal_service._strip_entity_id_recursive(result)
    return result


# ---- 人の答えを決定に残したとき ----

# 自動で積むときは誤りを減らすため、語の重なりを両方の問いで見る（短い方の7.5割、長い方の半分）
_AUTO_MIN_RATIO = 0.75
_AUTO_MAX_RATIO = 0.5
_ASK_SCAN_MAX = 500
# 同じ答えを続けて書き直しただけのものを、二度聞きに数えない
_REWRITE_MINUTES = 10

# その都度の許し（「マージしてよいか」）は、同じ文面でも毎回別のことを聞いている
_ONE_TIME = re.compile(r"(?:て|で)も?(?:よい|いい|良い|構わない|大丈夫)(?:です)?(?:か|[?？]|$)")

_CANDIDATE_NOTE = (
    "この問いには人が前にも答えていたので、二度聞きの候補として積んだ（人が答え直したなら earlier の記録が使われていない）。"
    "原因の見立てが違えば report_signal に context.signal_id と正しい route を渡して書き直す。今すぐ直せるなら how_to_fix のとおり直し、"
    "close の呼び出しで閉じる。別の問いか、人から言い直しただけなら update_signal の dismissed で閉じ、"
    "答えが変わったなら古い決定を add_relation(relation_type=\"supersedes\") で置き換えてから dismissed にする"
)


def question_words(question: str) -> tuple[str, set[str]]:
    line = _strip_work_head(_question_line(question))
    return line, {w.lower() for w in _concepts(line) + _short_words(line)}


def same_question(line: str, words: set[str], old_line: str, old_words: set[str]) -> bool:
    """2つの問いが同じことを聞いているか。語の重なりを両方の問いで見て、番号や版だけが違う問いは別の問いとみなす。"""
    # 語の取れない「どうしますか」は、文が同じでも何を聞いているか分からないので同じとみなさない
    if words and normalize_text(line) == normalize_text(old_line):
        return True
    hit = len(words & old_words)
    return (
        hit >= _MIN_WORDS
        and hit / min(len(words), len(old_words)) >= _AUTO_MIN_RATIO
        and hit / max(len(words), len(old_words)) >= _AUTO_MAX_RATIO
        and set(re.findall(r"\d+", line)) == set(re.findall(r"\d+", old_line))
    )


def asks_again(question: str, request: str) -> bool:
    """新しい依頼の文が、前の問いをもう一度聞いているか。前の問いの語の7.5割以上と番号がすべて入っているかで見る。"""
    line, words = question_words(question)
    # 「設定変更」のように別の語とつながって書かれることもあるので、文の中にあるかで見る
    lowered = request.lower()
    hit = [w for w in words if w in lowered]
    return (
        len(hit) >= _MIN_WORDS
        and len(hit) / len(words) >= _AUTO_MIN_RATIO
        and set(re.findall(r"\d+", line)) <= set(re.findall(r"\d+", request))
    )


def _was_delivered(conn: sqlite3.Connection, session_id: str | None, decision_id: int) -> bool:
    """その決定が、この窓の検索・取得・添付の結果に出ていたか。"""
    if not session_id:
        return False
    for table, column in (("search_telemetry", "results_json"), ("fetch_telemetry", "items_json")):
        if conn.execute(
            f"""
            SELECT 1 FROM {table} t, json_each(t.{column}) j
            WHERE t.caller_session_id = ? AND json_valid(t.{column})
              AND json_extract(j.value, '$.type') = 'decision' AND json_extract(j.value, '$.id') = ?
            """,
            (session_id, decision_id),
        ).fetchone():
            return True
    return conn.execute(
        "SELECT 1 FROM injection_telemetry WHERE caller_session_id = ? AND attached_type = 'decision' AND attached_id = ?",
        (session_id, decision_id),
    ).fetchone() is not None


def _earlier_answer(conn: sqlite3.Connection, ask: sqlite3.Row, session_id: str | None) -> tuple[sqlite3.Row, str] | None:
    """同じ問いに人が前に答えていた ask と、その問いの1行。生きている決定に残っているものだけを見る。"""
    aliases = AliasWords.load(conn)
    line, words = question_words(aliases.unify(ask["question"]))
    if _ONE_TIME.search(line):
        return None
    rows = conn.execute(
        """
        SELECT a.id, a.question, a.fingerprint, a.chosen, a.answer_body, a.promoted_decision_id AS decision_id,
               a.triaged_session_id
        FROM asks a JOIN decisions d ON d.id = a.promoted_decision_id
        WHERE a.status = 'promoted' AND a.kind = 'ask' AND a.decided_by = 'human' AND d.retracted_at IS NULL
          AND a.id != ? AND a.promoted_decision_id != ?
          AND a.answered_at <= datetime('now', ?)
        ORDER BY a.answered_at DESC, a.id DESC LIMIT ?
        """,
        (ask["id"], ask["decision_id"], f"-{_REWRITE_MINUTES} minutes", _ASK_SCAN_MAX),
    ).fetchall()
    hits = []
    for r in rows:
        if session_id is not None and r["triaged_session_id"] == session_id:
            continue
        old_line, old_words = question_words(aliases.unify(r["question"]))
        if r["fingerprint"] != ask["fingerprint"] and not same_question(line, words, old_line, old_words):
            continue
        hits.append((r, question_words(r["question"])[0]))
    if not hits:
        return None
    ids = [r["decision_id"] for r, _ in hits]
    # 別の作業・別のリポジトリに限った答えは、この窓には答えになっていない
    unusable = {*get_current_heads(conn, ids), *outside(conn, ids, Window.of(conn, session_id))}
    here = set(_domains(conn, None, [("decision", ask["decision_id"])]))
    for r, old_line in hits:
        there = set(_domains(conn, None, [("decision", r["decision_id"])]))
        # 別の分野の同じ形の問い（「区切り文字は何にする」）は別の問い
        if r["decision_id"] not in unusable and (not here or not there or here & there):
            return r, old_line
    return None


def queue_from_answer(conn: sqlite3.Connection, decision_id: int, session_id: str | None) -> dict | None:
    """人の答えを残した決定の問いに、前にも人が答えていれば、二度聞きの候補を積んで応答に添える欄を返す。

    hook が無くても、答えを残した時点で動く。原因はサーバーの見立てで、前の答えがこの窓の検索や
    取得の結果に出ていれば「見なかった」、出ていなければ「届いていなかった」。commit は呼び出し側。
    """
    asks = conn.execute(
        """
        SELECT id, question, fingerprint, chosen, answer_body, promoted_decision_id AS decision_id FROM asks
        WHERE promoted_decision_id = ? AND decided_by = 'human' AND status = 'promoted' AND kind = 'ask'
        ORDER BY id
        """,
        (decision_id,),
    ).fetchall()
    for ask in asks:
        found = _earlier_answer(conn, ask, session_id)
        if found is None:
            continue
        earlier, line = found
        route = "C" if _was_delivered(conn, session_id, earlier["decision_id"]) else "B"
        answer = " ".join((ask["chosen"] or ask["answer_body"] or "").split())[:_ANSWER_CHARS]
        queued = queue(
            conn, "precedent_miss", f"二度聞き: {line[:_QUESTION_CHARS]}", detail=answer or None,
            refs=[{"type": "decision", "id": earlier["decision_id"]}],
            context={"route": route, "route_inferred": True, "repeat_decision_id": decision_id},
            session_id=session_id, candidate=True,
        )
        if queued is None:
            # この問いは前に見送った。同じ決定に結ばれたほかの問いは続けて見る
            continue
        row = conn.execute("SELECT * FROM signal_events WHERE id = ?", (queued["id"],)).fetchone()
        item = _item(conn, row, _load(row["context"]))
        item["earlier_answer"] = " ".join((earlier["chosen"] or earlier["answer_body"] or "").split())[:_ANSWER_CHARS]
        return {"note": _CANDIDATE_NOTE, "signal_id": queued["id"], **item}
    return None


def attach_from_answer(conn: sqlite3.Connection, result: dict, decision_id: int, session_id: str | None) -> None:
    """queue_from_answer の結果を応答の repeat_question に足す（commit まで行う）。失敗しても記録は成功のまま。"""
    try:
        block = queue_from_answer(conn, decision_id, session_id)
        conn.commit()
    except Exception:  # noqa: BLE001 添え物。照合に失敗しても応答は返す
        conn.rollback()
        logger.warning("queue_from_answer failed", exc_info=True)
        return
    if block:
        result["repeat_question"] = block
