"""作業の行と詳細欄を組み立てる純粋関数群（画面に依存しない）。

文字幅・折り返し・Markdownは text を使う。担い手ごとの様式（HUMAN など）は
描画側（TUIの palette）が色に置き換える。
"""
from __future__ import annotations

from src.cli.core.glyphs import (
    CHECK_MET,
    CHECK_OPEN,
    CHECK_WAIVED,
    KIND_GLYPHS,
    check_mark,
)
from src.cli.core.text import (  # noqa: F401  # 描画側がこのモジュール経由で使う
    ACCENT,
    BOLD,
    CODE,
    DIM,
    HEADING,
    NORMAL,
    Line,
    Segment,
    local_time,
    parse_inline,
    plain,
    plain_title,
    render_markdown,
    text_width,
    truncate,
    wrap_segments,
)
from src.cli.core.text import age_text as utc_age_text
from src.cli.core.work import KIND_LABELS as _KIND_LABELS
from src.cli.core.work import STATUS_LABELS

__all__ = [
    "ACCENT",
    "BOLD",
    "CODE",
    "DIM",
    "HEADING",
    "NORMAL",
    "Line",
    "local_time",
    "plain",
    "render_markdown",
    "text_width",
    "truncate",
    "wrap_segments",
]

# 担い手・状態ごとの様式。描画側が色に置き換える。
HUMAN = "holder_human"
EXTERNAL = "holder_external"
CLAUDE = "holder_claude"
QUIET = "holder_none"
LIVE = "live"
STALLED = "stalled"
DONE = "done"
FOCUS = "focus"

HOLDER_STYLES = {"human": HUMAN, "external": EXTERNAL, "claude": CLAUDE, "none": QUIET}
_ACTOR_LABELS = {"human": "You", "external": "External", "claude": "Claude"}
MET = "met"
NOT_MET = "open"
WAIVED = "waived"
_CHECK_MARKS = {MET: CHECK_MET, NOT_MET: CHECK_OPEN, WAIVED: CHECK_WAIVED}
_SPARK = "▁▂▃▄▅▆▇█"
SPARK_DAYS = 7



def work_title(item: dict) -> str:
    """一覧の題。頭の「[統合]」は外し、ほかの作業と混ざって並ぶので統合には ✷ を付ける。"""
    raw = str(item.get("title") or "")
    title = plain_title(raw)
    orch = "orch" in (item.get("tags") or []) or raw.lstrip().startswith("[統合]") or bool(item.get("is_orch"))
    return f"✷ {title}" if orch else title

def age_text(hours: int | None) -> str:
    """最後に触れてからの時間を短く。"""
    if hours is None:
        return "?"
    if hours < 1:
        return "<1h"
    if hours < 48:
        return f"{hours}h"
    return f"{hours // 24}d"


def spark(days: list[int] | None, width: int = SPARK_DAYS) -> str:
    """直近の日ごとのログ数を小さな棒にする（記録が無い日は・）。"""
    values = list(days or [])[-width:]
    values = [0] * (width - len(values)) + values
    top = max(values) or 1
    return "".join("·" if v == 0 else _SPARK[min(len(_SPARK) - 1, (v * len(_SPARK) - 1) // top)] for v in values)


def stop_style(item: dict) -> str:
    stop = item.get("stop") or {}
    kind = stop.get("kind")
    if kind == "done":
        return DONE
    if kind == "stalled":
        return STALLED
    if kind in ("live", "working"):
        return LIVE
    if kind in ("idle", "resting"):
        return QUIET
    return HOLDER_STYLES.get(stop.get("holder", "none"), QUIET)


def children_text(summary: dict | None, labels: dict[str, str]) -> str:
    """子の内訳「子4（開3）: 人の作業待ち1・止まってる1」。完了は数だけ。"""
    if not summary:
        return ""
    parts = [
        f"{labels.get(kind, kind)}{count}"
        for kind, count in sorted(summary["by_kind"].items(), key=lambda kv: -kv[1])
        if kind != "done"
    ]
    head = f"{summary['total']} children ({summary['open']} open)"
    return head + (": " + " · ".join(parts) if parts else "")


def row_line(item: dict, width: int, *, labels: dict[str, str], selected: bool = False) -> Line:
    """一覧の1行: ◐ #id 題名 ……  ▁▃· 経過。止まり方は記号と色だけで示す。選んだ印は描画側（行の並び）が付ける。"""
    stop = item.get("stop") or {}
    style = stop_style(item)
    glyph = KIND_GLYPHS.get(stop.get("kind", ""), "?")
    ident = f"#{item['id']} "
    tail_spark = spark(item.get("log_days"))
    tail_age = f" {age_text(item.get('hours_since_touch')):>4}"
    show_spark = width >= 72
    fixed = 2 + text_width(ident) + text_width(tail_age)
    if show_spark:
        fixed += 1 + text_width(tail_spark)
    room = width - fixed
    title = work_title(item)
    title_style = BOLD if selected else (DONE if stop.get("kind") == "done" else NORMAL)
    shown = truncate(title, max(room, 1))
    line: Line = [(glyph + " ", style), (ident, DIM), (shown, title_style)]
    rest = room - text_width(shown)
    line.append((" " * max(rest, 0), NORMAL))
    if show_spark:
        line.append((" " + tail_spark, LIVE if any(item.get("log_days") or []) else DIM))
    line.append((tail_age, DIM))
    return line


def _section(out: list[Line], title: str, width: int) -> None:
    if out and out[-1]:
        out.append([])
    label = f"{title} "
    out.append([(label, HEADING), ("─" * max(width - text_width(label), 0), DIM)])


def _ref(items: dict[int, dict], activity_id: int) -> Line:
    item = items.get(activity_id)
    if item is None:
        return [(f"#{activity_id}", DIM)]
    stop = item.get("stop") or {}
    return [
        (KIND_GLYPHS.get(stop.get("kind", ""), "?") + " ", stop_style(item)),
        (f"#{activity_id} ", DIM),
        (work_title(item), NORMAL),
        (f"  {_KIND_LABELS.get(stop.get('kind', ''), stop.get('label') or '')}", stop_style(item)),
    ]


def _ref_lines(out: list[Line], title: str, ids: list[int], items: dict[int, dict], width: int) -> None:
    if not ids:
        return
    _section(out, title, width)
    for activity_id in ids:
        out.extend(wrap_segments(_ref(items, activity_id), width, ("  ", NORMAL), ("    ", NORMAL)))


HARNESS_LABELS = {"claude_code": "Claude", "claude-code": "Claude", "codex": "Codex"}


def harness_label(harness: str | None) -> str:
    return HARNESS_LABELS.get(harness or "", (harness or "?").replace("_", " ").title())


def session_name(session: dict) -> str:
    """セッションの短い名前: 別名があれば別名、無ければ短いid。"""
    return str(session.get("alias") or session.get("short_id") or "?")


def session_line(session: dict, indent: str = "  ") -> Line:
    """セッション1つの行: ● Claude  investigate-42  build-box  12m ago。"""
    harness = harness_label(session.get("harness"))
    style = LIVE if session.get("alive") else DIM
    when = utc_age_text(session.get("last_heartbeat_at") or session.get("last_checkin_at"))
    line: Line = [
        (indent + ("●" if session.get("alive") else "○") + " ", style),
        (f" {harness} ", "codex" if harness == "Codex" else "claude_badge"),
        (" " + session_name(session), BOLD if session.get("alive") else DIM),
        (f"  {session.get('host') or '?'}", DIM),
    ]
    if when:
        line.append((f"  {when}", DIM))
    if not session.get("alive"):
        line.append(("  ended", DIM))
    return line


def condition_state(c: dict) -> str:
    """条件が満たされたか（MET）・まだか（NOT_MET）・要らなくなったか（WAIVED）。

    作業に束縛された条件は、束縛先の作業が完了していれば満たしたとみなす（判定前は条件の状態が
    openのままのことがあるため）。要らなくなった条件は満たしたとは数えない。"""
    state = c.get("state")
    if state == "waived":
        return WAIVED
    if state == "satisfied":
        return MET
    if c.get("bound_type") == "activity" and c.get("bound_status") == "completed":
        return MET
    return NOT_MET


def condition_mark(c: dict) -> str:
    return check_mark(_CHECK_MARKS[condition_state(c)])


def checklist_lines(goal: dict | None, width: int, limit: int | None = None) -> list[Line]:
    """goalの条件を1つ1行で、■ 満たした・□ まだ・⊟ 要らなくなった の印を付けて並べる。条件が無ければ空。

    limitを渡すと、その数の条件まで並べ、残りは「+N more conditions」の1行にする。"""
    out: list[Line] = []
    conditions = list((goal or {}).get("conditions") or [])
    shown = conditions if limit is None else conditions[:limit]
    for c in shown:
        state = condition_state(c)
        mark = condition_mark(c)
        style = HOLDER_STYLES.get(c.get("actor"), NORMAL) if state == NOT_MET else DIM
        out.extend(wrap_segments([(c.get("statement") or "", NORMAL if state == NOT_MET else DIM)], width, (f"{mark} ", style)))
    if len(conditions) > len(shown):
        out.append([(f"+{len(conditions) - len(shown)} more conditions", DIM)])
    return out


def condition_lines(goal: dict, width: int, resolvable: list[int]) -> list[Line]:
    """goalの条件を1つ1行で。人・外部が持つ開いた条件には y/n で選ぶ番号を振る。"""
    out: list[Line] = []
    numbers = {cid: n for n, cid in enumerate(resolvable, start=1)}
    for c in goal.get("conditions") or []:
        mark = condition_mark(c)
        actor = _ACTOR_LABELS.get(c.get("actor"), c.get("actor") or "?")
        number = numbers.get(c["id"])
        lead = f"[{number}] " if number else "    "
        text = c.get("statement") or ""
        if c.get("bound_type") == "activity" and c.get("bound_id"):
            status = STATUS_LABELS.get(c.get("bound_status") or "", c.get("bound_status") or "?")
            text += f"  → #{c['bound_id']} ({status})"
        elif c.get("bound_type") == "ask" and c.get("bound_id"):
            text += f"  → ask #{c['bound_id']} ({c.get('bound_status') or '?'})"
        if condition_state(c) == WAIVED:
            text += "  (not needed)"
        is_open = condition_state(c) == NOT_MET
        style = HOLDER_STYLES.get(c.get("actor"), NORMAL) if is_open else DIM
        out.extend(
            wrap_segments([(text, NORMAL if is_open else DIM)], width, (f"  {lead}{mark} {actor}: ", style))
        )
        if c.get("note"):
            indent = " " * text_width(f"  {lead}{mark} ")
            out.extend(wrap_segments([(c["note"], DIM)], width, (indent, DIM)))
    return out


def _pr_label(pr: dict, pr_states: dict[str, str]) -> str:
    state = pr_states.get(pr["url"])
    return f"{pr['owner']}/{pr['repo']}#{pr['number']}" + (f"  {state}" if state else "")


def detail_lines(
    item: dict,
    items: dict[int, dict],
    width: int,
    labels: dict[str, str],
    resolvable: list[int],
    progress: dict | None = None,
    pr_states: dict[str, str] | None = None,
) -> list[Line]:
    """詳細欄: いま → 条件 → 最後にやったこと → ブランチ・PR → 記録 → ask → つながり → 説明。

    「タスクを振ったけど、どこまでやったっけ」が1画面で読めるように、終わったこと（条件の済み・
    ログ）と残り（まだの条件・子）と、コードの在り処（ブランチ・PR・作業した場所）を先に置く。
    """
    pr_states = pr_states or {}
    out: list[Line] = []
    stop = item.get("stop") or {}
    style = stop_style(item)
    out.extend(wrap_segments([(work_title(item), HEADING)], width, (f"#{item['id']} ", DIM)))
    meta = (
        f"{STATUS_LABELS.get(item.get('status') or '', item.get('status'))} · "
        f"last touched {local_time(item.get('last_touch_at'))} ({age_text(item.get('hours_since_touch'))} ago) · "
        f"created {local_time(item.get('created_at'))}"
    )
    out.extend(wrap_segments([(meta, DIM)], width))
    if item.get("tags"):
        out.extend(wrap_segments([(" ".join(item["tags"]), DIM)], width))

    _section(out, "Now", width)
    glyph = KIND_GLYPHS.get(stop.get("kind", ""), "?")
    label = labels.get(stop.get("kind", ""), stop.get("label") or "")
    out.append([(f"{glyph} {label}", style)])
    session = item.get("session")
    if session:
        where = session.get("host") or "some machine"
        since = utc_age_text(session.get("started_at"))
        out.append([(f"  {where}", LIVE), (f" · since {since}" if since else "", DIM)])
    sessions = item.get("sessions") or []
    if sessions:
        _section(out, "Sessions  m to message", width)
        for sess in sessions:
            out.append(session_line(sess))
    if stop.get("reason"):
        out.extend(wrap_segments(parse_inline(stop["reason"]), width, ("  ", NORMAL)))
    if stop.get("order_reason"):
        out.extend(wrap_segments([(stop["order_reason"], DIM)], width, ("  ", NORMAL)))
    if stop.get("human_waits"):
        waits = stop["human_waits"]
        rest = f"  +{waits['count'] - 1} more" if waits["count"] > 1 else ""
        out.extend(wrap_segments([(waits["first"] + rest, HUMAN)], width, ("  Also waiting on you: ", HUMAN)))
    if stop.get("stale_reason") and stop["stale_reason"] not in (stop.get("reason") or ""):
        out.extend(wrap_segments([(stop["stale_reason"], DIM)], width, ("  Reason given before it stopped: ", DIM)))
    roots = stop.get("root_causes") or []
    if roots:
        more = (stop.get("root_cause_count") or len(roots)) - len(roots)
        _ref_lines(out, "Root causes  o to jump" + (f"  +{more} more" if more > 0 else ""), roots, items, width)

    goal = item.get("goal")
    if goal and goal.get("conditions"):
        verdict = ""
        if goal.get("closed") and goal.get("verdict"):
            verdict = "  verdict: " + ("achieved" if goal["verdict"] == "achieved" else "failed")
        elif goal.get("closed"):
            verdict = "  closed"
        elif goal.get("verdict"):
            # 判定の後に開き直したgoal（verdictは前の判定のまま残る）
            verdict = "  being judged again"
        hint = "  y done / n not needed" if resolvable else ""
        # 済んだ数や割合の棒は出さない（要らなくなった条件も済みに数えてしまう）。条件そのものを並べる
        _section(out, f"Conditions{verdict}{hint}", width)
        if goal.get("statement"):
            out.extend(wrap_segments(parse_inline(goal["statement"]), width, ("  ", DIM)))
        out.extend(condition_lines(goal, width, resolvable))

    logs = (progress or {}).get("logs")
    last = logs[0] if logs else item.get("last_log")
    _section(out, "Last done", width)
    if last:
        out.extend(wrap_segments([(last.get("title") or "(untitled)", BOLD)], width, (f"  {local_time(last.get('created_at'))}  ", DIM)))
        if last.get("excerpt"):
            for line in render_markdown(last["excerpt"], width - 4)[:6]:
                out.append([("    ", NORMAL), *[(t, DIM if st == NORMAL else st) for t, st in line]])
    else:
        out.append([("  No logs", DIM)])

    if progress is not None:
        prs = progress.get("prs") or []
        branches = progress.get("branches") or []
        sessions = progress.get("sessions") or []
        if prs or branches or sessions:
            hint = "  P to check PR states" if prs else ""
            _section(out, f"Branches · PRs · where it ran{hint}", width)
            for pr in prs[:6]:
                state = pr_states.get(pr["url"], "")
                pr_style = {"merged": DONE, "closed": DIM}.get(state.split(" ")[0] if state else "", ACCENT)
                out.extend(wrap_segments([(_pr_label(pr, pr_states), pr_style)], width, ("  PR  ", DIM)))
            for branch in branches[:6]:
                out.extend(wrap_segments([(branch, NORMAL)], width, ("  ⎇   ", DIM)))
            for session in sessions[:3]:
                where = ":".join(x for x in (session.get("host"), session.get("cwd")) if x) or "?"
                when = local_time(session.get("last_heartbeat_at") or session.get("last_checkin_at"))
                state = "ended" if session.get("ended") else "alive"
                out.extend(wrap_segments([(f"{where}  {when} {state}", NORMAL)], width, ("  ▣   ", DIM)))
        if logs:
            count = progress.get("log_count") or len(logs)
            _section(out, f"Logs, newest first {len(logs)}/{count}", width)
            for log in logs:
                out.extend(
                    wrap_segments([(log.get("title") or "(untitled)", NORMAL)], width, (f"  {local_time(log.get('created_at'))}  ", DIM))
                )
        decisions = progress.get("decisions") or []
        if decisions:
            _section(out, "Decisions", width)
            for d in decisions:
                out.extend(wrap_segments([(d.get("title") or "", NORMAL)], width, (f"  {local_time(d.get('created_at'))}  ", DIM)))
        materials = progress.get("materials") or []
        if materials:
            _section(out, "Materials", width)
            for m in materials:
                out.extend(wrap_segments([(m.get("title") or "", NORMAL)], width, (f"  {local_time(m.get('updated_at'))}  ", DIM)))
    else:
        out.append([("  Reading the records…", DIM)])

    asks = item.get("asks") or []
    if asks:
        _section(out, "Open asks  a to answer", width)
        for ask in asks:
            out.extend(wrap_segments([(f"ask #{ask['id']}  {local_time(ask.get('first_seen_at'))}", DIM)], width, ("  ", NORMAL)))
            for line in render_markdown(ask.get("question") or "", width - 2)[:8]:
                out.append([("  ", NORMAL), *line])

    summary = item.get("children_summary")
    if summary:
        _ref_lines(out, children_text(summary, labels), item.get("children") or [], items, width)
    _ref_lines(out, "Depends on", item.get("depends_on") or [], items, width)
    _ref_lines(out, "Waiting on this", item.get("blocks") or [], items, width)
    _ref_lines(out, "Parents  u to jump", item.get("parents") or [], items, width)

    if item.get("description"):
        _section(out, "Description", width)
        out.extend(render_markdown(item["description"], width))
        if item.get("description_truncated"):
            out.append([("(cut short)", DIM)])
    return out
