"""統合の点と線のグラフを、端末の升目に並べる（画面に依存しない）。

並べ方:
- 根（統合そのもの）を左端、ゴール（◎）を右端に置く
- 子は依存のいちばん長い道で段（列）を決め、同じ段に並ぶもの（並行して進むもの）は縦に積む。
  段の中の順は、前の段で線の出る点の行の中央に近い順（線がまっすぐになりやすく、交わりにくい）
- 段を2つ以上またぐ線は、間の段に字の無い通り道を置いて、その行を横に抜ける（点の字を横切らない）
- 段と段の間では、縦の線を筋ごとに別の桁に引く。同じ点から出る線・同じ点へ入る線は1本の筋にまとめ、
  筋の左右の順は、横の線が他の筋を横切る数の少ないものを選ぶ。線は点の字の上を通らない
- 入れ子の統合は、開くとその場で子を広げる（入れ子の統合の後ろに子が並び、子の終わりから
  入れ子の統合を待っていた作業へ線がつながる）
- 線は細い罫線で、曲がり角は丸い（╭╮╰╯）。ゴールへの線だけ点線（┄）。線の色は出る側の状態
  （済み・動いている・あなたの番・異常）に合わせる
- 作業の点の下に、短い止まり方を1行出す（あなたの番・異常・動いているものは塗った札にする）
- 幅を渡されたら、その幅に収まるまで、段の間を詰め、題を2行に折り、題を短くする
- 見た目は CALM_TUI_GRAPH_STYLE で選べる（card: 点を角の丸い枠で囲む・既定 / dots: 枠なし /
  bold: 枠なしで太い線 / metro: 路線図のように駅の下に題を置く）。並べ方はどれも同じ

結果は升目（1行ずつ、1桁ずつの字と様式の名前）と、どの桁がどの作業かの対応。
点と線を決める部分（build）と、升目に置く部分（layout・draw）を分けてあるので、
ゴールどうしのつながり（src.cli.core.goals）も同じ描き方で出せる。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from itertools import permutations

from src.cli.core import glyphs
from src.cli.core.model import (
    BAD,
    CLAUDE,
    DONE,
    GOAL,
    ORCH,
    QUIET,
    RUN,
    YOU,
    Snapshot,
    display_title,
    elapsed_text,
    layers,
    node_glyph,
    node_kind,
    node_style,
    stop_label,
)
from src.cli.core.text import NO_LINE_START, char_width, truncate

LABEL_WIDTH = 16
ROW_PITCH = 3
# 点の下の止まり方は、題を短くしてもこの幅までは出す（"1 open · 1 yours" の札が読める）
STOP_MIN = 18
ROOT = "root"
GOAL_KEY = "goal"

# 点の鍵（作業のid・根・ゴール・段をまたぐ線の通り道）
Key = str | int | tuple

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

_HEAVY = {
    _E | _W: "━", _E: "━", _W: "━",
    _N | _S: "┃", _N: "┃", _S: "┃",
    _E | _S: "┏", _W | _S: "┓", _E | _N: "┗", _W | _N: "┛",
    _N | _S | _E: "┣", _N | _S | _W: "┫", _E | _W | _S: "┳", _E | _W | _N: "┻",
    _N | _E | _S | _W: "╋",
}
_HEAVY_DOTTED = {_E | _W: "┅", _E: "┅", _W: "┅", _N | _S: "┇", _N: "┇", _S: "┇"}

# 見た目（並べ方は同じで、点の描き方と線の太さが変わる）
CARD = "card"
DOTS = "dots"
BOLD = "bold"
METRO = "metro"
LOOKS = (CARD, DOTS, BOLD, METRO)


def _look_from_env() -> str:
    look = os.environ.get("CALM_TUI_GRAPH_STYLE", CARD).strip().lower()
    return look if look in LOOKS else CARD


LOOK = _look_from_env()
# 枠の左右に足す幅（枠の字1桁ずつ。題を削らないよう、中の余白は取らない）
CARD_PAD = 2


@dataclass
class Node:
    key: Key
    glyph: str
    label: str
    style: str
    stop: str = ""
    layer: int = 0
    slot: int = 0
    x: int = 0
    activity_id: int | None = None
    badge: str = ""
    # 並べたときに決まるもの: 題の行（1行か2行に折って切ったもの）・点の下に出す止まり方・行の間隔
    lines: tuple[str, ...] = ()
    stop_shown: str = ""
    pitch: int = ROW_PITCH
    # 段を2つ以上またぐ線の通り道（字は無い）
    via: bool = False
    # 上に空ける行（状態ごとの面の見出しの分）
    top: int = 0

    @property
    def label_lines(self) -> tuple[str, ...]:
        if self.lines:
            return self.lines
        return (truncate(self.label, LABEL_WIDTH),) if self.label else ()

    @property
    def card(self) -> bool:
        return LOOK == CARD and not self.via

    @property
    def first_width(self) -> int:
        """1行目（記号・題の1行目・札）の幅。線はこの右から出る。"""
        if self.via:
            return 0
        if LOOK == METRO:
            return 1
        lines = self.label_lines
        return 1 + (1 + _width(lines[0]) if lines else 0) + (1 + _width(self.badge) if self.badge else 0)

    @property
    def width(self) -> int:
        """中身の幅（枠は含まない）。"""
        if LOOK == METRO and not self.via:
            lines = list(self.label_lines)
            if lines and self.badge:
                lines[0] = f"{lines[0]} {self.badge}"
            return max([1] + [_width(line) for line in lines])
        return max([self.first_width] + [2 + _width(line) for line in self.label_lines[1:]])

    @property
    def stop_text(self) -> str:
        """点の下の1行。札にするものは左右に1桁ずつ余白を足す。"""
        if self.stop_shown:
            return self.stop_shown
        if not self.stop:
            return ""
        return f" {self.stop} " if self.style in PILL_STYLES else self.stop

    @property
    def footprint(self) -> int:
        inner = max(self.width, _width(self.stop_text))
        return inner + CARD_PAD if self.card else inner

    @property
    def y(self) -> int:
        """線がつながる行（枠のときは枠の内側の1行目）。"""
        return self.top + (1 if LOOK == CARD else 0) + self.slot * self.pitch

    @property
    def stop_y(self) -> int:
        below = 1 if LOOK == METRO and self.label_lines and not self.via else 0
        return self.y + below + max(len(self.label_lines), 1)

    @property
    def bottom(self) -> int:
        """この点が使ういちばん下の行（枠の下の辺を含む）。"""
        last = self.stop_y if self.stop_text else self.stop_y - 1
        return last + 1 if self.card else last


@dataclass
class Edge:
    src: str | int
    dst: str | int
    kind: str


@dataclass
class Picture:
    """升目。rowsは1行ずつ、(字, 様式)の並び。幅2の字の右半分は字が空文字。

    line_cellsは線を引いた桁、text_cellsは点の字を置いた桁（どちらも (x, y)）。"""

    rows: list[list[tuple[str, str]]]
    hits: dict[tuple[int, int], int] = field(default_factory=dict)
    nodes: dict[str | int, Node] = field(default_factory=dict)
    edges: list[Edge] = field(default_factory=list)
    line_cells: set[tuple[int, int]] = field(default_factory=set)
    text_cells: set[tuple[int, int]] = field(default_factory=set)
    fits: bool = True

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


def _everything(nodes: dict[str | int, Node], vias: dict[Key, Node]) -> dict[Key, Node]:
    """点と通り道をまとめて鍵で引けるようにする。"""
    return {key: node for key, node in [*nodes.items(), *vias.items()]}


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
                kid, node_glyph(act), display_title(act),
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


@dataclass(frozen=True)
class Fit:
    """題の幅と段の間の詰め方。leadは段の右端から最初の筋まで、tailは最後の筋から次の段まで。"""

    label: int
    lines: int
    lead: int
    lane: int
    tail: int
    straight: int


# 幅を渡されて余裕があるときは、題を削らないよう広く取って2行まで折る（長い題が見切れないように）
WIDE_FITS = (
    Fit(24, 2, 2, 2, 4, 6),
    Fit(20, 2, 2, 2, 4, 6),
)
# ゆったりから順に試し、渡された幅に収まった最初のものを使う
FITS = (
    Fit(LABEL_WIDTH, 1, 2, 2, 4, 6),
    Fit(LABEL_WIDTH, 1, 2, 1, 3, 4),
    Fit(12, 2, 2, 1, 3, 4),
    Fit(10, 2, 2, 1, 3, 4),
    Fit(10, 2, 2, 1, 2, 3),
    Fit(8, 2, 2, 1, 2, 3),
    Fit(6, 2, 2, 1, 2, 3),
)


@dataclass
class Segment:
    """隣り合う段の間の線（通り道を含む）。"""

    src: Key
    dst: Key
    kind: str
    style: str


@dataclass
class Net:
    """段の間で1本の筋を共にする線（同じ点から出る、または同じ点へ入る）。"""

    segments: list[Segment]
    left: set[int]
    right: set[int]

    @property
    def lo(self) -> int:
        return min(self.left | self.right)

    @property
    def hi(self) -> int:
        return max(self.left | self.right)

    @property
    def straight(self) -> bool:
        return len(self.segments) == 1 and self.left == self.right


@dataclass
class Plan:
    """並べた結果: 通り道・段ごとの筋・段の幅・使った詰め方。"""

    fit: Fit
    vias: dict[Key, Node]
    gaps: dict[int, list[Net]]
    lanes: dict[int, dict[int, int]]
    columns: dict[int, int]
    fits: bool = True


_RANK = {RUN: 4, YOU: 3, BAD: 2, LINE: 1, DONE: 0}


def wrap_label(text: str, width: int, lines: int) -> tuple[str, ...]:
    """題を幅widthの1行か2行にする。空白があればそこで折り、無ければ2行に収まるなら半分あたりで、
    収まらなければ1行目を埋めて折る。2行目に収まらない分は…で切る。"""
    if not text:
        return ()
    total = _width(text)
    if lines <= 1 or total <= width:
        return (truncate(text, width),)
    target = width if total > 2 * width else (total + 1) // 2
    limit = cut = used = 0
    for i, ch in enumerate(text):
        used += char_width(ch)
        if used > width:
            break
        limit = i + 1
        if used <= target or cut == 0:
            cut = i + 1
    space = text.rfind(" ", 0, limit + 1)
    if space > 0 and _width(text[:space]) * 2 >= width:
        cut = space
    while cut < limit and text[cut] in NO_LINE_START:
        cut += 1  # 「ー」や句読点を2行目の頭に置かない（簡易の禁則）
    return (text[:cut].rstrip(), truncate(text[cut:].strip(), width))


def _segments(nodes: dict[str | int, Node], edges: list[Edge]) -> tuple[dict[Key, Node], list[Segment]]:
    """線を隣り合う段の間の線に分ける。段をまたぐ線は、入る点ごとに通り道を共にする。"""
    vias: dict[Key, Node] = {}
    found: dict[tuple, Segment] = {}

    def add(src: Key, dst: Key, kind: str, style: str) -> None:
        key = (src, dst)
        old = found.get(key)
        if old is None:
            found[key] = Segment(src, dst, kind, style)
        elif _RANK.get(style, 1) > _RANK.get(old.style, 1):
            old.style = style

    for edge in edges:
        if edge.src not in nodes or edge.dst not in nodes:
            continue
        src, dst = nodes[edge.src], nodes[edge.dst]
        if dst.layer <= src.layer:
            continue  # 輪になっている線は引かない
        style = edge_style(src, dst)
        prev: Key = edge.src
        for layer in range(src.layer + 1, dst.layer):
            key = ("via", edge.dst, edge.kind, layer)
            if key not in vias:
                vias[key] = Node(key, "", "", LINE, layer=layer, via=True)
            add(prev, key, edge.kind, style)
            prev = key
        add(prev, edge.dst, edge.kind, style)
    return vias, list(found.values())


def _slots(nodes: dict, vias: dict, segments: list[Segment]) -> None:
    """段ごとに、前の段で線の出る点の行の中央に近いところへ置く。"""
    everything = _everything(nodes, vias)
    by_layer: dict[int, list[Node]] = {}
    for node in everything.values():
        by_layer.setdefault(node.layer, []).append(node)
    incoming: dict = {}
    for seg in segments:
        incoming.setdefault(seg.dst, []).append(seg.src)
    for layer in sorted(by_layer):
        if layer == 0 and ROOT in nodes:
            continue
        taken: set[int] = set()
        wants = []
        for order, node in enumerate(by_layer[layer]):
            srcs = sorted(everything[s].slot for s in incoming.get(node.key, []) if s != ROOT and s in everything)
            want = srcs[(len(srcs) - 1) // 2] if srcs else order
            wants.append((want, node.via, order, node))
        for want, _via, _order, node in sorted(wants, key=lambda w: (w[0], w[1], w[2])):
            slot = want
            step = 0
            while slot in taken or slot < 0:
                step += 1
                slot = want + (step + 1) // 2 * (1 if step % 2 else -1)
            node.slot = slot
            taken.add(slot)
    if ROOT in nodes:
        first = [n for n in by_layer.get(1, []) if not n.via]
        nodes[ROOT].slot = sorted(n.slot for n in first)[(len(first) - 1) // 2] if first else 0


def _nets(everything: dict, segments: list[Segment]) -> dict[int, list[Net]]:
    """段の間ごとの筋。出る線が2本以上の点は出る側で、そうでなければ入る点でまとめる。"""
    gaps: dict[int, dict[tuple, Net]] = {}
    out_count: dict = {}
    for seg in segments:
        out_count[seg.src] = out_count.get(seg.src, 0) + 1
    for seg in segments:
        src, dst = everything[seg.src], everything[seg.dst]
        key = ("s", seg.src) if out_count[seg.src] > 1 else ("t", seg.dst)
        net = gaps.setdefault(src.layer, {}).setdefault(key, Net([], set(), set()))
        net.segments.append(seg)
        net.left.add(src.slot)
        net.right.add(dst.slot)
    return {layer: list(nets.values()) for layer, nets in gaps.items()}


def _score(order: list[Net]) -> int:
    """筋の並びの悪さ。別の線と同じ桁を通るのは強く避け、横切るのはなるべく避ける。"""
    score = 0
    for i, net in enumerate(order):
        for r in net.left:
            for other in order[:i]:
                if r in other.right:
                    score += 1000
                elif r not in other.left and other.lo < r < other.hi:
                    score += 1
        for r in net.right:
            for other in order[i + 1:]:
                if r in other.left:
                    score += 1000
                elif r not in other.right and other.lo < r < other.hi:
                    score += 1
    return score


def _order_lanes(nets: list[Net]) -> list[Net]:
    laned = sorted((n for n in nets if not n.straight), key=lambda n: (n.lo, n.hi))
    if len(laned) <= 1:
        return laned
    if len(laned) <= 7:
        return list(min(permutations(laned), key=lambda p: _score(list(p))))
    order = list(laned)
    improved = True
    while improved:
        improved = False
        for i in range(len(order) - 1):
            swapped = order[:i] + [order[i + 1], order[i]] + order[i + 2:]
            if _score(swapped) < _score(order):
                order = swapped
                improved = True
    return order


def layout(nodes: dict[str | int, Node], edges: list[Edge], width: int | None = None) -> Plan:
    """段（列）と行（slot）と桁を決める。根（ROOT）とゴール（GOAL_KEY）は無くてもよい。

    widthを渡すと、その幅に収まる詰め方を選ぶ（どれでも収まらなければいちばん詰めたもの）。"""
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

    vias, segments = _segments(nodes, edges)
    _slots(nodes, vias, segments)
    everything = _everything(nodes, vias)
    gaps = _nets(everything, segments)
    orders = {layer: _order_lanes(nets) for layer, nets in gaps.items()}
    plan = None
    for fit in (*WIDE_FITS, *FITS) if width is not None else FITS[:1]:
        plan = _place(nodes, vias, gaps, orders, fit)
        right = max((n.x + n.footprint for n in nodes.values()), default=0) + 1
        if width is None or right <= width:
            plan.fits = True
            return plan
    assert plan is not None
    plan.fits = False
    return plan


def _place(nodes: dict, vias: dict, gaps: dict[int, list[Net]], orders: dict[int, list[Net]], fit: Fit) -> Plan:
    pitch = fit.lines + 2 + (1 if LOOK in (CARD, METRO) else 0)
    for node in nodes.values():
        node.lines = wrap_label(node.label, fit.label, fit.lines)
        node.pitch = pitch
        node.stop_shown = ""
        if node.stop:
            cap = max(node.width, fit.label + 2, STOP_MIN)
            node.stop_shown = f" {truncate(node.stop, cap - 2)} " if node.style in PILL_STYLES else truncate(node.stop, cap)
    for via in vias.values():
        via.pitch = pitch
    everything = _everything(nodes, vias)
    by_layer: dict[int, list[Node]] = {}
    for node in everything.values():
        by_layer.setdefault(node.layer, []).append(node)
    columns: dict[int, int] = {}
    lanes: dict[int, dict[int, int]] = {}
    x = 0
    for layer in sorted(by_layer):
        column = by_layer[layer]
        for node in column:
            node.x = x
        columns[layer] = max((n.footprint for n in column if not n.via), default=0)
        end = x + columns[layer]
        order = orders.get(layer, [])
        lanes[layer] = {id(net): end + fit.lead + i * fit.lane for i, net in enumerate(order)}
        x = end + (fit.straight if not order else fit.lead + (len(order) - 1) * fit.lane + fit.tail)
    return Plan(fit=fit, vias=vias, gaps=gaps, lanes=lanes, columns=columns)


def render(snapshot: Snapshot, orch_id: int, expanded: set[int] | None = None, width: int | None = None) -> Picture:
    nodes, edges = build(snapshot, orch_id, expanded)
    if not nodes:
        return Picture(rows=[])
    plan = layout(nodes, edges, width)
    return draw(nodes, edges, plan)


def edge_style(src: Node, dst: Node) -> str:
    """線の色: 出る側の状態に合わせる（どちらかが動いていれば動いている色）。"""
    if src.style == RUN or dst.style == RUN:
        return RUN
    if src.style == DONE:
        return DONE
    if src.style in (YOU, BAD):
        return src.style
    return LINE


def draw(nodes: dict[str | int, Node], edges: list[Edge], plan: Plan | None = None) -> Picture:
    """並べ終えた点と線を升目に描く。"""
    if not nodes:
        return Picture(rows=[])
    if plan is None:
        plan = layout(nodes, edges)
    everything = _everything(nodes, plan.vias)
    lines: dict[tuple[int, int], tuple[int, str, str]] = {}

    def mark(x: int, y: int, bits: int, kind: str, style: str) -> None:
        old_bits, old_kind, old_style = lines.get((x, y), (0, kind, style))
        # 点線は他の線と重なれば実線にする
        if old_bits and old_kind != kind:
            kind = DEP if DEP in (kind, old_kind) else PARENT
        if old_bits and _RANK.get(old_style, 1) > _RANK.get(style, 1):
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

    def out_x(node: Node) -> int:
        if node.via:
            return node.x + plan.columns.get(node.layer, 0)
        if node.card:
            return node.x + node.footprint
        return node.x + node.first_width + 1

    def in_x(node: Node) -> int:
        return node.x - 1

    arrows: list[tuple[int, int, str]] = []
    for layer, nets in plan.gaps.items():
        for net in nets:
            lane = plan.lanes.get(layer, {}).get(id(net))
            for seg in net.segments:
                src, dst = everything[seg.src], everything[seg.dst]
                if lane is None:
                    hline(src.y, out_x(src), in_x(dst), seg.kind, seg.style)
                else:
                    hline(src.y, out_x(src), lane, seg.kind, seg.style)
                    vline(lane, src.y, dst.y, seg.kind, seg.style)
                    hline(dst.y, lane, in_x(dst), seg.kind, seg.style)
                if not dst.via:
                    arrows.append((in_x(dst), dst.y, seg.style))
    for via in plan.vias.values():
        kind = str(via.key[2]) if isinstance(via.key, tuple) else DEP
        left = lines.get((via.x - 1, via.y))
        style = left[2] if left else LINE
        hline(via.y, via.x - 1, out_x(via), kind, style)

    real = list(nodes.values())
    width = max([n.x + n.footprint for n in real] + [x + 1 for x, _ in lines]) + 1
    height = max([n.bottom + 1 for n in real] + [y + 1 for _, y in lines])
    heavy = LOOK in (BOLD, METRO)
    grid: list[list[tuple[str, str]]] = [[(" ", "")] * width for _ in range(height)]
    for (x, y), (bits, kind, style) in lines.items():
        if not (0 <= y < height and 0 <= x < width) or not bits:
            continue
        dotted, solid = (_HEAVY_DOTTED, _HEAVY) if heavy else (_DOTTED, _ROUND)
        table = dotted if kind == TO_GOAL and bits in dotted else solid
        grid[y][x] = (table.get(bits, "┼"), style)
    for x, y, style in arrows:
        if 0 <= x < width:
            grid[y][x] = (ARROW, style)

    hits: dict[tuple[int, int], int] = {}
    text_cells: set[tuple[int, int]] = set()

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
                text_cells.add((x + dx, y))
                if activity_id is not None:
                    hits[(x + dx, y)] = activity_id
            x += w
        return x

    for node in real:
        label_style = DONE if node.style == DONE else LABEL
        label_lines = node.label_lines
        cx = node.x + (1 if node.card else 0)
        x = put(cx, node.y, node.glyph, node.style, node.activity_id)
        if LOOK == METRO:
            for n, line in enumerate(label_lines, start=1):
                x = put(cx, node.y + n, line, label_style, node.activity_id)
                if n == 1 and node.badge:
                    put(x + 1, node.y + n, node.badge, BADGE, node.activity_id)
        else:
            if label_lines:
                x = put(x, node.y, " ", node.style, node.activity_id)
                x = put(x, node.y, label_lines[0], label_style, node.activity_id)
            if node.badge:
                x = put(x, node.y, " ", "", node.activity_id)
                put(x, node.y, node.badge, BADGE, node.activity_id)
            for n, line in enumerate(label_lines[1:], start=1):
                put(cx + 2, node.y + n, line, label_style, node.activity_id)
        if node.stop_text:
            style = f"pill_{node.style}" if node.style in PILL_STYLES else _stop_style(node.style)
            put(cx, node.stop_y, node.stop_text, style, node.activity_id)
        if node.card:
            _frame(grid, node, hits, lines)
    line_cells = {xy for xy, (bits, _k, _s) in lines.items() if bits} | {(x, y) for x, y, _ in arrows}
    return Picture(
        rows=grid, hits=hits, nodes=nodes, edges=edges,
        line_cells=line_cells, text_cells=text_cells, fits=plan.fits,
    )


def _frame(
    grid: list[list[tuple[str, str]]], node: Node, hits: dict[tuple[int, int], int],
    lines: dict[tuple[int, int], tuple[int, str, str]],
) -> None:
    """枠の見た目のとき、点を角の丸い枠で囲む。線が出ていく行は右の辺を ├ にする。"""
    x0, x1 = node.x, node.x + node.footprint - 1
    y0, y1 = node.y - 1, node.bottom
    style = f"card_{node.style}"
    height, width = len(grid), len(grid[0]) if grid else 0

    def cell(x: int, y: int, ch: str) -> None:
        if 0 <= y < height and 0 <= x < width:
            grid[y][x] = (ch, style)
            if node.activity_id is not None:
                hits[(x, y)] = node.activity_id

    for x in range(x0 + 1, x1):
        cell(x, y0, "─")
        cell(x, y1, "─")
    for y in range(y0 + 1, y1):
        cell(x0, y, "│")
        leaving = lines.get((x1 + 1, y), (0, "", ""))[0] & _E
        cell(x1, y, "├" if leaving else "│")
    cell(x0, y0, "╭")
    cell(x1, y0, "╮")
    cell(x0, y1, "╰")
    cell(x1, y1, "╯")
    # 枠の中は空いた桁も含めて押せば当たる（選んだときに枠ごと塗れる）
    if node.activity_id is not None:
        for y in range(max(y0 + 1, 0), min(y1, height)):
            for x in range(x0 + 1, min(x1, width)):
                hits[(x, y)] = node.activity_id


def _stop_style(style: str) -> str:
    if style in (DONE, QUIET):
        return DONE
    if style == LABEL:
        return STOP
    return style if style != "claude" else STOP


# ---- 状態ごとの面（統合の線が無い作業を並べる） ----

# (見出し, その様式, 入る止まり方)。空の列は出さない
BOARD_COLUMNS = (
    ("Your turn", YOU, frozenset({"ask", "human"})),
    ("Running", RUN, frozenset({"live", "working"})),
    ("Stuck", BAD, frozenset({"stalled", "halted", "dep", "external", "close", "judge", "children", "unstarted"})),
    ("Not started", CLAUDE, frozenset({"idle"})),
)
# 1列に並べる点の上限（超えた分は列の下に数だけ出す）
BOARD_COLUMN_CAP = 12
BOARD_TOP = 2


def board_columns(snapshot: Snapshot, activity_ids: list[int]) -> list[tuple[str, str, list[dict]]]:
    """作業を状態の列に分ける。列の中は渡された順のまま。どの列にも入らない止まり方は最後の列へ。"""
    columns: list[tuple[str, str, list[dict]]] = [(title, style, []) for title, style, _ in BOARD_COLUMNS]
    for activity_id in activity_ids:
        act = snapshot.activities.get(activity_id)
        if act is None:
            continue
        kind = node_kind(act)
        for n, (_title, _style, kinds) in enumerate(BOARD_COLUMNS):
            if kind in kinds:
                columns[n][2].append(act)
                break
        else:
            columns[-1][2].append(act)
    return [c for c in columns if c[2]]


def board_stop(activity: dict) -> str:
    """面の点の下の1行: 止まり方に、時刻の入っていないものには最後に触ってからの時間を添える。"""
    label = stop_label(activity)
    if node_kind(activity) in ("live", "stalled"):
        return label
    touched = elapsed_text(activity.get("last_touch_at"))
    return f"{label} · {touched}" if touched else label


def board(snapshot: Snapshot, activity_ids: list[int], width: int | None = None) -> Picture:
    """統合の線が無い作業を、状態の列（Your turn・Running・Stuck・Not started）に並べる。

    線は引かない。列の上に見出しと数、列に入りきらない分は列の下に「+N more」。"""
    columns = board_columns(snapshot, activity_ids)
    if not columns:
        return Picture(rows=[])
    nodes: dict[str | int, Node] = {}
    overflow: dict[int, int] = {}
    for layer, (_title, _style, acts) in enumerate(columns):
        for slot, act in enumerate(acts[:BOARD_COLUMN_CAP]):
            nodes[act["id"]] = Node(
                act["id"], node_glyph(act), display_title(act), node_style(act), board_stop(act),
                layer=layer, slot=slot, activity_id=act["id"], top=BOARD_TOP,
            )
        overflow[layer] = max(len(acts) - BOARD_COLUMN_CAP, 0)
    plan = None
    for fit in (*WIDE_FITS, *FITS) if width is not None else FITS[:1]:
        plan = _place(nodes, {}, {}, {}, fit)
        right = max(n.x + n.footprint for n in nodes.values()) + 1
        if width is None or right <= width:
            plan.fits = True
            break
        plan.fits = False
    assert plan is not None
    picture = draw(nodes, [], plan)
    xs = {n.layer: n.x for n in nodes.values()}
    extra = 0
    for layer in overflow:
        if overflow[layer]:
            column = [n for n in nodes.values() if n.layer == layer]
            extra = max(extra, max(n.bottom for n in column) + 2 - picture.height)
    for _ in range(max(extra, 0)):
        picture.rows.append([(" ", "")] * picture.width)
    for layer, (title, style, acts) in enumerate(columns):
        x = xs[layer]
        room = max(plan.columns.get(layer, 0), 8)
        _write(picture, x, 0, truncate(title, room - 3), style)
        _write(picture, x + _width(truncate(title, room - 3)) + 1, 0, str(len(acts)), "faint")
        if overflow[layer]:
            bottom = max(n.bottom for n in nodes.values() if n.layer == layer) + 1
            _write(picture, x, bottom, f"+{overflow[layer]} more", "faint")
    return picture


def _write(picture: Picture, x: int, y: int, text: str, style: str) -> None:
    """升目の行yの桁xから字を置く（幅をはみ出す分は置かない）。"""
    if not (0 <= y < len(picture.rows)):
        return
    row = picture.rows[y]
    for ch in text:
        w = char_width(ch)
        if x + w > len(row):
            break
        row[x] = (ch, style)
        if w == 2:
            row[x + 1] = ("", style)
        x += w
