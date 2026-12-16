"""統合の点と線のグラフを描く欄。並べ方は src.cli.core.graph にある。

クリック: 点を選ぶ。入れ子の統合（✷）はその場で子を開く・閉じる。あなたの番の点（金色の ◐）は
答える欄を開く。動いている点と線は空色で、ゆっくり明滅する（動きを減らす設定では明滅しない）。
"""
from __future__ import annotations

from rich.segment import Segment
from rich.style import Style
from textual import events
from textual.binding import Binding
from textual.geometry import Size
from textual.message import Message
from textual.scroll_view import ScrollView
from textual.strip import Strip

from src.cli.core import graph
from src.cli.core.model import RUN, Snapshot
from src.cli.tui import palette

PULSE_SECONDS = 0.6


class GraphView(ScrollView, can_focus=True):
    DEFAULT_CSS = """
    GraphView {
        height: 1fr;
        width: 1fr;
        scrollbar-size: 1 1;
    }
    """

    BINDINGS = [
        Binding("left,h", "move(-1, 0)", "左", show=False),
        Binding("right,l", "move(1, 0)", "右", show=False),
        Binding("up,k", "move(0, -1)", "上", show=False),
        Binding("down,j", "move(0, 1)", "下", show=False),
        Binding("enter", "open", "開く", show=False),
    ]

    class Picked(Message):
        """点を選んだ（activity_id）。openならダブルクリックかEnter。"""

        def __init__(self, view: GraphView, activity_id: int, open: bool) -> None:
            super().__init__()
            self.view = view
            self.activity_id = activity_id
            self.open = open

        @property
        def control(self) -> GraphView:
            return self.view

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self.snapshot: Snapshot | None = None
        self.orch_id: int | None = None
        self.expanded: set[int] = set()
        self.picture = graph.Picture(rows=[])
        self.selected: int | None = None
        self.pulse = False

    def on_mount(self) -> None:
        if self.app.animation_level != "none":
            self.set_interval(PULSE_SECONDS, self._toggle_pulse)

    def _toggle_pulse(self) -> None:
        if not self.display or not any(n.style == RUN for n in self.picture.nodes.values()):
            return
        self.pulse = not self.pulse
        self.refresh()

    def show(self, snapshot: Snapshot, orch_id: int | None) -> None:
        if orch_id != self.orch_id:
            self.expanded = set()
            self.selected = None
            self.scroll_to(0, 0, animate=False)
        self.snapshot = snapshot
        self.orch_id = orch_id
        self._layout()

    def _layout(self) -> None:
        if self.snapshot is None or self.orch_id is None:
            self.picture = graph.Picture(rows=[])
        else:
            self.picture = graph.render(self.snapshot, self.orch_id, self.expanded)
        self.virtual_size = Size(self.picture.width + 1, self.picture.height + 1)
        if self.selected is not None and self.selected not in self.picture.nodes:
            self.selected = None
        self.refresh()

    def toggle(self, activity_id: int) -> None:
        """入れ子の統合を開く・閉じる。"""
        if activity_id in self.expanded:
            self.expanded.discard(activity_id)
        else:
            self.expanded.add(activity_id)
        self._layout()

    def select(self, activity_id: int) -> None:
        self.selected = activity_id
        where = self.picture.where(activity_id)
        if where is not None:
            self.scroll_to_region_of(*where)
        self.refresh()

    def scroll_to_region_of(self, x: int, y: int) -> None:
        width, height = self.size.width, self.size.height
        target_x = self.scroll_offset.x
        target_y = self.scroll_offset.y
        if x < target_x or x > target_x + width - 20:
            target_x = max(x - 4, 0)
        if y < target_y or y > target_y + height - 3:
            target_y = max(y - 2, 0)
        self.scroll_to(target_x, target_y, animate=False)

    # ---- 操作 ----

    def _activity_nodes(self) -> list[graph.Node]:
        return [n for k, n in self.picture.nodes.items() if isinstance(k, int)]

    def action_move(self, dx: int, dy: int) -> None:
        nodes = self._activity_nodes()
        if not nodes:
            return
        current = self.picture.nodes.get(self.selected) if self.selected is not None else None
        if current is None:
            self._pick(nodes[0].key, open=False)
            return
        best = None
        for node in nodes:
            if node is current:
                continue
            if dx and (node.layer - current.layer) * dx <= 0:
                continue
            if dy and ((node.slot - current.slot) * dy <= 0 or node.layer != current.layer):
                continue
            distance = abs(node.layer - current.layer) * 10 + abs(node.slot - current.slot)
            if best is None or distance < best[0]:
                best = (distance, node)
        if best is not None:
            self._pick(best[1].key, open=False)

    def action_open(self) -> None:
        if self.selected is not None:
            self._pick(self.selected, open=True)

    def _pick(self, key: object, *, open: bool) -> None:
        if not isinstance(key, int):
            return
        self.select(key)
        self.post_message(self.Picked(self, key, open))

    def on_click(self, event: events.Click) -> None:
        x = int(event.x + self.scroll_offset.x)
        y = int(event.y + self.scroll_offset.y)
        activity_id = self.picture.hits.get((x, y))
        if activity_id is None or activity_id == self.orch_id:
            return
        event.stop()
        self.focus()
        act = (self.snapshot.activities.get(activity_id) if self.snapshot else None) or {}
        if act.get("is_orch") and act.get("children"):
            self.toggle(activity_id)
        self._pick(activity_id, open=event.chain >= 2 or bool(act.get("asks")))

    # ---- 描画 ----

    def render_line(self, y: int) -> Strip:
        scroll_x, scroll_y = self.scroll_offset
        n = int(y + scroll_y)
        width = self.size.width
        if not self.picture.rows:
            if y == 0:
                return Strip([Segment(" 左で統合を選ぶと、ここに点と線で出る", palette.style("dim"))]).crop(0, width)
            return Strip.blank(width)
        if not (0 <= n < len(self.picture.rows)):
            return Strip.blank(width)
        selected_cells = set()
        if self.selected is not None:
            selected_cells = {xy for xy, aid in self.picture.hits.items() if aid == self.selected and xy[1] == n}
        segments: list[Segment] = []
        for x, (ch, name) in enumerate(self.picture.rows[n]):
            if ch == "":
                continue
            st: Style = palette.style("run_dim" if name == RUN and self.pulse else name)
            if (x, n) in selected_cells:
                st = st + palette.SELECTED_BG + Style(underline=True)
            segments.append(Segment(palette.glyph(ch), st))
        return Strip(segments).crop(int(scroll_x), int(scroll_x) + width).extend_cell_length(width)
