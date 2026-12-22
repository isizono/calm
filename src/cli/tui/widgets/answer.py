"""答える欄。Asks・Graphのどちらのタブでも同じものを使う。

上から: 統合からの道 → 統合の子の鎖（◀ here）→ 問い（Markdown）→ 選択肢（★はおすすめ）→
背景（Markdown）→ 下書き → 送るボタンと状態。

送る相手は開いた時点のaskにidで留める。送り方の決まりは src.cli.core.answer にある。
"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Markdown, Static, TextArea

from src.cli.core import answer as flow_mod
from src.cli.core.answer import (
    ANSWER,
    ASK_KINDS,
    COUNTDOWN,
    DISMISS,
    KIND_LABELS,
    SATISFY,
    SENDING,
    WAIVE,
    WITHDRAW,
    AnswerFlow,
    Submit,
    Target,
    ask_target,
    can_start,
    condition_target,
)
from src.cli.core.glyphs import STAR
from src.cli.core.model import Snapshot, display_title
from src.cli.core.text import (
    ask_body_lines,
    plain_title,
    status_text,
    text_width,
    truncate,
)
from src.cli.tui import palette
from src.cli.tui.widgets.rows import Row, RowList

if TYPE_CHECKING:
    from src.cli.tui.app import CalmApp

class AnswerBox(TextArea):
    """下書きの欄。Enterは2回続けたときだけ送信に進む（1回目のEnterでは改行しない）。

    前のキーからpaste_gap秒より早く届いたEnterは、貼り付けや日本語入力の確定でまとめて
    届いたものとみなし、改行として扱う。
    """

    paste_gap = 0.012

    def __init__(self, pane: AnswerPane, **kwargs) -> None:
        super().__init__(soft_wrap=True, tab_behavior="focus", **kwargs)
        self.pane = pane
        self._last_key_at = 0.0

    async def _on_key(self, event: events.Key) -> None:
        now = time.monotonic()
        gap = now - self._last_key_at
        self._last_key_at = now
        flow = self.pane.flow
        if flow.mode == COUNTDOWN:
            # 送信待ちの間は、どのキーも取り消しにだけ使う（文字は入れない）
            event.stop()
            event.prevent_default()
            self.pane.cancel_send()
            return
        if flow.mode == SENDING:
            event.stop()
            event.prevent_default()
            return
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            result = flow.press_enter(self.text, now, pasted=gap < self.paste_gap)
            if result == flow_mod.NEWLINE:
                self.insert("\n")
            self.pane.update_status()
            return
        if event.key == "escape":
            event.stop()
            event.prevent_default()
            if not flow.drop_pending():
                self.pane.leave_box()
            self.pane.update_status()
            return
        if event.is_printable:
            flow.message = None
            if flow.typed():
                self.insert("\n")
        elif flow.drop_pending():
            # 1回目のEnterの後のBackspace等は、Enterを取り消すだけにする
            event.stop()
            event.prevent_default()
            self.pane.update_status()
            return
        await super()._on_key(event)
        self.pane.update_status()

    async def _on_paste(self, event: events.Paste) -> None:
        self.pane.flow.enter_pending = False
        if self.pane.flow.mode in (COUNTDOWN, SENDING):
            event.stop()
            event.prevent_default()
            return
        await super()._on_paste(event)


class AnswerPane(Vertical):
    DEFAULT_CSS = """
    AnswerPane {
        width: 1fr;
        height: 1fr;
        padding: 0 1;
    }
    AnswerPane #body {
        height: 1fr;
        overflow-x: hidden;
    }
    AnswerPane #chain {
        height: 1;
        margin: 0 0 1 0;
    }
    AnswerPane .label {
        height: 1;
        color: $text-muted;
        text-style: bold;
    }
    AnswerPane Markdown {
        margin: 0;
        padding: 0 1 0 0;
        background: transparent;
    }
    AnswerPane Markdown MarkdownBlock {
        margin: 0 0 1 0;
    }
    AnswerPane #context-label {
        margin: 1 0 0 0;
    }
    AnswerPane #context {
        color: $text-muted;
    }
    AnswerPane #choices {
        height: auto;
        margin: 1 0 0 0;
    }
    AnswerPane #choices Button {
        margin: 0 1 0 0;
    }
    /* 答えの選択肢は押せると分かる見た目にする（押すと下書きに入るだけで、送らない） */
    AnswerPane #choices Button.choice {
        background: $primary 30%;
        color: $text;
        text-style: bold;
        padding: 0 1;
    }
    AnswerPane #choices Button.choice:hover {
        background: $primary 60%;
    }
    AnswerPane #choices Button.choice:focus {
        background: $primary 60%;
        text-style: bold reverse;
    }
    AnswerPane #box {
        height: 6;
        border: round $border;
    }
    AnswerPane #box:focus {
        border: round $warning;
    }
    AnswerPane #actions {
        height: 1;
    }
    AnswerPane #actions Button {
        margin: 0 1 0 0;
    }
    AnswerPane #status {
        width: 1fr;
    }
    AnswerPane .hidden {
        display: none;
    }
    """

    def __init__(self, *, empty: str = "", id: str | None = None, classes: str | None = None) -> None:
        super().__init__(id=id, classes=classes)
        self.flow = AnswerFlow()
        self.ask: dict | None = None
        self.activity: dict | None = None
        self.condition: dict | None = None
        self.empty = empty or "Select on the left to answer here"
        self.snapshot: Snapshot | None = None
        self._choice_buttons: list[tuple[str, str, str]] = []

    @property
    def calm(self) -> CalmApp:
        return self.app  # type: ignore[return-value]

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="body"):
            yield Static(id="crumb")
            yield RowList(id="chain")
            yield Static(id="question-label", classes="label")
            yield Markdown(id="question")
            yield Horizontal(id="choices")
            yield Static("Context", id="context-label", classes="label")
            yield Markdown(id="context")
            yield Static(id="read")
        yield AnswerBox(self, id="box", placeholder="Write here (Enter twice to send · Esc within 2s cancels)", compact=True)
        with Horizontal(id="actions"):
            yield Button("Send", id="send", compact=True, variant="primary")
            yield Static(id="status")

    def on_mount(self) -> None:
        self.query_one("#chain", RowList).can_focus = False
        self._redraw()

    # ---- 開く ----

    @property
    def box(self) -> AnswerBox:
        return self.query_one("#box", AnswerBox)

    def show_ask(self, ask: dict, kind: str = ANSWER, snapshot: Snapshot | None = None) -> bool:
        """askを開いて留める。開けない（取り下げられない等）ときはFalse。"""
        refused = can_start(kind, ask)
        if refused:
            self.flow.set_message(refused, flow_mod.WARN)
            self.update_status()
            return False
        self._save_draft()
        self.ask = ask
        self.activity = None
        self.condition = None
        if snapshot is not None:
            self.snapshot = snapshot
        self._open(ask_target(ask, kind))
        return True

    def show_condition(self, activity: dict, condition: dict, kind: str = SATISFY, snapshot: Snapshot | None = None) -> None:
        self._save_draft()
        self.ask = None
        self.activity = activity
        self.condition = condition
        if snapshot is not None:
            self.snapshot = snapshot
        self._open(condition_target(condition, kind, activity.get("id")))

    def show_read(self, ask: dict) -> None:
        """閉じたaskを読むだけで出す（答える欄は使わない。答えた後なら d で見送れる）。"""
        self._save_draft()
        self.ask = ask
        self.activity = self.condition = None
        self.flow.clear()
        self._load_draft()
        self._redraw()

    def show_nothing(self) -> None:
        self._save_draft()
        self.ask = self.activity = self.condition = None
        self.flow.clear()
        self._load_draft()
        self._redraw()

    def _open(self, target: Target) -> None:
        self.flow.open(target)
        self._load_draft()
        self._redraw()

    def _load_draft(self) -> None:
        target = self.flow.target
        text = self.calm.drafts.get(target.draft_key) if target else ""
        box = self.box
        if box.text != text:
            box.load_text(text)
            box.move_cursor(box.document.end)
        box.disabled = target is None

    def _save_draft(self) -> None:
        target = self.flow.target
        if target is not None and self.is_mounted:
            self.calm.drafts.put(target.draft_key, self.box.text)

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        event.stop()
        self._save_draft()

    def start_kind(self, kind: str) -> None:
        """同じaskで、取り下げ・見送りの理由を書く入力に替える。"""
        if self.ask is None:
            self.flow.set_message("No ask is open", flow_mod.WARN)
            self.update_status()
            return
        if self.show_ask(self.ask, kind):
            self.focus_box()

    def focus_box(self) -> None:
        if self.flow.target is not None:
            self.box.focus()

    def leave_box(self) -> None:
        self.calm.focus_list(force=True)

    # ---- 読み直し ----

    def refresh_from(self, snapshot: Snapshot) -> None:
        """読み直したスナップショットで、留めたaskが閉じた・書き換わったかを確かめる。"""
        self.snapshot = snapshot
        target = self.flow.target
        if target is None:
            self._redraw()
            return
        if target.is_ask:
            if target.kind == DISMISS:
                self._redraw()
                return
            latest = snapshot.asks_by_id.get(target.ref)
            if latest is None and len(snapshot.asks) < int(snapshot.ask_counts.get("open") or 0):
                # 一覧に載る数を超えているだけかもしれない。閉じたとは言えないので触らない
                self._redraw()
                return
            fresh = self.flow.refresh(latest, has_draft=bool(self.box.text.strip()))
            if fresh is not None and latest is not None:
                old_key = target.draft_key
                self.ask = latest
                if fresh.draft_key != old_key:
                    self.calm.drafts.put(fresh.draft_key, self.box.text)
            elif latest is not None:
                self.ask = latest
        else:
            found = None
            for act in snapshot.activities.values():
                for c in ((act.get("goal") or {}).get("conditions") or []):
                    if c.get("id") == target.ref:
                        found = (act, c)
            if found is None or found[1].get("state") != "open":
                if self.flow.closed is None:
                    self.flow.closed = "This task was done or dropped elsewhere"
                    if self.flow.mode == COUNTDOWN:
                        self.flow.mode = flow_mod.EDIT
                        self.flow.deadline = None
                    self.flow.set_message(f"{self.flow.closed}. Cannot send; the draft is kept", flow_mod.WARN)
            else:
                self.activity, self.condition = found
        self._redraw()

    # ---- 送る ----

    def tick(self, now: float) -> None:
        if self.flow.mode != COUNTDOWN:
            return
        submit = self.flow.tick(now)
        if submit is not None:
            self.calm.send(self, submit)
        self.update_status()

    def cancel_send(self) -> bool:
        cancelled = self.flow.cancel()
        self.update_status()
        return cancelled

    def request_send(self) -> None:
        """送るボタン: Enter 2回と同じく、2秒の取り消し待ちに入る。"""
        now = time.monotonic()
        text = self.box.text
        self.flow.enter_pending = True
        self.flow.press_enter(text, now)
        self.update_status()

    def on_sent(self, submit: Submit, result: dict) -> None:
        self.calm.drafts.put(submit.target.draft_key, "")
        self.flow.on_ok(result)
        self.ask = self.activity = self.condition = None
        self._load_draft()
        self._redraw()

    def on_send_failed(self, message: str, status: int | None) -> None:
        self.flow.on_error(message, status)
        self.update_status()

    def on_key(self, event: events.Key) -> None:
        # 送るボタン等にいるときも、送信待ちは Esc・Space で取り消せる
        if self.flow.mode == COUNTDOWN and event.key in ("escape", "space"):
            event.stop()
            self.cancel_send()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        button_id = event.button.id or event.button.name or ""
        if button_id == "send":
            self.request_send()
            return
        if button_id.startswith("choice-") and self.ask is not None:
            choices = self.ask.get("choices") or []
            n = int(button_id.split("-", 1)[1])
            if n < len(choices) and self.flow.target is not None and self.flow.target.kind == ANSWER:
                # 選択肢は下書きに入れるだけ。送るのはEnter 2回か送るボタン
                self.box.load_text(str(choices[n]))
                self.box.move_cursor(self.box.document.end)
                self.flow.set_message("Choice put in the draft. Add more if you like, then Enter twice to send")
                self.focus_box()
                self.update_status()
            return
        if button_id in ("cond-satisfied", "cond-waived") and self.activity is not None and self.condition is not None:
            kind = SATISFY if button_id == "cond-satisfied" else WAIVE
            text = self.box.text
            self.show_condition(self.activity, self.condition, kind)
            if text and not self.box.text:
                self.box.load_text(text)
            self.focus_box()

    def on_row_list_cell_clicked(self, event: RowList.CellClicked) -> None:
        event.stop()
        if isinstance(event.target, int):
            self.calm.open_activity(event.target)

    # ---- 描画 ----

    def _markdown(self, widget_id: str, text: str) -> None:
        md = self.query_one(f"#{widget_id}", Markdown)
        md.display = bool(text.strip())
        if getattr(md, "_calm_source", None) != text:
            md._calm_source = text  # type: ignore[attr-defined]
            md.update(text).call_next(md)

    def _redraw(self) -> None:
        if not self.is_mounted:
            return
        crumb = self.query_one("#crumb", Static)
        chain = self.query_one("#chain", RowList)
        label = self.query_one("#question-label", Static)
        context_label = self.query_one("#context-label", Static)
        read = self.query_one("#read", Static)
        choices = self.query_one("#choices", Horizontal)
        width = max(self.size.width - 4, 30)
        target = self.flow.target
        wanted: list[tuple[str, str, str]] = []
        if target is not None and self.ask is not None and target.kind == ANSWER:
            for n, choice in enumerate(self.ask.get("choices") or []):
                star = f" {STAR}" if self.ask.get("recommended") == choice else ""
                wanted.append((f"choice-{n}", palette.glyph(f"{choice}{star}"), "default"))
        elif target is not None and self.ask is None:
            wanted.append(("cond-satisfied", "Done", "primary" if target.kind == SATISFY else "default"))
            wanted.append(("cond-waived", "Not needed", "primary" if target.kind == WAIVE else "default"))
        if wanted != self._choice_buttons:
            # 選択肢が変わったときだけ並べ直す（名前で見分けるのでidは付けない）
            self._choice_buttons = wanted
            choices.remove_children()
            for name, text, variant in wanted:
                classes = "choice" if name.startswith("choice-") else ""
                choices.mount(Button(text, name=name, compact=True, variant=variant, classes=classes))  # type: ignore[arg-type]
        choices.display = bool(wanted)
        if target is None and self.ask is not None:
            self._render_read(self.ask, width)
            return
        if target is None:
            crumb.update(palette.text([(self.empty, "dim")]))
            chain.set_rows([])
            chain.display = False
            label.update("")
            context_label.display = False
            read.update("")
            self._markdown("question", "")
            self._markdown("context", "")
            self.box.disabled = True
            self.query_one("#send", Button).disabled = True
            self.update_status()
            return
        self.box.disabled = False
        read.update("")
        snapshot = self.snapshot or self.calm.snapshot
        activity_id = target.activity_id
        path = snapshot.ask_path(self.ask) if self.ask is not None else (snapshot.path_of(activity_id) if activity_id else [])
        crumb.update(self._crumb(path, width, snapshot.integrated))
        chain.set_rows(self._chain_rows(snapshot, path, activity_id))
        chain.display = bool(chain.rows)
        if self.ask is not None:
            head = KIND_LABELS[target.kind] if target.kind != ANSWER else "Question"
            pill = "pill_you" if target.kind == ANSWER else "pill_bad"
            label.update(palette.text([(f" {head} ", pill), (f"  #{self.ask.get('id_raw')}", "faint")]))
            self._markdown("question", str(self.ask.get("question") or ""))
            context = str(self.ask.get("context") or "")
            context_label.display = bool(context.strip())
            self._markdown("context", context)
        else:
            act = self.activity or {}
            label.update(palette.text([(" Your task ", "pill_you"), (f"  for {truncate(display_title(act, mark=True), 40)}", "faint")]))
            self._markdown("question", f"**{target.question}**")
            description = str(act.get("description") or "")
            context_label.display = bool(description.strip())
            self._markdown("context", description)
        self.query_one("#send", Button).disabled = False
        self.update_status()

    def _render_read(self, ask: dict, width: int) -> None:
        self.query_one("#crumb", Static).update(palette.text([(f"#{ask.get('id_raw')}  {status_text(ask)}", "dim")]))
        chain = self.query_one("#chain", RowList)
        chain.set_rows([])
        chain.display = False
        self.query_one("#question-label", Static).update("")
        self.query_one("#context-label", Static).display = False
        self._markdown("question", "")
        self._markdown("context", "")
        lines = ask_body_lines(ask, width)
        hint = "d to dismiss (needs a reason)" if can_start(DISMISS, ask) is None else ""
        if hint:
            lines.extend([[("", "")], [(hint, "dim")]])
        self.query_one("#read", Static).update(palette.lines(lines))
        self.box.disabled = True
        self.query_one("#send", Button).disabled = True
        self.update_status()

    def _crumb(self, path: list[dict], width: int, integrated: bool = True) -> Text:
        if not path:
            return palette.text([("Not in any orchestration" if integrated else "Not tied to any work", "dim")])
        parts: list[tuple[str, str]] = []
        for n, node in enumerate(path):
            if n:
                parts.append((" › ", "faint"))
            last = n == len(path) - 1
            title = truncate(plain_title(node.get("title")), 28)
            parts.append((title, "bold" if last else ("orch" if node.get("is_orch") else "dim")))
        return palette.text(parts)

    def _chain_rows(self, snapshot: Snapshot, path: list[dict], activity_id: int | None) -> list[Row]:
        orch_id = None
        for node in reversed(path):
            if node.get("is_orch") and node.get("id") != activity_id:
                orch_id = int(node["id"])
                break
        if orch_id is None:
            return []
        here = snapshot.child_toward(orch_id, activity_id) if activity_id is not None else None
        segments: list[tuple[str, str]] = []
        hits: list[tuple[int, int, object]] = []
        x = 0
        for cell in snapshot.chain(orch_id, here=here):
            width = text_width(palette.glyph(cell.text))
            if cell.activity_id is not None:
                hits.append((x, x + width, cell.activity_id))
            segments.append((cell.text, cell.style))
            x += width
        return [Row(segments, key=None, hits=hits)]

    def update_status(self) -> None:
        if not self.is_mounted:
            return
        status = self.query_one("#status", Static)
        flow = self.flow
        now = time.monotonic()
        if flow.mode == COUNTDOWN:
            left = flow.remaining(now)
            status.update(palette.text([(f" Sending in {left:.1f}s  Esc or Space to cancel", "warn")]))
            return
        if flow.mode == SENDING:
            status.update(palette.text([(" Sending…", "warn")]))
            return
        if flow.closed is not None:
            status.update(palette.text([(f" {flow.closed}. Cannot send", "warn")]))
            self.query_one("#send", Button).disabled = True
            return
        if flow.message is not None:
            text, level = flow.message
            status.update(palette.text([(" " + text, level)]))
            return
        if flow.enter_pending:
            status.update(palette.text([(" Enter again to send (typing makes it a newline)", "you")]))
            return
        if flow.target is not None:
            label = KIND_LABELS[flow.target.kind]
            status.update(palette.text([(f" {label}  Enter twice to send", "dim")]))
        else:
            status.update("")


__all__ = ["ASK_KINDS", "AnswerBox", "AnswerPane", "WITHDRAW"]
