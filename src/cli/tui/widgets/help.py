"""h か ? で開くヘルプ。上に記号の意味（2列）、下にタブごとの主なキー。Esc・q・h・? で閉じる。"""
from __future__ import annotations

from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

from src.cli.core.legend import (
    HELP_CLOSE,
    HELP_TITLE,
    KEY_GROUPS,
    Section,
    mark_sections,
)
from src.cli.core.text import Line, text_width, wrap_segments
from src.cli.tui import palette

# キーの欄の、タブの名前の幅
TAB_COLUMN = 12


def _width(segments: Line) -> int:
    return sum(text_width(palette.glyph(t)) for t, _ in segments)


def mark_lines(sections: list[Section], width: int) -> list[Line]:
    """見出しと「記号  意味」の行。記号の列は節の中で揃え、意味が長ければ意味の頭に揃えて折る。"""
    out: list[Line] = []
    for section in sections:
        if out:
            out.append([])
        out.append([(section.title, "heading")])
        column = max(_width(e.mark) for e in section.entries) + 2
        for entry in section.entries:
            lead: Line = [(" ", ""), *entry.mark, (" " * (column - _width(entry.mark)), "")]
            indent = 1 + column
            for n, line in enumerate(wrap_segments([(entry.meaning, "normal")], max(width - indent, 10))):
                out.append([*lead, *line] if n == 0 else [(" " * indent, ""), *line])
    return out


def key_lines(width: int) -> list[Line]:
    """タブごとに「キー 意味」を横に詰めて並べる。1組は途中で折らず、入らなければ次の行へ。"""
    out: list[Line] = [[("Keys", "heading")]]
    for tab, pairs in KEY_GROUPS:
        line: Line = [(" " + tab.ljust(TAB_COLUMN - 1), "dim")]
        used = TAB_COLUMN
        for key, meaning in pairs:
            chunk: Line = [(f" {key} ", "key"), (f" {meaning}  ", "keydesc")]
            size = _width(chunk)
            if used + size > width and used > TAB_COLUMN:
                out.append(line)
                line, used = [(" " * TAB_COLUMN, "")], TAB_COLUMN
            line.extend(chunk)
            used += size
        out.append(line)
    return out


class HelpScreen(ModalScreen[None]):
    DEFAULT_CSS = """
    HelpScreen {
        align: center middle;
        background: $background 60%;
    }
    HelpScreen > #help-frame {
        width: 116;
        max-width: 98%;
        height: auto;
        max-height: 98%;
        border: round $primary;
        border-title-color: $text;
        border-title-style: bold;
        border-subtitle-color: $text-muted;
        background: $surface;
        padding: 0 1;
    }
    HelpScreen #help-scroll {
        height: auto;
        max-height: 100%;
    }
    HelpScreen #help-columns {
        height: auto;
    }
    HelpScreen .help-marks {
        width: 1fr;
        height: auto;
    }
    HelpScreen #help-marks-left {
        padding: 0 2 0 0;
    }
    HelpScreen #help-keys {
        height: auto;
        margin: 1 0 0 0;
    }
    """

    BINDINGS = [
        Binding("escape,q,h,question_mark", "close", "Close", show=False),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(id="help-frame") as frame:
            frame.border_title = HELP_TITLE
            frame.border_subtitle = HELP_CLOSE
            with VerticalScroll(id="help-scroll"):
                with Horizontal(id="help-columns"):
                    yield Static(id="help-marks-left", classes="help-marks")
                    yield Static(id="help-marks-right", classes="help-marks")
                yield Static(id="help-keys")

    def on_mount(self) -> None:
        self.call_after_refresh(self._fill)

    def on_resize(self, event: events.Resize) -> None:
        self._fill()

    def _fill(self) -> None:
        sections = mark_sections()
        for name, part in (("#help-marks-left", sections[:2]), ("#help-marks-right", sections[2:])):
            box = self.query_one(name, Static)
            width = max(box.content_region.width, 30)
            box.update(palette.lines(mark_lines(part, width)))
        keys = self.query_one("#help-keys", Static)
        keys.update(palette.lines(key_lines(max(keys.content_region.width, 40))))

    def action_close(self) -> None:
        self.dismiss(None)


__all__ = ["HelpScreen"]
