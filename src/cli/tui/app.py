"""CALMのTUI。作業・グラフ・askを1つの画面の4つのタブで見て、その場で答える。

上: あなたの番・作業中・止まってる の数（押すとそこへ）。
タブ: 1 いま / 2 グラフ / 3 ask / 4 一覧。
下: 動いている作業（どの機械で、どれだけ経ったか）と、キーの手引き・知らせ。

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
from src.cli.core.client import CalmError, pr_state
from src.cli.core.model import RUN, Snapshot, elapsed_text, node_glyph, node_kind
from src.cli.core.text import local_time, text_width, truncate
from src.cli.core.work import Effect
from src.cli.tui import palette
from src.cli.tui.tabs.ask import AskTab
from src.cli.tui.tabs.graph import GraphTab
from src.cli.tui.tabs.list import ListTab
from src.cli.tui.tabs.now import NowTab
from src.cli.tui.widgets.answer import AnswerPane
from src.cli.tui.widgets.rows import Row, RowList

TABS = ("now", "graph", "ask", "list")
TAB_TITLES = {"now": "1 いま", "graph": "2 グラフ", "ask": "3 ask", "list": "4 一覧"}
TAB_HINTS = {
    "now": "a 答える  ] [ 次・前  g グラフ  Enter 2回で送る",
    "graph": "← → ↑ ↓ 点を移る  Enter 開く  ✷ を押すと開く  Esc 答える欄を閉じる",
    "ask": "← → 待ち・振り分け待ち・最近  a 答える  w 取り下げ  d 見送り  e エディタ",
    "list": "/ 絞る  f F 止まり方  H 担い手  c 完了  s S p 寝かせ・棚上げ・未着手  y n 済み・不要  P PR",
}
NARROW_WIDTH = 100
QUIT_WINDOW_SECONDS = 3.0
MESSAGE_SECONDS = 8.0


class CalmApp(App):
    CSS_PATH = "theme.tcss"
    TITLE = "CALM"

    BINDINGS = [
        Binding("1", "tab('now')", "いま", show=False),
        Binding("2", "tab('graph')", "グラフ", show=False),
        Binding("3", "tab('ask')", "ask", show=False),
        Binding("4", "tab('list')", "一覧", show=False),
        Binding("a", "answer", "答える", show=False),
        Binding("right_square_bracket", "step(1)", "次のask", show=False),
        Binding("left_square_bracket", "step(-1)", "前のask", show=False),
        Binding("g", "graph_here", "グラフで見る", show=False),
        Binding("slash", "search", "絞る", show=False),
        Binding("r", "reload", "読み直す", show=False),
        Binding("q", "quit_guarded", "終わる", show=False),
        Binding("ctrl+c", "quit_guarded", "終わる", show=False, priority=True),
    ]

    def __init__(
        self,
        client,
        *,
        tab: str = "now",
        drafts: DraftStore | None = None,
        ascii: bool = False,
        refresh_seconds: float = 10.0,
    ) -> None:
        super().__init__()
        self.client = client
        self.first_tab = tab if tab in TABS else "now"
        self.drafts = drafts if drafts is not None else DraftStore(None)
        self.refresh_seconds = refresh_seconds
        self.snapshot = Snapshot()
        self.loaded = False
        self.quit_armed_at: float | None = None
        self.message: tuple[str, str, float] | None = None
        # 画面を組み終えたか（App.is_mountedは子の確認用で、自分には使えない）
        self.ready = False
        palette.ASCII = ascii

    # ---- 組み立て ----

    def compose(self) -> ComposeResult:
        yield Static(id="counts")
        with TabbedContent(initial=self.first_tab, id="tabs"):
            with TabPane(TAB_TITLES["now"], id="now"):
                yield NowTab(id="now-tab")
            with TabPane(TAB_TITLES["graph"], id="graph"):
                yield GraphTab(id="graph-tab")
            with TabPane(TAB_TITLES["ask"], id="ask"):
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
    def now_tab(self) -> NowTab:
        return self.query_one(NowTab)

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

    def focus_list(self) -> None:
        tabs: dict[str, NowTab | GraphTab | AskTab | ListTab] = {
            "now": self.now_tab,
            "graph": self.graph_tab,
            "ask": self.ask_tab,
            "list": self.list_tab,
        }
        tabs[self.active_tab].focus_main()

    # ---- 読み込み ----

    def reload(self) -> None:
        include_resting = self.list_tab.state.include_resting if self.ready else False
        self.run_worker(lambda: self._load(include_resting), thread=True, group="load", exclusive=True)

    def _load(self, include_resting: bool) -> None:
        try:
            data = self.client.snapshot(include_resting)
        except CalmError as e:
            self.call_from_thread(self.notify_message, f"読めなかった: {e}", "error")
            return
        self.call_from_thread(self.apply_snapshot, data)

    def apply_snapshot(self, data: dict) -> None:
        self.snapshot = Snapshot(data)
        self.loaded = True
        self.now_tab.update_from(self.snapshot)
        self.graph_tab.update_from(self.snapshot)
        self.ask_tab.update_from(self.snapshot)
        self.list_tab.update_from(data)
        self._render_counts()
        self._render_running()
        self._prune_drafts()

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
                self.call_from_thread(self.notify_message, f"askを読めなかった: {e}", "error")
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

        self.notify_message("PRの状態を調べている…")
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
                self.call_from_thread(self.notify_message, f"変えられなかった: {e}", "error")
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
                    raise CalmError(f"送り方が分からない: {target.kind}")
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
            self.notify_message("書く相手が開かれていない", "warn")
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
            self.notify_message(f"エディタを開けなかった: {e}", "error")
            return
        finally:
            path.unlink(missing_ok=True)
        pane.box.load_text(text)
        pane.focus_box()
        pane.flow.set_message("エディタの内容を下書きに入れた。Enter 2回で送る")
        pane.update_status()

    # ---- 行き先 ----

    def open_ask(self, ask_id: int) -> None:
        """askをaskタブで開いて、答える欄へ。"""
        self.action_tab("ask")
        if self.ask_tab.open_ask(ask_id):
            self.ask_tab.pane.focus_box()
        else:
            self.notify_message(f"ask #{ask_id} は回答待ちの一覧に無い", "warn")

    def open_activity(self, activity_id: int) -> None:
        """作業を押した: あなたの番ならその場の答える欄で開く。それ以外はグラフで出す。"""
        snapshot = self.snapshot
        act = snapshot.activities.get(activity_id)
        if act is None:
            return
        tab = self.active_tab
        for q in snapshot.home_queue():
            if q.activity is None or q.activity["id"] != activity_id:
                continue
            if tab == "now":
                self.now_tab.open_item(q)
            elif tab == "graph":
                if q.ask is not None:
                    self.graph_tab.open_ask_drawer(q.ask)
                elif q.condition is not None:
                    self.graph_tab.open_condition_drawer(q.activity, q.condition)
            elif q.ask is not None:
                self.open_ask(int(q.ask["id_raw"]))
            return
        self.show_in_graph(activity_id)

    def show_in_graph(self, activity_id: int) -> None:
        self.action_tab("graph")
        self.graph_tab.show_activity(activity_id)

    def notify_message(self, text: str, level: str = "info") -> None:
        self.message = (text, level, time.monotonic())
        self._render_hints()

    # ---- アクション ----

    def action_tab(self, name: str) -> None:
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
        if tab == "now":
            self.now_tab.pane.focus_box()
        elif tab == "graph":
            if self.graph_tab.pane.display:
                self.graph_tab.pane.focus_box()
        elif tab == "ask":
            self.ask_tab.pane.focus_box()
        else:
            item = self.list_tab.state.current
            if item is not None and item.get("asks"):
                self.open_ask(int(item["asks"][0]["id"]))
            else:
                self.notify_message("この作業を止めているaskは無い", "warn")

    def action_step(self, delta: int) -> None:
        if self.active_tab == "ask":
            self.ask_tab.step(delta)
            return
        if self.active_tab != "now":
            self.action_tab("now")
        self.now_tab.step(delta)

    def action_graph_here(self) -> None:
        tab = self.active_tab
        activity_id: int | None = None
        if tab == "list":
            activity_id = self.list_tab.selected_activity
        elif tab in ("now", "ask"):
            pane = self.now_tab.pane if tab == "now" else self.ask_tab.pane
            target = pane.flow.target
            activity_id = target.activity_id if target is not None else None
            if activity_id is None and tab == "now":
                key = self.query_one("#stuck", RowList).selected_key
                activity_id = key if isinstance(key, int) else None
        if activity_id is None:
            self.action_tab("graph")
            return
        self.show_in_graph(activity_id)

    def action_search(self) -> None:
        self.action_tab("list")
        tab = self.list_tab
        tab._run(tab.state.handle_key("/"))

    def action_reload(self) -> None:
        self.notify_message("読み直している…")
        self.reload()

    def action_quit_guarded(self) -> None:
        now = time.monotonic()
        if self.drafts.has_any() and (self.quit_armed_at is None or now - self.quit_armed_at > QUIT_WINDOW_SECONDS):
            self.quit_armed_at = now
            self.notify_message("送っていない下書きがある（ファイルに残る）。終わるならもう一度 q", "warn")
            return
        self.exit()

    def action_goto_running(self) -> None:
        self.action_tab("list")
        self.list_tab.show_view("running")

    def action_goto_stuck(self) -> None:
        self.action_tab("now")
        self.query_one("#stuck", RowList).focus()

    # ---- 上と下の帯 ----

    def _render_counts(self) -> None:
        counts = self.snapshot.counts() if self.loaded else {"yours": "?", "running": "?", "stuck": "?"}
        g = palette.glyph
        text = (
            f"[bold {palette.GOLD}][@click=app.tab('now')] {g(glyphs.KIND_GLYPHS['ask'])} あなたの番 {counts['yours']} [/][/]"
            f"[dim]│[/][{palette.SKY}][@click=app.goto_running] {g(glyphs.KIND_GLYPHS['live'])} 作業中 {counts['running']} [/][/]"
            f"[dim]│[/][@click=app.goto_stuck] {g(glyphs.KIND_GLYPHS['stalled'])} 止まってる {counts['stuck']} [/]"
        )
        if self.loaded and self.snapshot.generated_at:
            text += f"[dim]   {local_time(self.snapshot.generated_at)[6:]} に読んだ  r で読み直す[/]"
        self.query_one("#counts", Static).update(text)

    def _render_running(self) -> None:
        running = self.snapshot.running()
        segments: list[tuple[str, str]] = [("動いている ", "dim")]
        hits: list[tuple[int, int, object]] = []
        x = text_width("動いている ")
        for n, act in enumerate(running):
            if n:
                segments.append(("  │  ", "dim"))
                x += 5
            session = act.get("session") or {}
            where = " ".join(p for p in (session.get("host"), elapsed_text(session.get("started_at"))) if p)
            title = truncate(str(act.get("title") or ""), 20)
            chunk = [(node_glyph(act) + " ", RUN), (title, "normal" if node_kind(act) == "live" else "dim")]
            if where:
                chunk.append((" " + where, "dim"))
            width = sum(text_width(palette.glyph(t)) for t, _ in chunk)
            hits.append((x, x + width, act["id"]))
            segments.extend(chunk)
            x += width
        if not running:
            segments.append(("いま動いているものは無い", "dim"))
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
        tab = self.active_tab
        hints.update(palette.text([(" 1-4 タブ  ", "dim"), (TAB_HINTS.get(tab, ""), "dim"), ("  r 読み直す  q 終わる", "dim")]))


def run(client, *, tab: str = "now", ascii: bool = False, drafts_path: Path | None = None) -> None:
    from src.cli.core.answer import default_draft_path

    app = CalmApp(client, tab=tab, ascii=ascii, drafts=DraftStore(drafts_path or default_draft_path()))
    app.run()
