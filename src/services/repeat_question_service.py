"""二度聞き（人に同じことを二度言わせた）と、人が先に見つけた食い違いを、直すまで持つ列。

積むときに原因（記録に無かった・届いていなかった・見なかった）と前の答えの記録を求め、似たものが
あればそこへまとめる。直していないものは作業を開いた応答に直し方と一緒に出し、開いた窓が直して
閉じる。閉じたあとに似たものがまた積まれたら、前にどう直したかを付けて開き直す。

置き場は signal_events のまま。原因・前の直し方などは context に入れる。
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from pathlib import Path

from src.infra.git_repo import resolve_main_repo_root
from src.services import breach_service, signal_service, warning_service
from src.services.ask_handover_service import caller_takes_orphans
from src.services.dedup_helpers import normalize_text
from src.services.supersede_service import get_current_heads
from src.services.tag_service import get_effective_tags_batch_by_ids
from src.services.wait_evidence_service import _concepts, _short_words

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
            "SELECT id, role, activity_id, verdict, reason FROM warnings WHERE decision_id = ? ORDER BY id", (did,)
        ).fetchall()
        partners = [r for r in rows if r["role"] == "partner" and r["activity_id"] in acts]
        if not partners:
            continue
        for r in [r for r in rows if r["role"] == "writer"] + partners:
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
            "原因が「記録に無かった」なので、人の答えを add_decisions に ask.decided_by=\"human\" と問いを付けて残し、"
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
    "A": "人の答えを add_decisions に ask={decided_by: \"human\", question, chosen} を付けて残す",
    "B": (
        "earlier の記録が次は届くようにする。人が使った言い方を対象の別名に足す（set_subject の aliases）、"
        "同じ意味のタグを寄せる（update_tag の canonical）、今の作業やトピックに結ぶ・留める（add_relation・add_pin）のどれか"
    ),
    "C": (
        "同じ問いを人に聞く前に確かめが入るようにする。write_feedback_entry(timing=\"output\", strength=\"notify\") で、"
        "その問いの語が自分の出力に出たら find_answers を引いて earlier の記録を使う、と知らせる"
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
