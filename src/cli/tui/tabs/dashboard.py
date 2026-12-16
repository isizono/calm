"""Dashboard: ひと目で見る画面。

左: Asks（あなたの答え待ち）・Your tasks（あなたの作業待ちの条件）・Standalone（どの統合にも
入っていない、最近触った作業と、その後ろのセッション）。右: 選んだものの概要。下: 統合ごとの鎖。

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
from src.cli.core.workview import harness_label
from src.cli.tui import palette
from src.cli.tui.widgets.overview import Overview
from src.cli.tui.widgets.rows import Row, RowList

if TYPE_CHECKING:
    from src.cli.tui.app import CalmApp

ORCH_TITLE_WIDTH = 24
LISTS = ("dash-asks", "dash-tasks", "dash-standalone")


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


def standalone_row(act: dict, width: int) -> Row:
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
    segments = [(node_glyph(act) + " ", node_style(act)), (title + " " * max(room - text_width(title), 0), "normal")]
    segments.extend(badges)
    segments.append(("  " + age, "dim"))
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
        recent, more = snapshot.standalone_recent()
        self.rows("dash-asks").border_title = f"Asks · {len(asks)}"
        self.rows("dash-asks").set_rows([queue_row(q, width) for q in asks])
        self.rows("dash-tasks").border_title = f"Your tasks · {len(tasks)}"
        self.rows("dash-tasks").set_rows([queue_row(q, width) for q in tasks])
        standalone = self.rows("dash-standalone")
        standalone.border_title = f"Standalone · {len(recent) + more} in {STANDALONE_HOURS}h"
        rows = [standalone_row(a, width) for a in recent]
        if more:
            rows.append(Row([(f"  +{more} more in the List tab", "faint")]))
        standalone.set_rows(rows)
        orchs = snapshot.orchs()
        self.rows("dash-orchs").border_title = f"Orchestrations · {len(orchs)}"
        self.rows("dash-orchs").set_rows([orch_row(snapshot, o) for o in orchs])
        if self.current is None:
            queue = asks or tasks
            first = queue[0] if queue else None
            if first is not None:
                self.show_key("dash-asks" if first.kind == "ask" else "dash-tasks", first.key)
            elif recent:
                self.show_key("dash-standalone", recent[0]["id"])
            else:
                self.overview.show_nothing()
        else:
            self.show_key(*self.current)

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
