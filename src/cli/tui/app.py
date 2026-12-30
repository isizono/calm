"""CALMのTUI。作業・グラフ・askを1つの画面の4つのタブで見て、その場で答える。

上: CALM の札と、Asks・Your tasks・Live・Stuck の数（押すとそこへ）。
タブ: 1 Dashboard / 2 Graph / 3 Asks / 4 List。
下: 動いている作業（どの機械で、どれだけ経ったか）と、キーの手引き・知らせ。

どのタブでも、選んでいる作業に対して R で題を付け直し、m でその作業のセッションへ一言送れる
（送る前に宛先・機械・担い手・本文を見せ、Sendを押したときだけ送る）。

サーバーとのやりとりはすべて別のスレッドで行い、画面は止めない。
"""
from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
import time
from pathlib import Path

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.markup import escape
from textual.widgets import Static, TabbedContent, TabPane

from src.cli.core import glyphs
from src.cli.core.answer import (
    ANSWER,
    CONDITION_KINDS,
    DISMISS,
    SATISFY,
    WAIVE,
    WITHDRAW,
    DraftStore,
    Submit,
)
from src.cli.core.client import NEEDS_NEWER_SERVER, CalmError, pr_state
from src.cli.core.model import (
    RUN,
    Snapshot,
    display_title,
    elapsed_text,
    node_glyph,
    node_kind,
)
from src.cli.core.text import local_time, text_width, truncate
from src.cli.core.work import STATUS_LABELS, Effect
from src.cli.core.workview import harness_label, session_name
from src.cli.tui import palette
from src.cli.tui.tabs.ask import AskTab
from src.cli.tui.tabs.dashboard import DashboardTab
from src.cli.tui.tabs.graph import GraphTab
from src.cli.tui.tabs.list import ListTab
from src.cli.tui.widgets.answer import AnswerPane
from src.cli.tui.widgets.dialogs import (
    FilterDialog,
    MessageDialog,
    RenameDialog,
    StatusDialog,
)
from src.cli.tui.widgets.help import HelpScreen
from src.cli.tui.widgets.overview import (
    ACT_ANSWER,
    ACT_GRAPH,
    ACT_MESSAGE,
    ACT_OPEN,
    ACT_RENAME,
    ACT_STATUS,
    Overview,
)
from src.cli.tui.widgets.rows import Row, RowList

TABS = ("dashboard", "graph", "asks", "list")
# 前のタブ名 → 今のタブ名
TAB_ALIASES = {"now": "dashboard", "ask": "asks"}
TAB_TITLES = {"dashboard": "1 Dashboard", "graph": "2 Graph", "asks": "3 Asks", "list": "4 List"}
# 下の帯に出すのは、その画面でまず要るキーだけ。残りは ? のヘルプに並べる
TAB_HINTS: dict[str, list[tuple[str, str]]] = {
    "dashboard": [("↑↓", "move"), ("Enter", "jump")],
    "graph": [("←→↑↓", "move"), ("Enter", "answer")],
    "asks": [("a", "answer")],
    "list": [("/", "search"), ("f", "filter")],
}
# 前の版のサーバー（/api/board が無い）では使えない操作
NEWER_SERVER_ACTIONS = frozenset({ACT_RENAME, ACT_MESSAGE})
LEGACY_NOTE = f"{NEEDS_NEWER_SERVER} to rename work or message its session"
# 下の案内のうち、クリックでも動かせるもの（(キー, 説明) → 操作）
HINT_ACTIONS: dict[tuple[str, str], str] = {
    ("Enter", "jump"): "app.answer",
    ("Enter", "answer"): "app.answer",
    ("a", "answer"): "app.answer",
    ("/", "search"): "app.search",
    ("f", "filter"): "app.filter",
    ("?", "help"): "app.help",
    ("q", "quit"): "app.quit_guarded",
}
NARROW_WIDTH = 100
QUIT_WINDOW_SECONDS = 3.0
MESSAGE_SECONDS = 8.0


def tab_name(name: str) -> str:
    return TAB_ALIASES.get(name, name)


class CalmApp(App):
    CSS_PATH = "theme.tcss"
    TITLE = "CALM"

    BINDINGS = [
        Binding("1", "tab('dashboard')", "Dashboard", show=False),
        Binding("2", "tab('graph')", "Graph", show=False),
        Binding("3", "tab('asks')", "Asks", show=False),
        Binding("4", "tab('list')", "List", show=False),
        Binding("a", "answer", "Answer", show=False),
        Binding("right_square_bracket", "step(1)", "Next ask", show=False),
        Binding("left_square_bracket", "step(-1)", "Previous ask", show=False),
        Binding("g", "graph_here", "Graph", show=False),
        Binding("R", "rename", "Rename", show=False),
        Binding("m", "message", "Message", show=False),
        Binding("O", "older", "Older work", show=False),
        Binding("slash", "search", "Filter", show=False),
        Binding("r", "reload", "Reload", show=False),
        Binding("h,question_mark", "help", "Help", show=False),
        Binding("q", "quit_guarded", "Quit", show=False),
        Binding("ctrl+c", "quit_guarded", "Quit", show=False, priority=True),
    ]

    def __init__(
        self,
        client,
        *,
        tab: str = "dashboard",
        drafts: DraftStore | None = None,
        ascii: bool = False,
        refresh_seconds: float = 10.0,
    ) -> None:
        super().__init__()
        self.client = client
        tab = tab_name(tab)
        self.first_tab = tab if tab in TABS else "dashboard"
        self.drafts = drafts if drafts is not None else DraftStore(None)
        self.refresh_seconds = refresh_seconds
        self.snapshot = Snapshot()
        self.loaded = False
        self.quit_armed_at: float | None = None
        self.message: tuple[str, str, float] | None = None
        # 画面を組み終えたか（App.is_mountedは子の確認用で、自分には使えない）
        self.ready = False
        palette.ASCII = ascii
        glyphs.ASCII = ascii
        self.register_theme(palette.THEME)
        self.theme = palette.THEME.name

    # ---- 組み立て ----

    def compose(self) -> ComposeResult:
        yield Static(id="header")
        with TabbedContent(initial=self.first_tab, id="tabs"):
            with TabPane(TAB_TITLES["dashboard"], id="dashboard"):
                yield DashboardTab(id="dashboard-tab")
            with TabPane(TAB_TITLES["graph"], id="graph"):
                yield GraphTab(id="graph-tab")
            with TabPane(TAB_TITLES["asks"], id="asks"):
                yield AskTab(id="ask-tab")
            with TabPane(TAB_TITLES["list"], id="list"):
                yield ListTab(id="list-tab")
        yield RowList(id="running")
        yield Static(id="hints")

    def on_mount(self) -> None:
        self.ready = True
        self.query_one("#running", RowList).can_focus = False
        self._render_counts()
        self._render_hints()
        self.set_interval(0.1, self._tick)
        if self.refresh_seconds > 0:
            self.set_interval(self.refresh_seconds, self.reload)
        self._apply_width(self.size.width)
        self.reload()
        self.call_after_refresh(self.focus_list)

    def on_resize(self, event: events.Resize) -> None:
        self._apply_width(event.size.width)

    def _apply_width(self, width: int) -> None:
        self.set_class(width < NARROW_WIDTH, "-narrow")

    # ---- 部品を引く ----

    @property
    def dashboard_tab(self) -> DashboardTab:
        return self.query_one(DashboardTab)

    @property
    def graph_tab(self) -> GraphTab:
        return self.query_one(GraphTab)

    @property
    def ask_tab(self) -> AskTab:
        return self.query_one(AskTab)

    @property
    def list_tab(self) -> ListTab:
        return self.query_one(ListTab)

    @property
    def panes(self) -> list[AnswerPane]:
        return list(self.query(AnswerPane))

    @property
    def active_tab(self) -> str:
        return self.query_one("#tabs", TabbedContent).active or self.first_tab

    def focus_list(self, force: bool = False) -> None:
        tabs: dict[str, DashboardTab | GraphTab | AskTab | ListTab] = {
            "dashboard": self.dashboard_tab,
            "graph": self.graph_tab,
            "asks": self.ask_tab,
            "list": self.list_tab,
        }
        tab = tabs[self.active_tab]
        focused = self.focused
        if not force and focused is not None and tab in focused.ancestors:
            return  # 移った先で焦点が決まっている（askを開いて答える欄へ、など）
        tab.focus_main()

    # ---- 読み込み ----

    def reload(self) -> None:
        include_resting = self.list_tab.state.include_resting if self.ready else False
        self.run_worker(lambda: self._load(include_resting), thread=True, group="load", exclusive=True)

    def _load(self, include_resting: bool) -> None:
        try:
            data = self.client.snapshot(include_resting)
        except CalmError as e:
            self.call_from_thread(self.notify_message, f"Could not load: {e}", "error")
            return
        self.call_from_thread(self.apply_snapshot, data)

    def apply_snapshot(self, data: dict) -> None:
        # 前の版のサーバーだと分かった最初の読み込みで一度だけ、使えない操作を知らせる
        first_legacy = bool(data.get("legacy_server")) and not (self.loaded and self.snapshot.legacy)
        self.snapshot = Snapshot(data)
        self.loaded = True
        hidden = NEWER_SERVER_ACTIONS if self.snapshot.legacy else frozenset()
        for overview in self.query(Overview):
            overview.hidden_actions = hidden
        self.dashboard_tab.update_from(self.snapshot)
        self.graph_tab.update_from(self.snapshot)
        self.ask_tab.update_from(self.snapshot)
        self.list_tab.update_from(data)
        self._render_counts()
        self._render_running()
        self._render_hints()
        self._prune_drafts()
        if first_legacy:
            self.notify_message(LEGACY_NOTE, "warn")

    def _prune_drafts(self) -> None:
        snapshot = self.snapshot
        if len(snapshot.asks) < int(snapshot.ask_counts.get("open") or 0):
            return
        alive: set[str] = set()
        for ask_id in snapshot.asks_by_id:
            alive.update({f"{ANSWER}:{ask_id}", f"{WITHDRAW}:{ask_id}"})
        for act in snapshot.activities.values():
            for c in ((act.get("goal") or {}).get("conditions") or []):
                if c.get("state") == "open":
                    alive.update({f"{SATISFY}:{c.get('id')}", f"{WAIVE}:{c.get('id')}"})
        keep = {k for k in self.drafts.keys() if k.startswith(f"{DISMISS}:")}
        keep.update(p.flow.target.draft_key for p in self.panes if p.flow.target is not None)
        self.drafts.prune(alive, keep)

    def load_asks(self, view: str) -> None:
        def work() -> None:
            try:
                result = self.client.list_asks(view)
            except CalmError as e:
                self.call_from_thread(self.notify_message, f"Could not load asks: {e}", "error")
                return
            self.call_from_thread(self.ask_tab.set_listed, view, list(result.get("asks") or []))

        self.run_worker(work, thread=True, group="asks", exclusive=True)

    def load_progress(self, activity_id: int) -> None:
        def work() -> None:
            try:
                progress = self.client.progress(activity_id)
            except CalmError as e:
                progress = {"error": str(e), "logs": []}
            self.call_from_thread(self._set_progress, activity_id, progress)

        self.list_tab.state.progress.setdefault(activity_id, None)  # type: ignore[arg-type]
        self.run_worker(work, thread=True, group=f"progress-{activity_id}")

    def _set_progress(self, activity_id: int, progress: dict) -> None:
        self.list_tab.state.set_progress(activity_id, progress)
        self.list_tab.render_all()

    def load_pr_states(self, tab: ListTab, activity_id: int | None) -> None:
        progress = tab.state.progress.get(activity_id) if activity_id is not None else None
        prs = (progress or {}).get("prs") or []

        def work() -> None:
            for pr in prs:
                state = pr_state(pr["url"])
                self.call_from_thread(tab.state.pr_states.__setitem__, pr["url"], state)
            self.call_from_thread(tab.render_all)

        self.notify_message("Checking PR states…")
        self.run_worker(work, thread=True, group="pr")

    def run_list_effect(self, tab: ListTab, effect: Effect) -> None:
        def work() -> None:
            try:
                if effect.kind == "set_status":
                    assert effect.activity_id is not None and effect.status is not None
                    self.client.set_status(effect.activity_id, effect.status, effect.reason or None)
                else:
                    assert effect.condition_id is not None and effect.state is not None
                    self.client.resolve_condition(effect.condition_id, effect.state, effect.reason or "")
            except CalmError as e:
                self.call_from_thread(self.notify_message, f"Could not change it: {e}", "error")
                return
            self.call_from_thread(self._list_effect_done, tab, effect)

        self.run_worker(work, thread=True, group="write")

    def _list_effect_done(self, tab: ListTab, effect: Effect) -> None:
        tab.state.on_done(effect)
        tab.render_all()
        self.reload()

    # ---- 送る ----

    def _tick(self) -> None:
        now = time.monotonic()
        for pane in self.panes:
            pane.tick(now)
        if self.message is not None and now - self.message[2] > MESSAGE_SECONDS:
            self.message = None
            self._render_hints()

    def send(self, pane: AnswerPane, submit: Submit) -> None:
        target = submit.target

        def work() -> None:
            try:
                if target.kind == ANSWER:
                    result = self.client.answer(target.ref, submit.text, expected_question=target.question, expected_version=target.version)
                elif target.kind == WITHDRAW:
                    result = self.client.withdraw(target.ref, submit.text)
                elif target.kind == DISMISS:
                    result = self.client.dismiss(target.ref, submit.text)
                elif target.kind in CONDITION_KINDS:
                    result = self.client.resolve_condition(target.ref, target.kind, submit.text)
                else:  # pragma: no cover - 種類は上で尽きている
                    raise CalmError(f"Unknown kind to send: {target.kind}")
            except CalmError as e:
                self.call_from_thread(self._send_failed, pane, str(e), e.status)
                return
            self.call_from_thread(self._sent, pane, submit, result)

        self.run_worker(work, thread=True, group="send")

    def _sent(self, pane: AnswerPane, submit: Submit, result: dict) -> None:
        pane.on_sent(submit, result)
        self.reload()

    def _send_failed(self, pane: AnswerPane, message: str, status: int | None) -> None:
        pane.on_send_failed(message, status)
        if status == 409:
            self.reload()

    def edit_in_editor(self, pane: AnswerPane) -> None:
        target = pane.flow.target
        if target is None:
            self.notify_message("Nothing is open to write to", "warn")
            return
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as f:
            f.write(pane.box.text)
            path = Path(f.name)
        try:
            with self.suspend():
                subprocess.run([*shlex.split(editor), str(path)], check=False)
            text = path.read_text(encoding="utf-8").rstrip("\n")
        except (OSError, ValueError) as e:
            self.notify_message(f"Could not open the editor: {e}", "error")
            return
        finally:
            path.unlink(missing_ok=True)
        pane.box.load_text(text)
        pane.focus_box()
        pane.flow.set_message("Put the editor text in the draft. Enter twice to send")
        pane.update_status()

    # ---- 行き先 ----

    def open_ask(self, ask_id: int) -> None:
        """askをAsksタブで開いて、答える欄へ。"""
        self.action_tab("asks")
        if self.ask_tab.open_ask(ask_id):
            self.ask_tab.pane.focus_box()
        else:
            self.notify_message(f"Ask #{ask_id} is not among the open asks", "warn")

    def open_in_list(self, activity_id: int) -> None:
        """作業をListタブの詳しい欄で開く。"""
        self.action_tab("list")
        self.list_tab.select(activity_id)

    def open_activity(self, activity_id: int) -> None:
        """作業を押した: あなたの番ならその場で答える。それ以外はグラフで出す。"""
        snapshot = self.snapshot
        if snapshot.activities.get(activity_id) is None:
            return
        tab = self.active_tab
        for q in snapshot.home_queue():
            if q.activity is None or q.activity["id"] != activity_id:
                continue
            if tab == "graph":
                if q.ask is not None:
                    self.graph_tab.open_ask_drawer(q.ask)
                elif q.condition is not None:
                    self.graph_tab.open_condition_drawer(q.activity, q.condition)
            elif q.ask is not None:
                self.open_ask(int(q.ask["id_raw"]))
            else:
                self.open_in_list(activity_id)
            return
        self.show_in_graph(activity_id)

    def show_in_graph(self, activity_id: int) -> None:
        self.action_tab("graph")
        self.graph_tab.show_activity(activity_id)

    def notify_message(self, text: str, level: str = "info") -> None:
        self.message = (text, level, time.monotonic())
        self._render_hints()

    def current_activity(self) -> int | None:
        """今のタブで選んでいる作業（題を変える・セッションへ送る相手）。"""
        tab = self.active_tab
        if tab == "dashboard":
            return self.dashboard_tab.overview.activity_id
        if tab == "graph":
            graph = self.graph_tab
            return graph.picked if graph.picked is not None else graph.view.selected
        if tab == "asks":
            target = self.ask_tab.pane.flow.target
            if target is not None and target.activity_id is not None:
                return target.activity_id
            ask = self.ask_tab.pane.ask
            return self.snapshot.ask_activity(ask) if ask is not None else None
        return self.list_tab.selected_activity

    # ---- 題・メッセージ・状態 ----

    def _activity_or_warn(self, activity_id: int | None) -> dict | None:
        act = self.snapshot.activities.get(activity_id) if activity_id is not None else None
        if act is None:
            self.notify_message("Select a work first", "warn")
        return act

    def _newer_server_or_warn(self) -> bool:
        if self.snapshot.legacy:
            self.notify_message(LEGACY_NOTE, "warn")
            return False
        return True

    def rename_activity(self, activity_id: int | None) -> None:
        if not self._newer_server_or_warn():
            return
        act = self._activity_or_warn(activity_id)
        if act is None:
            return
        aid = int(act["id"])

        def done(title: str | None) -> None:
            if title:
                self._write(lambda: self.client.rename(aid, title), f'Renamed #{aid} to "{title}"')

        self.push_screen(RenameDialog(aid, str(act.get("title") or "")), done)

    def message_activity(self, activity_id: int | None) -> None:
        if not self._newer_server_or_warn():
            return
        act = self._activity_or_warn(activity_id)
        if act is None:
            return
        if act.get("status") == "completed":
            self.notify_message("This work is done; no session waits on it", "warn")
            return
        aid = int(act["id"])
        sessions = list(act.get("sessions") or [])

        def done(result: dict | None) -> None:
            if not result:
                self.notify_message("Message not sent")
                return
            target = next((x for x in sessions if x.get("session_id") == result.get("session_id")), None)
            to = f"{harness_label(target.get('harness'))} {session_name(target)} on {target.get('host') or '?'}" if target else "the next session on this work"
            self._write(
                lambda: self.client.send_message(aid, result["text"], result.get("session_id"), result.get("alias")),
                f"Sent to {to}",
            )

        self.push_screen(MessageDialog(act, sessions), done)

    def change_status(self, activity_id: int | None) -> None:
        act = self._activity_or_warn(activity_id)
        if act is None:
            return
        aid = int(act["id"])

        def done(result: tuple[str, str] | None) -> None:
            if result:
                status, reason = result
                self._write(lambda: self.client.set_status(aid, status, reason or None), f"#{aid} is now {STATUS_LABELS.get(status, status)}")

        self.push_screen(StatusDialog(act), done)

    def _write(self, call, ok: str) -> None:
        def work() -> None:
            try:
                call()
            except CalmError as e:
                self.call_from_thread(self.notify_message, f"Not done: {e}", "error")
                return
            self.call_from_thread(self.notify_message, ok)
            self.call_from_thread(self.reload)

        self.run_worker(work, thread=True, group="write")

    def on_overview_action(self, event: Overview.Action) -> None:
        event.stop()
        if event.action == ACT_ANSWER and event.kind == "ask" and isinstance(event.ref, int):
            self.open_ask(event.ref)
        elif event.action == ACT_OPEN and event.activity_id is not None:
            self.open_in_list(event.activity_id)
        elif event.action == ACT_GRAPH and event.activity_id is not None:
            self.show_in_graph(event.activity_id)
        elif event.action == ACT_RENAME:
            self.rename_activity(event.activity_id)
        elif event.action == ACT_MESSAGE:
            self.message_activity(event.activity_id)
        elif event.action == ACT_STATUS:
            self.change_status(event.activity_id)

    # ---- アクション ----

    def action_tab(self, name: str) -> None:
        name = tab_name(name)
        if name not in TABS:
            return
        # 隠れるタブの中に焦点を残すと、Textualがそのタブへ戻してしまうので先に外す
        self.screen.set_focus(None)
        self.query_one("#tabs", TabbedContent).active = name
        self._render_hints()
        self.call_after_refresh(self.focus_list)

    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        self._render_hints()
        self.call_after_refresh(self.focus_list)

    def action_answer(self) -> None:
        tab = self.active_tab
        if tab == "dashboard":
            dash = self.dashboard_tab
            if dash.current is not None:
                dash.jump(*dash.current)
        elif tab == "graph":
            graph = self.graph_tab
            if graph.answering:
                graph.pane.focus_box()
            elif graph.view.selected is not None:
                graph.open_node(graph.view.selected, answer=True)
                if graph.answering:
                    graph.pane.focus_box()
        elif tab == "asks":
            self.ask_tab.pane.focus_box()
        else:
            item = self.list_tab.state.current
            if item is not None and item.get("asks"):
                self.open_ask(int(item["asks"][0]["id"]))
            else:
                self.notify_message("No ask blocks this work", "warn")

    def action_step(self, delta: int) -> None:
        if self.active_tab != "asks":
            self.action_tab("asks")
        self.ask_tab.step(delta)

    def action_graph_here(self) -> None:
        activity_id = self.current_activity() if self.active_tab != "graph" else None
        if activity_id is None:
            self.action_tab("graph")
            return
        self.show_in_graph(activity_id)

    def action_rename(self) -> None:
        self.rename_activity(self.current_activity())

    def action_message(self) -> None:
        self.message_activity(self.current_activity())

    def action_search(self) -> None:
        self.action_tab("list")
        tab = self.list_tab
        tab._run(tab.state.handle_key("/"))

    def action_filter(self) -> None:
        self.action_tab("list")
        self.pick_filter()

    def pick_filter(self) -> None:
        """一覧の絞り込みを、上下で選ぶ窓から選ぶ。"""
        state = self.list_tab.state

        def done(result: tuple[str, str | None] | None) -> None:
            if result is not None:
                state.apply_filter(*result)
                self.list_tab.render_all()

        self.push_screen(FilterDialog(state.filter_choices()), done)

    def action_reload(self) -> None:
        self.notify_message("Reloading…")
        self.reload()

    def action_help(self) -> None:
        """記号の意味と主なキーを開く。題の付け直しなどの窓の上には重ねない。"""
        if len(self.screen_stack) == 1:
            self.push_screen(HelpScreen())

    def action_quit_guarded(self) -> None:
        now = time.monotonic()
        if self.drafts.has_any() and (self.quit_armed_at is None or now - self.quit_armed_at > QUIT_WINDOW_SECONDS):
            self.quit_armed_at = now
            self.notify_message("Unsent drafts are kept in a file. Press q again to quit", "warn")
            return
        self.exit()

    def action_older(self) -> None:
        """しばらく触られていない作業を開く・畳む（Listはタブの中で受ける）。

        DashboardでYour tasksの欄にいるときは、その欄の古い作業待ちを開く・畳む。"""
        tab = self.active_tab
        if tab == "dashboard" and self.dashboard_tab.current_list() == "dash-tasks" and self.dashboard_tab.toggle_old_tasks():
            return
        if tab in ("dashboard", "graph"):
            self.open_older_in_list()
        elif tab == "list":
            self.list_tab.toggle_stale()

    def open_older_in_list(self) -> None:
        """Listタブで、畳んだ古い作業を開いて見せる。"""
        self.action_tab("list")
        self.list_tab.show_older()

    def action_goto_running(self) -> None:
        self.action_tab("list")
        self.list_tab.show_view("running")

    def action_goto_stuck(self) -> None:
        self.action_tab("list")
        self.list_tab.show_view("stuck")

    def action_goto_dashboard(self, name: str) -> None:
        self.action_tab("dashboard")
        self.call_after_refresh(self.dashboard_tab.rows(name).focus)

    # ---- 上と下の帯 ----

    def _render_counts(self) -> None:
        loaded = self.loaded
        counts = self.snapshot.counts() if loaded else {}

        def n(key: str) -> str:
            return str(counts.get(key, "?"))

        g = palette.glyph
        bg = palette.BG
        # 人の作業待ち（goalの条件）は統合を使っていなければ出ない数なので、そのときは0なら出さない
        show_tasks = not loaded or self.snapshot.integrated or bool(counts.get("tasks"))
        tasks = (
            f"[@click=app.goto_dashboard('dash-tasks')][{palette.GOLD}] {g(glyphs.KIND_GLYPHS['human'])} Your tasks [bold]{n('tasks')}[/] [/][/]"
            if show_tasks
            else ""
        )
        text = (
            f"[bold {bg} on {palette.PRIMARY}] {g(glyphs.GOAL)} CALM [/] "
            f"[@click=app.goto_dashboard('dash-asks')][{palette.GOLD}] {g(glyphs.KIND_GLYPHS['ask'])} Asks [bold]{n('asks')}[/] [/][/]"
            + tasks
            + f"[@click=app.goto_running][{palette.SKY}] {g(glyphs.KIND_GLYPHS['live'])} Live [bold]{n('running')}[/] [/][/]"
            f"[@click=app.goto_stuck][{palette.MUTED}] {g(glyphs.KIND_GLYPHS['stalled'])} Stuck [bold]{n('stuck')}[/] [/][/]"
        )
        if loaded and self.snapshot.generated_at:
            text += f"[{palette.DIM}]   loaded {local_time(self.snapshot.generated_at)[6:]} · [@click=app.reload]r reload[/][/]"
        self.query_one("#header", Static).update(text)

    def _render_running(self) -> None:
        running = self.snapshot.running()
        segments: list[tuple[str, str]] = [(" Live ", "pill_run"), (" ", "")]
        hits: list[tuple[int, int, object]] = []
        x = text_width(" Live  ")
        for n, act in enumerate(running):
            if n:
                segments.append(("  ·  ", "faint"))
                x += 5
            session = act.get("session") or {}
            where = " ".join(p for p in (session.get("host"), elapsed_text(session.get("started_at"))) if p)
            title = truncate(display_title(act), 20)
            chunk = [(node_glyph(act) + " ", RUN), (title, "normal" if node_kind(act) == "live" else "dim")]
            if where:
                chunk.append((" " + where, "dim"))
            width = sum(text_width(palette.glyph(t)) for t, _ in chunk)
            hits.append((x, x + width, act["id"]))
            segments.extend(chunk)
            x += width
        if not running:
            segments.append(("Nothing is running now", "dim"))
        self.query_one("#running", RowList).set_rows([Row(segments, hits=hits)])

    def on_row_list_cell_clicked(self, event: RowList.CellClicked) -> None:
        if event.rows.id == "running" and isinstance(event.target, int):
            event.stop()
            self.show_in_graph(event.target)

    def _render_hints(self) -> None:
        if not self.ready:
            return
        hints = self.query_one("#hints", Static)
        if self.message is not None:
            text, level, _ = self.message
            hints.update(palette.text([(" " + text, level)]))
            return
        # 押せる案内（? help など）はクリックでも同じ操作になる
        parts = [" "]
        for key, label in [("1-4", "tabs"), *TAB_HINTS.get(self.active_tab, []), ("?", "help"), ("q", "quit")]:
            chunk = f"[bold {palette.BG} on {palette.KEY_BG}] {escape(key)} [/][{palette.MUTED}] {escape(label)}  [/]"
            action = HINT_ACTIONS.get((key, label))
            parts.append(f"[@click={action}]{chunk}[/]" if action else chunk)
        hints.update("".join(parts))


def run(client, *, tab: str = "dashboard", ascii: bool = False, drafts_path: Path | None = None) -> None:
    from src.cli.core.answer import default_draft_path

    app = CalmApp(client, tab=tab, ascii=ascii, drafts=DraftStore(drafts_path or default_draft_path()))
    app.run()
