"""概要の欄。Dashboardの右と、グラフの点の横に出す。

askなら問いと背景をMarkdownで、人の作業ならその条件を、作業なら止まり方・ゴールの条件（書いてあるときだけ）・
セッション・最後の記録を出し、下に押せるボタンを並べる（押すと Overview.Action が上へ届く。何をするかはアプリが決める）。
"""
from __future__ import annotations

from collections.abc import Callable

from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import Button, Markdown, Static

from src.cli.core.model import (
    QueueItem,
    Snapshot,
    display_title,
    node_glyph,
    node_style,
    stop_label,
)
from src.cli.core.text import (
    Line,
    age_text,
    local_time,
    plain_title,
    truncate,
    wrap_segments,
)
from src.cli.core.work import STATUS_LABELS
from src.cli.core.workview import checklist_lines, session_line
from src.cli.tui import palette

ACT_ANSWER = "answer"
ACT_OPEN = "open"
ACT_RENAME = "rename"
ACT_MESSAGE = "message"
ACT_STATUS = "status"
ACT_GRAPH = "graph"
ACTION_LABELS = {
    ACT_ANSWER: "Answer",
    ACT_OPEN: "Open",
    ACT_RENAME: "Rename",
    ACT_MESSAGE: "Message",
    ACT_STATUS: "Status",
    ACT_GRAPH: "Graph",
}


def crumb_line(snapshot: Snapshot, activity_id: int | None) -> Line:
    """統合からその作業までの道。統合を使っていないときは、統合に触れる言葉を出さない（空）。"""
    if not snapshot.integrated:
        return []
    if activity_id is None:
        return [("Not in any orchestration", "dim")]
    path = snapshot.path_of(activity_id)
    parts: Line = []
    for n, node in enumerate(path[:-1]):
        if n:
            parts.append((" › ", "faint"))
        parts.append((truncate(plain_title(node.get("title")), 24), "orch" if node.get("is_orch") else "dim"))
    if not parts:
        return [("Other work", "dim")]
    return parts


def activity_body(snapshot: Snapshot, act: dict, width: int) -> list[Line]:
    out: list[Line] = []
    crumb = crumb_line(snapshot, act["id"])
    if crumb:
        out.append(crumb)
    out.extend(wrap_segments([(display_title(act), "heading")], width, (node_glyph(act) + " ", node_style(act))))
    status = STATUS_LABELS.get(str(act.get("status") or ""), str(act.get("status") or ""))
    touched = age_text(act.get("last_touch_at"))
    out.append([(f" {stop_label(act)} ", f"pill_{node_style(act)}" if node_style(act) in ("you", "run", "bad") else "pill_dim"), (f"  {status}", "dim"), (f" · touched {touched}" if touched else "", "dim")])
    reason = str((act.get("stop") or {}).get("reason") or "")
    if reason and act.get("status") != "completed":
        out.append([("", "")])
        out.extend(wrap_segments([(reason, "normal")], width, ("Why  ", "dim"), ("     ", "dim")))
    conditions = checklist_lines(act.get("goal"), width)
    if conditions:
        out.append([("", "")])
        out.append([("Conditions", "heading")])
        out.extend(conditions)
    sessions = act.get("sessions") or []
    out.append([("", "")])
    if sessions:
        out.append([("Sessions", "heading"), (f"  {len(sessions)}", "dim")])
        out.extend(session_line(s, "") for s in sessions)
    else:
        out.append([("Sessions", "heading"), ("  none on this work in the last day", "dim")])
    last = act.get("last_log") or {}
    if last.get("title"):
        out.append([("", "")])
        out.append([("Last log", "heading"), (f"  {local_time(last.get('created_at'))}", "dim")])
        out.extend(wrap_segments([(str(last["title"]), "normal")], width))
    description = str(act.get("description") or "").strip()
    if description:
        out.append([("", "")])
        out.append([("Description", "heading")])
        for line in description.splitlines()[:6]:
            out.extend(wrap_segments([(line, "dim")], width))
    return out


class Overview(Vertical):
    DEFAULT_CSS = """
    Overview {
        height: 1fr;
    }
    Overview #ov-scroll {
        height: 1fr;
        overflow-x: hidden;
    }
    Overview #ov-md {
        margin: 0;
        padding: 0;
        background: transparent;
    }
    Overview #ov-md MarkdownBlock {
        margin: 0 0 1 0;
    }
    Overview #ov-actions {
        height: 1;
        margin: 1 0 0 0;
    }
    Overview #ov-actions Button {
        margin: 0 1 0 0;
    }
    """

    class Action(Message):
        """ボタンを押した。kindは ask・task・activity・goal、refはそのid（taskはQueueItemのkey）。"""

        def __init__(self, overview: Overview, action: str, kind: str, ref: object, activity_id: int | None) -> None:
            super().__init__()
            self.overview = overview
            self.action = action
            self.kind = kind
            self.ref = ref
            self.activity_id = activity_id

        @property
        def control(self) -> Overview:
            return self.overview

    def __init__(self, *, empty: str = "", id: str | None = None, classes: str | None = None) -> None:
        super().__init__(id=id, classes=classes)
        self.empty = empty or "Select something on the left"
        self.kind: str | None = None
        self.ref: object = None
        self.activity_id: int | None = None
        self._buttons: list[str] = []
        self._markdown = ""
        # つないだサーバーに無い操作（前の版のサーバーでの題の付け直し・一言）はボタンを出さない
        self.hidden_actions: frozenset[str] = frozenset()
        # 幅で折り返しの変わる中身を、幅が決まった・変わったときに描き直すための最後の呼び出し
        self._redraw: Callable[[], None] | None = None
        self._drawn_width = 0

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="ov-scroll"):
            yield Static(id="ov-head")
            yield Markdown(id="ov-md")
            yield Static(id="ov-body")
        yield Horizontal(id="ov-actions")

    def on_mount(self) -> None:
        self.show_nothing()

    @property
    def width(self) -> int:
        return max(self.size.width - 2, 30)

    def on_resize(self, event: events.Resize) -> None:
        # 隠れていた欄を開いた直後は幅0で描いてしまうので、幅が決まったら描き直す
        if self._redraw is not None and self.width != self._drawn_width:
            self._redraw()

    def _set(self, head: list[Line], markdown: str, body: list[Line], buttons: list[str]) -> None:
        self.query_one("#ov-head", Static).update(palette.lines(head) if head else "")
        md = self.query_one("#ov-md", Markdown)
        md.display = bool(markdown.strip())
        if markdown != self._markdown:
            self._markdown = markdown
            md.update(markdown).call_next(md)
        self.query_one("#ov-body", Static).update(palette.lines(body) if body else "")
        buttons = [b for b in buttons if b not in self.hidden_actions]
        if buttons != self._buttons:
            self._buttons = buttons
            bar = self.query_one("#ov-actions", Horizontal)
            bar.remove_children()
            for n, name in enumerate(buttons):
                bar.mount(Button(ACTION_LABELS[name], name=name, compact=True, variant="primary" if n == 0 else "default"))
        self.query_one("#ov-actions").display = bool(buttons)

    def show_nothing(self) -> None:
        self._redraw = None
        self.kind = self.ref = self.activity_id = None
        self._set([[(self.empty, "dim")]], "", [], [])

    def show_ask(self, snapshot: Snapshot, ask: dict) -> None:
        self._redraw = None
        self.kind, self.ref = "ask", int(ask["id_raw"])
        self.activity_id = snapshot.ask_activity(ask)
        crumb = crumb_line(snapshot, self.activity_id) if self.activity_id is not None else [("Not tied to any work", "dim")]
        head: list[Line] = [crumb] if crumb else []
        head.append([(" Your answer ", "pill_you"), (f"  #{ask.get('id_raw')} · asked {age_text(ask.get('first_seen_at'))}", "dim")])
        head.append([("", "")])
        markdown = str(ask.get("question") or "")
        choices = ask.get("choices") or []
        if choices:
            markdown += "\n\n" + "\n".join(f"- {c}" + (" ★" if c == ask.get("recommended") else "") for c in choices)
        context = str(ask.get("context") or "").strip()
        if context:
            markdown += "\n\n---\n\n" + context
        body: list[Line] = []
        if self.activity_id is not None:
            act = snapshot.activities.get(self.activity_id) or {}
            body.append([("Blocks  ", "dim"), (display_title(act, mark=True), "normal")])
        buttons = [ACT_ANSWER] + ([ACT_OPEN, ACT_MESSAGE] if self.activity_id is not None else [])
        self._set(head, markdown, body, buttons)

    def show_task(self, snapshot: Snapshot, q: QueueItem) -> None:
        self._redraw, self._drawn_width = (lambda: self.show_task(snapshot, q)), self.width
        act = q.activity or {}
        self.kind, self.ref = "task", q.key
        self.activity_id = act.get("id")
        crumb = crumb_line(snapshot, self.activity_id)
        head: list[Line] = [crumb] if crumb else []
        head.append([(" Your task ", "pill_you"), (f"  since {age_text(q.age)}" if q.age else "", "dim")])
        head.append([("", "")])
        head.extend(wrap_segments([(q.title, "heading")], self.width))
        body: list[Line] = [[("", "")], [("For  ", "dim"), (display_title(act, mark=True), "normal")]]
        description = str(act.get("description") or "").strip()
        if description:
            body.append([("", "")])
            for line in description.splitlines()[:6]:
                body.extend(wrap_segments([(line, "dim")], self.width))
        self._set(head, "", body, [ACT_OPEN, ACT_RENAME, ACT_MESSAGE])

    def show_activity(self, snapshot: Snapshot, act: dict, *, buttons: list[str] | None = None) -> None:
        self._redraw = lambda: self.show_activity(snapshot, act, buttons=buttons)
        self._drawn_width = self.width
        self.kind, self.ref = "activity", act["id"]
        self.activity_id = act["id"]
        self._set([], "", activity_body(snapshot, act, self.width), buttons if buttons is not None else [ACT_OPEN, ACT_RENAME, ACT_MESSAGE])

    def show_lines(self, kind: str, ref: object, activity_id: int | None, lines: list[Line], buttons: list[str] | None = None) -> None:
        self._redraw = None
        self.kind, self.ref, self.activity_id = kind, ref, activity_id
        self._set([], "", lines, buttons or [])

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        name = event.button.name or ""
        if name and self.kind is not None:
            self.post_message(self.Action(self, name, self.kind, self.ref, self.activity_id))
