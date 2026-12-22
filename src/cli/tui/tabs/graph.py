"""Graph: 左に統合（またはゴールのまとまり）の並び、右に点と線、その下に選んだ点の欄。

v（か上の Activities | Goals）で、作業のグラフとゴールどうしのつながりを切り替える。
左の並びの最後の Work は、どの統合にも入っていない最近の作業を状態の列に並べた面（統合を
使っていなければこれだけが出る）。しばらく（14日）触られていない作業は描かず、その下の行か O で
Listタブの畳んだ行を開いて見せる。goalのつながりが無ければ、Activities | Goals の切り替えは出さない。
点に載せると説明が出る。点を押すとグラフの下に欄が開き（グラフの幅はそのまま）、その点に対して:
答える（askか人の作業で止まっている点）・題を変える・セッションへ送る・状態を変える・詳しく見る。
矢印で点を選んでいる間は、グラフの下の1行にその点の要約を出す。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Static

from src.cli.core import glyphs, goals, tooltip
from src.cli.core.model import (
    Snapshot,
    display_title,
    node_glyph,
    node_style,
    stop_label,
)
from src.cli.core.text import text_width, truncate
from src.cli.core.work import RESTING_STATUSES, STALE_DAYS
from src.cli.tui import palette
from src.cli.tui.widgets.answer import AnswerPane
from src.cli.tui.widgets.graphview import ACTIVITIES, BOARD, GOALS, GraphView
from src.cli.tui.widgets.overview import Overview
from src.cli.tui.widgets.rows import Row, RowList

if TYPE_CHECKING:
    from src.cli.tui.app import CalmApp

MODE_LABELS = {ACTIVITIES: "Activities", GOALS: "Goals"}
HINT = "hover for details · click a node to act · ←→↑↓ move"
# 左の並びの、状態の面と、畳んだ古い作業の行の鍵（統合の行の鍵は作業のid）
BOARD_ROW = "board"
OLDER_ROW = "older"
NODE_ACTIONS = (
    ("answer", "Answer"),
    ("rename", "Rename"),
    ("message", "Message"),
    ("status", "Status"),
    ("open", "Detail"),
)


class GraphTab(Horizontal):
    DEFAULT_CSS = """
    GraphTab #graph-side {
        width: 32;
    }
    GraphTab #graph-mode {
        height: 1;
        margin: 0 0 1 0;
    }
    GraphTab #graph-center {
        width: 1fr;
    }
    GraphTab #graph-main {
        height: 1fr;
    }
    GraphTab #graph-info {
        height: 1;
        color: $text-muted;
    }
    GraphTab #graph-drawer {
        height: 50%;
    }
    GraphTab #graph-drawer.-answering {
        height: 70%;
    }
    GraphTab #node-actions {
        height: 1;
        margin: 0 0 1 0;
    }
    GraphTab #node-actions Button {
        margin: 0 1 0 0;
    }
    GraphTab #graph-answer {
        padding: 0;
    }
    """

    BINDINGS = [
        Binding("escape", "close_drawer", "Close", show=False),
        Binding("v", "toggle_mode", "Activities/Goals", show=False),
    ]

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.mode = ACTIVITIES
        self.group_index = 0
        self.picked: int | None = None
        self.answering = False
        # 状態の面に、古くても一度だけ載せる作業（g で古い作業を開いたとき）
        self.board_pin: int | None = None
        self.has_goal_links = False

    def compose(self) -> ComposeResult:
        with Vertical(id="graph-side", classes="panel"):
            yield RowList(id="graph-mode")
            yield RowList(id="graph-list", empty="Nothing to draw")
        with Vertical(id="graph-center"):
            with Vertical(id="graph-main", classes="panel"):
                yield GraphView(id="graph-view")
                yield Static(id="graph-info")
            with Vertical(id="graph-drawer", classes="panel"):
                with Horizontal(id="node-actions"):
                    for name, label in NODE_ACTIONS:
                        yield Button(label, name=name, compact=True, variant="primary" if name == "answer" else "default")
                yield Overview(id="graph-overview")
                yield AnswerPane(id="graph-answer", empty="Pick a node that waits on you to answer here")

    def on_mount(self) -> None:
        self.query_one("#graph-drawer").display = False
        self.query_one("#graph-mode", RowList).can_focus = False
        self.view.describe = self.describe
        self._render_mode()

    @property
    def calm(self) -> CalmApp:
        return self.app  # type: ignore[return-value]

    @property
    def pane(self) -> AnswerPane:
        return self.query_one("#graph-answer", AnswerPane)

    @property
    def overview(self) -> Overview:
        return self.query_one("#graph-overview", Overview)

    @property
    def view(self) -> GraphView:
        return self.query_one("#graph-view", GraphView)

    @property
    def orch_list(self) -> RowList:
        return self.query_one("#graph-list", RowList)

    @property
    def showing_board(self) -> bool:
        return self.mode == ACTIVITIES and self.view.mode == BOARD

    @property
    def drawer_open(self) -> bool:
        return bool(self.query_one("#graph-drawer").display)

    # ---- 見方の切り替え ----

    def _render_mode(self) -> None:
        segments: list[tuple[str, str]] = []
        hits: list[tuple[int, int, object]] = []
        x = 0
        for mode in (ACTIVITIES, GOALS):
            label = f" {MODE_LABELS[mode]} "
            w = text_width(label)
            hits.append((x, x + w, mode))
            segments.append((label, "focus" if mode == self.mode else "pill_dim"))
            segments.append((" ", ""))
            x += w + 1
        segments.append((" v", "faint"))
        mode_row = self.query_one("#graph-mode", RowList)
        mode_row.set_rows([Row(segments, hits=hits)])
        # goalのつながりが1つも無ければ、Goalsの面は空なので切り替えを出さない
        mode_row.display = self.has_goal_links or self.mode == GOALS
        if self.mode == GOALS:
            title = "Goal groups"
        elif self.calm.loaded and not self.calm.snapshot.orchs(top_only=False):
            title = "Work"
        else:
            title = "Orchestrations"
        self.query_one("#graph-side").border_title = title

    def set_mode(self, mode: str) -> None:
        if mode == self.mode:
            return
        self.mode = mode
        self.close_drawer()
        self._render_mode()
        self.update_from(self.calm.snapshot)

    def action_toggle_mode(self) -> None:
        if self.mode == ACTIVITIES and not self.has_goal_links:
            self.calm.notify_message("No goal links yet. They show here once a goal's condition is bound to another work")
            return
        self.set_mode(GOALS if self.mode == ACTIVITIES else ACTIVITIES)

    # ---- 中身 ----

    def update_from(self, snapshot: Snapshot) -> None:
        self.has_goal_links = bool(goals.groups(snapshot))
        if self.mode == GOALS and not self.has_goal_links:
            self.mode = ACTIVITIES
        self._render_mode()
        if self.mode == GOALS:
            self._update_goals(snapshot)
        else:
            self._update_orchs(snapshot)
        self.pane.refresh_from(snapshot)
        if self.picked is not None and self.drawer_open and not self.answering:
            self._fill_drawer(snapshot, self.picked)

    def _board_ids(self, snapshot: Snapshot) -> tuple[list[int], int]:
        """状態の面に載せる作業（どの統合にも入っていない、閉じていない、最近の作業）と、畳んだ古い作業の数。"""
        recent: list[int] = []
        old = 0
        fresh, stale = snapshot.open_work()
        for act in fresh + stale:
            if not snapshot.is_standalone(act["id"]):
                continue
            if snapshot.stale(act) and act["id"] != self.board_pin:
                old += 1
            else:
                recent.append(act["id"])
        return recent, old

    def _update_orchs(self, snapshot: Snapshot) -> None:
        orchs = snapshot.orchs(top_only=False)
        rows = []
        queue = snapshot.home_queue()
        for o in orchs:
            nested = any(snapshot.activities.get(p, {}).get("is_orch") for p in o.get("parents") or [])
            mark = glyphs.NESTED if nested else glyphs.ORCH
            yours = sum(1 for q in queue if any(n.get("id") == o["id"] for n in q.path))
            tail: tuple[str, str] = (f" {yours} ", "pill_you") if yours else ("", "")
            title = truncate(display_title(o), 22 if not nested else 20)
            rows.append(Row([(("  " if nested else "") + mark + " ", "orch"), (title + " ", "normal"), tail], key=o["id"]))
        board_ids, old = self._board_ids(snapshot)
        if board_ids or old:
            if rows:
                rows.append(Row([("", "")]))
            label = "Work by state" if orchs else "By state"
            yours = sum(1 for a in board_ids if node_style(snapshot.activities[a]) == "you")
            tail = (f" {yours} ", "pill_you") if yours else ("", "")
            rows.append(Row([(glyphs.BOARD + " ", "accent"), (f"{label} ", "normal"), (f"{len(board_ids)} ", "dim"), tail], key=BOARD_ROW))
        if old:
            rows.append(Row([(f"  ▸ {old} older than {STALE_DAYS}d", "faint"), ("  O", "faint")], key=OLDER_ROW))
        self.orch_list.set_rows(rows)
        if self.view.mode == BOARD or not orchs:
            self._show_board(snapshot, board_ids)
            return
        current = self.view.orch_id if self.view.mode == ACTIVITIES else None
        if current not in snapshot.activities and orchs:
            current = orchs[0]["id"]
        self._show(snapshot, current)

    def _show_board(self, snapshot: Snapshot, board_ids: list[int] | None = None) -> None:
        if board_ids is None:
            board_ids = self._board_ids(snapshot)[0]
        self.view.show_board(snapshot, board_ids)
        self.orch_list.select_key(BOARD_ROW, notify=False)
        main = self.query_one("#graph-main")
        main.border_title = f"{glyphs.BOARD} Work by state · {len(board_ids)} touched in {STALE_DAYS}d"
        main.border_subtitle = HINT + " · O older work"
        self._info(snapshot)

    def _update_goals(self, snapshot: Snapshot) -> None:
        groups = goals.groups(snapshot)
        self._groups = groups
        rows = []
        for n, g in enumerate(groups):
            tail: tuple[str, str] = (f" {g.yours} ", "pill_you") if g.yours else ("", "")
            rows.append(Row([(glyphs.GOAL + " ", "goal"), (truncate(g.title, 20) + " ", "normal"), (f"{len(g.goal_ids)} ", "dim"), tail], key=n))
        self.orch_list.set_rows(rows)
        if not groups:
            self.view.show_goals(snapshot, [])
            self.query_one("#graph-main").border_title = "Goals"
            self._info(snapshot)
            return
        self.group_index = min(self.group_index, len(groups) - 1)
        self._show_group(snapshot, self.group_index)

    def _show_group(self, snapshot: Snapshot, index: int) -> None:
        groups = getattr(self, "_groups", [])
        if not (0 <= index < len(groups)):
            return
        self.group_index = index
        group = groups[index]
        self.view.show_goals(snapshot, group.goal_ids)
        self.orch_list.select_key(index, notify=False)
        self.query_one("#graph-main").border_title = f"{glyphs.GOAL} {truncate(group.title, 40)} · {len(group.goal_ids)} goals"
        self.query_one("#graph-main").border_subtitle = HINT
        self._info(snapshot)

    def _show(self, snapshot: Snapshot, orch_id: int | None) -> None:
        self.view.show(snapshot, orch_id)
        if orch_id is not None:
            self.orch_list.select_key(orch_id, notify=False)
        orch = snapshot.activities.get(orch_id) if orch_id is not None else None
        main = self.query_one("#graph-main")
        main.border_title = f"{glyphs.ORCH} {truncate(str(orch.get('title') or ''), 48)}" if orch else "Graph"
        main.border_subtitle = HINT + " · ✷ opens"
        self._info(snapshot)

    def show_activity(self, activity_id: int) -> None:
        """その作業を含む統合を出して、その点を選ぶ。"""
        if self.mode != ACTIVITIES:
            self.mode = ACTIVITIES
            self._render_mode()
            self._update_orchs(self.calm.snapshot)
        snapshot = self.calm.snapshot
        orch_id = snapshot.top_orch(activity_id) if not (snapshot.activities.get(activity_id) or {}).get("is_orch") else activity_id
        if orch_id is None:
            orch_id = snapshot.nearest_orch(activity_id)
        if orch_id is None:
            act = snapshot.activities.get(activity_id) or {}
            if act.get("status") == "completed" or act.get("status") in RESTING_STATUSES:
                self.calm.notify_message("This work is not in any orchestration", "warn")
                return
            # どの統合にも入っていない作業は、状態の面で出す（古い作業もこのときだけ載せる）
            self.board_pin = activity_id if snapshot.stale(act) else None
            self.close_drawer()
            self._update_orchs(snapshot)
            self._show_board(snapshot)
            self.view.select(activity_id)
            self._info(snapshot)
            self.view.focus()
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

    def describe(self, activity_id: int) -> Text | None:
        """点に載せたときの説明。"""
        snapshot = self.calm.snapshot
        lines = tooltip.goal_lines(snapshot, activity_id) if self.view.mode == GOALS else tooltip.activity_lines(snapshot, activity_id)
        return palette.lines(lines) if lines else None

    def _info(self, snapshot: Snapshot) -> None:
        """矢印で選んだ点の要約を1行。何も選んでいないか、下の欄が開いていれば出さない。"""
        info = self.query_one("#graph-info", Static)
        selected = self.view.selected
        act = snapshot.activities.get(selected) if selected is not None else None
        if act is None or self.drawer_open:
            info.display = False
            return
        reason = (act.get("stop") or {}).get("reason") or ""
        line = [(node_glyph(act) + " ", node_style(act)), (display_title(act), "bold"), ("  " + stop_label(act), node_style(act))]
        if reason:
            line.append(("  " + reason.splitlines()[0], "dim"))
        info.update(palette.text(line))
        info.display = True

    # ---- 右の欄 ----

    def _answerable(self, snapshot: Snapshot, activity_id: int) -> tuple[dict | None, tuple[dict, dict] | None]:
        act = snapshot.activities.get(activity_id) or {}
        for a in act.get("asks") or []:
            ask = snapshot.asks_by_id.get(int(a["id"]))
            if ask is not None:
                return ask, None
        for q in snapshot.home_queue():
            if q.kind == "human" and q.activity is not None and q.activity["id"] == activity_id and q.condition is not None:
                return None, (q.activity, q.condition)
        return None, None

    def _fill_drawer(self, snapshot: Snapshot, activity_id: int) -> None:
        act = snapshot.activities.get(activity_id)
        if act is None:
            self.close_drawer()
            return
        ask, cond = self._answerable(snapshot, activity_id)
        for button in self.query("#node-actions Button").results(Button):
            if button.name == "answer":
                button.display = ask is not None or cond is not None
            if button.name == "message":
                button.disabled = act.get("status") == "completed"
            if button.name in ("rename", "message"):
                # 前の版のサーバーには題の付け直しと一言のルートが無い
                button.display = not snapshot.legacy
        drawer = self.query_one("#graph-drawer")
        drawer.border_title = f"#{activity_id} {truncate(str(act.get('title') or ''), 30)}"
        if self.view.mode == GOALS:
            self.overview.show_lines("goal", activity_id, activity_id, tooltip.goal_lines(snapshot, activity_id, 60))
        else:
            self.overview.show_activity(snapshot, act, buttons=[])

    def _open_drawer(self, activity_id: int | None) -> None:
        """グラフの下に欄を開く。グラフの幅は変えず、選んだ点が見えるようにスクロールする。"""
        drawer = self.query_one("#graph-drawer")
        drawer.display = True
        self.query_one("#graph-info").display = False
        if activity_id is not None:
            self.picked = activity_id
            self._fill_drawer(self.calm.snapshot, activity_id)
            if activity_id in self.view.picture.nodes and self.view.selected != activity_id:
                self.view.select(activity_id)
            self.call_after_refresh(self.view.keep_selected_visible)

    def open_node(self, activity_id: int, *, answer: bool = False) -> None:
        snapshot = self.calm.snapshot
        self._open_drawer(activity_id)
        ask, cond = self._answerable(snapshot, activity_id)
        if answer and (ask is not None or cond is not None):
            self.start_answer(ask, cond)
        else:
            self.answering = False
            self.query_one("#graph-drawer").remove_class("-answering")
            self.overview.display = True
            self.pane.display = False

    def start_answer(self, ask: dict | None, cond: tuple[dict, dict] | None) -> None:
        self.answering = True
        self.query_one("#graph-drawer").add_class("-answering")
        self.overview.display = False
        self.pane.display = True
        if ask is not None:
            self.pane.show_ask(ask, snapshot=self.calm.snapshot)
        elif cond is not None:
            self.pane.show_condition(cond[0], cond[1], snapshot=self.calm.snapshot)

    def open_ask_drawer(self, ask: dict) -> None:
        self._open_drawer(self.calm.snapshot.ask_activity(ask))
        self.start_answer(ask, None)

    def open_condition_drawer(self, activity: dict, condition: dict) -> None:
        self._open_drawer(activity["id"])
        self.start_answer(None, (activity, condition))

    def close_drawer(self) -> None:
        self.answering = False
        self.picked = None
        if self.is_mounted:
            drawer = self.query_one("#graph-drawer")
            drawer.display = False
            drawer.remove_class("-answering")
            self._info(self.calm.snapshot)

    def action_close_drawer(self) -> None:
        if self.drawer_open:
            self.close_drawer()
            self.view.focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.parent is None or event.button.parent.id != "node-actions":
            return
        event.stop()
        activity_id = self.picked
        if activity_id is None:
            return
        name = event.button.name
        if name == "answer":
            ask, cond = self._answerable(self.calm.snapshot, activity_id)
            self.start_answer(ask, cond)
            self.pane.focus_box()
        elif name == "rename":
            self.calm.rename_activity(activity_id)
        elif name == "message":
            self.calm.message_activity(activity_id)
        elif name == "status":
            self.calm.change_status(activity_id)
        elif name == "open":
            self.calm.open_in_list(activity_id)

    # ---- 左の並び・点 ----

    def on_row_list_selected(self, event: RowList.Selected) -> None:
        if event.rows.id != "graph-list":
            return
        if event.key == BOARD_ROW:
            event.stop()
            self.close_drawer()
            self._show_board(self.calm.snapshot)
            return
        if not isinstance(event.key, int):
            return
        event.stop()
        self.close_drawer()
        self.board_pin = None
        if self.mode == GOALS:
            self._show_group(self.calm.snapshot, event.key)
        else:
            self._show(self.calm.snapshot, event.key)

    def on_row_list_activated(self, event: RowList.Activated) -> None:
        if event.rows.id == "graph-list":
            event.stop()
            if event.key == OLDER_ROW:
                self.calm.open_older_in_list()
                return
            self.view.focus()

    def on_row_list_cell_clicked(self, event: RowList.CellClicked) -> None:
        if event.rows.id == "graph-mode" and isinstance(event.target, str):
            event.stop()
            self.set_mode(event.target)

    def on_graph_view_picked(self, event: GraphView.Picked) -> None:
        event.stop()
        self._info(self.calm.snapshot)
        self.open_node(event.activity_id, answer=event.open)

    def focus_main(self) -> None:
        self.view.focus()
