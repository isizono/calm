"""いま: 左にあなたの番と、Claude・外部の番で止まっているもの。右で答える。下に統合ごとの鎖。"""
from __future__ import annotations

from typing import TYPE_CHECKING

from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Static

from src.cli.core import glyphs
from src.cli.core.model import (
    YOU,
    QueueItem,
    Snapshot,
    node_glyph,
    node_style,
    stop_label,
)
from src.cli.core.text import text_width, truncate
from src.cli.tui import palette
from src.cli.tui.widgets.answer import AnswerPane
from src.cli.tui.widgets.rows import Row, RowList

if TYPE_CHECKING:
    from src.cli.tui.app import CalmApp

ORCH_TITLE_WIDTH = 22


def queue_row(q: QueueItem, width: int) -> Row:
    tail = f"  {glyphs.UNBLOCKS}{q.unblocks}" if q.unblocks else ""
    where = "あなたの作業" if q.kind == "human" else ""
    if not where and q.path:
        top = q.path[0]
        where = truncate(str(top.get("title") or ""), 14) if top.get("is_orch") else ""
    room = max(width - 2 - text_width(tail) - (text_width(where) + 2 if where else 0) - 2, 8)
    segments = [(glyphs.KIND_GLYPHS["ask"] + " ", YOU), (truncate(q.title, room), "normal"), (tail, YOU)]
    if where:
        segments.append(("  " + where, "dim"))
    return Row(segments, key=q.key)


def stuck_row(act: dict, width: int) -> Row:
    label = stop_label(act)
    reason = (act.get("stop") or {}).get("reason") or ""
    title = truncate(str(act.get("title") or ""), max(width // 2, 12))
    rest = truncate(f"{label}  {reason}" if reason and reason != label else label, max(width - text_width(title) - 6, 6))
    return Row([(node_glyph(act) + " ", node_style(act)), (title, "normal"), ("  " + rest, "dim")], key=act["id"])


def orch_row(snapshot: Snapshot, orch: dict) -> Row:
    title = truncate(str(orch.get("title") or ""), ORCH_TITLE_WIDTH)
    pad = " " * max(ORCH_TITLE_WIDTH - text_width(title), 0)
    segments: list[tuple[str, str]] = [(glyphs.ORCH + " ", "orch"), (title + pad + "  ", "normal")]
    x = sum(text_width(palette.glyph(s)) for s, _ in segments)
    hits: list[tuple[int, int, object]] = []
    for cell in snapshot.chain(orch["id"]):
        w = text_width(palette.glyph(cell.text))
        if cell.activity_id is not None and cell.activity_id != orch["id"]:
            hits.append((x, x + w, cell.activity_id))
        segments.append((cell.text, cell.style))
        x += w
    return Row(segments, key=orch["id"], hits=hits)


class NowTab(Vertical):
    DEFAULT_CSS = """
    NowTab #now-main {
        height: 1fr;
    }
    NowTab #now-left {
        width: 46%;
        min-width: 34;
    }
    NowTab .head {
        height: 1;
        color: $text-muted;
    }
    NowTab #queue {
        height: 2fr;
    }
    NowTab #stuck {
        height: 1fr;
    }
    NowTab #now-orchs {
        height: auto;
        max-height: 8;
    }
    """

    def compose(self) -> ComposeResult:
        with Horizontal(id="now-main"):
            with Vertical(id="now-left"):
                yield Static(id="queue-head", classes="head")
                yield RowList(id="queue", empty="あなたの番は無い")
                yield Static(id="stuck-head", classes="head")
                yield RowList(id="stuck", empty="止まっているものは無い")
            yield AnswerPane(id="now-answer", empty="左の「あなたの番」を選ぶと、ここで答えられる")
        yield Static(id="orchs-head", classes="head")
        yield RowList(id="now-orchs", empty="開いた統合は無い")

    @property
    def calm(self) -> CalmApp:
        return self.app  # type: ignore[return-value]

    @property
    def pane(self) -> AnswerPane:
        return self.query_one("#now-answer", AnswerPane)

    @property
    def queue(self) -> RowList:
        return self.query_one("#queue", RowList)

    def update_from(self, snapshot: Snapshot) -> None:
        width = max(self.query_one("#now-left").size.width - 2, 30)
        items = snapshot.home_queue()
        self._items = {q.key: q for q in items}
        self.query_one("#queue-head", Static).update(palette.text([("あなたの番 ", "you"), (str(len(items)), "you")]))
        self.queue.set_rows([queue_row(q, width) for q in items])
        stuck = snapshot.stuck_elsewhere()
        self.query_one("#stuck-head", Static).update(palette.text([("Claude・外部の番で止まってる ", "dim"), (str(len(stuck)), "dim")]))
        self.query_one("#stuck", RowList).set_rows([stuck_row(a, width) for a in stuck])
        orchs = snapshot.orchs()
        self.query_one("#orchs-head", Static).update(palette.text([("統合 ", "dim"), (str(len(orchs)), "dim"), ("  記号を押すとその作業へ", "dim")]))
        self.query_one("#now-orchs", RowList).set_rows([orch_row(snapshot, o) for o in orchs])
        self.pane.refresh_from(snapshot)
        if self.pane.flow.target is None and self.pane.ask is None and items and not self.pane.flow.history:
            # 開いたときは、いちばん動くものを右に出しておく（送るのは書いてEnter 2回）
            self.open_item(items[0])

    def on_resize(self, event: events.Resize) -> None:
        if self.calm.loaded and event.size.width:
            self.update_from(self.calm.snapshot)

    def open_item(self, q: QueueItem) -> None:
        snapshot = self.calm.snapshot
        if q.ask is not None:
            self.pane.show_ask(q.ask, snapshot=snapshot)
        elif q.activity is not None and q.condition is not None:
            self.pane.show_condition(q.activity, q.condition, snapshot=snapshot)
        self.queue.select_key(q.key, notify=False)

    def open_key(self, key: object) -> bool:
        q = getattr(self, "_items", {}).get(key)
        if q is None:
            return False
        self.open_item(q)
        return True

    def step(self, delta: int) -> None:
        """] [ で次・前のあなたの番へ。"""
        rows = [r.key for r in self.queue.rows if r.key is not None]
        if not rows:
            return
        target = self.pane.flow.target
        current = None if target is None else (f"ask:{target.ref}" if target.is_ask else f"cond:{target.ref}")
        keys = list(rows)
        here = keys.index(current) if current in keys else None
        n = 0 if here is None else (here + delta) % len(keys)
        self.open_key(keys[n])

    def on_row_list_selected(self, event: RowList.Selected) -> None:
        if event.rows.id == "queue":
            event.stop()
            self.open_key(event.key)

    def on_row_list_activated(self, event: RowList.Activated) -> None:
        event.stop()
        if event.rows.id == "queue":
            self.open_key(event.key)
            self.pane.focus_box()
        elif isinstance(event.key, int):
            self.calm.show_in_graph(event.key)

    def on_row_list_cell_clicked(self, event: RowList.CellClicked) -> None:
        if event.rows.id != "now-orchs" or not isinstance(event.target, int):
            return
        event.stop()
        self.calm.open_activity(event.target)

    def focus_main(self) -> None:
        self.queue.focus()
