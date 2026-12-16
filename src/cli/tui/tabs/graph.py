"""グラフ: 左に統合の並び、右に選んだ統合の点と線。あなたの番の点を押すと、答える欄が横に出る。"""
from __future__ import annotations

from typing import TYPE_CHECKING

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Static

from src.cli.core import glyphs
from src.cli.core.model import Snapshot, node_glyph, node_style, stop_label
from src.cli.core.text import truncate
from src.cli.tui import palette
from src.cli.tui.widgets.answer import AnswerPane
from src.cli.tui.widgets.graphview import GraphView
from src.cli.tui.widgets.rows import Row, RowList

if TYPE_CHECKING:
    from src.cli.tui.app import CalmApp


class GraphTab(Horizontal):
    DEFAULT_CSS = """
    GraphTab #graph-orchs {
        width: 30;
    }
    GraphTab #graph-main {
        width: 1fr;
    }
    GraphTab #graph-title {
        height: 1;
    }
    GraphTab #graph-info {
        height: 2;
        color: $text-muted;
    }
    GraphTab #graph-answer {
        width: 48%;
        border-left: solid $panel-lighten-2;
    }
    """

    BINDINGS = [Binding("escape", "close_drawer", "答える欄を閉じる", show=False)]

    def compose(self) -> ComposeResult:
        yield RowList(id="graph-orchs", empty="開いた統合は無い")
        with Vertical(id="graph-main"):
            yield Static(id="graph-title")
            yield GraphView(id="graph-view")
            yield Static(id="graph-info")
        yield AnswerPane(id="graph-answer", empty="点を押すと、ここで答えられる")

    def on_mount(self) -> None:
        self.pane.display = False

    @property
    def calm(self) -> CalmApp:
        return self.app  # type: ignore[return-value]

    @property
    def pane(self) -> AnswerPane:
        return self.query_one("#graph-answer", AnswerPane)

    @property
    def view(self) -> GraphView:
        return self.query_one("#graph-view", GraphView)

    @property
    def orch_list(self) -> RowList:
        return self.query_one("#graph-orchs", RowList)

    def update_from(self, snapshot: Snapshot) -> None:
        orchs = snapshot.orchs(top_only=False)
        rows = []
        for o in orchs:
            nested = any(snapshot.activities.get(p, {}).get("is_orch") for p in o.get("parents") or [])
            mark = glyphs.NESTED if nested else glyphs.ORCH
            yours = sum(1 for q in snapshot.home_queue() if any(n.get("id") == o["id"] for n in q.path))
            tail = f" {glyphs.KIND_GLYPHS['ask']}{yours}" if yours else ""
            rows.append(Row([(("  " if nested else "") + mark + " ", "orch"), (truncate(str(o.get("title") or ""), 22), "normal"), (tail, "you")], key=o["id"]))
        self.orch_list.set_rows(rows)
        current = self.view.orch_id
        if current not in snapshot.activities and orchs:
            current = orchs[0]["id"]
        self._show(snapshot, current)
        self.pane.refresh_from(snapshot)

    def _show(self, snapshot: Snapshot, orch_id: int | None) -> None:
        self.view.show(snapshot, orch_id)
        if orch_id is not None:
            self.orch_list.select_key(orch_id, notify=False)
        orch = snapshot.activities.get(orch_id) if orch_id is not None else None
        title = self.query_one("#graph-title", Static)
        if orch is None:
            title.update("")
        else:
            title.update(palette.text([(glyphs.ORCH + " ", "orch"), (str(orch.get("title") or ""), "bold"), ("  ✷ を押すと開く・閉じる", "dim")]))
        self._info(snapshot)

    def show_activity(self, activity_id: int) -> None:
        """その作業を含む統合を出して、その点を選ぶ。"""
        snapshot = self.calm.snapshot
        orch_id = snapshot.top_orch(activity_id) if not (snapshot.activities.get(activity_id) or {}).get("is_orch") else activity_id
        if orch_id is None:
            orch_id = snapshot.nearest_orch(activity_id)
        if orch_id is None:
            self.calm.notify_message("この作業はどの統合にも入っていない", "warn")
            return
        # 入れ子の中にあれば、その入れ子を開いておく
        for node in snapshot.path_of(activity_id)[1:-1]:
            if node.get("is_orch"):
                self.view.expanded.add(int(node["id"]))
        self._show(snapshot, orch_id)
        if activity_id != orch_id:
            self.view.select(activity_id)
        self._info(snapshot)
        self.view.focus()

    def _info(self, snapshot: Snapshot) -> None:
        info = self.query_one("#graph-info", Static)
        selected = self.view.selected
        act = snapshot.activities.get(selected) if selected is not None else None
        if act is None:
            info.update(palette.text([("点を選ぶと、ここに止まり方が出る  ← → ↑ ↓ で点を移る・Enter で開く", "dim")]))
            return
        reason = (act.get("stop") or {}).get("reason") or ""
        first = [(node_glyph(act) + " ", node_style(act)), (str(act.get("title") or ""), "bold"), ("  " + stop_label(act), node_style(act))]
        info.update(palette.lines([first, [("  " + truncate(reason, 100), "dim")]]))

    def open_ask_drawer(self, ask: dict) -> None:
        self.pane.display = True
        self.pane.show_ask(ask, snapshot=self.calm.snapshot)

    def open_condition_drawer(self, activity: dict, condition: dict) -> None:
        self.pane.display = True
        self.pane.show_condition(activity, condition, snapshot=self.calm.snapshot)

    def action_close_drawer(self) -> None:
        if self.pane.display:
            self.pane.display = False
            self.view.focus()

    def on_row_list_selected(self, event: RowList.Selected) -> None:
        if event.rows.id == "graph-orchs" and isinstance(event.key, int):
            event.stop()
            self._show(self.calm.snapshot, event.key)

    def on_row_list_activated(self, event: RowList.Activated) -> None:
        if event.rows.id == "graph-orchs":
            event.stop()
            self.view.focus()

    def on_graph_view_picked(self, event: GraphView.Picked) -> None:
        event.stop()
        snapshot = self.calm.snapshot
        self._info(snapshot)
        act = snapshot.activities.get(event.activity_id) or {}
        if not event.open:
            return
        if act.get("asks"):
            ask = snapshot.asks_by_id.get(int(act["asks"][0]["id"]))
            if ask is not None:
                self.open_ask_drawer(ask)
                return
        for q in snapshot.home_queue():
            if q.kind == "human" and q.activity is not None and q.activity["id"] == event.activity_id and q.condition is not None:
                self.open_condition_drawer(q.activity, q.condition)
                return

    def focus_main(self) -> None:
        self.view.focus()
