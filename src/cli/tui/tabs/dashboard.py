"""Dashboard: ひと目で見る画面。

左: Asks（あなたの答え待ち）・Your tasks（あなたの作業待ちの条件。新しく積まれた順で、14日より
前に積まれたものは1行に畳む。押すかOで開く）・Other work（どの統合にも
入っていない、最近触った作業と、その後ろのセッション）。右: 選んだものの概要。下: 統合ごとの鎖。

統合を使っていないとき（統合も条件の付いたgoalも無い）は、Your tasks と統合の鎖を出さず、
Other work の代わりに Work（閉じていない作業を、作業中を先に最後に触ったのが新しい順）を広く出す。
しばらく（14日）触られていない作業はここには出さない（Listタブで畳んで残し、O でそこを開く）。

選ぶと右に概要、Enterかダブルクリックでその場所へ（askはAsksタブで答える欄を開く、
人の作業と単発の作業はListタブの詳しい欄）。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical

from src.cli.core import glyphs
from src.cli.core.model import (
    STANDALONE_HOURS,
    YOU,
    QueueItem,
    Snapshot,
    display_title,
    node_glyph,
    node_style,
)
from src.cli.core.text import age_text, plain_title, text_width, truncate
from src.cli.core.work import STALE_DAYS
from src.cli.core.workview import harness_label
from src.cli.tui import palette
from src.cli.tui.widgets.overview import Overview
from src.cli.tui.widgets.rows import Row, RowList

if TYPE_CHECKING:
    from src.cli.tui.app import CalmApp

ORCH_TITLE_WIDTH = 24
LISTS = ("dash-asks", "dash-tasks", "dash-standalone")
# Your tasks の畳んだ行を押したときの行き先
TASKS_FOLD = "tasks-fold"
# 統合を使っていないときの Asks の欄の高さ（枠を含む）の上限
PLAIN_ASKS_MAX = 12


def _where(q: QueueItem) -> str:
    for node in q.path:
        if node.get("is_orch"):
            return plain_title(node.get("title"))
    return ""


def queue_row(q: QueueItem, width: int) -> Row:
    age = age_text(q.age).replace(" ago", "")
    where = truncate(_where(q) if q.kind == "ask" else display_title(q.activity, mark=True), 18)
    room = max(width - 3 - text_width(age) - (20 if where else 0) - 2, 8)
    title = truncate(q.title, room)
    segments = [(glyphs.KIND_GLYPHS["ask"] + " ", YOU), (title + " " * max(room - text_width(title), 0), "normal")]
    if where:
        segments.append(("  " + where + " " * max(18 - text_width(where), 0), "faint"))
    segments.append(("  " + age, "dim"))
    return Row(segments, key=q.key)


def tasks_fold_row(count: int, shown: bool, width: int) -> Row:
    """古いあなたの作業待ちを畳んだ行。押すと開く・畳む。"""
    mark = "▾" if shown else "▸"
    action = "O to fold" if shown else "click or O to show"
    text = f"{mark} {count} older than {STALE_DAYS} days · {action}"
    return Row([(text, "faint")], hits=[(0, max(width, text_width(text)), TASKS_FOLD)])


def standalone_row(act: dict, width: int, *, faded: bool = False) -> Row:
    sessions = act.get("sessions") or []
    badges: list[tuple[str, str]] = []
    for s in sessions[:2]:
        harness = harness_label(s.get("harness"))
        badges.append((" ", ""))
        badges.append((f" {harness} ", ("codex" if harness == "Codex" else "claude_badge") if s.get("alive") else "pill_dim"))
        badges.append((" " + str(s.get("host") or "?"), "dim" if s.get("alive") else "faint"))
    age = age_text(act.get("last_touch_at")).replace(" ago", "")
    tail_width = sum(text_width(t) for t, _ in badges) + text_width(age) + 2
    room = max(width - 3 - tail_width, 8)
    title = truncate(display_title(act), room)
    segments = [(node_glyph(act) + " ", node_style(act)), (title + " " * max(room - text_width(title), 0), "faint" if faded else "normal")]
    segments.extend(badges)
    segments.append(("  " + age, "faint" if faded else "dim"))
    return Row(segments, key=act["id"])


def orch_row(snapshot: Snapshot, orch: dict) -> Row:
    title = truncate(display_title(orch), ORCH_TITLE_WIDTH)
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


class DashboardTab(Vertical):
    DEFAULT_CSS = """
    DashboardTab #dash-main {
        height: 1fr;
    }
    DashboardTab #dash-left {
        width: 52%;
        min-width: 36;
    }
    DashboardTab #dash-asks {
        height: 2fr;
        min-height: 4;
    }
    DashboardTab #dash-tasks {
        height: 1fr;
        min-height: 3;
    }
    DashboardTab #dash-standalone {
        height: 1fr;
        min-height: 4;
    }
    DashboardTab #dash-overview {
        width: 1fr;
    }
    DashboardTab #dash-orchs {
        height: auto;
        max-height: 8;
    }
    DashboardTab RowList.panel {
        padding: 0;
    }
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._queue: dict[object, QueueItem] = {}
        self.current: tuple[str, object] | None = None
        # 統合を使っていない形で出しているか（update_fromで決まる）
        self.plain = False
        self._old_tasks = 0
        # Your tasks の古いものを開いているか
        self.show_old_tasks = False

    def compose(self) -> ComposeResult:
        with Horizontal(id="dash-main"):
            with Vertical(id="dash-left"):
                yield RowList(id="dash-asks", classes="panel -you", empty="Nothing waits for your answer")
                yield RowList(id="dash-tasks", classes="panel -you", empty="No task waits for you")
                yield RowList(id="dash-standalone", classes="panel", empty=f"No other work touched in the last {STANDALONE_HOURS}h")
            yield Overview(id="dash-overview", classes="panel", empty="Select an ask, a task or a work on the left")
        yield RowList(id="dash-orchs", classes="panel", empty="No open orchestration")

    def on_mount(self) -> None:
        self.query_one("#dash-asks").border_title = "Asks"
        self.query_one("#dash-tasks").border_title = "Your tasks"
        self.query_one("#dash-standalone").border_title = "Other work"
        self.query_one("#dash-overview").border_title = "Overview"
        self.query_one("#dash-orchs").border_title = "Orchestrations"

    @property
    def calm(self) -> CalmApp:
        return self.app  # type: ignore[return-value]

    @property
    def overview(self) -> Overview:
        return self.query_one("#dash-overview", Overview)

    def rows(self, name: str) -> RowList:
        return self.query_one(f"#{name}", RowList)

    def update_from(self, snapshot: Snapshot) -> None:
        width = max(self.query_one("#dash-left").size.width - 4, 32)
        asks = snapshot.your_asks()
        recent_tasks, old_tasks = snapshot.split_tasks()
        tasks = recent_tasks + old_tasks if self.show_old_tasks else recent_tasks
        self._queue = {q.key: q for q in asks + tasks}
        self.plain = not snapshot.integrated
        self.rows("dash-asks").border_title = f"Asks · {len(asks)}"
        ask_width = self._room("dash-asks", len(asks), width)
        self.rows("dash-asks").set_rows([queue_row(q, ask_width) for q in asks])
        self.rows("dash-tasks").border_title = f"Your tasks · {len(recent_tasks) + len(old_tasks)}"
        shown = recent_tasks + (old_tasks if self.show_old_tasks else [])
        task_width = self._room("dash-tasks", len(shown) + (1 if old_tasks else 0), width)
        task_rows = [queue_row(q, task_width) for q in recent_tasks]
        if old_tasks:
            task_rows.append(tasks_fold_row(len(old_tasks), self.show_old_tasks, task_width))
            if self.show_old_tasks:
                task_rows.extend(queue_row(q, task_width) for q in old_tasks)
        self.rows("dash-tasks").set_rows(task_rows)
        self._old_tasks = len(old_tasks)
        self._apply_shape(len(asks), len(recent_tasks) + len(old_tasks))
        if self.plain:
            first_work = self._fill_work(snapshot, width)
        else:
            first_work = self._fill_standalone(snapshot, width)
            orchs = snapshot.orchs()
            self.rows("dash-orchs").border_title = f"Orchestrations · {len(orchs)}"
            self.rows("dash-orchs").set_rows([orch_row(snapshot, o) for o in orchs])
        if self.current is not None and self.current[0] == "dash-tasks" and not self.rows("dash-tasks").display:
            self.current = None
        if self.current is None:
            queue = asks or tasks
            first = queue[0] if queue else None
            if first is not None:
                self.show_key("dash-asks" if first.kind == "ask" else "dash-tasks", first.key)
            elif first_work is not None:
                self.show_key("dash-standalone", first_work)
            else:
                self.overview.show_nothing()
        else:
            self.show_key(*self.current)

    def _room(self, name: str, count: int, width: int) -> int:
        """欄に収まらず縦のスクロールバーが出るときは、その分だけ行を詰める（右端の経過を切らない）。"""
        rows = self.rows(name)
        if rows.content_size.height and count > rows.content_size.height:
            return width - (rows.scrollbar_size_vertical or 1)
        return width

    def _apply_shape(self, asks: int, tasks: int) -> None:
        """統合を使っていないときは、人の作業待ちの欄（空のとき）と統合の鎖を隠し、
        Asksの欄をaskの数に合わせて縮めて、作業の欄を広げる。"""
        self.rows("dash-tasks").display = not self.plain or tasks > 0
        self.rows("dash-orchs").display = not self.plain
        self.rows("dash-asks").styles.height = min(max(asks, 1) + 2, PLAIN_ASKS_MAX) if self.plain else "2fr"
        self.rows("dash-standalone").styles.height = "1fr"

    def _fill_standalone(self, snapshot: Snapshot, width: int) -> object | None:
        recent, more = snapshot.standalone_recent()
        standalone = self.rows("dash-standalone")
        standalone.border_title = f"Other work · {len(recent) + more} in {STANDALONE_HOURS}h"
        standalone.empty = f"No other work touched in the last {STANDALONE_HOURS}h"
        rows = [standalone_row(a, width) for a in recent]
        if more:
            rows.append(Row([(f"  +{more} more in the List tab", "faint")]))
        standalone.set_rows(rows)
        return recent[0]["id"] if recent else None

    def _fill_work(self, snapshot: Snapshot, width: int) -> object | None:
        """統合を使っていないときの作業の欄: 最近触った作業だけ。しばらく触られていない作業は出さない。"""
        recent, _old = snapshot.open_work()
        work = self.rows("dash-standalone")
        work.border_title = f"Work · {len(recent)} touched in {STALE_DAYS}d"
        work.empty = f"No work touched in the last {STALE_DAYS} days"
        width = self._room("dash-standalone", len(recent), width)
        work.set_rows([standalone_row(a, width) for a in recent])
        return recent[0]["id"] if recent else None

    def on_resize(self, event: events.Resize) -> None:
        if self.calm.loaded and event.size.width:
            self.update_from(self.calm.snapshot)

    def show_key(self, list_name: str, key: object) -> bool:
        """左の1件を右の概要に出す。見つからなければ概要を空にする。"""
        snapshot = self.calm.snapshot
        if list_name in ("dash-asks", "dash-tasks"):
            q = self._queue.get(key)
            if q is None:
                self.current = None
                self.overview.show_nothing()
                return False
            if q.ask is not None:
                self.overview.show_ask(snapshot, q.ask)
            else:
                self.overview.show_task(snapshot, q)
        else:
            act = snapshot.activities.get(key) if isinstance(key, int) else None
            if act is None:
                self.current = None
                self.overview.show_nothing()
                return False
            self.overview.show_activity(snapshot, act)
        self.current = (list_name, key)
        for name in LISTS:
            if name == list_name:
                self.rows(name).select_key(key, notify=False)
        return True

    def jump(self, list_name: str, key: object) -> None:
        """Enter・ダブルクリック: askはAsksタブで答える欄を、それ以外はListタブの詳しい欄を開く。"""
        if list_name in ("dash-asks", "dash-tasks"):
            q = self._queue.get(key)
            if q is None:
                return
            if q.ask is not None:
                self.calm.open_ask(int(q.ask["id_raw"]))
            elif q.activity is not None:
                self.calm.open_in_list(q.activity["id"])
        elif isinstance(key, int):
            self.calm.open_in_list(key)

    def on_row_list_selected(self, event: RowList.Selected) -> None:
        if event.rows.id in LISTS:
            event.stop()
            self.show_key(event.rows.id or "", event.key)

    def on_row_list_activated(self, event: RowList.Activated) -> None:
        event.stop()
        if event.rows.id in LISTS:
            self.show_key(event.rows.id or "", event.key)
            self.jump(event.rows.id or "", event.key)
        elif event.rows.id == "dash-orchs" and isinstance(event.key, int):
            self.calm.show_in_graph(event.key)

    def current_list(self) -> str | None:
        """いま手元にある左の欄（フォーカスのある欄、無ければ最後に選んだ欄）。"""
        focused = self.app.focused
        if isinstance(focused, RowList) and focused.id in LISTS:
            return focused.id
        return self.current[0] if self.current else None

    def toggle_old_tasks(self) -> bool:
        """Your tasks の古いものを開く・畳む。畳むものが無ければ何もせず False。"""
        if not self._old_tasks:
            return False
        self.show_old_tasks = not self.show_old_tasks
        if not self.show_old_tasks and self.current is not None and self.current[0] == "dash-tasks":
            q = self._queue.get(self.current[1])
            if q is not None and q not in self.calm.snapshot.split_tasks()[0]:
                self.current = None  # 開いた中のものを選んだまま畳んだ
        self.update_from(self.calm.snapshot)
        return True

    def on_row_list_cell_clicked(self, event: RowList.CellClicked) -> None:
        if event.target == TASKS_FOLD:
            event.stop()
            self.toggle_old_tasks()
            return
        if event.rows.id != "dash-orchs" or not isinstance(event.target, int):
            return
        event.stop()
        self.calm.show_in_graph(event.target)

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        widget = event.widget
        if isinstance(widget, RowList) and widget.id in LISTS and widget.selected_key is not None:
            if self.current is None or self.current[0] != widget.id:
                self.show_key(widget.id or "", widget.selected_key)

    def focus_main(self) -> None:
        name = self.current[0] if self.current else "dash-asks"
        self.rows(name).focus()
