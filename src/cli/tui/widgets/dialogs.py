"""手で題を付け直す・セッションへ一言送る・状態を変える、の小さな窓。

どれも送る前に中身を見せ、はっきり押したときだけ返す（Escはやめる）。
"""
from __future__ import annotations

from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Input,
    OptionList,
    RadioButton,
    RadioSet,
    Static,
    TextArea,
)
from textual.widgets.option_list import Option

from src.cli.core import glyphs
from src.cli.core.work import KIND_LABELS, KIND_ORDER
from src.cli.core.workview import harness_label, session_name
from src.cli.tui import palette

TITLE_MAX = 40  # サーバーの題の上限（title_validation.TITLE_MAX_LEN）と同じ


_DIALOG_CSS = """
{name} {{
    align: center middle;
    background: $background 60%;
}}
{name} > #frame {{
    width: 72;
    max-width: 95%;
    height: auto;
    max-height: 90%;
    border: round $primary;
    border-title-color: $text;
    border-title-style: bold;
    background: $surface;
    padding: 1 2;
}}
{name} .row {{
    height: auto;
    margin: 1 0 0 0;
}}
{name} .row Button {{
    margin: 0 1 0 0;
}}
{name} .muted {{
    color: $text-muted;
}}
"""


def session_label(session: dict) -> str:
    alive = "live" if session.get("alive") else "ended"
    return f"{harness_label(session.get('harness'))} · {session.get('host') or '?'} · {session_name(session)} · {alive}"


class RenameDialog(ModalScreen[str | None]):
    """題を付け直す。Saveで新しい題を返す（変えていなければNone）。"""

    DEFAULT_CSS = _DIALOG_CSS.format(name="RenameDialog")
    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]

    def __init__(self, activity_id: int, title: str) -> None:
        super().__init__()
        self.activity_id = activity_id
        self.old = title

    def compose(self) -> ComposeResult:
        with Vertical(id="frame") as frame:
            frame.border_title = f"Rename #{self.activity_id}"
            yield Static(palette.text([("Now  ", "dim"), (self.old, "normal")]))
            yield Input(value=self.old, id="title", max_length=TITLE_MAX)
            yield Static(id="count", classes="muted")
            with Horizontal(classes="row"):
                yield Button("Save", id="save", variant="primary", compact=True)
                yield Button("Cancel", id="cancel", compact=True)

    def on_mount(self) -> None:
        self._count()
        self.query_one("#title", Input).focus()

    def _count(self) -> None:
        value = self.query_one("#title", Input).value
        n = len(value.strip())
        style = "error" if n == 0 else "dim"
        self.query_one("#count", Static).update(palette.text([(f"{n}/{TITLE_MAX}  Enter to save · Esc to cancel", style)]))
        self.query_one("#save", Button).disabled = n == 0 or value.strip() == self.old

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        self._count()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._save()

    def _save(self) -> None:
        value = self.query_one("#title", Input).value.strip()
        if not value or value == self.old:
            return
        self.dismiss(value)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "save":
            self._save()
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class MessageDialog(ModalScreen[dict | None]):
    """作業のセッションへ一言送る。書く → 確かめる（宛先・機械・担い手・本文）→ Send。"""

    DEFAULT_CSS = _DIALOG_CSS.format(name="MessageDialog") + """
    MessageDialog #text {
        height: 6;
    }
    MessageDialog #review {
        height: auto;
        max-height: 14;
        border: round $border;
        padding: 0 1;
    }
    MessageDialog RadioSet {
        width: 100%;
        border: none;
        background: $surface;
    }
    """
    BINDINGS = [Binding("escape", "back", "Back", show=False)]

    def __init__(self, activity: dict, sessions: list[dict]) -> None:
        super().__init__()
        self.activity = activity
        self.sessions = list(sessions)
        self.choice = 0
        self.confirming = False

    def compose(self) -> ComposeResult:
        with Vertical(id="frame") as frame:
            frame.border_title = "Message a session"
            yield Static(palette.text([("Work  ", "dim"), (f"#{self.activity.get('id')} ", "dim"), (str(self.activity.get("title") or ""), "bold")]))
            with Vertical(id="compose"):
                if self.sessions:
                    yield Static(palette.text([("To", "dim")]), classes="row")
                    with RadioSet(id="sessions"):
                        for n, s in enumerate(self.sessions):
                            yield RadioButton(session_label(s), value=n == 0)
                else:
                    yield Static(
                        palette.text([("No session is on this work now. The message waits for the next one that picks it up.", "warn")]),
                        classes="row",
                    )
                yield Static(palette.text([("Message", "dim")]), classes="row")
                yield TextArea(id="text", soft_wrap=True, compact=True)
                with Horizontal(classes="row"):
                    yield Button("Review", id="review-btn", variant="primary", compact=True)
                    yield Button("Cancel", id="cancel", compact=True)
            with Vertical(id="confirm"):
                with VerticalScroll(id="review"):
                    yield Static(id="review-body")
                yield Static(id="note", classes="muted row")
                with Horizontal(classes="row"):
                    yield Button("Send", id="send", variant="primary", compact=True)
                    yield Button("Back", id="back", compact=True)

    def on_mount(self) -> None:
        self.query_one("#confirm").display = False
        self.query_one("#text", TextArea).focus()

    @property
    def target(self) -> dict | None:
        return self.sessions[self.choice] if self.sessions else None

    @property
    def text(self) -> str:
        return self.query_one("#text", TextArea).text.strip()

    def on_radio_set_changed(self, event: RadioSet.Changed) -> None:
        event.stop()
        self.choice = event.index

    def review(self) -> None:
        if not self.text:
            self.notify("Write a message first", severity="warning")
            return
        self.confirming = True
        target = self.target
        rows: list[list[tuple[str, str]]] = []
        if target is not None:
            harness = harness_label(target.get("harness"))
            rows.append([("Session  ", "dim"), (session_name(target), "bold"), (f"  ({target.get('short_id') or '?'})", "dim")])
            rows.append([("Machine  ", "dim"), (str(target.get("host") or "?"), "normal")])
            rows.append([("Harness  ", "dim"), (f" {harness} ", "codex" if harness == "Codex" else "claude_badge"), ("  live" if target.get("alive") else "  ended", "run" if target.get("alive") else "dim")])
        else:
            rows.append([("Session  ", "dim"), ("whichever picks up this work next", "normal")])
        rows.append([("Work     ", "dim"), (str(self.activity.get("title") or ""), "normal")])
        rows.append([("", "")])
        for line in self.text.splitlines() or [""]:
            rows.append([(line, "normal")])
        self.query_one("#review-body", Static).update(palette.lines(rows))
        if target is None:
            note = "Read by the next session that picks up this work."
        elif harness_label(target.get("harness")) == "Codex":
            note = "Codex reads it at its next check-in."
        else:
            note = "Delivered when this session next stops."
        self.query_one("#note", Static).update(note)
        self.query_one("#compose").display = False
        self.query_one("#confirm").display = True
        self.query_one("#send", Button).focus()

    def back(self) -> None:
        self.confirming = False
        self.query_one("#confirm").display = False
        self.query_one("#compose").display = True
        self.query_one("#text", TextArea).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        button = event.button.id
        if button == "review-btn":
            self.review()
        elif button == "send" and self.confirming:
            target = self.target
            self.dismiss(
                {
                    "text": self.text,
                    "session_id": (target or {}).get("session_id"),
                    "alias": (target or {}).get("alias"),
                }
            )
        elif button == "back":
            self.back()
        elif button == "cancel":
            self.dismiss(None)

    def on_key(self, event: events.Key) -> None:
        if event.key == "ctrl+s" and not self.confirming:
            event.stop()
            self.review()

    def action_back(self) -> None:
        if self.confirming:
            self.back()
        else:
            self.dismiss(None)


STATUS_CHOICES = (
    ("completed", "Complete"),
    ("snoozed", "Snooze"),
    ("shelved", "Shelve"),
    ("pending", "Pending"),
)


class StatusDialog(ModalScreen[tuple[str, str] | None]):
    """作業の状態を変える。理由は任意（完了・寝かせ・棚上げの理由として残る）。"""

    DEFAULT_CSS = _DIALOG_CSS.format(name="StatusDialog")
    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]

    def __init__(self, activity: dict) -> None:
        super().__init__()
        self.activity = activity

    def compose(self) -> ComposeResult:
        with Vertical(id="frame") as frame:
            frame.border_title = "Change status"
            yield Static(palette.text([(f"#{self.activity.get('id')} ", "dim"), (str(self.activity.get("title") or ""), "bold"), (f"  now {self.activity.get('status')}", "dim")]))
            yield Input(id="reason", placeholder="Reason (optional)", compact=True, classes="row")
            with Horizontal(classes="row"):
                for status, label in STATUS_CHOICES:
                    yield Button(label, id=f"st-{status}", compact=True, disabled=status == self.activity.get("status"))
                yield Button("Cancel", id="cancel", compact=True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        button = event.button.id or ""
        if button.startswith("st-"):
            self.dismiss((button[3:], self.query_one("#reason", Input).value.strip()))
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


# 記号の意味と、案内の帯に出さないキー。? か h で開く
HELP_KEYS: list[tuple[str, list[tuple[str, str]]]] = [
    ("Everywhere", [("1-4", "tabs"), ("/", "search"), ("R", "rename"), ("m", "message a session"), ("g", "show in graph"), ("r", "reload"), ("q", "quit")]),
    ("Dashboard", [("↑↓", "move"), ("Tab", "next panel"), ("Enter", "jump"), ("O", "older work")]),
    ("Graph", [("←→↑↓", "move"), ("v", "activities / goals"), ("Enter", "answer"), ("Esc", "close")]),
    ("Asks", [("←→", "open / triage / recent"), ("a", "answer"), ("[ ]", "previous / next"), ("w", "withdraw"), ("d", "dismiss"), ("e", "editor")]),
    ("List", [("←→", "stuck / running / all"), ("f", "filter"), ("Esc", "clear filter"), ("O", "older work"), ("o", "jump to what blocks it"), ("u", "jump to parent"), ("c", "done"), ("s S p", "snooze / shelve / pending"), ("U", "undo"), ("y n", "condition done / not needed"), ("P", "PR status"), ("z x", "show resting / done")]),
]


# 記号の見本に付ける色（一覧では誰の番かで色が決まるので、いちばんよく出る色で見せる）
_LEGEND_STYLES = {
    "ask": "holder_human", "human": "holder_human", "dep": "dim", "children": "dim", "external": "holder_external",
    "close": "accent", "judge": "accent", "stalled": "stalled", "unstarted": "quiet", "live": "live",
    "working": "live", "idle": "quiet", "resting": "quiet", "done": "done",
}


class HelpDialog(ModalScreen[None]):
    """記号の意味とキーの一覧。画面には出しっぱなしにせず、ここでだけ見せる。"""

    DEFAULT_CSS = _DIALOG_CSS.format(name="HelpDialog")
    BINDINGS = [
        Binding("escape", "close", "Close", show=False),
        Binding("question_mark", "close", "Close", show=False),
        Binding("h", "close", "Close", show=False),
        Binding("q", "close", "Close", show=False),
    ]

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="frame") as frame:
            frame.border_title = "Help"
            frame.border_subtitle = "Esc to close"
            yield Static(palette.text(self._segments()))

    def _segments(self) -> list[tuple[str, str]]:
        segments: list[tuple[str, str]] = [("Status\n", "heading")]
        seen: set[tuple[str, str]] = set()
        for kind in KIND_ORDER:
            glyph = glyphs.kind_glyph(kind)
            style = _LEGEND_STYLES.get(kind, "normal")
            if (glyph, style) in seen:
                # 同じ記号・同じ色のものは1行にまとめる
                continue
            same = [KIND_LABELS.get(k, k) for k in KIND_ORDER if glyphs.kind_glyph(k) == glyph and _LEGEND_STYLES.get(k, "normal") == style]
            seen.add((glyph, style))
            segments.append((f"  {glyph}  ", style))
            segments.append((" / ".join(same) + "\n", "normal"))
        for title, keys in HELP_KEYS:
            segments.append((f"\n{title}\n", "heading"))
            for key, label in keys:
                segments.append((f"  {key:<8}", "accent"))
                segments.append((f"{label}\n", "normal"))
        return segments

    def action_close(self) -> None:
        self.dismiss(None)


class FilterDialog(ModalScreen[tuple[str, str | None] | None]):
    """一覧の絞り込みを上下で選ぶ。Enterで決める、Escでやめる。"""

    DEFAULT_CSS = _DIALOG_CSS.format(name="FilterDialog") + """
FilterDialog OptionList {
    height: auto;
    max-height: 20;
    border: none;
    background: $surface;
    padding: 0;
}
"""
    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]

    def __init__(self, choices: list[tuple[str, str | None, str]]) -> None:
        super().__init__()
        self.choices = choices

    def compose(self) -> ComposeResult:
        with Vertical(id="frame") as frame:
            frame.border_title = "Filter"
            frame.border_subtitle = "↑↓ choose · Enter apply · Esc cancel"
            yield OptionList(*[Option(palette.glyph(label), id=str(n)) for n, (_, _, label) in enumerate(self.choices)])

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        field, value, _ = self.choices[int(event.option.id or 0)]
        self.dismiss((field, value))

    def action_cancel(self) -> None:
        self.dismiss(None)
