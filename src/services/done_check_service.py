"""待ちの「済んだと分かる確かめ方」を、書かせる・見せる・決定の反映に付ける。

待ちは、goalの条件（担い手が人・外、または確かめ方のある条件）と、作業に書かれた止まっている理由。
確かめ方は見る対象（target）と済んだ印（done）で、見た結果（seen）を書いて閉じる。誰かの「やった」や
答えの記録だけでは済みに数えない（condition_resolution.UNCONFIRMED_WHERE）。

- 書かせる: 作業を人や外の待ちで止める呼び出しの応答で、確かめ方の無い待ちに求める
- 見せる: 作業を開いた応答と、人に聞く直前の応答の先頭に出す（middleware/done_check_middleware）
- 反映: 決定のreflectから、反映を確かめるClaudeの条件を1つ足す

サーバーは対象を見に行かない。見るのは応答を読んだ窓。時刻で回る処理も持たない。
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass

from src.services import wait_evidence_service
from src.services.check_target import (
    exact_marks,
    names_mark,
    parse_check,
    pull_urls,
    visible_from_outside,
)
from src.services.condition_resolution import UNCONFIRMED_WHERE

_SHOWN_MAX = 3
_TEXT_MAX = 80
_CHECK_MAX = 160
_LATER_SHOWN = 2
_REFLECT_SHOWN = 3
_SCAN_MAX = 500

PULL_DONE = "マージ（merged）か取り下げ（closed）になっている"

_EXAMPLE = '"check": {"target": "見る対象（PRのアドレス・ファイル・画面など）", "done": "それがどう見えたら済みか"}'


# ========================================
# 書かせる
# ========================================


def condition_request(conn: sqlite3.Connection, condition_ids: list[int]) -> dict | None:
    """人か外の待ちとして開いたのに、確かめ方の無い条件へ書き足しを求める。無ければNone。

    問いに結んだ条件（答えそのものを待つ）と、作業や記録に結んだ条件（結んだ先の状態で分かる）には求めない。
    """
    if not condition_ids:
        return None
    marks = ",".join("?" * len(condition_ids))
    rows = conn.execute(
        f"""
        SELECT id, statement FROM goal_conditions
        WHERE id IN ({marks}) AND state = 'open' AND actor IN ('human', 'external')
          AND check_target IS NULL AND bound_type IS NULL
        ORDER BY id
        """,
        condition_ids,
    ).fetchall()
    if not rows:
        return None
    return {
        "note": (
            "済んだと分かる確かめ方が無い待ち。update_goalのchangesに"
            f'{{"op": "edit", "id": 条件id, {_EXAMPLE}}} を渡して足す。'
            "人の考えや判断を待つ条件なら要らない（答えの記録に結んで閉じる）"
        ),
        "conditions": [{"id_raw": r["id"], "statement": _clip(r["statement"], _TEXT_MAX)} for r in rows],
    }


STOP_REQUEST = (
    "人か外の待ちなのに、済んだと分かる確かめ方が無い。update_activityのstop_checkに"
    '{"target": "見る対象", "done": "それがどう見えたら済みか"} を渡して足す'
)


# ========================================
# 見せる
# ========================================


@dataclass(frozen=True)
class Wait:
    """確かめてから進める待ち1件。check_target が無いものは、文にPRのアドレスがある待ち。"""

    kind: str  # condition | stop | ask
    id: int
    text: str
    since: str
    target: str | None
    done: str | None
    seen: str | None
    checked_at: str | None
    claimed: bool  # 済みと書かれたが、まだ見て確かめていない
    goal_id: int | None = None
    activity_id: int | None = None
    open_ask_id: int | None = None  # 条件が結ばれている、まだ開いた問い

    @property
    def pulls(self) -> list[str]:
        return [] if self.target else pull_urls(self.text)


_CONDITION_SQL = f"""
    SELECT gc.id, gc.goal_id, gc.statement, gc.note, gc.updated_at, gc.check_target, gc.check_done, gc.check_seen,
           gc.checked_at, gc.state,
           (SELECT k.id FROM asks k WHERE gc.bound_type = 'ask' AND k.id = gc.bound_id AND k.status = 'open')
               AS open_ask_id
    FROM goal_conditions gc JOIN goals g ON g.id = gc.goal_id
    WHERE g.closed = 0
      AND (gc.check_target IS NOT NULL OR gc.actor IN ('human', 'external'))
      AND (gc.state = 'open' OR (gc.check_target IS NOT NULL AND {UNCONFIRMED_WHERE}))
"""
_STOP_SQL = """
    SELECT id, stop_reason, stop_reason_at, stop_check_target, stop_check_done, stop_check_seen, stop_checked_at
    FROM activities
    WHERE stop_reason IS NOT NULL AND status != 'completed'
      AND (stop_check_target IS NOT NULL OR stop_holder IN ('human', 'external'))
"""
# 人待ちの条件に結んだ問いは条件の側で見る
_ASK_SQL = f"""
    SELECT k.id, k.question, k.first_seen_at FROM asks k
    WHERE k.status = 'open' AND NOT {wait_evidence_service.ask_bound_to_human_wait_sql("k")}
"""


def _conditions(rows) -> list[Wait]:
    return [
        Wait(
            kind="condition", id=r["id"], goal_id=r["goal_id"], since=r["updated_at"],
            text=r["statement"] + ("\n" + r["note"] if r["note"] else ""),
            target=r["check_target"], done=r["check_done"], seen=r["check_seen"], checked_at=r["checked_at"],
            claimed=r["state"] == "satisfied", open_ask_id=r["open_ask_id"],
        )
        for r in rows
    ]


def _stops(rows) -> list[Wait]:
    return [
        Wait(
            kind="stop", id=r["id"], activity_id=r["id"], text=r["stop_reason"], since=r["stop_reason_at"],
            target=r["stop_check_target"], done=r["stop_check_done"], seen=r["stop_check_seen"],
            checked_at=r["stop_checked_at"], claimed=False,
        )
        for r in rows
    ]


def _asks(rows) -> list[Wait]:
    return [
        Wait(kind="ask", id=r["id"], text=r["question"], since=r["first_seen_at"],
             target=None, done=None, seen=None, checked_at=None, claimed=False)
        for r in rows
    ]


def _checkable(waits: list[Wait]) -> list[Wait]:
    return [w for w in waits if w.target or w.pulls]


def waits_of_activity(conn: sqlite3.Connection, activity_id: int) -> list[Wait]:
    """この作業を止めている待ちのうち、見て確かめられるもの。"""
    conditions = conn.execute(
        _CONDITION_SQL + " AND gc.goal_id = (SELECT goal_id FROM goal_activities WHERE activity_id = ?) ORDER BY gc.id",
        (activity_id,),
    )
    stops = conn.execute(_STOP_SQL + " AND id = ?", (activity_id,))
    asks = conn.execute(
        _ASK_SQL + " AND EXISTS (SELECT 1 FROM ask_blocks ab WHERE ab.ask_id = k.id AND ab.activity_id = ?) ORDER BY k.id",
        (activity_id,),
    )
    return _checkable(_conditions(conditions) + _stops(stops) + _asks(asks))


def waits_near(conn: sqlite3.Connection, question: str) -> list[Wait]:
    """これから聞く問いと同じ話の、見て確かめられる待ち。同じ対象を名指しするか、珍しい語を含めて語が重なるもの。"""
    waits = _checkable(
        _conditions(conn.execute(_CONDITION_SQL + " ORDER BY gc.id DESC LIMIT ?", (_SCAN_MAX,)))
        + _stops(conn.execute(_STOP_SQL + " ORDER BY id DESC LIMIT ?", (_SCAN_MAX,)))
        + _asks(conn.execute(_ASK_SQL + " ORDER BY k.id DESC LIMIT ?", (_SCAN_MAX,)))
    )
    if not waits:
        return []
    named = {
        i for i, w in enumerate(waits)
        if any(names_mark(question, m) for t in ([w.target] if w.target else w.pulls) for m in exact_marks(t))
    }
    near = wait_evidence_service.texts_near(
        conn, question, [" ".join(filter(None, (w.text, w.target, w.done))) for w in waits]
    )
    return [waits[i] for i in sorted(named)] + [waits[i] for i in near if i not in named]


def _clip(text: str, limit: int) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _later_records(conn: sqlite3.Connection, waits: list[Wait]) -> dict[tuple[str, int], list[dict]]:
    """待ちごとの、待ち始めより後の別の記録。"""
    found: dict[tuple[str, int], list[dict]] = {}
    by_condition = wait_evidence_service.later_records_for_conditions(conn, [w.id for w in waits if w.kind == "condition"])
    by_ask = wait_evidence_service.later_records_for_asks(conn, [w.id for w in waits if w.kind == "ask"])
    found.update({("condition", i): records for i, records in by_condition.items()})
    found.update({("ask", i): records for i, records in by_ask.items()})
    stops = [
        wait_evidence_service.WaitItem(
            key=("stop", w.id), text=w.text, context="", since=w.since, thread_activity_ids=(w.id,), target=w.target,
        )
        for w in waits if w.kind == "stop"
    ]
    found.update(wait_evidence_service.find_later_records(conn, stops))
    return found


def _withdraw(ask_id: int) -> str:
    return f'resolve_ask(ask_id={ask_id}, action="withdraw", obsolete=true, reason=見たもの)'


def _how_to_write(w: Wait) -> str:
    check = {"target": w.pulls[0], "done": PULL_DONE} if not w.target else None
    if w.kind == "stop":
        if check:
            return f"update_activity(activity_id={w.id}, stop_check={json.dumps(check, ensure_ascii=False)}) で確かめ方を足す"
        return (
            f"update_activity(activity_id={w.id}, stop_check={{\"seen\": 見たもの}})。"
            'もう止まっていなければ stop_reason="" も渡す'
        )
    if w.kind == "ask":
        return f"それで問いの答えも決まっていれば {_withdraw(w.id)}"
    edit = (
        json.dumps({"op": "edit", "id": w.id, "check": check}, ensure_ascii=False) + ", " if check else ""
    )
    still = '"state": "open"' if w.claimed else '"checked": true'
    ask = (
        f"。済みなら結んだ問いも {_withdraw(w.open_ask_id)} で下げる（それで答えが決まらない問いなら、条件も問いもそのまま待つ）"
        if w.open_ask_id is not None else ""
    )
    return (
        f'update_goal(goal_id={w.goal_id}, changes=[{edit}{{"op": "set", "id": {w.id}, "seen": 見たもの, '
        f'済みなら "state": "satisfied"・まだなら {still}}}])' + ask
    )


def render(
    conn: sqlite3.Connection, waits: list[Wait], *, asking: bool, remote: bool, posted_ask_id: int | None = None
) -> str | None:
    """応答の先頭に置く文。待ちが無ければNone。

    asking は人に聞く直前か。posted_ask_id は、いま積んだ問い（もう人の箱にあるので、要らなければ下げさせる）。
    remote は手元のコマンドを打てない窓か（外から見える対象だけ確かめさせる）。
    """
    if not waits:
        return None
    shown = waits[:_SHOWN_MAX]
    later = _later_records(conn, shown)
    head = (
        "人に聞く前に、同じ話の待ちがもう済んでいないか見て確かめ、見た結果を書いてから聞く。"
        if asking else "この作業の待ちが済んだか、先に見て確かめて結果を書く。人に聞くのは確かめた後。"
    )
    if posted_ask_id is not None:
        head = (
            "いま積んだ問いと同じ話の待ちがある。もう済んでいないか見て確かめ、見た結果を書く。"
            f"問いが要らなくなったら {_withdraw(posted_ask_id)} で下げる。"
        )
    lines = [f"{head}誰かが「やった」と言っただけでは閉じない（{len(waits)}件）"]
    for n, w in enumerate(shown, 1):
        subject = "「" + _clip(w.text.split("\n", 1)[0], _TEXT_MAX) + "」"
        if w.claimed:
            subject += "は済みと言われただけで未確認"
        lines.append(f"{n}. {subject}")
        if w.target:
            lines.append(f"   見る対象: {w.target} / 済んだ印: {_clip(w.done or '', _CHECK_MAX)}")
        else:
            lines.append(f"   確かめ方の無い古い待ち。{' '.join(w.pulls[:2])} が{PULL_DONE}かを見る")
        if w.checked_at or w.seen:
            seen = f"「{_clip(w.seen, _CHECK_MAX)}」" if w.seen else "見た結果は書かれていない"
            lines.append(f"   前に確かめた: {(w.checked_at or '')[:16]}（UTC）{seen}")
        elif w.target:
            lines.append("   前に確かめた: まだ一度もない")
        if records := later.get((w.kind, w.id)):
            titles = "・".join(f"{r['type']} {r['id_raw']}「{r['title']}」" for r in records[:_LATER_SHOWN])
            more = f" ほか{len(records) - _LATER_SHOWN}件" if len(records) > _LATER_SHOWN else ""
            lines.append(f"   待ち始めより後の記録: {titles}{more}")
        if remote and w.target and not visible_from_outside(w.target):
            lines.append(
                "   この窓では確かめられない（手元の機械でしか見えない）。手元の窓に頼むか人に見てもらい、見えたものを書く"
            )
        lines.append(f"   書く: {_how_to_write(w)}")
    if len(waits) > _SHOWN_MAX:
        lines.append(f"ほか{len(waits) - _SHOWN_MAX}件は get_goal のconditionsのcheckで見る")
    return "\n".join(lines)


# ========================================
# 決定の反映
# ========================================

# 仕組みを外す・変えると書いた決定か。言い方と仕組みの名が同じ文にあるときだけ当てる
_MECHANISM = re.compile(
    r"仕組み|hook|フック|cron|定期|ルーチン|routine|自動|スクリプト|サーバー|ジョブ|常駐|見回り|通知|"
    r"プラグイン|skill|スキル|ツール|道具|設定|ワークフロー|workflow|\bCI\b",
    re.IGNORECASE,
)
_CHANGES_IT = re.compile(
    r"外す|外した|やめる|やめた|止める|止めた|廃止|撤去|撤廃|取り除|取りやめ|無効|切り替え|差し替え|置き換え|移行|有効に"
)

REFLECT_REQUEST = (
    "仕組みを外す・変えると決めた決定。決めただけで実際には変わっていないことが無いよう、反映を確かめる待ちを1つ足す: "
)


def touches_mechanism(title: str | None, decision: str) -> bool:
    return any(
        _MECHANISM.search(line) and _CHANGES_IT.search(line)
        for line in re.split(r"[。\n]", f"{title or ''}\n{decision}")
    )


def parse_reflect(value: object) -> dict | None:
    """add_decisionsのreflectを確かめる。{"target", "done", "activity_id"?}。不正なら ValueError。"""
    if value is None:
        return None
    check: dict = parse_check(value, "reflect", extra=("activity_id",))
    activity_id = value.get("activity_id") if isinstance(value, dict) else None
    if activity_id is not None and (not isinstance(activity_id, int) or isinstance(activity_id, bool)):
        raise ValueError("reflect.activity_id must be an integer")
    return {**check, "activity_id": activity_id}


def _reflect_condition(decision_id: int, title: str, check: dict) -> dict:
    return {
        "statement": f"決定「{_clip(title, _TEXT_MAX)}」の反映を確かめる",
        "actor": "claude",
        "note": f"決定{decision_id}",
        "check": check,
    }


def add_reflect_wait(
    conn: sqlite3.Connection, decision_id: int, title: str, reflect: dict, session_id: str | None
) -> dict:
    """決定の反映を確かめる条件を、作業の未判定のgoalに1つ足す（決定と同じトランザクションで）。

    作業はreflectのactivity_id、無ければ呼び出した窓が開いている作業。足せる作業やgoalが無ければ、
    書く呼び出しを next に返す（決定は残す）。指した作業が無いときは ValueError。
    """
    activity_id = reflect["activity_id"]
    if activity_id is not None:
        if conn.execute("SELECT 1 FROM activities WHERE id = ?", (activity_id,)).fetchone() is None:
            raise ValueError(f"reflect: activity {activity_id} not found")
    elif session_id:
        row = conn.execute(
            "SELECT last_checkin_activity_id FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        activity_id = row[0] if row else None
    check = {"target": reflect["target"], "done": reflect["done"]}
    condition = _reflect_condition(decision_id, title, check)
    goal = conn.execute(
        "SELECT g.id, g.handle FROM goal_activities ga JOIN goals g ON g.id = ga.goal_id "
        "WHERE ga.activity_id = ? AND g.closed = 0",
        (activity_id,),
    ).fetchone()
    if goal is None:
        spec = {"new": {"handle": f"reflect-{decision_id}", "statement": condition["statement"], "conditions": [condition]}}
        return {
            "added": False,
            "next": f"set_goal(activity_id={activity_id or '反映する作業のid'}, goal={json.dumps(spec, ensure_ascii=False)})",
        }
    cursor = conn.execute(
        "INSERT INTO goal_conditions (goal_id, statement, actor, note, check_target, check_done) "
        "VALUES (?, ?, 'claude', ?, ?, ?)",
        (goal["id"], condition["statement"], condition["note"], check["target"], check["done"]),
    )
    return {"added": True, "condition_id_raw": cursor.lastrowid, "goal_handle": goal["handle"]}


def reflect_request(decisions: list[tuple[int, str | None, str]]) -> str | None:
    """reflectの無い決定（id・題・本文）のうち、仕組みを外す・変えると書いたものに反映の待ちを求める文。"""
    hit = [(i, title or decision) for i, title, decision in decisions if touches_mechanism(title, decision)]
    if not hit:
        return None
    calls = [
        json.dumps(
            {"op": "add", **_reflect_condition(i, title, {"target": "見る対象", "done": "反映されたと分かる印"})},
            ensure_ascii=False,
        )
        for i, title in hit[:_REFLECT_SHOWN]
    ]
    more = f"ほか{len(hit) - _REFLECT_SHOWN}件の決定も同じ形で足す。" if len(hit) > _REFLECT_SHOWN else ""
    return (
        f"{REFLECT_REQUEST}update_goalのchangesに [{', '.join(calls)}] を渡す（goalが無ければset_goalのconditionsに書く）。{more}"
        "この作業の中でもう反映して見て確かめたか、実際に変わるものが無い決定なら要らない"
    )
