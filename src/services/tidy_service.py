"""溜まった片付けから1件を選び、作業を開いた窓に渡す。

片付けの一覧は持たない。判定だけ・人の確認だけが残った作業、返事の無い人待ち、食い違ったままの決定の組、
止まっているのに自動では閉じられない作業を、渡すときにその場で導く。残すのは渡した記録（tidy_handouts）だけ。

判定・取り下げ・棚上げは、渡された窓が道具で行う。サーバーは勝手に状態を変えない。結果は、窓が道具を
呼んだ後（TidyMiddleware）と、次に渡す前に、渡した相手の今の状態から読んで記録に付ける。
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime

from src import config
from src.handling_table import amount
from src.services import oneoff_autoclose_service as autoclose
from src.services.ask_lines import LEARNABLE_TYPES
from src.services.condition_resolution import UNCONFIRMED_WHERE
from src.services.dashboard_service import format_readable_id
from src.services.near_decision_service import LIVING_DECISION
from src.services.oneoff_autoclose_service import (
    AUTO_BUNDLE_HANDLE_PREFIX,
    PROGRESS_SQL,
    days_since,
)

# 判定・確認だけが残ったgoalと、返事で食い違うと分かった決定を、渡すまでに置く日数
SETTLE_DAYS = amount("tidy_settle_days")
# 同じものをもう一度渡すまでの日数。この日数動かなければ、その渡しは手付かずとして閉じる
REST_DAYS = amount("tidy_rest_days")
# 残すと決まったものと、MAX_TRIES回渡しても動かなかったものを、もう一度渡すまでの日数
LONG_REST_DAYS = amount("tidy_long_rest_days")
MAX_TRIES = amount("tidy_tries")
# 同じ窓（識別子の無い接続はまとめて1つ）に渡す間隔
SAME_WINDOW_HOURS = amount("tidy_window_hours")

_MAX_LINES = 3
_LINE_CHARS = 80


@dataclass(frozen=True)
class Item:
    kind: str
    target_id: int
    idle_days: int
    text: str
    other_id: int = 0


def _cut(text: str, limit: int = _LINE_CHARS) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _bullets(lines: list[str]) -> str:
    more = [f"- ほか{len(lines) - _MAX_LINES}件"] if len(lines) > _MAX_LINES else []
    return "\n".join([f"- {line}" for line in lines[:_MAX_LINES]] + more)


def _days_ago(now: datetime, days: int) -> str:
    return autoclose.cutoff(now, days)


def _domains(conn: sqlite3.Connection, activity_id: int) -> set[str]:
    return {
        r[0]
        for r in conn.execute(
            "SELECT t.name FROM activity_tags at JOIN tags t ON t.id = at.tag_id "
            "WHERE at.activity_id = ? AND t.namespace = 'domain'",
            (activity_id,),
        )
    }


def is_kept(conn: sqlite3.Connection, activity_id: int) -> bool:
    """止まっても閉じないと決めた領域の作業か。"""
    return bool(_domains(conn, activity_id) & config.AUTOCLOSE_KEEP_DOMAINS)


def _shelve_how(conn: sqlite3.Connection, activity_ids: list[int]) -> str:
    """待ちをやめた後の、止めていた作業の扱い。閉じない領域の作業は棚上げにさせない。"""
    kept = [i for i in activity_ids if is_kept(conn, i)]
    free = [i for i in activity_ids if i not in kept]
    parts = []
    if free:
        ids = "・".join(map(str, free))
        parts.append(f'作業{ids}は、ほかに進めることが無ければ update_activity(status="shelved", stop_reason=何が起きたら再開するか, stop_holder="claude")')
    if kept:
        ids = "・".join(map(str, kept))
        parts.append(f'作業{ids}は閉じない領域なので棚上げにせず、次に何をするかを update_activity(stop_reason=…, stop_holder="claude") に書く')
    return "。".join(parts)


# ---- 判定だけ・人の確認だけが残ったgoal ----


def _open_goals(conn: sqlite3.Connection, now: datetime, exclude_id: int | None) -> list[sqlite3.Row]:
    """未判定で条件が1つ以上あり、SETTLE_DAYS日以上進んでいないgoal。いま開いた作業のgoalは入れない。"""
    return conn.execute(
        f"""
        SELECT * FROM (
            SELECT g.id, g.statement,
                   MAX({PROGRESS_SQL}) AS progress_at,
                   (SELECT COUNT(*) FROM goal_conditions c WHERE c.goal_id = g.id) AS total,
                   (SELECT COUNT(*) FROM goal_conditions c WHERE c.goal_id = g.id AND c.state = 'satisfied') AS satisfied,
                   (SELECT COUNT(*) FROM goal_conditions c WHERE c.goal_id = g.id AND c.state = 'open') AS open,
                   (SELECT COUNT(*) FROM goal_conditions c
                    WHERE c.goal_id = g.id AND c.state = 'open' AND (c.actor <> 'human' OR (
                        c.bound_type = 'ask' AND EXISTS (SELECT 1 FROM asks k WHERE k.id = c.bound_id AND k.status = 'open')
                    ))) AS elsewhere,
                   (SELECT COUNT(*) FROM goal_conditions gc WHERE gc.goal_id = g.id AND {UNCONFIRMED_WHERE}) AS unconfirmed
            FROM goals g JOIN goal_activities ga ON ga.goal_id = g.id JOIN activities a ON a.id = ga.activity_id
            WHERE g.closed = 0 AND substr(g.handle, 1, ?) <> ?
              AND EXISTS (SELECT 1 FROM goal_activities x JOIN activities o ON o.id = x.activity_id
                          WHERE x.goal_id = g.id AND o.status IN ('pending', 'in_progress'))
              AND NOT EXISTS (SELECT 1 FROM goal_activities x WHERE x.goal_id = g.id AND x.activity_id = ?)
            GROUP BY g.id
        ) WHERE total > 0 AND progress_at <= ?
        """,
        (len(AUTO_BUNDLE_HANDLE_PREFIX), AUTO_BUNDLE_HANDLE_PREFIX, exclude_id or 0, _days_ago(now, SETTLE_DAYS)),
    ).fetchall()


def _goal_works(conn: sqlite3.Connection, goal_id: int) -> str:
    return _bullets([
        format_readable_id(r["id"], r["title"])
        for r in conn.execute(
            "SELECT a.id, a.title FROM goal_activities ga JOIN activities a ON a.id = ga.activity_id "
            "WHERE ga.goal_id = ? AND a.status IN ('pending', 'in_progress') ORDER BY a.id",
            (goal_id,),
        )
    ])


def _judge(conn: sqlite3.Connection, now: datetime, exclude_id: int | None) -> Iterator[Item]:
    for g in _open_goals(conn, now, exclude_id):
        if g["open"] or g["unconfirmed"]:
            continue
        idle = days_since(now, g["progress_at"])
        verdict = (
            f'達成していれば judge_goal({g["id"]}, "achieved")' if g["satisfied"]
            else f'条件は全部見送りなので judge_goal({g["id"]}, "failed", note=わけ)'
        )
        yield Item("judge", g["id"], idle, (
            f"条件は全部済んでいて、判定だけが{idle}日残っている。\n"
            f"goal: {_cut(g['statement'])}\n{_goal_works(conn, g['id'])}\n"
            f"get_goalで条件と記録を見て、{verdict}。まだやることがあれば、それがこのgoalに要るものなら "
            "update_goal で条件に足し、別の話なら add_activity で切り出してから判定する"
        ))


def _confirm(conn: sqlite3.Connection, now: datetime, exclude_id: int | None) -> Iterator[Item]:
    for g in _open_goals(conn, now, exclude_id):
        if g["elsewhere"] or not (g["open"] or g["unconfirmed"]):
            continue
        idle = days_since(now, g["progress_at"])
        left = [
            _cut(r["statement"])
            for r in conn.execute(
                f"SELECT gc.statement FROM goal_conditions gc WHERE gc.goal_id = ? AND (gc.state = 'open' OR {UNCONFIRMED_WHERE}) "
                "ORDER BY gc.id",
                (g["id"],),
            )
        ]
        yield Item("confirm", g["id"], idle, (
            f"人の確認だけを残して{idle}日止まっている。\n"
            f"goal {g['id']}: {_cut(g['statement'])}\n残り:\n{_bullets(left)}\n"
            "答えが記録に無いか find_answers と get_goal で見る。答えがあるか、自分で見て確かめられれば update_goal で済みにし、"
            "要らなくなっていれば waived にして、judge_goal で判定する。残りが別の話なら add_activity で切り出してから判定する。"
            "戻せない・外に出る・お金・設計の根っこ・好みに当たるものだけ、add_ask（condition_idsに条件）で人に聞く"
        ))


# ---- 返事の無い人待ち ----

_THREE_ANSWERS = "「まだ要る・済んだ・やめる」"


def _asks(conn: sqlite3.Connection, now: datetime, exclude_id: int | None) -> Iterator[Item]:
    if config.WAIT_RECHECK_DAYS <= 0:
        return
    for k in conn.execute(
        "SELECT id, question, ask_type, risks, last_seen_at FROM asks "
        "WHERE status = 'open' AND kind = 'ask' AND origin = 'inbox' AND last_seen_at <= ?",
        (_days_ago(now, config.WAIT_RECHECK_DAYS),),
    ).fetchall():
        blocked = [
            r[0]
            for r in conn.execute(
                "SELECT b.activity_id FROM ask_blocks b JOIN activities a ON a.id = b.activity_id "
                "WHERE b.ask_id = ? AND a.status NOT IN ('completed', 'shelved') ORDER BY 1",
                (k["id"],),
            )
        ]
        idle = days_since(now, k["last_seen_at"])
        drop = f'resolve_ask({k["id"]}, "withdraw", obsolete=true, reason=わけ) で閉じる'
        if after := _shelve_how(conn, blocked):
            drop += f"。{after}"
        yield Item("ask", k["id"], idle, (
            f"人への問いに{idle}日返事が無い。\n「{_cut(k['question'], 160)}」\n"
            f"まず find_answers と止めている作業を見て、もう済んでいれば {drop}。\n{_ask_or_drop(k, blocked, drop)}"
        ))


def _ask_or_drop(ask: sqlite3.Row, blocked: list[int], drop: str) -> str:
    keep = (
        f"update_activity({blocked[0]}, stop_reason=人がまだ要ると答えた日と何を待つか, stop_holder=\"human\") に残す"
        if blocked else "add_ask に同じ問い・背景を渡して積み直す"
    )
    human = (
        f"人にこの1件だけ{_THREE_ANSWERS}で聞く。まだ要るなら {keep}。済んだ・やめるなら上と同じに閉じる"
    )
    if config.ASK_RECEIVER == "orchestrator":
        human = "人に出すのはオーケストレーターなので自分では聞かず、add_ask に同じ問い・背景を渡して積み直す"
    risks = json.loads(ask["risks"]) if ask["risks"] else []
    if risks or (ask["ask_type"] and ask["ask_type"] not in LEARNABLE_TYPES):
        return f"済んでいなければ、大事な問いなので{human}"
    if ask["ask_type"]:
        return "済んでいなければ、人に聞き直さず、おすすめで決めて進めるか、同じように閉じる（どちらでも問いは閉じる）"
    return (
        f"済んでいなければ、戻せない・外に出る・お金・設計の根っこ・好みに当たる問いだけ、{human}。"
        "ほかは人に聞き直さず、同じように閉じる"
    )


def _stops(conn: sqlite3.Connection, now: datetime, exclude_id: int | None) -> Iterator[Item]:
    if config.WAIT_RECHECK_DAYS <= 0:
        return
    for a in conn.execute(
        """
        SELECT a.id, a.title, a.stop_reason, a.stop_reason_at FROM activities a
        WHERE a.stop_holder = 'human' AND a.status IN ('pending', 'in_progress') AND a.stop_reason_at <= ? AND a.id <> ?
          AND NOT EXISTS (SELECT 1 FROM ask_blocks b JOIN asks k ON k.id = b.ask_id
                          WHERE b.activity_id = a.id AND k.status = 'open')
        """,
        (_days_ago(now, config.WAIT_RECHECK_DAYS), exclude_id or 0),
    ).fetchall():
        idle = days_since(now, a["stop_reason_at"])
        yield Item("stop", a["id"], idle, (
            f"人の手を待つと書かれたまま{idle}日たっている。\n- {format_readable_id(a['id'], a['title'])}\n"
            f"待ち: {_cut(a['stop_reason'], 160)}\n"
            f'記録と実物を見て、済んでいれば update_activity({a["id"]}, stop_reason="")で消して続きを進めるか完了にする。'
            f"済んでいなければ、戻せない・外に出る・お金・設計の根っこ・好みに当たる待ちだけ、人にこの1件だけ{_THREE_ANSWERS}で聞き、"
            f"まだ要るなら stop_reason を書き直す。ほかは人に聞かずにやめる: {_shelve_how(conn, [a['id']])}"
        ))


# ---- 食い違ったままの決定の組 ----


def _decision_lines(conn: sqlite3.Connection, *ids: int) -> str:
    return "\n".join(
        f"- 決定{i}: {_cut(conn.execute('SELECT decision FROM decisions WHERE id = ?', (i,)).fetchone()[0], 120)}" for i in ids
    )


def _conflicts(conn: sqlite3.Connection, now: datetime, exclude_id: int | None) -> Iterator[Item]:
    for r in conn.execute(
        f"""
        SELECT e.source_id, e.target_id, e.created_at FROM decision_supersedes e
        WHERE e.kind = 'destabilizes' AND e.created_at <= ?
          AND NOT EXISTS (SELECT 1 FROM decision_destabilization_resolutions x
                          WHERE x.source_id = e.source_id AND x.target_id = e.target_id)
          AND EXISTS (SELECT 1 FROM decisions d WHERE d.id = e.source_id AND {LIVING_DECISION})
          AND EXISTS (SELECT 1 FROM decisions d WHERE d.id = e.target_id AND {LIVING_DECISION})
        """,
        (_days_ago(now, SETTLE_DAYS),),
    ).fetchall():
        source, target = r["source_id"], r["target_id"]
        idle = days_since(now, r["created_at"])
        yield Item("conflict", source, idle, (
            f"後の決定が前の決定を揺らがせたまま、{idle}日どちらにするか決まっていない。\n"
            f"{_decision_lines(conn, source, target)}\n"
            f'get_by_idsで両方の理由を読み、前の決定がそのまま成り立つなら resolve_destabilization({source}, {target}, "reaffirmed", note=わけ)、'
            '直すなら add_decisions で書いて "revised"、もう成り立たないなら "retracted"。'
            "人が決めたことどうしがぶつかり、記録からどちらか分からないときだけ人に聞く"
        ), other_id=target)


def _unsettled(conn: sqlite3.Connection, now: datetime, exclude_id: int | None) -> Iterator[Item]:
    for r in conn.execute(
        f"""
        SELECT w.id, w.decision_id, w.reason, w.replied_at, a.id AS activity_id, a.title
        FROM warnings w JOIN activities a ON a.id = w.activity_id
        WHERE w.role = 'partner' AND w.verdict = 'conflict' AND w.near_decision_id IS NULL AND w.replied_at <= ?
          AND a.status NOT IN ('completed', 'shelved') AND a.id <> ?
          AND EXISTS (SELECT 1 FROM decisions d WHERE d.id = w.decision_id AND {LIVING_DECISION})
        """,
        (_days_ago(now, SETTLE_DAYS), exclude_id or 0),
    ).fetchall():
        idle = days_since(now, r["replied_at"])
        yield Item("unsettled", r["id"], idle, (
            f"決定と作業が食い違うと返事があったまま、{idle}日片付いていない。\n{_decision_lines(conn, r['decision_id'])}\n"
            f"- {format_readable_id(r['activity_id'], r['title'])}\n食い違い: {_cut(r['reason'], 120)}\n"
            f"両方を読み、決定を直すなら add_decisions（supersedes=[{r['decision_id']}]）。作業を合わせるか、もう食い違っていなければ、"
            f'check_in({r["activity_id"]}) で開いて直し、reply_warning({r["id"]}, "compatible", わけ)。'
            "人が決めたことを変えるときだけ人に聞く"
        ))


# ---- 止まっているのに、自動では閉じられない作業 ----

_BLOCKER_LABELS = {
    "goal": "判定していないgoalがある",
    "bound": "ほかのgoalの条件に結ばれている",
    "sibling": "同じgoalに終わっていない作業がある",
    "followup": "この後に立てた作業がつながっている",
    "domain": "領域が付いていない",
}
# 止まっているわけがあるので渡さない（pin・依存・返事待ちは、それぞれの仕組みが受け持つ）
_LEAVE_ALONE = {"pinned", "dependency", "ask"}


def _stalled(conn: sqlite3.Connection, now: datetime) -> Iterator[tuple[sqlite3.Row, set[str], bool]]:
    """進みが自動クローズの日数以上止まった、開いている作業（行, 領域, 続いているプロジェクトか）。"""
    limits = [d for d in (config.STALE_AUTOCLOSE_DAYS, config.PROJECT_STALE_DAYS) if d > 0]
    if not limits:
        return
    status, params = autoclose.status_clause("stale", now)
    cutoff = _days_ago(now, min(limits))
    rows = conn.execute(
        f"SELECT * FROM (SELECT a.id, a.title, {PROGRESS_SQL} AS progress_at FROM activities a "
        f"WHERE {status} AND a.created_at <= ?) WHERE progress_at <= ?",
        (*params, cutoff, cutoff),
    ).fetchall()
    non_project = autoclose.find_non_project_domains(conn) if rows else set()
    for row in rows:
        domains = _domains(conn, row["id"])
        project = bool(domains) and not domains <= non_project
        limit = config.PROJECT_STALE_DAYS if project else config.STALE_AUTOCLOSE_DAYS
        if limit > 0 and row["progress_at"] <= _days_ago(now, limit):
            yield row, domains, project


def _closes(conn: sqlite3.Connection, now: datetime, exclude_id: int | None) -> Iterator[Item]:
    ready = {
        g["id"] for g in _open_goals(conn, now, exclude_id) if not g["elsewhere"]
    }  # 判定・確認として渡すgoal
    non_project = None
    for row, domains, project in _stalled(conn, now):
        if row["id"] == exclude_id or domains & config.AUTOCLOSE_KEEP_DOMAINS:
            continue
        goal = conn.execute(
            "SELECT g.id, g.handle FROM goal_activities ga JOIN goals g ON g.id = ga.goal_id WHERE ga.activity_id = ?",
            (row["id"],),
        ).fetchone()
        if goal and (goal["id"] in ready or goal["handle"].startswith(AUTO_BUNDLE_HANDLE_PREFIX)):
            continue
        if non_project is None:
            non_project = autoclose.find_non_project_domains(conn)
        find = autoclose.project_stale_blockers_with_conn if project else autoclose.stale_blockers_with_conn
        blockers = find(conn, row["id"], non_project)
        if _LEAVE_ALONE & set(blockers) or conn.execute(
            "SELECT 1 FROM activities WHERE id = ? AND stop_holder = 'human'", (row["id"],)
        ).fetchone():
            continue
        idle = days_since(now, row["progress_at"])
        why = "・".join(_BLOCKER_LABELS[b] for b in blockers) or "題や説明が直されたか、止まっているわけが書かれてから日が浅い"
        yield Item("close", row["id"], idle, (
            f"{idle}日仕事が進んでいない（{why}ので、自動では閉じていない）。\n- {format_readable_id(row['id'], row['title'])}\n"
            f'記録と実物を見て、済んでいれば update_activity({row["id"]}, status="completed", closed_by="claude", closed_reason=見たもの)。'
            "一部だけ残っていれば、残りを add_activity で切り出してから完了にする。進める予定が無ければ "
            'status="shelved" と stop_reason=何が起きたら再開するか, stop_holder="claude"。'
            "続けるなら、棚上げにせず stop_reason と stop_holder に止まっているわけだけ書く"
        ))


_SOURCES: dict[str, Callable[[sqlite3.Connection, datetime, int | None], Iterator[Item]]] = {
    "judge": _judge,
    "ask": _asks,
    "confirm": _confirm,
    "conflict": _conflicts,
    "unsettled": _unsettled,
    "stop": _stops,
    "close": _closes,
}


# ---- 渡す ----


def _resting(conn: sqlite3.Connection, kind: str, now: datetime) -> set[tuple[int, int]]:
    """渡したばかりなので、まだもう一度渡さないもの。"""
    return {
        (r["target_id"], r["other_id"])
        for r in conn.execute(
            """
            SELECT target_id, other_id, outcome, MAX(shown_at) AS shown_at, COUNT(*) AS tries
            FROM tidy_handouts WHERE kind = ? GROUP BY target_id, other_id
            """,
            (kind,),
        )
        if r["shown_at"]
        > _days_ago(now, LONG_REST_DAYS if r["outcome"] == "kept" or r["tries"] >= MAX_TRIES else REST_DAYS)
    }


def take_with_conn(
    conn: sqlite3.Connection, now: datetime, session_id: str | None, *, exclude_id: int | None = None
) -> Item | None:
    """渡す1件を選び、渡した記録を書いて返す（commitは呼び出し側）。渡すものが無ければNone。

    種類は、最後に渡したのが一番古いものから順に見る（1つの種類が溜まっていても、ほかの種類が埋もれない）。
    種類の中では、長く止まっているものから。
    """
    record_outcomes_with_conn(conn, None)
    conn.execute(
        "UPDATE tidy_handouts SET outcome = 'unhandled' WHERE outcome IS NULL AND shown_at <= ?",
        (_days_ago(now, REST_DAYS),),
    )
    seen = conn.execute("SELECT COALESCE(MAX(id), 0) FROM tidy_handouts").fetchone()[0]
    if conn.execute(
        "SELECT 1 FROM tidy_handouts WHERE session_id IS ? AND shown_at > datetime(?, ?)",
        (session_id, _days_ago(now, 0), f"-{SAME_WINDOW_HOURS} hours"),
    ).fetchone():
        return None
    last = dict(conn.execute("SELECT kind, MAX(id) FROM tidy_handouts GROUP BY kind").fetchall())
    for kind in sorted(_SOURCES, key=lambda k: last.get(k, 0)):
        resting = _resting(conn, kind, now)
        items = [i for i in _SOURCES[kind](conn, now, exclude_id) if (i.target_id, i.other_id) not in resting]
        if not items:
            continue
        item = max(items, key=lambda i: (i.idle_days, -i.target_id))
        # 同時に作業を開いた窓が先に取っていたら、同じものを二重に渡さないよう今回は渡さない
        cursor = conn.execute(
            "INSERT INTO tidy_handouts (kind, target_id, other_id, session_id, shown_at) "
            "SELECT ?, ?, ?, ?, ? WHERE (SELECT COALESCE(MAX(id), 0) FROM tidy_handouts) = ?",
            (kind, item.target_id, item.other_id, session_id, _days_ago(now, 0), seen),
        )
        return item if cursor.rowcount == 1 else None
    return None


# ---- 結果 ----


def _exists(conn: sqlite3.Connection, sql: str, *params) -> bool:
    return conn.execute(sql, params).fetchone() is not None


def _activity_outcome(conn: sqlite3.Connection, activity_id: int, shown_at: str) -> str | None:
    row = conn.execute(
        f"SELECT a.status, a.stop_reason_at, a.stop_holder, {PROGRESS_SQL} AS progress_at FROM activities a WHERE a.id = ?",
        (activity_id,),
    ).fetchone()
    if row is None or row["status"] == "completed":
        return "done"
    if row["status"] == "shelved":
        return "shelved"
    if (row["stop_reason_at"] or "") >= shown_at or row["progress_at"] >= shown_at:
        return "kept"
    return None


def _goal_outcome(conn: sqlite3.Connection, h: sqlite3.Row) -> str | None:
    goal = conn.execute("SELECT closed FROM goals WHERE id = ?", (h["target_id"],)).fetchone()
    if goal is None or goal["closed"] or _exists(
        conn, "SELECT 1 FROM goal_conditions WHERE goal_id = ? AND updated_at >= ?", h["target_id"], h["shown_at"]
    ):
        return "done"
    outcomes = {
        _activity_outcome(conn, r[0], h["shown_at"])
        for r in conn.execute("SELECT activity_id FROM goal_activities WHERE goal_id = ?", (h["target_id"],)).fetchall()
    }
    if "kept" in outcomes:
        return "kept"
    return None if None in outcomes else "shelved" if "shelved" in outcomes else "done"


def _ask_outcome(conn: sqlite3.Connection, h: sqlite3.Row) -> str | None:
    ask = conn.execute("SELECT status, last_seen_at FROM asks WHERE id = ?", (h["target_id"],)).fetchone()
    if ask is None or ask["status"] != "open":
        return "done"
    if ask["last_seen_at"] >= h["shown_at"] or _exists(
        conn,
        "SELECT 1 FROM ask_blocks b JOIN activities a ON a.id = b.activity_id WHERE b.ask_id = ? AND a.stop_reason_at >= ?",
        h["target_id"], h["shown_at"],
    ):
        return "kept"
    return None


def _stop_outcome(conn: sqlite3.Connection, h: sqlite3.Row) -> str | None:
    if _exists(
        conn, "SELECT 1 FROM activities WHERE id = ? AND status NOT IN ('completed', 'shelved') AND stop_holder IS NOT 'human'",
        h["target_id"],
    ):
        return "done"
    return _activity_outcome(conn, h["target_id"], h["shown_at"])


def _living(conn: sqlite3.Connection, decision_id: int) -> bool:
    return _exists(conn, f"SELECT 1 FROM decisions d WHERE d.id = ? AND {LIVING_DECISION}", decision_id)


def _conflict_outcome(conn: sqlite3.Connection, h: sqlite3.Row) -> str | None:
    pair = (h["target_id"], h["other_id"])
    open_edge = _exists(
        conn, "SELECT 1 FROM decision_supersedes WHERE source_id = ? AND target_id = ? AND kind = 'destabilizes'", *pair
    ) and not _exists(
        conn, "SELECT 1 FROM decision_destabilization_resolutions WHERE source_id = ? AND target_id = ?", *pair
    )
    return None if open_edge and all(_living(conn, i) for i in pair) else "done"


def _unsettled_outcome(conn: sqlite3.Connection, h: sqlite3.Row) -> str | None:
    w = conn.execute(
        "SELECT w.decision_id, w.verdict, a.status FROM warnings w JOIN activities a ON a.id = w.activity_id WHERE w.id = ?",
        (h["target_id"],),
    ).fetchone()
    if w is None or w["verdict"] != "conflict" or w["status"] == "completed" or not _living(conn, w["decision_id"]):
        return "done"
    return "shelved" if w["status"] == "shelved" else None


_OUTCOMES: dict[str, Callable[[sqlite3.Connection, sqlite3.Row], str | None]] = {
    "judge": _goal_outcome,
    "confirm": _goal_outcome,
    "ask": _ask_outcome,
    "stop": _stop_outcome,
    "conflict": _conflict_outcome,
    "unsettled": _unsettled_outcome,
    "close": lambda conn, h: _activity_outcome(conn, h["target_id"], h["shown_at"]),
}


def record_outcomes_with_conn(conn: sqlite3.Connection, session_id: str | None) -> int:
    """渡したまま結果の付いていないものを今の状態と見比べ、片付いていれば結果を書く。書いた件数を返す。"""
    count = 0
    for h in conn.execute(
        "SELECT id, kind, target_id, other_id, shown_at FROM tidy_handouts WHERE outcome IS NULL"
    ).fetchall():
        if outcome := _OUTCOMES[h["kind"]](conn, h):
            count += conn.execute(
                "UPDATE tidy_handouts SET outcome = ?, done_at = CURRENT_TIMESTAMP, done_session_id = ? "
                "WHERE id = ? AND outcome IS NULL",
                (outcome, session_id, h["id"]),
            ).rowcount
    return count


# ---- 数 ----


def kept_domain_backlog(conn: sqlite3.Connection) -> dict[str, int]:
    """閉じないと決めた領域ごとの、自動クローズの日数以上止まっている作業の件数。"""
    counts = dict.fromkeys(sorted(config.AUTOCLOSE_KEEP_DOMAINS), 0)
    for _row, domains, _project in _stalled(conn, datetime.now(UTC)):
        for domain in domains & config.AUTOCLOSE_KEEP_DOMAINS:
            counts[domain] += 1
    return counts
