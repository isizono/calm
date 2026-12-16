"""グラフの点にマウスを載せたときの説明と、概要の欄の中身（画面に依存しない）。

- askで止まっている点: 問いと、背景の頭
- それ以外の点: 状態・止まり方の理由・後ろにいるセッション・最後の記録
- ゴールの点: ゴールの文と条件の数
"""
from __future__ import annotations

import re

from src.cli.core.model import Snapshot, node_kind, node_style, stop_label
from src.cli.core.text import Line, summarize, truncate, wrap_segments
from src.cli.core.work import STATUS_LABELS
from src.cli.core.workview import harness_label, session_name

TOOLTIP_WIDTH = 56
CONTEXT_LINES = 3


_MARKUP = re.compile(r"(\*\*|__|`)")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+")
_HEADING = re.compile(r"^\s*#{1,6}\s+")


def plain_markdown(text: str) -> str:
    """説明の小窓は文字だけなので、Markdownの印（強調・見出し・箇条の記号）を外す。"""
    lines = []
    for raw in text.splitlines():
        line = _HEADING.sub("", raw)
        line = _BULLET.sub("• ", line)
        lines.append(_MARKUP.sub("", line))
    return "\n".join(lines)


def _wrapped(text: str, style: str, width: int, limit: int | None = None) -> list[Line]:
    out: list[Line] = []
    for raw in text.splitlines():
        if not raw.strip():
            continue
        out.extend(wrap_segments([(raw.strip(), style)], width))
        if limit is not None and len(out) >= limit:
            return out[:limit]
    return out


def session_text(session: dict) -> str:
    alive = "live" if session.get("alive") else "ended"
    return f"{harness_label(session.get('harness'))} · {session.get('host') or '?'} · {session_name(session)} · {alive}"


def activity_lines(snapshot: Snapshot, activity_id: int, width: int = TOOLTIP_WIDTH) -> list[Line]:
    act = snapshot.activities.get(activity_id)
    if act is None:
        return []
    out: list[Line] = []
    asks = [snapshot.asks_by_id[int(a["id"])] for a in act.get("asks") or [] if int(a["id"]) in snapshot.asks_by_id]
    if asks:
        ask = asks[0]
        out.extend(_wrapped(summarize(str(ask.get("question") or "")), "you", width, 3))
        context = str(ask.get("context") or "")
        if context.strip():
            out.extend(_wrapped(plain_markdown(context), "dim", width, CONTEXT_LINES))
        out.append([(f"#{activity_id} ", "dim"), (truncate(str(act.get("title") or ""), width - 8), "normal")])
        if len(asks) > 1:
            out.append([(f"+{len(asks) - 1} more asks", "dim")])
        return out
    out.append([(truncate(str(act.get("title") or ""), width), "bold")])
    status = STATUS_LABELS.get(str(act.get("status") or ""), str(act.get("status") or ""))
    out.append([("Status  ", "dim"), (status, "normal"), ("  ·  ", "dim"), (stop_label(act), node_style(act))])
    reason = str((act.get("stop") or {}).get("reason") or "")
    if reason and node_kind(act) != "done":
        out.extend(_wrapped("Why  " + reason, "dim", width, 2))
    sessions = act.get("sessions") or []
    for s in sessions[:3]:
        out.append([("● " if s.get("alive") else "○ ", "run" if s.get("alive") else "dim"), (session_text(s), "normal" if s.get("alive") else "dim")])
    if not sessions and act.get("session"):
        live = act["session"]
        out.append([("● ", "run"), (f"{harness_label(live.get('harness'))} · {live.get('host') or '?'}", "normal")])
    last = act.get("last_log") or {}
    if last.get("title"):
        out.append([("Last  ", "dim"), (truncate(str(last["title"]), width - 6), "normal")])
    return out


def goal_lines(snapshot: Snapshot, owner_id: int, width: int = TOOLTIP_WIDTH) -> list[Line]:
    act = snapshot.activities.get(owner_id) or {}
    goal = act.get("goal") or {}
    out: list[Line] = [[(truncate(str(act.get("title") or ""), width), "bold")]]
    if goal.get("statement"):
        out.extend(_wrapped(str(goal["statement"]), "normal", width, 2))
    conds = goal.get("conditions") or []
    done = len([c for c in conds if c.get("state") in ("satisfied", "waived")])
    state = "closed" if goal.get("closed") else "open"
    out.append([("Goal  ", "dim"), (state, "normal"), (f"  ·  {done}/{len(conds)} conditions met", "dim")])
    for c in [c for c in conds if c.get("state") == "open"][:4]:
        mark = "you" if c.get("actor") == "human" else "dim"
        out.append([("□ ", mark), (truncate(str(c.get("statement") or ""), width - 2), "normal")])
    return out
