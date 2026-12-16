"""統合の点と線のグラフを、端末の升目に並べる（画面に依存しない）。

並べ方:
- 根（統合そのもの）を左端、ゴール（◎）を右端に置く
- 子は依存のいちばん長い道で段（列）を決め、同じ段に並ぶもの（並行して進むもの）は縦に積む
- 入れ子の統合は、開くとその場で子を広げる（入れ子の統合の後ろに子が並び、子の終わりから
  入れ子の統合を待っていた作業へ線がつながる）
- 線は細い罫線で、曲がり角は丸い（╭╮╰╯）。ゴールへの線だけ点線（┄）。線の色は出る側の状態
  （済み・動いている・あなたの番・異常）に合わせる
- 作業の点の下に、短い止まり方を1行出す（あなたの番・異常・動いているものは塗った札にする）

結果は升目（1行ずつ、1桁ずつの字と様式の名前）と、どの桁がどの作業かの対応。
点と線を決める部分（build）と、升目に置く部分（layout・draw）を分けてあるので、
ゴールどうしのつながり（src.cli.core.goals）も同じ描き方で出せる。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from src.cli.core import glyphs
from src.cli.core.model import (
    BAD,
    DONE,
    GOAL,
    ORCH,
    QUIET,
    RUN,
    YOU,
    Snapshot,
    layers,
    node_glyph,
    node_style,
    stop_label,
)
from src.cli.core.text import char_width, truncate

LABEL_WIDTH = 16
GAP = 6
ROW_PITCH = 3
ROOT = "root"
GOAL_KEY = "goal"

# 線の種類
DEP = "dep"
PARENT = "parent"
TO_GOAL = "goal"

# 様式の名前（描画側が色にする）
LINE = "line"
LABEL = "label"
STOP = "stop"
BADGE = "badge"

_N, _E, _S, _W = 1, 2, 4, 8
_ROUND = {
    _E | _W: "─", _E: "─", _W: "─",
    _N | _S: "│", _N: "│", _S: "│",
    _E | _S: "╭", _W | _S: "╮", _E | _N: "╰", _W | _N: "╯",
    _N | _S | _E: "├", _N | _S | _W: "┤", _E | _W | _S: "┬", _E | _W | _N: "┴",
    _N | _E | _S | _W: "┼",
}
_DOTTED = {_E | _W: "┄", _E: "┄", _W: "┄", _N | _S: "┆", _N: "┆", _S: "┆"}
ARROW = "▸"
# 札（塗った背景）にする止まり方の様式
PILL_STYLES = frozenset({YOU, BAD, RUN})


@dataclass
class Node:
    key: str | int
    glyph: str
    label: str
    style: str
    stop: str = ""
    layer: int = 0
    slot: int = 0
    x: int = 0
    activity_id: int | None = None
    badge: str = ""

    @property
    def width(self) -> int:
        return 1 + (1 + _width(self.label) if self.label else 0) + (1 + _width(self.badge) if self.badge else 0)

    @property
    def stop_text(self) -> str:
        """点の下の1行。札にするものは左右に1桁ずつ余白を足す。"""
        if not self.stop:
            return ""
        return f" {self.stop} " if self.style in PILL_STYLES else self.stop

    @property
    def footprint(self) -> int:
        return max(self.width, _width(self.stop_text))

    @property
    def y(self) -> int:
        return self.slot * ROW_PITCH


@dataclass
class Edge:
    src: str | int
    dst: str | int
    kind: str


@dataclass
class Picture:
    """升目。rowsは1行ずつ、(字, 様式)の並び。幅2の字の右半分は字が空文字。"""

    rows: list[list[tuple[str, str]]]
    hits: dict[tuple[int, int], int] = field(default_factory=dict)
    nodes: dict[str | int, Node] = field(default_factory=dict)
    edges: list[Edge] = field(default_factory=list)

    @property
    def width(self) -> int:
        return max((len(r) for r in self.rows), default=0)

    @property
    def height(self) -> int:
        return len(self.rows)

    def text(self) -> str:
        return "\n".join("".join(ch for ch, _ in row).rstrip() for row in self.rows)

    def where(self, activity_id: int) -> tuple[int, int] | None:
        node = self.nodes.get(activity_id)
        return (node.x, node.y) if node else None


def _width(text: str) -> int:
    return sum(char_width(ch) for ch in text)


def build(snapshot: Snapshot, orch_id: int, expanded: set[int] | None = None) -> tuple[dict[str | int, Node], list[Edge]]:
    """点と線を決める（まだ升目には置かない）。"""
    expanded = expanded or set()
    orch = snapshot.activities.get(orch_id)
    if orch is None:
        return {}, []
    nodes: dict[str | int, Node] = {
        ROOT: Node(ROOT, glyphs.ORCH, "", ORCH, activity_id=orch_id),
    }
    edges: list[Edge] = []

    def add_group(parent_key: str | int, parent_id: int, sinks_to: list[str | int], seen: set[int]) -> None:
        kids = [k["id"] for k in snapshot.children_in_order(parent_id) if k["id"] not in seen]
        seen.update(kids)
        kid_set = set(kids)
        for kid in kids:
            act = snapshot.activities[kid]
            nodes[kid] = Node(
                kid, node_glyph(act), truncate(str(act.get("title") or ""), LABEL_WIDTH),
                node_style(act), stop_label(act), activity_id=kid, badge=progress_badge(act),
            )
        outgoing: dict[int, list[int]] = {k: [] for k in kids}
        for kid in kids:
            deps = [d for d in snapshot.activities[kid].get("depends_on") or [] if d in kid_set]
            for d in deps:
                outgoing[d].append(kid)
            if not deps:
                edges.append(Edge(parent_key, kid, PARENT))
        for kid in kids:
            act = snapshot.activities[kid]
            # 入れ子の統合を開いていれば、子を広げて、その終わりをこの作業の後ろへつなぐ
            after: list[str | int] = list(outgoing[kid]) or list(sinks_to)
            if act.get("is_orch") and kid in expanded and act.get("children"):
                add_group(kid, kid, after, seen)
                continue
            for nxt in after:
                edges.append(Edge(kid, nxt, DEP if nxt != GOAL_KEY and not isinstance(nxt, str) else TO_GOAL))

    add_group(ROOT, orch_id, [GOAL_KEY], {orch_id})
    nodes[GOAL_KEY] = Node(GOAL_KEY, glyphs.GOAL, "", DONE if orch.get("status") == "completed" else GOAL, activity_id=orch_id)
    if not any(e.dst == GOAL_KEY for e in edges):
        edges.append(Edge(ROOT, GOAL_KEY, TO_GOAL))
    return nodes, edges


def progress_badge(activity: dict) -> str:
    """入れ子の統合の点に付ける「済んだ子/子の数」。"""
    summary = activity.get("children_summary") or {}
    total = summary.get("total")
    if not activity.get("is_orch") or not isinstance(total, int) or total <= 0:
        return ""
    done = total - int(summary.get("open") or 0)
    return f"{done}/{total}"


def layout(nodes: dict[str | int, Node], edges: list[Edge]) -> None:
    """段（列）と行（slot）と桁を決める。根（ROOT）とゴール（GOAL_KEY）は無くてもよい。"""
    keys = list(nodes)
    index = {k: n for n, k in enumerate(keys)}
    preds: dict[int, list[int]] = {index[k]: [] for k in keys}
    for e in edges:
        if e.dst != GOAL_KEY and e.src in index and e.dst in index:
            preds[index[e.dst]].append(index[e.src])
    depth = layers(list(preds), preds)
    last = max((depth[index[k]] for k in keys if k != GOAL_KEY), default=0)
    for k in keys:
        nodes[k].layer = last + 1 if k == GOAL_KEY else depth[index[k]]

    by_layer: dict[int, list[Node]] = {}
    for k in keys:
        by_layer.setdefault(nodes[k].layer, []).append(nodes[k])
    incoming: dict[str | int, list[str | int]] = {}
    for e in edges:
        incoming.setdefault(e.dst, []).append(e.src)

    # 1段目から順に、前の作業の行の平均に近い空いた行へ置く（線がまっすぐになりやすい）
    for layer in sorted(by_layer):
        if layer == 0 and ROOT in nodes:
            continue
        taken: set[int] = set()
        members = by_layer[layer]
        wants = []
        for order, node in enumerate(members):
            srcs = [nodes[s] for s in incoming.get(node.key, []) if s != ROOT and s in nodes and nodes[s].layer < layer]
            want = round(sum(s.slot for s in srcs) / len(srcs)) if srcs else order
            wants.append((want, order, node))
        for want, _order, node in sorted(wants, key=lambda w: (w[0], w[1])):
            slot = want
            step = 0
            while slot in taken or slot < 0:
                step += 1
                slot = want + (step + 1) // 2 * (1 if step % 2 else -1)
            node.slot = slot
            taken.add(slot)
    if ROOT in nodes:
        first = by_layer.get(1, [])
        nodes[ROOT].slot = sorted(n.slot for n in first)[(len(first) - 1) // 2] if first else 0

    x = 0
    for layer in sorted(by_layer):
        column = by_layer[layer]
        for node in column:
            node.x = x
        x += max(n.footprint for n in column) + GAP


def render(snapshot: Snapshot, orch_id: int, expanded: set[int] | None = None) -> Picture:
    nodes, edges = build(snapshot, orch_id, expanded)
    if not nodes:
        return Picture(rows=[])
    layout(nodes, edges)
    return draw(nodes, edges)


def edge_style(src: Node, dst: Node) -> str:
    """線の色: 出る側の状態に合わせる（どちらかが動いていれば動いている色）。"""
    if src.style == RUN or dst.style == RUN:
        return RUN
    if src.style == DONE:
        return DONE
    if src.style in (YOU, BAD):
        return src.style
    return LINE


def draw(nodes: dict[str | int, Node], edges: list[Edge]) -> Picture:
    """並べ終えた点と線を升目に描く。"""
    if not nodes:
        return Picture(rows=[])
    width = max(n.x + n.footprint for n in nodes.values()) + 1
    height = max(n.y for n in nodes.values()) + 2
    lines: dict[tuple[int, int], tuple[int, str, str]] = {}

    def mark(x: int, y: int, bits: int, kind: str, style: str) -> None:
        old_bits, old_kind, old_style = lines.get((x, y), (0, kind, style))
        # 点線は他の線と重なれば実線にする
        if old_bits and old_kind != kind:
            kind = DEP if DEP in (kind, old_kind) else PARENT
        rank = {RUN: 4, YOU: 3, BAD: 2, LINE: 1, DONE: 0}
        if old_bits and rank.get(old_style, 1) > rank.get(style, 1):
            style = old_style
        lines[(x, y)] = (old_bits | bits, kind, style)

    def hline(y: int, x0: int, x1: int, kind: str, style: str) -> None:
        a, b = min(x0, x1), max(x0, x1)
        for x in range(a, b + 1):
            bits = (_W if x > a else 0) | (_E if x < b else 0)
            mark(x, y, bits, kind, style)

    def vline(x: int, y0: int, y1: int, kind: str, style: str) -> None:
        a, b = min(y0, y1), max(y0, y1)
        for y in range(a, b + 1):
            bits = (_N if y > a else 0) | (_S if y < b else 0)
            mark(x, y, bits, kind, style)

    def row_free(y: int, x0: int, x1: int, skip: set) -> bool:
        a, b = min(x0, x1), max(x0, x1)
        for n in nodes.values():
            if n.key in skip:
                continue
            if n.y == y and n.x <= b and n.x + n.width > a:
                return False
            if n.y + 1 == y and n.stop and n.x <= b and n.x + _width(n.stop_text) > a:
                return False
        return True

    out_degree: dict[str | int, int] = {}
    in_degree: dict[str | int, int] = {}
    for edge in edges:
        out_degree[edge.src] = out_degree.get(edge.src, 0) + 1
        in_degree[edge.dst] = in_degree.get(edge.dst, 0) + 1

    arrows: list[tuple[int, int, str]] = []
    for edge in edges:
        if edge.src not in nodes or edge.dst not in nodes:
            continue
        src, dst = nodes[edge.src], nodes[edge.dst]
        style = edge_style(src, dst)
        start = src.x + src.width + 1
        end = dst.x - 2
        if end < start:
            continue
        ys, yt = src.y, dst.y
        skip = {src.key, dst.key}
        if ys == yt and row_free(ys, start, end, skip):
            hline(ys, start, end, edge.kind, style)
            arrows.append((end + 1, yt, style))
            continue
        # 曲がる桁: 出る側のすぐ後ろ（止まり方の行より右）か、入る側のすぐ前
        near_source = min(max(start + 1, src.x + _width(src.stop_text) + 1), end)
        near_target = max(end - 1, near_source)
        fan_out = out_degree.get(src.key, 0) > 1 and in_degree.get(dst.key, 0) == 1
        choices = [near_source, near_target] if fan_out else [near_target, near_source]
        bend = None
        for column in choices:
            first, second = (ys, yt)
            if row_free(first, start, column, skip) and row_free(second, column, end, skip):
                bend = column
                break
        if bend is not None:
            hline(ys, start, bend, edge.kind, style)
            vline(bend, ys, yt, edge.kind, style)
            hline(yt, bend, end, edge.kind, style)
        else:
            # どちらの行も他の点にふさがれている: 点の無い行（行と行の間）を回り道する
            detour = yt - 1 if yt > ys else ys - 1
            hline(ys, start, near_source, edge.kind, style)
            vline(near_source, ys, detour, edge.kind, style)
            hline(detour, near_source, near_target, edge.kind, style)
            vline(near_target, detour, yt, edge.kind, style)
            hline(yt, near_target, end, edge.kind, style)
        arrows.append((end + 1, yt, style))

    grid: list[list[tuple[str, str]]] = [[(" ", "")] * width for _ in range(height)]
    for (x, y), (bits, kind, style) in lines.items():
        if not (0 <= y < height and 0 <= x < width) or not bits:
            continue
        table = _DOTTED if kind == TO_GOAL and bits in _DOTTED else _ROUND
        grid[y][x] = (table.get(bits, "┼"), style)
    for x, y, style in arrows:
        if 0 <= x < width:
            grid[y][x] = (ARROW, style)

    hits: dict[tuple[int, int], int] = {}

    def put(x: int, y: int, text: str, style: str, activity_id: int | None) -> int:
        for ch in text:
            w = char_width(ch)
            if w <= 0:
                continue
            if x + w > width:
                break
            grid[y][x] = (ch, style)
            if w == 2:
                grid[y][x + 1] = ("", style)
            for dx in range(w):
                if activity_id is not None:
                    hits[(x + dx, y)] = activity_id
            x += w
        return x

    for node in nodes.values():
        x = put(node.x, node.y, node.glyph, node.style, node.activity_id)
        if node.label:
            x = put(x, node.y, " ", node.style, node.activity_id)
            x = put(x, node.y, node.label, DONE if node.style == DONE else LABEL, node.activity_id)
        if node.badge:
            x = put(x, node.y, " ", "", node.activity_id)
            put(x, node.y, node.badge, BADGE, node.activity_id)
        if node.stop:
            if node.style in PILL_STYLES:
                text = " " + truncate(node.stop, max(node.width, LABEL_WIDTH + 2) - 2) + " "
                put(node.x, node.y + 1, text, f"pill_{node.style}", node.activity_id)
            else:
                put(node.x, node.y + 1, truncate(node.stop, max(node.width, LABEL_WIDTH + 2)), _stop_style(node.style), node.activity_id)
    return Picture(rows=grid, hits=hits, nodes=nodes, edges=edges)


def _stop_style(style: str) -> str:
    if style in (DONE, QUIET):
        return DONE
    if style == LABEL:
        return STOP
    return style if style != "claude" else STOP
