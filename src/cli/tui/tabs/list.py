"""List: 作業を Stuck・Running・All・Resting で絞り、右に詳しく出す。

Stuck・All では、しばらく（14日）触られていない作業を最後の1行に畳む。O か、その行のEnter・
ダブルクリックで下に開く・畳む。語で絞っている間は畳まない。

キーは前の作業ボードと同じ（c s S p U y n f F H @ d o u z x、/ で語を絞る）。
数字の 1〜4 はタブの切り替えに、PRの状態は P に移した。g でグラフに出す。
R で題を付け直し、m でその作業のセッションへ一言送る（アプリ全体のキー）。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Input, Static

from src.cli.core import workview
from src.cli.core.text import text_width
from src.cli.core.work import (
    FOLD_ROW,
    FOLDING_VIEWS,
    INPUT,
    INPUT_PROMPTS,
    INPUT_QUERY,
    PICK,
    STALE_DAYS,
    VIEW_ALL,
    VIEW_LABELS,
    VIEWS,
    Effect,
    ListState,
    fold_text,
)
from src.cli.tui import palette
from src.cli.tui.widgets.rows import Row, RowList

if TYPE_CHECKING:
    from src.cli.tui.app import CalmApp

# Textualのキー名 → 一覧の状態機械のキー名
_KEY_NAMES = {
    "left": "LEFT",
    "right": "RIGHT",
    "escape": "ESC",
    "backspace": "BACKSPACE",
    "ctrl+u": "CTRL_U",
}
# 一覧の状態機械に渡す文字のキー（ほかの文字はタブの切り替えなどアプリのキーへ流す）
_STATE_CHARS = frozenset("csSpUynfFH@douzxPO/")


class ListTab(Horizontal):
    DEFAULT_CSS = """
    ListTab #list-left {
        width: 52%;
        min-width: 40;
    }
    ListTab #list-views {
        height: 1;
        margin: 0 0 1 0;
    }
    ListTab #list-filter {
        height: 1;
    }
    ListTab #list-input {
        height: 1;
        display: none;
    }
    ListTab #list-input.shown {
        display: block;
    }
    ListTab #list-detail {
        width: 1fr;
        padding: 0 1;
    }
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.state = ListState()

    def compose(self) -> ComposeResult:
        with Vertical(id="list-left", classes="panel"):
            yield RowList(id="list-views")
            yield Static(id="list-filter")
            yield Input(id="list-input", compact=True)
            yield RowList(id="list-rows", empty="No work here")
        with VerticalScroll(id="list-detail", classes="panel"):
            yield Static(id="list-detail-body")

    def on_mount(self) -> None:
        self.query_one("#list-views", RowList).can_focus = False
        self.query_one("#list-left").border_title = "Work"
        self.query_one("#list-detail").border_title = "Detail"

    @property
    def calm(self) -> CalmApp:
        return self.app  # type: ignore[return-value]

    @property
    def rows(self) -> RowList:
        return self.query_one("#list-rows", RowList)

    # ---- 中身 ----

    def update_from(self, data: dict) -> None:
        self.state.set_board(data)
        self.render_all()

    def render_all(self) -> None:
        state = self.state
        width = max(self.query_one("#list-left").size.width - 4, 40)
        segments: list[tuple[str, str]] = []
        hits: list[tuple[int, int, object]] = []
        x = 0
        for view in VIEWS:
            label = f" {VIEW_LABELS[view]} {state.view_count(view)} "
            w = text_width(label)
            hits.append((x, x + w, view))
            segments.append((label, "focus" if view == state.view else "pill_dim"))
            segments.append((" ", ""))
            x += w + 1
        segments.append((" ← →", "faint"))
        self.query_one("#list-views", RowList).set_rows([Row(segments, hits=hits)])
        rows = []
        for r in state.rows:
            if r.id == FOLD_ROW:
                rows.append(Row([(" " + fold_text(state.folded, state.show_stale), "dim")], key=FOLD_ROW))
                continue
            item = state.items[r.id]
            line = workview.row_line(item, width, labels=state.kind_labels)
            if state.show_stale and state.folds() and state.stale(item):
                # 畳んだ行の下の古い作業は、色を落として出す
                line = [(text, "faint") for text, _ in line]
            rows.append(Row(line, key=r.id))
        self.rows.set_rows(rows)
        if state.selected_id is not None:
            self.rows.select_key(state.selected_id, notify=False)
        self._render_filter()
        self._render_detail()
        need = state.needs_progress()
        if need is not None:
            self.calm.load_progress(need)

    def _render_filter(self) -> None:
        state = self.state
        line: list[tuple[str, str]] = []
        if state.mode == PICK:
            line.append(("Pick the condition by number (Esc to stop)", "warn"))
        elif state.message is not None:
            text, level = state.message
            line.append((text, level))
        elif state.filters_active():
            line.append(("Filter: " + state.filter_text() + "  Esc to clear", "accent"))
        else:
            line.append(("", "faint"))
        self.query_one("#list-filter", Static).update(palette.text(line))

    def _render_detail(self) -> None:
        state = self.state
        body = self.query_one("#list-detail-body", Static)
        item = state.current
        if item is None and state.on_fold_row:
            action = "fold them again" if state.show_stale else "list them below"
            body.update(palette.lines([
                [(f"{state.folded} work untouched for {STALE_DAYS}+ days", "heading")],
                [("", "")],
                [("Still open, folded at the end so the recent work comes first.", "normal")],
                [("", "")],
                [("Enter or O", "key"), (f" {action}", "dim")],
            ]))
            return
        if item is None:
            body.update(palette.text([("Select a work to see it here", "dim")]))
            return
        width = max(self.query_one("#list-detail").size.width - 4, 30)
        resolvable = [c["id"] for c in state.resolvable_conditions(item)]
        lines = workview.detail_lines(
            item, state.items, width, state.kind_labels, resolvable, state.progress.get(item["id"]), state.pr_states
        )
        if state.mode == PICK:
            for n, cid in enumerate(state.pick_options, start=1):
                for c in ((item.get("goal") or {}).get("conditions") or []):
                    if c.get("id") == cid:
                        lines.insert(0, [(f" [{n}] {c.get('statement')}", "you")])
        body.update(palette.lines(lines))

    def on_resize(self, event: events.Resize) -> None:
        if self.state.loaded and event.size.width:
            self.render_all()

    # ---- キー ----

    def on_key(self, event: events.Key) -> None:
        state = self.state
        if self.query_one("#list-input", Input).has_focus:
            if event.key == "escape":
                event.stop()
                self.input_escape()
            return
        if state.mode == PICK:
            if event.character and event.character.isdigit() or event.key == "escape":
                event.stop()
                self._run(state.handle_key("ESC" if event.key == "escape" else event.character or ""))
            return
        name = _KEY_NAMES.get(event.key)
        if name is None and event.character in _STATE_CHARS:
            name = event.character
        if name is None:
            return
        event.stop()
        if name == "f":
            self.calm.pick_filter()
            return
        self._run(state.handle_key(name))

    def on_row_list_selected(self, event: RowList.Selected) -> None:
        if event.rows.id != "list-rows":
            return
        event.stop()
        for n, r in enumerate(self.state.rows):
            if r.id == event.key:
                self.state.select_index(n)
        self._render_detail()
        need = self.state.needs_progress()
        if need is not None:
            self.calm.load_progress(need)

    def on_row_list_activated(self, event: RowList.Activated) -> None:
        if event.rows.id == "list-rows":
            event.stop()
            self._run(self.state.handle_key("ENTER"))

    def on_row_list_cell_clicked(self, event: RowList.CellClicked) -> None:
        if event.rows.id == "list-views" and isinstance(event.target, str):
            event.stop()
            self._run(self.state.switch_view(event.target))
            self.render_all()

    def show_view(self, view: str) -> None:
        self._run(self.state.switch_view(view))
        self.render_all()

    def toggle_stale(self) -> None:
        self.state.toggle_stale()
        self.render_all()

    def show_older(self) -> None:
        """畳んだ古い作業を開いて、その見出しの行を選ぶ（Graphから O で来たとき）。"""
        state = self.state
        if state.view not in FOLDING_VIEWS:
            self._run(state.switch_view(VIEW_ALL))
        state.show_stale = True
        state.selected_id = FOLD_ROW
        state.rebuild()
        self.render_all()
        self.rows.focus()

    def select(self, activity_id: int) -> None:
        self.state.jump_to(activity_id)
        self.render_all()

    # ---- 入力欄 ----

    def _open_input(self) -> None:
        box = self.query_one("#list-input", Input)
        state = self.state
        target = state.input_target_label()
        box.placeholder = INPUT_PROMPTS.get(state.input_kind, "") + (f"  {target}" if target else "") + "  Enter to confirm · Esc to stop"
        box.value = state.input_text
        box.add_class("shown")
        box.focus()

    def _close_input(self) -> None:
        box = self.query_one("#list-input", Input)
        box.remove_class("shown")
        self.rows.focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        if self.state.mode == INPUT and self.state.input_kind == INPUT_QUERY:
            self.state.set_query(event.value)
            self.render_all()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        effects = self.state.finish_input(event.value)
        self._close_input()
        self._run(effects)

    def input_escape(self) -> None:
        self._run(self.state.handle_key("ESC"))
        self._close_input()

    # ---- 外の仕事 ----

    def _run(self, effects: list[Effect]) -> None:
        state = self.state
        for effect in effects:
            if effect.kind == "reload":
                self.calm.reload()
            elif effect.kind in ("set_status", "resolve"):
                self.calm.run_list_effect(self, effect)
            elif effect.kind == "pr_status":
                self.calm.load_pr_states(self, effect.activity_id)
            elif effect.kind == "graph" and effect.activity_id is not None:
                self.calm.show_in_graph(effect.activity_id)
            elif effect.kind == "answer" and effect.ask_id is not None:
                self.calm.open_ask(effect.ask_id)
        if state.mode == INPUT and not self.query_one("#list-input", Input).has_class("shown"):
            self._open_input()
        self.render_all()

    def focus_main(self) -> None:
        self.rows.focus()

    @property
    def selected_activity(self) -> int | None:
        return self.state.selected_activity


__all__ = ["ListTab"]
