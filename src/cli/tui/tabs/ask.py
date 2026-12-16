"""ask: 待ち・振り分け待ち・最近を切り替える。待ちは統合ごとにまとめ、答えると動く数の多い順。

右は答える欄。w で取り下げ、d で見送り（理由が要る）、e で $EDITOR に書く。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical

from src.cli.core import glyphs
from src.cli.core.answer import DISMISS, WITHDRAW
from src.cli.core.client import VIEW_LABELS, VIEW_OPEN, VIEW_TRIAGE, VIEWS
from src.cli.core.model import NO_ORCH, YOU, Snapshot, group_asks
from src.cli.core.text import age_text, status_text, summarize, text_width, truncate
from src.cli.tui.widgets.answer import AnswerPane
from src.cli.tui.widgets.rows import Row, RowList

if TYPE_CHECKING:
    from src.cli.tui.app import CalmApp


def ask_row(ask: dict, width: int) -> Row:
    unblocks = int(ask.get("unblocks") or 0)
    tail = f"  {glyphs.UNBLOCKS}{unblocks}" if unblocks else ""
    age = age_text(ask.get("first_seen_at"))
    room = max(width - 4 - text_width(tail) - text_width(age) - 2, 8)
    glyph = glyphs.KIND_GLYPHS["ask"] if ask.get("status") == "open" else glyphs.KIND_GLYPHS["done"]
    style = YOU if ask.get("status") == "open" else "done"
    return Row(
        [("  " + glyph + " ", style), (truncate(summarize(str(ask.get("question") or "")), room), "normal"), (tail, YOU), ("  " + age, "dim")],
        key=int(ask["id_raw"]),
    )


class AskTab(Horizontal):
    DEFAULT_CSS = """
    AskTab #ask-left {
        width: 46%;
        min-width: 34;
    }
    AskTab #ask-views {
        height: 1;
    }
    """

    BINDINGS = [
        Binding("left", "view(-1)", "前の表示", show=False),
        Binding("right", "view(1)", "次の表示", show=False),
        Binding("w", "withdraw", "取り下げる", show=False),
        Binding("d", "dismiss", "見送る", show=False),
        Binding("e", "editor", "エディタで書く", show=False),
    ]

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.view = VIEW_OPEN
        self.listed: dict[str, list[dict]] = {}

    def compose(self) -> ComposeResult:
        with Vertical(id="ask-left"):
            yield RowList(id="ask-views")
            yield RowList(id="asks", empty="ここに出るaskは無い")
        yield AnswerPane(id="ask-answer", empty="左でaskを選ぶと、ここで答えられる")

    def on_mount(self) -> None:
        self.query_one("#ask-views", RowList).can_focus = False

    @property
    def calm(self) -> CalmApp:
        return self.app  # type: ignore[return-value]

    @property
    def pane(self) -> AnswerPane:
        return self.query_one("#ask-answer", AnswerPane)

    @property
    def rows(self) -> RowList:
        return self.query_one("#asks", RowList)

    def _views_row(self, snapshot: Snapshot) -> Row:
        counts = {VIEW_OPEN: snapshot.ask_counts.get("open"), VIEW_TRIAGE: snapshot.ask_counts.get("triage")}
        segments: list[tuple[str, str]] = []
        hits: list[tuple[int, int, object]] = []
        x = 0
        for view in VIEWS:
            count = counts.get(view)
            label = f" {VIEW_LABELS[view]}" + (f" {count}" if count is not None else "") + " "
            w = text_width(label)
            hits.append((x, x + w, view))
            segments.append((label, "focus" if view == self.view else "dim"))
            segments.append(("│", "dim"))
            x += w + 1
        segments.append(("  ← → で切り替え", "dim"))
        return Row(segments[:-2] + segments[-1:], hits=hits)

    def current_asks(self) -> list[dict]:
        if self.view == VIEW_OPEN:
            return list(self.calm.snapshot.asks)
        return list(self.listed.get(self.view) or [])

    def update_from(self, snapshot: Snapshot) -> None:
        self.query_one("#ask-views", RowList).set_rows([self._views_row(snapshot)])
        self._rebuild()
        self.pane.refresh_from(snapshot)

    def set_listed(self, view: str, asks: list[dict]) -> None:
        self.listed[view] = asks
        if view == self.view:
            self._rebuild()

    def _rebuild(self) -> None:
        snapshot = self.calm.snapshot
        width = max(self.query_one("#ask-left").size.width - 2, 30)
        rows: list[Row] = []
        asks = self.current_asks()
        if self.view == VIEW_OPEN:
            for orch_id, title, members in group_asks(snapshot, asks):
                mark = glyphs.ORCH + " " if orch_id is not None else ""
                rows.append(Row([(mark, "orch"), (truncate(title if orch_id is not None else NO_ORCH, width - 4), "dim" if orch_id is None else "bold")]))
                rows.extend(ask_row(a, width) for a in members)
        else:
            for a in asks:
                row = ask_row(a, width)
                row.segments.append(("  " + status_text(a), "dim"))
                rows.append(row)
        self.rows.set_rows(rows)
        if self.pane.flow.target is None and self.pane.ask is None and self.rows.selected_key is not None:
            # 開いたときは選んだ行を右に出しておく（送るのは書いてEnter 2回）
            ask = self._ask(self.rows.selected_key)
            if ask is not None and ask.get("status") == "open":
                self.pane.show_ask(ask, snapshot=snapshot)

    def on_resize(self, event: events.Resize) -> None:
        if self.calm.loaded and event.size.width:
            self._rebuild()

    def _ask(self, ask_id: object) -> dict | None:
        for a in self.current_asks():
            if a.get("id_raw") == ask_id:
                return a
        return None

    def open_ask(self, ask_id: int) -> bool:
        if self.view != VIEW_OPEN:
            self._switch(VIEW_OPEN)
        ask = self.calm.snapshot.asks_by_id.get(ask_id)
        if ask is None:
            return False
        self.rows.select_key(ask_id, notify=False)
        self.pane.show_ask(ask, snapshot=self.calm.snapshot)
        return True

    def step(self, delta: int) -> None:
        keys = [r.key for r in self.rows.rows if r.key is not None]
        if not keys:
            return
        target = self.pane.flow.target
        here = keys.index(target.ref) if target is not None and target.is_ask and target.ref in keys else None
        key = keys[0 if here is None else (here + delta) % len(keys)]
        self.rows.select_key(key)

    def _switch(self, view: str) -> None:
        self.view = view
        self.query_one("#ask-views", RowList).set_rows([self._views_row(self.calm.snapshot)])
        self._rebuild()
        if view != VIEW_OPEN:
            self.calm.load_asks(view)

    def action_view(self, step: int) -> None:
        self._switch(VIEWS[(VIEWS.index(self.view) + step) % len(VIEWS)])

    def action_withdraw(self) -> None:
        self.pane.start_kind(WITHDRAW)

    def action_dismiss(self) -> None:
        self.pane.start_kind(DISMISS)

    def action_editor(self) -> None:
        self.calm.edit_in_editor(self.pane)

    def on_row_list_selected(self, event: RowList.Selected) -> None:
        if event.rows.id != "asks":
            return
        event.stop()
        ask = self._ask(event.key)
        if ask is None:
            return
        if ask.get("status") == "open":
            self.pane.show_ask(ask, snapshot=self.calm.snapshot)
        else:
            self.pane.show_read(ask)

    def on_row_list_activated(self, event: RowList.Activated) -> None:
        if event.rows.id == "asks":
            event.stop()
            self.pane.focus_box()

    def on_row_list_cell_clicked(self, event: RowList.CellClicked) -> None:
        if event.rows.id == "ask-views" and isinstance(event.target, str):
            event.stop()
            self._switch(event.target)

    def focus_main(self) -> None:
        self.rows.focus()
