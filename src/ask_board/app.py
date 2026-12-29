"""cursesでボードを描き、キーを状態機械（state.py）に渡し、頼まれた仕事（client.py）をする。"""
from __future__ import annotations

import curses
import os
import shlex
import subprocess
import tempfile
import time

from src.ask_board import render
from src.ask_board.client import (
    VIEW_LABELS,
    VIEW_OPEN,
    VIEW_TRIAGE,
    VIEWS,
    AskBoardError,
    AskClient,
    not_in_inbox,
)
from src.ask_board.state import (
    ANSWER,
    BROWSE,
    COUNTDOWN,
    ERROR,
    HELP,
    INPUT,
    INPUT_LABELS,
    SENDING,
    WARN,
    BoardState,
    Effect,
)

AUTO_RELOAD_SECONDS = 30.0
_TICK_MS = 200
_MAX_DRAFT_ROWS = 6

HELP_TEXT = """\
# askボードの使い方

## 見る
- ↑ ↓（j k）: askを選ぶ
- PgDn PgUp（Space b）: 本文を送る・戻す
- ← →（Tab h l）: 表示を切り替える（回答待ち → 振り分け待ち → 最近の全件）
- r: 読み直す（30秒ごとにも読み直す）
- 上の帯の「積み漏れ」: 人の答えを待っているのに、受け箱に積まれていないとサーバーが気づいた問いの数

## 答える
- a か Enter: 回答を書く（日本語入力もそのまま打てる）
- 1 2 3: その選択肢を下書きに入れる（続けて打てば書き足せる）
- e: 外部エディタ（$VISUAL か $EDITOR、無ければ vi）で書く
- 入力中: Enter を2回で送信。1回目のあとに続けて打つと改行になる
- 貼り付けた文の中の改行は、送信にならずそのまま改行になる
- 空行を入れたいときや長い文は e（Ctrl+E）のエディタで書く
- 入力中: Esc で一覧に戻る（下書きは残る）、Ctrl+U で全部消す、Ctrl+E でエディタ
- 送信は2秒待ってから。その間に Esc か Space を押すと取り消して下書きに戻る（日本語入力がオンでもこの2つは届く）

## 片付ける
- w: 回答待ちのaskを取り下げる（理由を書いて Enter2回）
- d: 回答済みで振り分け前のaskを見送りにする（理由を書いて Enter2回）
- 決定にする（promote）のはClaude側で行う。ボードからはしない

## 終わる
- q: 終了（送っていない下書きがあれば、もう一度 q）

何かキーを押すと戻る。
"""

_KEY_NAMES = {
    curses.KEY_UP: "UP",
    curses.KEY_DOWN: "DOWN",
    curses.KEY_LEFT: "LEFT",
    curses.KEY_RIGHT: "RIGHT",
    curses.KEY_PPAGE: "PGUP",
    curses.KEY_NPAGE: "PGDN",
    curses.KEY_HOME: "HOME",
    curses.KEY_END: "END",
    curses.KEY_BACKSPACE: "BACKSPACE",
    curses.KEY_DC: "BACKSPACE",
    curses.KEY_ENTER: "ENTER",
    curses.KEY_RESIZE: "RESIZE",
    curses.KEY_BTAB: "LEFT",
}
_CONTROL_NAMES = {
    "\n": "ENTER",
    "\r": "ENTER",
    "\x7f": "BACKSPACE",
    "\b": "BACKSPACE",
    "\x1b": "ESC",
    "\t": "TAB",
    "\x15": "CTRL_U",
    "\x05": "CTRL_E",
    "\x04": "CTRL_D",
}


def normalize_key(key: int | str) -> str | None:
    """curses.get_wch() の戻り値を state.py のキー名に揃える。扱わないキーはNone。"""
    if isinstance(key, int):
        return _KEY_NAMES.get(key)
    if key in _CONTROL_NAMES:
        return _CONTROL_NAMES[key]
    if len(key) == 1 and key.isprintable():
        return key
    return None


class Painter:
    """様式の名前を curses の属性に置き換えて描く。"""

    def __init__(self, screen: curses.window) -> None:
        self.screen = screen
        self.attrs: dict[str, int] = {
            render.NORMAL: curses.A_NORMAL,
            render.HEADING: curses.A_BOLD,
            render.BOLD: curses.A_BOLD,
            render.CODE: curses.A_NORMAL,
            render.DIM: curses.A_DIM,
            render.ACCENT: curses.A_BOLD,
            "selected": curses.A_REVERSE,
            "warn": curses.A_BOLD,
            "error": curses.A_BOLD,
        }
        if curses.has_colors():
            curses.start_color()
            try:
                curses.use_default_colors()
                background = -1
            except curses.error:
                background = curses.COLOR_BLACK
            pairs = {
                render.HEADING: curses.COLOR_CYAN,
                render.CODE: curses.COLOR_YELLOW,
                render.ACCENT: curses.COLOR_GREEN,
                "warn": curses.COLOR_YELLOW,
                "error": curses.COLOR_RED,
            }
            for number, (name, color) in enumerate(pairs.items(), start=1):
                curses.init_pair(number, color, background)
                self.attrs[name] = self.attrs[name] | curses.color_pair(number)

    def text(self, y: int, x: int, text: str, style: str = render.NORMAL, extra: int = 0) -> int:
        """幅に収まる分だけ描き、描いた表示幅を返す。"""
        height, width = self.screen.getmaxyx()
        if y < 0 or y >= height or x >= width:
            return 0
        room = width - x - (1 if y == height - 1 else 0)
        clipped = render.truncate(text, room, ellipsis="")
        try:
            self.screen.addstr(y, x, clipped, self.attrs.get(style, curses.A_NORMAL) | extra)
        except curses.error:
            pass
        return render.text_width(clipped)

    def line(self, y: int, x: int, line: render.Line, extra: int = 0) -> None:
        for text, style in line:
            x += self.text(y, x, text, style, extra)

    def fill(self, y: int, style: str = render.NORMAL, extra: int = 0) -> None:
        height, width = self.screen.getmaxyx()
        if 0 <= y < height:
            self.text(y, 0, " " * width, style, extra)


class BoardApp:
    def __init__(self, screen: curses.window, client: AskClient, view: str = VIEW_OPEN) -> None:
        self.screen = screen
        self.client = client
        self.state = BoardState(view=view)
        self.painter = Painter(screen)
        self.last_reload = 0.0
        self.cursor: tuple[int, int] | None = None
        self._draft_cursor: tuple[int, int] | None = None

    # ---- 仕事 ----

    def reload(self) -> None:
        self.last_reload = time.monotonic()
        shown = self.state.view
        try:
            result = self.client.list_asks(shown)
            self.state.set_asks(result.get("asks", []))
            self.state.not_in_inbox = not_in_inbox(result)
            if shown in (VIEW_OPEN, VIEW_TRIAGE):
                self.state.counts[shown] = int(result.get("total_count", 0))
        except AskBoardError as e:
            self.state.set_asks([])
            self.state.set_message(str(e), ERROR)
        for view in (VIEW_OPEN, VIEW_TRIAGE):
            if view == shown:
                continue
            try:
                self.state.counts[view] = self.client.count(view)
            except AskBoardError:
                self.state.counts[view] = None
        self.state.human_waiting = self.client.human_waiting

    def submit(self, effect: Effect) -> list[Effect]:
        self.draw()
        text = effect.text or ""
        ask_id = effect.ask_id
        assert ask_id is not None
        try:
            if effect.input_kind == ANSWER:
                result = self.client.answer(ask_id, text)
            elif effect.input_kind == "withdraw":
                result = self.client.withdraw(ask_id, text)
            else:
                result = self.client.dismiss(ask_id, text)
        except AskBoardError as e:
            self.state.on_submit_error(str(e))
            return []
        return self.state.on_submit_ok(result)

    def edit_external(self, effect: Effect) -> None:
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
        with tempfile.NamedTemporaryFile("w+", suffix=".md", encoding="utf-8", delete=False) as handle:
            handle.write(effect.text or "")
            path = handle.name
        try:
            curses.def_prog_mode()
            curses.endwin()
            try:
                completed = subprocess.run([*shlex.split(editor), path], check=False)
            except (OSError, ValueError) as e:
                self.state.set_message(f"エディタ（{editor}）を開けなかった: {e}。下書きは変えていない", ERROR)
                return
            finally:
                curses.reset_prog_mode()
                self.screen.refresh()
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
        finally:
            os.unlink(path)
        assert effect.input_kind is not None and effect.ask_id is not None
        if completed.returncode != 0:
            self.state.set_message(f"エディタが {completed.returncode} で終わった。下書きは変えていない", WARN)
            return
        self.state.apply_external_edit(effect.input_kind, effect.ask_id, text)

    def run_effects(self, effects: list[Effect]) -> bool:
        """頼まれた仕事をする。終了を頼まれたらFalse。"""
        queue = list(effects)
        while queue:
            effect = queue.pop(0)
            if effect.kind == "quit":
                return False
            if effect.kind == "reload":
                self.reload()
            elif effect.kind == "submit":
                queue.extend(self.submit(effect))
            elif effect.kind == "edit_external":
                self.edit_external(effect)
            # 待っている間に打たれたキーは、画面が変わった後の別のaskに効いてしまうので捨てる
            curses.flushinp()
        return True

    # ---- 描画 ----

    def draw(self) -> None:
        self.screen.erase()
        self.cursor = None
        height, width = self.screen.getmaxyx()
        if height < 8 or width < 30:
            self.painter.text(0, 0, "端末が小さすぎる（30桁×8行以上にして）", "warn")
            self.screen.refresh()
            return
        if self.state.mode == HELP:
            self._draw_help(height, width)
        else:
            self._draw_header(width)
            footer = self._footer_lines(width)
            list_rows = self._draw_list(1, height, width)
            body_top = 1 + list_rows
            self.painter.text(body_top, 0, "─" * width, render.DIM)
            self._draw_body(body_top + 1, height - len(footer) - 1, width)
            self._draw_footer(height - len(footer), footer)
        if self.cursor is not None:
            try:
                curses.curs_set(1)
                self.screen.move(*self.cursor)
            except curses.error:
                pass
        else:
            try:
                curses.curs_set(0)
            except curses.error:
                pass
        self.screen.refresh()

    def _draw_header(self, width: int) -> None:
        self.painter.fill(0, render.NORMAL, curses.A_REVERSE)
        x = self.painter.text(0, 0, " CALM ask board ", render.BOLD, curses.A_REVERSE)
        for view in VIEWS:
            label = VIEW_LABELS[view]
            if view in (VIEW_OPEN, VIEW_TRIAGE):
                label += f" {self.state.count_label(view)}"
            text = f"[{label}]" if view == self.state.view else f" {label} "
            style = render.BOLD if view == self.state.view else render.NORMAL
            x += self.painter.text(0, x, " " + text, style, curses.A_REVERSE)
        x += self.painter.text(0, x, f"  {self.state.human_label()}", render.BOLD, curses.A_REVERSE)
        missing = render.not_in_inbox_label(self.state.not_in_inbox)
        if missing and x + render.text_width(missing) + 2 <= width:
            x += self.painter.text(0, x, f"  {missing}", render.BOLD, curses.A_REVERSE)
        hint = " ?:ヘルプ q:終了 "
        hint_x = width - render.text_width(hint)
        if hint_x > x:
            self.painter.text(0, hint_x, hint, render.NORMAL, curses.A_REVERSE)

    def _draw_list(self, top: int, height: int, width: int) -> int:
        asks = self.state.asks
        rows = min(max(len(asks), 1), max(3, (height - 8) // 3))
        if not asks:
            empty = f"（{self.state.view_label()}のaskは無い）"
            self.painter.text(top, 1, empty, render.DIM)
            return rows
        first = min(max(self.state.index - rows // 2, 0), max(len(asks) - rows, 0))
        for row, ask in enumerate(asks[first : first + rows]):
            i = first + row
            selected = i == self.state.index
            mark = "✎" if self.state.has_draft(ask["id_raw"]) else " "
            text = render.list_row(
                ask,
                width - 1,
                selected=selected,
                mark=mark,
                show_status=self.state.view != VIEW_OPEN,
            )
            extra = curses.A_REVERSE if selected else 0
            if selected:
                self.painter.fill(top + row, render.NORMAL, extra)
            self.painter.text(top + row, 0, text, render.BOLD if selected else render.NORMAL, extra)
        if len(asks) > rows:
            more = f" {self.state.index + 1}/{len(asks)} "
            self.painter.text(top + rows - 1, width - render.text_width(more) - 1, more, render.DIM)
        return rows

    def _draw_body(self, top: int, bottom: int, width: int) -> None:
        ask = self.state.current
        rows = bottom - top
        self.state.page = max(rows, 1)
        if ask is None or rows <= 0:
            return
        lines = render.ask_body_lines(ask, width - 2)
        max_scroll = max(len(lines) - rows, 0)
        self.state.scroll = min(self.state.scroll, max_scroll)
        for offset, line in enumerate(lines[self.state.scroll : self.state.scroll + rows]):
            self.painter.line(top + offset, 1, line)
        if max_scroll:
            position = f" {self.state.scroll + rows if self.state.scroll < max_scroll else len(lines)}/{len(lines)}行 "
            self.painter.text(bottom - 1, width - render.text_width(position) - 1, position, render.DIM)

    def _footer_lines(self, width: int) -> list[render.Line]:
        state = self.state
        self._draft_cursor = None
        lines: list[render.Line] = []
        if state.mode in (INPUT, COUNTDOWN, SENDING):
            label = f"{INPUT_LABELS[state.input_kind]} #{state.input_ask_id}"
            if state.mode == COUNTDOWN:
                remaining = state.remaining(time.monotonic())
                lines.append([(f" {label} を {remaining:.1f} 秒後に送る。Esc か Space で取り消し ", "warn")])
            elif state.mode == SENDING:
                lines.append([(f" {label} を送っている… ", "warn")])
            elif state.enter_pending:
                lines.append([(f" {label}: もう一度 Enter で送信（続けて打つと改行）", "warn")])
            else:
                lines.append([(f" {label}: Enter2回で送信  Esc 戻る  Ctrl+E エディタ  Ctrl+U 全消し", render.DIM)])
            draft_lines: list[render.Line] = []
            paragraphs = (state.draft or "").split("\n")
            for paragraph in paragraphs:
                draft_lines.extend(
                    render.wrap_segments([(paragraph, render.NORMAL)], width - 2, ("│", render.DIM), ("│", render.DIM))
                )
            # 折り返しは行末の空白を落とすので、カーソル位置は落ちた空白の分を足して求める
            trailing_spaces = len(paragraphs[-1]) - len(paragraphs[-1].rstrip(" "))
            cursor_x = sum(render.text_width(t) for t, _ in draft_lines[-1]) + trailing_spaces
            if state.enter_pending:
                draft_lines[-1] = [*draft_lines[-1], ("⏎", "warn")]
            lines.extend(draft_lines[-_MAX_DRAFT_ROWS:])
            self._draft_cursor = (len(lines) - 1, cursor_x)
        if state.message:
            text, level = state.message
            style = {"warn": "warn", "error": "error"}.get(level, render.DIM)
            lines.extend(render.wrap_segments([(text, style)], width - 1)[:2])
        if state.mode == BROWSE:
            lines.append([(" ↑↓ 選ぶ  a/Enter 回答  1-3 選択肢  e エディタ  w 取り下げ  d 見送り  ←→ 表示  r 読み直し", render.DIM)])
        return lines

    def _draw_footer(self, top: int, lines: list[render.Line]) -> None:
        height, width = self.screen.getmaxyx()
        self.painter.text(top - 1, 0, "─" * width, render.DIM)
        for offset, line in enumerate(lines):
            self.painter.line(top + offset, 0, line)
        if self.state.mode == INPUT and self._draft_cursor is not None:
            row, x = self._draft_cursor
            self.cursor = (top + row, min(x, width - 1))

    def _draw_help(self, height: int, width: int) -> None:
        for offset, line in enumerate(render.render_markdown(HELP_TEXT, width - 2)[: height - 1]):
            self.painter.line(offset, 1, line)

    # ---- ループ ----

    def _read_keys(self) -> list[int | str]:
        """キーを1つ待ち（最大_TICK_MS）、続けて届いているキーもまとめて読む。"""
        try:
            first = self.screen.get_wch()
        except curses.error:
            return []
        batch: list[int | str] = [first]
        self.screen.nodelay(True)
        try:
            while True:
                try:
                    batch.append(self.screen.get_wch())
                except curses.error:
                    break
        finally:
            self.screen.timeout(_TICK_MS)
        return batch

    def run(self) -> None:
        self.screen.keypad(True)
        self.screen.timeout(_TICK_MS)
        self.reload()
        running = True
        while running:
            self.draw()
            batch = self._read_keys()
            now = time.monotonic()
            effects: list[Effect] = []
            # 一度にまとめて届いたキー（貼り付け・日本語入力の確定）は、Enterを送信の
            # 操作として扱わない
            pasted = len(batch) > 1
            for raw in batch:
                if self.state.mode == COUNTDOWN and raw != curses.KEY_RESIZE:
                    # 送信待ちは、名前の無いキーでも取り消す
                    effects.extend(self.state.handle_key(normalize_key(raw) or "OTHER", now))
                    continue
                key = normalize_key(raw)
                if key is not None:
                    effects.extend(self.state.handle_key(key, now, pasted=pasted))
            effects.extend(self.state.tick(time.monotonic()))
            if (
                not effects
                and self.state.mode == BROWSE
                and now - self.last_reload >= AUTO_RELOAD_SECONDS
            ):
                effects.append(Effect("reload"))
            running = self.run_effects(effects)


def run(client: AskClient, view: str = VIEW_OPEN) -> None:
    os.environ.setdefault("ESCDELAY", "25")

    def _main(screen: curses.window) -> None:
        BoardApp(screen, client, view).run()

    curses.wrapper(_main)
