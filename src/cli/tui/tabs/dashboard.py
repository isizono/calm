"""Dashboard: ひと目で見る画面。

左: Asks（あなたの答え待ち）・Your tasks（あなたの作業待ちの条件）・Standalone（どの統合にも
入っていない、最近触った作業と、その後ろのセッション）。右: 選んだものの概要。下: 統合ごとの鎖。

統合を使っていないとき（統合も条件の付いたgoalも無い）は、Your tasks と統合の鎖を出さず、
Standalone の代わりに Work（閉じていない作業を、作業中を先に最後に触ったのが新しい順）を広く出す。
しばらく（14日）触られていない作業は最後の1行に畳み、O かその行のEnter・ダブルクリックで開く。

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
    node_glyph,
    node_style,
)
from src.cli.core.text import age_text, text_width, truncate
from src.cli.core.work import STALE_DAYS, fold_text
from src.cli.core.workview import harness_label
from src.cli.tui import palette
from src.cli.tui.widgets.overview import Overview
from src.cli.tui.widgets.rows import Row, RowList

if TYPE_CHECKING:
    from src.cli.tui.app import CalmApp

ORCH_TITLE_WIDTH = 24
LISTS = ("dash-asks", "dash-tasks", "dash-standalone")
# 畳んだ行の鍵（作業のidは数）
FOLD = "fold"
# 統合を使っていないときの Asks の欄の高さ（枠を含む）の上限
PLAIN_ASKS_MAX = 12


def _where(q: QueueItem) -> str:
    for node in q.path:
        if node.get("is_orch"):
            return str(node.get("title") or "")
    return ""


def queue_row(q: QueueItem, width: int) -> Row:
    age = age_text(q.age).replace(" ago", "")
    where = truncate(_where(q) if q.kind == "ask" else str((q.activity or {}).get("title") or ""), 18)
    room = max(width - 3 - text_width(age) - (20 if where else 0) - 2, 8)
    title = truncate(q.title, room)
    segments = [(glyphs.KIND_GLYPHS["ask"] + " ", YOU), (title + " " * max(room - text_width(title), 0), "normal")]
    if where:
        segments.append(("  " + where + " " * max(18 - text_width(where), 0), "faint"))
    segments.append(("  " + age, "dim"))
    return Row(segments, key=q.key)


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
    title = truncate(str(act.get("title") or ""), room)
    segments = [(node_glyph(act) + " ", node_style(act)), (title + " " * max(room - text_width(title), 0), "faint" if faded else "normal")]
    segments.extend(badges)
    segments.append(("  " + age, "faint" if faded else "dim"))
    return Row(segments, key=act["id"])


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
        # しばらく触られていない作業を畳んだ行の下に開いているか
        self.show_stale = False
        self._folded = 0

    def compose(self) -> ComposeResult:
        with Horizontal(id="dash-main"):
            with Vertical(id="dash-left"):
                yield RowList(id="dash-asks", classes="panel -you", empty="Nothing waits for your answer")
                yield RowList(id="dash-tasks", classes="panel -you", empty="No task waits for you")
                yield RowList(id="dash-standalone", classes="panel", empty=f"No standalone work touched in the last {STANDALONE_HOURS}h")
            yield Overview(id="dash-overview", classes="panel", empty="Select an ask, a task or a work on the left")
        yield RowList(id="dash-orchs", classes="panel", empty="No open orchestration")

    def on_mount(self) -> None:
        self.query_one("#dash-asks").border_title = "Asks"
        self.query_one("#dash-tasks").border_title = "Your tasks"
        self.query_one("#dash-standalone").border_title = "Standalone"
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
        tasks = snapshot.your_tasks()
        self._queue = {q.key: q for q in asks + tasks}
        self.plain = not snapshot.integrated
        self.rows("dash-asks").border_title = f"Asks · {len(asks)}"
        self.rows("dash-asks").set_rows([queue_row(q, width) for q in asks])
        self.rows("dash-tasks").border_title = f"Your tasks · {len(tasks)}"
        self.rows("dash-tasks").set_rows([queue_row(q, width) for q in tasks])
        self._apply_shape(len(asks), len(tasks))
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
        standalone.border_title = f"Standalone · {len(recent) + more} in {STANDALONE_HOURS}h"
        standalone.empty = f"No standalone work touched in the last {STANDALONE_HOURS}h"
        rows = [standalone_row(a, width) for a in recent]
        if more:
            rows.append(Row([(f"  +{more} more in the List tab", "faint")]))
        standalone.set_rows(rows)
        return recent[0]["id"] if recent else None

    def _fill_work(self, snapshot: Snapshot, width: int) -> object | None:
        """統合を使っていないときの作業の欄: 最近の作業と、その下に畳んだ古い作業。"""
        recent, old = snapshot.open_work()
        self._folded = len(old)
        if not old:
            self.show_stale = False
        work = self.rows("dash-standalone")
        work.border_title = f"Work · {len(recent)} touched in {STALE_DAYS}d"
        work.empty = "No open work"
        count = len(recent) + (1 + (len(old) if self.show_stale else 0) if old else 0)
        if work.size.height and count > work.size.height:
            width -= work.scrollbar_size_vertical or 1  # 縦のスクロールバーの分だけ詰める
        rows = [standalone_row(a, width) for a in recent]
        if old:
            rows.append(Row([(" " + fold_text(len(old), self.show_stale), "dim")], key=FOLD))
            if self.show_stale:
                rows.extend(standalone_row(a, width, faded=True) for a in old)
        work.set_rows(rows)
        if recent:
            return recent[0]["id"]
        return FOLD if old else None

    def toggle_stale(self) -> None:
        """畳んだ古い作業を開く・畳む（O、畳んだ行のEnter・ダブルクリック）。"""
        if not self.plain or not self._folded:
            self.calm.notify_message(
                f"Nothing here is untouched for {STALE_DAYS}+ days" if self.plain else "Older work is folded in the List tab (O there)"
            )
            return
        self.show_stale = not self.show_stale
        work = self.rows("dash-standalone")
        if not self.show_stale and self.current is not None and self.current[0] == "dash-standalone":
            act = self.calm.snapshot.activities.get(self.current[1]) if isinstance(self.current[1], int) else None
            if act is not None and self.calm.snapshot.stale(act):
                self.current = ("dash-standalone", FOLD)
        self.update_from(self.calm.snapshot)
        work.focus()
        if self.show_stale:
            self.show_key("dash-standalone", FOLD)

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
        elif key == FOLD:
            self.overview.show_lines("fold", FOLD, None, self._fold_lines())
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

    def _fold_lines(self) -> list[list[tuple[str, str]]]:
        n = self._folded
        return [
            [(f"{n} open work untouched for {STALE_DAYS}+ days", "heading")],
            [("", "")],
            [("Nobody has touched them for a while. They stay open, folded here so the recent work comes first.", "normal")],
            [("", "")],
            [("Enter or O", "key"), (" hide them" if self.show_stale else " list them here", "dim")],
            [("4 List", "key"), (" folds them the same way", "dim")],
        ]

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
        elif key == FOLD:
            self.toggle_stale()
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

    def on_row_list_cell_clicked(self, event: RowList.CellClicked) -> None:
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
