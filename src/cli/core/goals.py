"""ゴールどうしのつながりを、グラフと同じ升目に描く（画面に依存しない）。

- 点はゴール。ラベルはゴールを持つ作業の題、札は「満たした条件/条件の数」
- 線は2種類:
  - 下位のゴール: ゴールの条件が、別のゴールを持つ作業に結ばれている（その作業が済むと条件が満ちる）
  - 横の依存: ゴールに結ばれた作業が、別のゴールに結ばれた作業を待っている
- つながったゴールのまとまりごとに描く。まとまりの名前は、行き着く先（後ろに何も無い）のゴールの題

サーバーの /api/board の goal と conditions だけを読む（新しいデータは要らない）。
"""
from __future__ import annotations

from dataclasses import dataclass

from src.cli.core import glyphs
from src.cli.core.graph import (
    DEP,
    LABEL_WIDTH,
    PARENT,
    Edge,
    Node,
    Picture,
    draw,
    layout,
)
from src.cli.core.model import BAD, DONE, GOAL, RUN, YOU, Snapshot, node_kind
from src.cli.core.text import truncate


@dataclass
class GoalInfo:
    goal_id: int
    owners: list[int]
    statement: str
    closed: bool
    verdict: str | None
    total: int
    satisfied: int
    open_kinds: list[str]

    @property
    def owner(self) -> int:
        return self.owners[0]


@dataclass
class Group:
    """つながったゴールのまとまり。"""

    title: str
    goal_ids: list[int]
    yours: int
    open: int


def goals_of(snapshot: Snapshot) -> dict[int, GoalInfo]:
    found: dict[int, GoalInfo] = {}
    for act in snapshot.activities.values():
        goal = act.get("goal")
        if not goal or goal.get("goal_id") is None:
            continue
        goal_id = int(goal["goal_id"])
        if goal_id in found:
            found[goal_id].owners.append(act["id"])
            continue
        conds = list(goal.get("conditions") or [])
        kinds: list[str] = []
        for c in conds:
            if c.get("state") != "open":
                continue
            if c.get("bound_type") == "activity" and c.get("bound_id") in snapshot.activities:
                kinds.append(node_kind(snapshot.activities[int(c["bound_id"])]))
            elif c.get("actor") == "human":
                kinds.append("human")
        found[goal_id] = GoalInfo(
            goal_id=goal_id,
            owners=[act["id"]],
            statement=str(goal.get("statement") or ""),
            closed=bool(goal.get("closed")),
            verdict=goal.get("verdict"),
            total=len(conds),
            satisfied=len([c for c in conds if c.get("state") in ("satisfied", "waived")]),
            open_kinds=kinds,
        )
    return found


def edges_of(snapshot: Snapshot, goals: dict[int, GoalInfo]) -> list[Edge]:
    """ゴールどうしの線（前のゴール → 後のゴール）。同じ組は1本にする。"""
    owned_by: dict[int, int] = {}
    members: dict[int, set[int]] = {}
    for info in goals.values():
        for owner in info.owners:
            owned_by.setdefault(owner, info.goal_id)
    for act in snapshot.activities.values():
        goal = act.get("goal") or {}
        if goal.get("goal_id") is None:
            continue
        for c in goal.get("conditions") or []:
            if c.get("bound_type") == "activity" and c.get("bound_id") is not None:
                members.setdefault(int(c["bound_id"]), set()).add(int(goal["goal_id"]))
    seen: set[tuple[int, int]] = set()
    edges: list[Edge] = []

    def add(src: int, dst: int, kind: str) -> None:
        if src == dst or (src, dst) in seen:
            return
        seen.add((src, dst))
        edges.append(Edge(src, dst, kind))

    for activity_id, in_goals in members.items():
        sub = owned_by.get(activity_id)
        if sub is None:
            continue
        for g in sorted(in_goals):
            add(sub, g, PARENT)
    for act in snapshot.activities.values():
        mine = members.get(act["id"], set())
        for d in act.get("depends_on") or []:
            for g_dep in sorted(members.get(d, set())):
                for g in sorted(mine):
                    if g_dep not in mine:
                        add(g_dep, g, DEP)
    return edges


def style_of(info: GoalInfo) -> str:
    if info.closed:
        return BAD if info.verdict == "failed" else DONE
    if any(k in ("ask", "human") for k in info.open_kinds):
        return YOU
    if any(k == "stalled" for k in info.open_kinds):
        return BAD
    if any(k in ("live", "working") for k in info.open_kinds):
        return RUN
    return GOAL


def glyph_of(info: GoalInfo) -> str:
    if info.closed:
        return "✕" if info.verdict == "failed" else "✓"
    return glyphs.GOAL


def stop_of(info: GoalInfo) -> str:
    if info.closed:
        return "failed" if info.verdict == "failed" else "achieved"
    yours = len([k for k in info.open_kinds if k in ("ask", "human")])
    open_count = info.total - info.satisfied
    parts = [f"{open_count} open"]
    if yours:
        parts.append(f"{yours} yours")
    return " · ".join(parts)


def badge_of(info: GoalInfo) -> str:
    if info.total <= 0:
        return ""
    filled = min(round(info.satisfied / info.total * 4), 4)
    return "■" * filled + "□" * (4 - filled) + f" {info.satisfied}/{info.total}"


def groups(snapshot: Snapshot) -> list[Group]:
    """つながったゴールのまとまり。開いたゴールを含むものだけ。あなたの番の多い順、次に大きい順。"""
    goals = goals_of(snapshot)
    edges = edges_of(snapshot, goals)
    parent = {g: g for g in goals}

    def find(g: int) -> int:
        while parent[g] != g:
            parent[g] = parent[parent[g]]
            g = parent[g]
        return g

    for e in edges:
        a, b = find(int(e.src)), find(int(e.dst))
        if a != b:
            parent[a] = b
    comps: dict[int, list[int]] = {}
    for g in goals:
        comps.setdefault(find(g), []).append(g)
    has_out = {int(e.src) for e in edges}
    result = []
    for members in comps.values():
        if all(goals[g].closed for g in members):
            continue
        sinks = [g for g in members if g not in has_out] or members
        sink = min(sinks, key=lambda g: (goals[g].closed, g))
        title = str(snapshot.activities.get(goals[sink].owner, {}).get("title") or goals[sink].statement)
        yours = sum(len([k for k in goals[g].open_kinds if k in ("ask", "human")]) for g in members)
        open_goals = len([g for g in members if not goals[g].closed])
        result.append(Group(title=title, goal_ids=sorted(members), yours=yours, open=open_goals))
    result.sort(key=lambda gr: (-gr.yours, -len(gr.goal_ids), gr.title))
    return result


def render(snapshot: Snapshot, goal_ids: list[int]) -> Picture:
    """まとまりのゴールを点と線で描く。点の鍵とhitsは、ゴールを持つ作業のid。"""
    goals = goals_of(snapshot)
    wanted = [g for g in goal_ids if g in goals]
    if not wanted:
        return Picture(rows=[])
    nodes: dict[str | int, Node] = {}
    for g in wanted:
        info = goals[g]
        owner = snapshot.activities.get(info.owner) or {}
        nodes[info.owner] = Node(
            info.owner,
            glyph_of(info),
            truncate(str(owner.get("title") or info.statement), LABEL_WIDTH),
            style_of(info),
            stop_of(info),
            activity_id=info.owner,
            badge=badge_of(info),
        )
    edges = [
        Edge(goals[int(e.src)].owner, goals[int(e.dst)].owner, e.kind)
        for e in edges_of(snapshot, goals)
        if e.src in wanted and e.dst in wanted
    ]
    layout(nodes, edges)
    return draw(nodes, edges)
