"""行の並び（一覧・あなたの番・統合の鎖など、どのタブの左の並びにも使う）。

行は (文, 様式の名前) の並び。見出しの行（keyがNone）は選べない。
行の中の一部（鎖の1こまなど）にクリックの行き先を持たせられる。
マウス: クリックで選ぶ、ダブルクリックで開く、ホイールで送る。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from rich.segment import Segment
from textual import events
from textual.binding import Binding
from textual.geometry import Size
from textual.message import Message
from textual.scroll_view import ScrollView
from textual.strip import Strip

from src.cli.core.text import char_width
from src.cli.tui import palette


@dataclass
class Row:
    segments: list[tuple[str, str]]
    key: object | None = None
    # (始まりの桁, 終わりの桁, 行き先): その範囲のクリックは CellClicked になる
    hits: list[tuple[int, int, object]] = field(default_factory=list)


def row_width(segments: list[tuple[str, str]]) -> int:
    return sum(char_width(ch) for chunk, _ in segments for ch in palette.glyph(chunk))


class RowList(ScrollView, can_focus=True):
    """選べる行の並び。"""

    DEFAULT_CSS = """
    RowList {
        height: 1fr;
        overflow-x: hidden;
        scrollbar-size-vertical: 1;
    }
    """

    BINDINGS = [
        Binding("up,k", "move(-1)", "上", show=False),
        Binding("down,j", "move(1)", "下", show=False),
        Binding("pageup", "page(-1)", "前のページ", show=False),
        Binding("pagedown", "page(1)", "次のページ", show=False),
        Binding("home", "edge(-1)", "先頭", show=False),
        Binding("end", "edge(1)", "最後", show=False),
        Binding("enter", "activate", "開く", show=False),
    ]

    class Selected(Message):
        def __init__(self, rows: RowList, key: object) -> None:
            super().__init__()
            self.rows = rows
            self.key = key

        @property
        def control(self) -> RowList:
            return self.rows

    class Activated(Selected):
        """Enterかダブルクリックで開いた。"""

    class CellClicked(Message):
        def __init__(self, rows: RowList, target: object) -> None:
            super().__init__()
            self.rows = rows
            self.target = target

        @property
        def control(self) -> RowList:
            return self.rows

    def __init__(self, *, empty: str = "", id: str | None = None, classes: str | None = None) -> None:
        super().__init__(id=id, classes=classes)
        self.rows: list[Row] = []
        self.index: int | None = None
        self.empty = empty

    # ---- 中身 ----

    @property
    def selected_key(self) -> object | None:
        if self.index is None or not (0 <= self.index < len(self.rows)):
            return None
        return self.rows[self.index].key

    def set_rows(self, rows: list[Row], *, keep: bool = True) -> None:
        """行を入れ替える。keepなら同じkeyの行を選んだままにする（無ければ近い位置）。"""
        previous = self.selected_key if keep else None
        old_index = self.index
        self.rows = rows
        self.index = None
        if previous is not None:
            for n, row in enumerate(rows):
                if row.key == previous:
                    self.index = n
                    break
        if self.index is None:
            self.index = self._nearest_selectable(old_index or 0)
        width = max((row_width(r.segments) for r in rows), default=0) + 2
        self.virtual_size = Size(width, len(rows))
        self._keep_visible()
        self.refresh()

    def select_key(self, key: object, *, notify: bool = True) -> bool:
        for n, row in enumerate(self.rows):
            if row.key == key:
                self._select(n, notify=notify)
                return True
        return False

    def _nearest_selectable(self, start: int) -> int | None:
        if not self.rows:
            return None
        start = min(max(start, 0), len(self.rows) - 1)
        for distance in range(len(self.rows)):
            for n in (start + distance, start - distance):
                if 0 <= n < len(self.rows) and self.rows[n].key is not None:
                    return n
        return None

    def _select(self, n: int, *, notify: bool = True) -> None:
        if not (0 <= n < len(self.rows)) or self.rows[n].key is None:
            return
        changed = n != self.index
        self.index = n
        self._keep_visible()
        self.refresh()
        if notify and changed:
            self.post_message(self.Selected(self, self.rows[n].key))

    def _keep_visible(self) -> None:
        if self.index is None or not self.size.height:
            return
        top = int(self.scroll_offset.y)
        height = self.size.height
        if self.index < top:
            self.scroll_to(y=self.index, animate=False)
        elif self.index >= top + height:
            self.scroll_to(y=self.index - height + 1, animate=False)

    # ---- キー ----

    def _step(self, delta: int) -> None:
        if not self.rows:
            return
        n = self.index if self.index is not None else (-1 if delta > 0 else len(self.rows))
        while True:
            n += 1 if delta > 0 else -1
            if not (0 <= n < len(self.rows)):
                return
            if self.rows[n].key is not None:
                self._select(n)
                return

    def action_move(self, delta: int) -> None:
        self._step(delta)

    def action_page(self, direction: int) -> None:
        for _ in range(max(self.size.height - 1, 1)):
            before = self.index
            self._step(direction)
            if self.index == before:
                break

    def action_edge(self, direction: int) -> None:
        candidates = [n for n, r in enumerate(self.rows) if r.key is not None]
        if candidates:
            self._select(candidates[-1] if direction > 0 else candidates[0])

    def action_activate(self) -> None:
        key = self.selected_key
        if key is not None:
            self.post_message(self.Activated(self, key))

    # ---- マウス ----

    def on_click(self, event: events.Click) -> None:
        # 枠（border）の付いた欄でも、中身の左上から数える
        offset = event.get_content_offset(self)
        if offset is None:
            return
        n = int(offset.y + self.scroll_offset.y)
        if not (0 <= n < len(self.rows)):
            return
        row = self.rows[n]
        x = int(offset.x + self.scroll_offset.x) - 1  # 先頭の1桁は選んだ印
        for start, end, target in row.hits:
            if start <= x < end:
                event.stop()
                self.post_message(self.CellClicked(self, target))
                return
        if row.key is None:
            return
        self.focus()
        self._select(n)
        if event.chain >= 2:
            self.post_message(self.Activated(self, row.key))

    # ---- 描画 ----

    def render_line(self, y: int) -> Strip:
        return self._line(y).apply_style(self.rich_style)

    def _line(self, y: int) -> Strip:
        scroll_x, scroll_y = self.scroll_offset
        n = int(y + scroll_y)
        width = self.size.width
        if not self.rows:
            if y == 0 and self.empty:
                return Strip([Segment(" " + self.empty, palette.style("dim"))]).crop(0, width)
            return Strip.blank(width)
        if not (0 <= n < len(self.rows)):
            return Strip.blank(width)
        row = self.rows[n]
        selected = n == self.index and row.key is not None
        base = palette.SELECTED_BG if selected and self.has_focus else None
        marker = palette.glyph("▌") if selected else " "
        segments = [Segment(marker, palette.style("you" if self.has_focus else "dim"))]
        for chunk, name in row.segments:
            st = palette.style(name)
            segments.append(Segment(palette.glyph(chunk), base + st if base else st))
        strip = Strip(segments).crop(int(scroll_x), int(scroll_x) + width)
        if base is not None:
            strip = strip.extend_cell_length(width, base)
        return strip.extend_cell_length(width)

    def on_focus(self) -> None:
        self.refresh()

    def on_blur(self) -> None:
        self.refresh()

    def on_resize(self) -> None:
        self._keep_visible()
