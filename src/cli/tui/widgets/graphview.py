"""点と線のグラフを描く欄。並べ方は src.cli.core.graph（作業）と src.cli.core.goals（ゴール）にある。

3つの見方:
- 作業: 統合1つの子を、依存の順に点と線で
- ゴール: つながったゴールのまとまりを、下位のゴール・横の依存の線で
- 状態の面: どの統合にも入っていない最近の作業を、状態の列（あなたの番・動いている・止まっている・
  未着手）に並べる（線は無い）

欄の幅に収まるように並べる（段の間を詰め、題を2行に折り、短くする）。どうしても収まらない
ときだけ横にスクロールする。幅が変われば並べ直す。

マウス: 点に載せると説明が出る。押すと選んで、下の欄でその点に何かできる（答える・題を変える・
セッションへ送る・状態を変える・詳しく見る）。入れ子の統合（✷）は押すとその場で開く・閉じる。
動いている点と線は空色で、ゆっくり明滅する（動きを減らす設定では明滅しない）。

幅2の字（日本語）は升目では2桁を使うが、描くときは同じ様式の続きをまとめて1つの区切りにする
（1字ずつ区切ると、書き出したSVG等で字の間が空いて見える）。
"""
from __future__ import annotations

from collections.abc import Callable

from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.geometry import Size
from textual.message import Message
from textual.scroll_view import ScrollView
from textual.strip import Strip

from src.cli.core import goals, graph
from src.cli.core.model import RUN, Snapshot
from src.cli.tui import palette

PULSE_SECONDS = 0.6
ACTIVITIES = "activities"
GOALS = "goals"
BOARD = "board"


def merge_cells(cells: list[tuple[str, Style]]) -> list[Segment]:
    """同じ様式の続く字を1つの区切りにまとめる。"""
    segments: list[Segment] = []
    buffer: list[str] = []
    current: Style | None = None
    for ch, st in cells:
        if current is not None and st != current:
            segments.append(Segment("".join(buffer), current))
            buffer = []
        current = st
        buffer.append(ch)
    if current is not None and buffer:
        segments.append(Segment("".join(buffer), current))
    return segments


class GraphView(ScrollView, can_focus=True):
    DEFAULT_CSS = """
    GraphView {
        height: 1fr;
        width: 1fr;
        scrollbar-size: 1 1;
    }
    """

    BINDINGS = [
        # h は（どのタブでも）ヘルプを開くので、左右は矢印だけ
        Binding("left", "move(-1, 0)", "Left", show=False),
        Binding("right", "move(1, 0)", "Right", show=False),
        Binding("up,k", "move(0, -1)", "Up", show=False),
        Binding("down,j", "move(0, 1)", "Down", show=False),
        Binding("enter", "open", "Open", show=False),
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
        self.mode = ACTIVITIES
        self.orch_id: int | None = None
        self.goal_ids: list[int] = []
        self.board_ids: list[int] = []
        self.expanded: set[int] = set()
        self.picture = graph.Picture(rows=[])
        self.selected: int | None = None
        self.hovered: int | None = None
        self.pulse = False
        self.describe: Callable[[int], Text | None] | None = None

    def on_mount(self) -> None:
        if self.app.animation_level != "none":
            self.set_interval(PULSE_SECONDS, self._toggle_pulse)

    def _toggle_pulse(self) -> None:
        if not self.display or not any(n.style == RUN for n in self.picture.nodes.values()):
            return
        self.pulse = not self.pulse
        self.refresh()

    def show(self, snapshot: Snapshot, orch_id: int | None) -> None:
        if orch_id != self.orch_id or self.mode != ACTIVITIES:
            self.expanded = set()
            self.selected = None
            self.scroll_to(0, 0, animate=False)
        self.mode = ACTIVITIES
        self.snapshot = snapshot
        self.orch_id = orch_id
        self._layout()

    def show_goals(self, snapshot: Snapshot, goal_ids: list[int]) -> None:
        if goal_ids != self.goal_ids or self.mode != GOALS:
            self.selected = None
            self.scroll_to(0, 0, animate=False)
        self.mode = GOALS
        self.snapshot = snapshot
        self.goal_ids = list(goal_ids)
        self._layout()

    def show_board(self, snapshot: Snapshot, activity_ids: list[int]) -> None:
        if self.mode != BOARD:
            self.selected = None
            self.scroll_to(0, 0, animate=False)
        self.mode = BOARD
        self.orch_id = None
        self.snapshot = snapshot
        self.board_ids = list(activity_ids)
        self._layout()

    def _draw(self, width: int | None) -> graph.Picture:
        if self.snapshot is None:
            return graph.Picture(rows=[])
        if self.mode == BOARD:
            return graph.board(self.snapshot, self.board_ids, width)
        if self.mode == GOALS:
            return goals.render(self.snapshot, self.goal_ids, width)
        if self.orch_id is None:
            return graph.Picture(rows=[])
        return graph.render(self.snapshot, self.orch_id, self.expanded, width)

    def _layout(self) -> None:
        width = self.size.width or None
        self.picture = self._draw(width)
        if width is not None and self.picture.height > self.size.height:
            # 縦のスクロールバーが出る分だけ狭く並べ直す
            self.picture = self._draw(max(width - self.scrollbar_size_vertical, 1))
        self.virtual_size = Size(self.picture.width, self.picture.height)
        if self.selected is not None and self.selected not in self.picture.nodes:
            self.selected = None
        self.refresh()

    def on_resize(self, event: events.Resize) -> None:
        self._layout()
        self.call_after_refresh(self.keep_selected_visible)

    def keep_selected_visible(self) -> None:
        if self.selected is not None:
            where = self.picture.where(self.selected)
            if where is not None:
                self.scroll_to_region_of(*where)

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
        region = self.scrollable_content_region
        width, height = region.width, region.height
        node = self.picture.nodes.get(self.selected) if self.selected is not None else None
        tall = (node.bottom + 1 - node.y) if node is not None else 3
        target_x = self.scroll_offset.x
        target_y = self.scroll_offset.y
        if x < target_x or x > target_x + width - 20:
            target_x = max(x - 4, 0)
        if y < target_y or y + tall > target_y + height:
            target_y = max(y - 1, 0)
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

    def node_at(self, x: int, y: int) -> int | None:
        """升目の桁にある点（作業のid）。統合の根とゴールは数えない。"""
        activity_id = self.picture.hits.get((x, y))
        if activity_id is None or (self.mode == ACTIVITIES and activity_id == self.orch_id):
            return None
        return activity_id

    def _node_under(self, event: events.MouseEvent) -> int | None:
        offset = event.get_content_offset(self)
        if offset is None:
            return None
        return self.node_at(int(offset.x + self.scroll_offset.x), int(offset.y + self.scroll_offset.y))

    def on_click(self, event: events.Click) -> None:
        activity_id = self._node_under(event)
        if activity_id is None:
            return
        event.stop()
        self.focus()
        act = (self.snapshot.activities.get(activity_id) if self.snapshot else None) or {}
        if self.mode == ACTIVITIES and act.get("is_orch") and act.get("children"):
            self.toggle(activity_id)
        self._pick(activity_id, open=event.chain >= 2)

    def on_mouse_move(self, event: events.MouseMove) -> None:
        activity_id = self._node_under(event)
        if activity_id == self.hovered:
            return
        self.hovered = activity_id
        self.tooltip = self.describe(activity_id) if activity_id is not None and self.describe is not None else None
        self.refresh()

    def on_leave(self, event: events.Leave) -> None:
        if self.hovered is not None:
            self.hovered = None
            self.tooltip = None
            self.refresh()

    # ---- 描画 ----

    def render_line(self, y: int) -> Strip:
        return self._line(y).apply_style(self.rich_style)

    def _line(self, y: int) -> Strip:
        scroll_x, scroll_y = self.scroll_offset
        n = int(y + scroll_y)
        width = self.size.width
        if not self.picture.rows:
            if y == 1:
                empty = {
                    ACTIVITIES: " Pick an orchestration on the left to draw it here",
                    GOALS: " Pick a goal group on the left",
                    BOARD: " No open work was touched lately",
                }[self.mode]
                return Strip([Segment(empty, palette.style("dim"))]).crop(0, width)
            return Strip.blank(width)
        if not (0 <= n < len(self.picture.rows)):
            return Strip.blank(width)
        marked: dict[tuple[int, int], Style] = {}
        for xy, aid in self.picture.hits.items():
            if xy[1] != n:
                continue
            if aid == self.selected:
                marked[xy] = palette.SELECTED_BG + Style(underline=True)
            elif aid == self.hovered:
                marked[xy] = Style(underline=True)
        cells: list[tuple[str, Style]] = []
        for x, (ch, name) in enumerate(self.picture.rows[n]):
            if ch == "":
                continue
            st: Style = palette.style("run_dim" if name == RUN and self.pulse else name)
            extra = marked.get((x, n))
            if extra is not None:
                st = st + extra
            cells.append((palette.glyph(ch), st))
        return Strip(merge_cells(cells)).crop(int(scroll_x), int(scroll_x) + width).extend_cell_length(width)
