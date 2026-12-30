"""作業ボードの行と詳細欄を組み立てる純粋関数群（cursesに依存しない）。

文字幅・折り返し・Markdownはaskボードのrenderを使う。担い手ごとの様式（HUMAN など）は
描画側（app.py）が色に置き換える。
"""
from __future__ import annotations

from src.ask_board.render import (  # noqa: F401  # 描画側がこのモジュール経由で使う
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
    render_markdown,
    text_width,
    truncate,
    wrap_segments,
)
from src.work_board.state import HOLDER_LABELS, STATUS_LABELS, Row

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
# 止まり方の記号（agent-deck の ● 動いている / ◐ 人待ち / ○ 何もしていない / ✕ 異常 に倣う）
KIND_GLYPHS = {
    "ask": "◐",
    "human": "◐",
    "external": "◒",
    "halted": "✕",
    "dep": "↳",
    "children": "↳",
    "close": "◆",
    "judge": "◆",
    "stalled": "✕",
    "unstarted": "○",
    "live": "●",
    "working": "●",
    "idle": "○",
    "resting": "◌",
    "done": "✓",
}
_ACTOR_LABELS = {"human": "人", "external": "外部", "claude": "Claude"}
_STATE_MARKS = {"open": "□", "satisfied": "■", "waived": "－"}
_SPARK = "▁▂▃▄▅▆▇█"
SPARK_DAYS = 7
_BADGE_WIDTH = 12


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


def _pad(text: str, width: int) -> str:
    text = truncate(text, width)
    return text + " " * max(width - text_width(text), 0)


def _tree_prefix(row: Row) -> str:
    if row.depth == 0:
        return ("▾ " if row.expanded else "▸ ") if row.expandable else "  "
    guides = "".join("│ " if g else "  " for g in row.guides)
    branch = "└─" if row.last else "├─"
    mark = ("▾" if row.expanded else "▸") if row.expandable else "─"
    return f"{guides}{branch}{mark} "


def children_text(summary: dict | None, labels: dict[str, str]) -> str:
    """子の内訳「子4（開3）: 人の作業待ち1・止まってる1」。完了は数だけ。"""
    if not summary:
        return ""
    parts = [
        f"{labels.get(kind, kind)}{count}"
        for kind, count in sorted(summary["by_kind"].items(), key=lambda kv: -kv[1])
        if kind != "done"
    ]
    head = f"子{summary['total']}（開{summary['open']}）"
    return head + (": " + "・".join(parts) if parts else "")


def row_reason(item: dict, labels: dict[str, str]) -> str:
    """一覧の行の右側に出す一言。止まっていればその理由、動いていれば最後のログ。

    人の番の上の数件には並べた理由を、AIの番で人の待ちも残る作業にはその件数を頭に付ける。
    """
    stop = item.get("stop") or {}
    head = ""
    if stop.get("order_reason"):
        head = f"［{stop['order_reason']}］"
    elif stop.get("human_waits"):
        head = f"［人の待ち{stop['human_waits']['count']}件］"
    return head + _plain_reason(item, stop, labels)


def _plain_reason(item: dict, stop: dict, labels: dict[str, str]) -> str:
    if stop.get("kind") == "children":
        return children_text(item.get("children_summary"), labels) or stop.get("reason") or ""
    if stop.get("reason"):
        return stop["reason"]
    last = item.get("last_log")
    if last and last.get("title"):
        return "最後: " + last["title"]
    return ""


def row_line(item: dict, row: Row, width: int, *, tree: bool, labels: dict[str, str], selected: bool = False) -> Line:
    """一覧の1行: ▌ [枝] ◐ 止まり方 #id 題名 …… 理由  ▁▃· 経過。"""
    stop = item.get("stop") or {}
    style = stop_style(item)
    bar = ("▌", FOCUS) if selected else (" ", NORMAL)
    prefix = _tree_prefix(row) if tree else ""
    glyph = KIND_GLYPHS.get(stop.get("kind", ""), "?")
    badge = _pad(stop.get("label") or stop.get("kind") or "?", _BADGE_WIDTH)
    ident = f"#{item['id']} "
    tail_spark = spark(item.get("log_days"))
    tail_age = f" {age_text(item.get('hours_since_touch')):>4}"
    show_spark = width >= 72
    fixed = 1 + text_width(prefix) + 2 + _BADGE_WIDTH + 1 + text_width(ident) + text_width(tail_age)
    if show_spark:
        fixed += 1 + text_width(tail_spark)
    room = width - fixed
    title = item.get("title") or ""
    reason = row_reason(item, labels)
    title_style = BOLD if selected else (DONE if stop.get("kind") == "done" else NORMAL)
    line: Line = [bar, (prefix, DIM), (glyph + " ", style), (badge + " ", style), (ident, DIM)]
    if room <= 6 or not reason:
        shown = truncate(title, max(room, 1))
        line.append((shown, title_style))
        rest = room - text_width(shown)
    else:
        # 並べた理由のある行は、理由が読めるよう題名を少し詰める
        share = 2 if stop.get("order_reason") else 3
        title_room = max(min(text_width(title), room * share // 5), min(room, 10))
        shown = truncate(title, title_room)
        line.append((shown, title_style))
        rest = room - text_width(shown)
        if rest > 6:
            seg = "  " + truncate(reason, rest - 2)
            line.append((seg, DIM))
            rest -= text_width(seg)
    line.append((" " * max(rest, 0), NORMAL))
    if show_spark:
        line.append((" " + tail_spark, LIVE if any(item.get("log_days") or []) else DIM))
    line.append((tail_age, DIM))
    return line


def _holder_text(stop: dict) -> str:
    """詳細欄の「持っている」。根っこの担い手が分かれていれば、それぞれの数を添える。"""
    text = HOLDER_LABELS.get(stop.get("holder", "none"), "?")
    split = stop.get("root_holders") or {}
    if len(split) > 1:
        text += "（根っこ: " + "・".join(f"{HOLDER_LABELS.get(h, h)}{n}" for h, n in split.items()) + "）"
    return text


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
        (item.get("title") or "", NORMAL),
        (f"  {stop.get('label') or ''}", stop_style(item)),
    ]


def _ref_lines(out: list[Line], title: str, ids: list[int], items: dict[int, dict], width: int) -> None:
    if not ids:
        return
    _section(out, title, width)
    for activity_id in ids:
        out.extend(wrap_segments(_ref(items, activity_id), width, ("  ", NORMAL), ("    ", NORMAL)))


def progress_bar(done: int, total: int, width: int = 10) -> str:
    if total <= 0:
        return ""
    filled = round(width * done / total)
    return "■" * filled + "□" * (width - filled)


def condition_done(c: dict) -> bool:
    """条件が済んでいるか。作業に束縛された条件は、束縛先の作業が完了していれば済みとみなす
    （判定前は条件の状態がopenのままのことがあるため）。"""
    if c.get("state") != "open":
        return True
    return c.get("bound_type") == "activity" and c.get("bound_status") == "completed"


def condition_lines(goal: dict, width: int, resolvable: list[int]) -> list[Line]:
    """goalの条件。人・外部が持つ開いた条件には y/n で選ぶ番号を振る。"""
    out: list[Line] = []
    numbers = {cid: n for n, cid in enumerate(resolvable, start=1)}
    for c in goal.get("conditions") or []:
        mark = _STATE_MARKS.get(c.get("state"), "?")
        if c.get("state") == "open" and condition_done(c):
            mark = _STATE_MARKS["satisfied"]
        actor = _ACTOR_LABELS.get(c.get("actor"), c.get("actor") or "?")
        number = numbers.get(c["id"])
        lead = f"[{number}] " if number else "    "
        text = c.get("statement") or ""
        if c.get("bound_type") == "activity" and c.get("bound_id"):
            status = STATUS_LABELS.get(c.get("bound_status") or "", c.get("bound_status") or "?")
            text += f"  → #{c['bound_id']}（{status}）"
        elif c.get("bound_type") == "ask" and c.get("bound_id"):
            text += f"  → ask #{c['bound_id']}（{c.get('bound_status') or '?'}）"
        is_open = not condition_done(c)
        style = HOLDER_STYLES.get(c.get("actor"), NORMAL) if is_open else DIM
        out.extend(
            wrap_segments([(text, NORMAL if is_open else DIM)], width, (f"  {lead}{mark} {actor}: ", style))
        )
        if c.get("note"):
            out.extend(wrap_segments([(c["note"], DIM)], width, ("          ", DIM)))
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
    """詳細欄: いま → 進み具合 → 最後にやったこと → ブランチ・PR → 記録 → ask → つながり → 説明。

    「タスクを振ったけど、どこまでやったっけ」が1画面で読めるように、終わったこと（条件の済み・
    ログ）と残り（開いた条件・子）と、コードの在り処（ブランチ・PR・作業した場所）を先に置く。
    """
    pr_states = pr_states or {}
    out: list[Line] = []
    stop = item.get("stop") or {}
    holder = _holder_text(stop)
    style = stop_style(item)
    out.extend(wrap_segments([(item.get("title") or "", HEADING)], width, (f"#{item['id']} ", DIM)))
    meta = (
        f"{STATUS_LABELS.get(item.get('status') or '', item.get('status'))} · "
        f"最後に動いた {local_time(item.get('last_touch_at'))}（{age_text(item.get('hours_since_touch'))}前） · "
        f"作成 {local_time(item.get('created_at'))}"
    )
    out.extend(wrap_segments([(meta, DIM)], width))
    if item.get("tags"):
        out.extend(wrap_segments([(" ".join(item["tags"]), DIM)], width))

    _section(out, "いま", width)
    glyph = KIND_GLYPHS.get(stop.get("kind", ""), "?")
    out.append([(f"{glyph} {stop.get('label')}", style), (f"  持っている: {holder}", DIM)])
    if stop.get("reason"):
        out.extend(wrap_segments(parse_inline(stop["reason"]), width, ("  ", NORMAL)))
    if stop.get("order_reason"):
        out.extend(wrap_segments([(stop["order_reason"], DIM)], width, ("  ", NORMAL)))
    if stop.get("human_waits"):
        waits = stop["human_waits"]
        rest = f"  ほか{waits['count'] - 1}件" if waits["count"] > 1 else ""
        out.extend(wrap_segments([(waits["first"] + rest, HUMAN)], width, ("  人の待ち: ", HUMAN)))
    if stop.get("stale_reason") and stop["stale_reason"] not in stop["reason"]:
        out.extend(wrap_segments([(stop["stale_reason"], DIM)], width, ("  止まる前に書いた理由: ", DIM)))
    roots = stop.get("root_causes") or []
    if roots:
        more = (stop.get("root_cause_count") or len(roots)) - len(roots)
        _ref_lines(out, "根っこ  o で飛ぶ" + (f"  ほか{more}件" if more > 0 else ""), roots, items, width)

    goal = item.get("goal")
    if goal and goal.get("conditions"):
        conditions = goal["conditions"]
        done = sum(1 for c in conditions if condition_done(c))
        verdict = ""
        if goal.get("closed") and goal.get("verdict"):
            verdict = "  判定: " + ("達成" if goal["verdict"] == "achieved" else "失敗")
        elif goal.get("closed"):
            verdict = "  閉じている"
        elif goal.get("verdict"):
            # 判定の後に開き直したgoal（verdictは前の判定のまま残る）
            verdict = "  判定をやり直し中"
        hint = "  y 済み / n 不要" if resolvable else ""
        _section(out, f"進み具合 {progress_bar(done, len(conditions))} {done}/{len(conditions)}{verdict}{hint}", width)
        if goal.get("statement"):
            out.extend(wrap_segments(parse_inline(goal["statement"]), width, ("  ", DIM)))
        out.extend(condition_lines(goal, width, resolvable))

    logs = (progress or {}).get("logs")
    last = logs[0] if logs else item.get("last_log")
    _section(out, "最後にやったこと", width)
    if last:
        out.extend(wrap_segments([(last.get("title") or "（題なし）", BOLD)], width, (f"  {local_time(last.get('created_at'))}  ", DIM)))
        if last.get("excerpt"):
            for line in render_markdown(last["excerpt"], width - 4)[:6]:
                out.append([("    ", NORMAL), *[(t, DIM if st == NORMAL else st) for t, st in line]])
    else:
        out.append([("  ログが無い", DIM)])

    if progress is not None:
        prs = progress.get("prs") or []
        branches = progress.get("branches") or []
        sessions = progress.get("sessions") or []
        if prs or branches or sessions:
            hint = "  g でPRの状態を見る" if prs else ""
            _section(out, f"ブランチ・PR・作業した場所{hint}", width)
            for pr in prs[:6]:
                state = pr_states.get(pr["url"], "")
                pr_style = {"マージ済み": DONE, "閉じた": DIM}.get(state.split(" ")[0] if state else "", ACCENT)
                out.extend(wrap_segments([(_pr_label(pr, pr_states), pr_style)], width, ("  PR  ", DIM)))
            for branch in branches[:6]:
                out.extend(wrap_segments([(branch, NORMAL)], width, ("  ⎇   ", DIM)))
            for session in sessions[:3]:
                where = ":".join(x for x in (session.get("host"), session.get("cwd")) if x) or "?"
                when = local_time(session.get("last_heartbeat_at") or session.get("last_checkin_at"))
                state = "終わった" if session.get("ended") else "生きている"
                out.extend(wrap_segments([(f"{where}  {when} {state}", NORMAL)], width, ("  ▣   ", DIM)))
        if logs:
            count = progress.get("log_count") or len(logs)
            _section(out, f"記録 新しい順 {len(logs)}/{count}", width)
            for log in logs:
                out.extend(
                    wrap_segments([(log.get("title") or "（題なし）", NORMAL)], width, (f"  {local_time(log.get('created_at'))}  ", DIM))
                )
        decisions = progress.get("decisions") or []
        if decisions:
            _section(out, "決めたこと", width)
            for d in decisions:
                out.extend(wrap_segments([(d.get("title") or "", NORMAL)], width, (f"  {local_time(d.get('created_at'))}  ", DIM)))
        materials = progress.get("materials") or []
        if materials:
            _section(out, "資材", width)
            for m in materials:
                out.extend(wrap_segments([(m.get("title") or "", NORMAL)], width, (f"  {local_time(m.get('updated_at'))}  ", DIM)))
    else:
        out.append([("  記録を読んでいる…", DIM)])

    asks = item.get("asks") or []
    if asks:
        _section(out, "回答待ちのask  A でaskボード", width)
        for ask in asks:
            out.extend(wrap_segments([(f"ask #{ask['id']}  {local_time(ask.get('first_seen_at'))}", DIM)], width, ("  ", NORMAL)))
            for line in render_markdown(ask.get("question") or "", width - 2)[:8]:
                out.append([("  ", NORMAL), *line])

    summary = item.get("children_summary")
    if summary:
        _ref_lines(out, children_text(summary, labels), item.get("children") or [], items, width)
    _ref_lines(out, "待っている依存先", item.get("depends_on") or [], items, width)
    _ref_lines(out, "これを待っている作業", item.get("blocks") or [], items, width)
    _ref_lines(out, "親  u で飛ぶ", item.get("parents") or [], items, width)

    if item.get("description"):
        _section(out, "説明", width)
        out.extend(render_markdown(item["description"], width))
        if item.get("description_truncated"):
            out.append([("（長いので途中まで）", DIM)])
    return out
