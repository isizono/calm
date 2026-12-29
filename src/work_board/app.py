"""cursesで作業ボードを描き、キーを状態機械（state.py）に渡し、頼まれた仕事（client.py）をする。

見た目は2025〜2026年のTUIに倣う:
- Crush（charmbracelet）: 枠で囲まず、選んだ行と注目している欄を左端の太い縦棒「▌」と紫で示す。
  文字は「ふつう・控えめ・ヒント」の段で色を分け、欄の見出しは「見出し ───」の罫で区切る。
  幅が120桁に満たなければ詰めた並べ方にする
- lazyagent: 一覧と詳細の2欄を Tab で行き来し、詳細に作業した場所・ブランチ・最近の記録を出す。
  直近の動きを小さな棒（スパークライン）で見せる。f で絞り、/ で探す
- agent-deck: 状態の記号を「● 動いている・◐ 人待ち・○ 何もしていない・✕ 異常」に揃え、
  人を待っている所だけを1キー（@）で出す
"""
from __future__ import annotations

import curses
import os
import subprocess
import sys
import time

from src.work_board import render
from src.work_board.client import BoardError, WorkClient, pr_state
from src.work_board.state import (
    BROWSE,
    ERROR,
    FOCUS_DETAIL,
    HELP,
    INPUT,
    INPUT_PROMPTS,
    KIND_ORDER,
    PICK,
    VIEW_LABELS,
    VIEW_TREE,
    VIEWS,
    WARN,
    BoardState,
    Effect,
)

AUTO_RELOAD_SECONDS = 30.0
RETRY_SECONDS = 3.0  # まだ一度も読めていないときは、これだけ待って読み直す
_TICK_MS = 200
_WIDE = 120  # これ以上の幅なら一覧と詳細を左右に並べる

HELP_TEXT = """\
# 作業ボードの使い方

止まっている作業を「誰の手で・何を待って・どれだけ前から」止まっているかで並べる。

## 見る
- ↑ ↓（j k）: 作業を選ぶ。PgUp PgDn で大きく動く
- Tab: 一覧と詳細を行き来する（詳細にいる間は ↑↓ で詳細を送る）
- Space b: 一覧にいたまま詳細を送る・戻す
- 1 2 3 か [ ]: 表示を切り替える（止まってる所 → ツリー → 全部）
- ツリーでは Enter か ← → で開く・畳む。他の表示では Enter でツリーのその場所へ
- o: 根っこ（この作業を止めている、いちばん奥の作業）へ飛ぶ
- u: 親へ飛ぶ
- r: 読み直す（30秒ごとにも読み直す）

## 絞る
- @: 人が持っている所だけ（もう一度で外す）
- f F: 止まり方で絞る（進む・戻る）
- H: 担い手で絞る（人 → 外部 → Claude → なし）
- d: ドメインで絞る
- /: 語で絞る（題名・理由・タグ・#番号）
- Esc: 絞り込みを全部外す
- z: 寝かせ・棚上げも出す / 隠す
- x: ツリーに完了した子も出す / 隠す

## 変える
- c: 完了にする（理由を書いて Enter）
- s: 寝かせる  S: 棚上げにする  p: 未着手に戻す
- U: いま変えたstatusを元に戻す（1回だけ）
- y: 人・外部が持っている条件を済みにする（どう済んだかを書く）
- n: その条件を不要にする（なぜ要らないかを書く）
  条件が2つ以上あるときは、詳細の番号 [1] [2] … を押して選ぶ
- g: 記録に出てくるPRの今の状態を gh で調べる
- A: askボードを開く（閉じると戻る）

## 記号
- ◐ 人が持っている  ◒ 外部が持っている  ↳ 他の作業待ち（根っこの色）
- ◆ Claudeが決める・片付ける番  ✕ 止まってる  ● 動いている  ○ 未着手  ◌ 寝かせ  ✓ 完了
- 右端の棒は直近7日の記録の数、その右は最後に動いてからの時間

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
    curses.KEY_BTAB: "BTAB",
}
_CONTROL_NAMES = {
    "\n": "ENTER",
    "\r": "ENTER",
    "\x7f": "BACKSPACE",
    "\b": "BACKSPACE",
    "\x1b": "ESC",
    "\t": "TAB",
    "\x15": "CTRL_U",
}

# 256色が使えるときの色（Crushの配色に寄せる: 紫の注目・控えめな灰・状態ごとの色）
_COLORS_256 = {
    render.HUMAN: 220,
    render.EXTERNAL: 177,
    render.CLAUDE: 75,
    render.QUIET: 245,
    render.LIVE: 78,
    render.STALLED: 203,
    render.DONE: 108,
    render.FOCUS: 99,
    render.HEADING: 147,
    render.ACCENT: 141,
    render.CODE: 222,
    render.DIM: 244,
    "warn": 220,
    "error": 203,
    "key": 141,
}
_COLORS_8 = {
    render.HUMAN: curses.COLOR_YELLOW,
    render.EXTERNAL: curses.COLOR_MAGENTA,
    render.CLAUDE: curses.COLOR_CYAN,
    render.LIVE: curses.COLOR_GREEN,
    render.STALLED: curses.COLOR_RED,
    render.DONE: curses.COLOR_GREEN,
    render.FOCUS: curses.COLOR_MAGENTA,
    render.HEADING: curses.COLOR_CYAN,
    render.ACCENT: curses.COLOR_MAGENTA,
    render.CODE: curses.COLOR_YELLOW,
    "warn": curses.COLOR_YELLOW,
    "error": curses.COLOR_RED,
    "key": curses.COLOR_MAGENTA,
}
_BOLD_STYLES = {render.HEADING, render.BOLD, render.FOCUS, render.HUMAN, render.STALLED, "warn", "error", "key"}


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
        self.attrs: dict[str, int] = {name: curses.A_NORMAL for name in _COLORS_256}
        self.attrs[render.NORMAL] = curses.A_NORMAL
        self.attrs[render.DIM] = curses.A_DIM
        self.attrs[render.QUIET] = curses.A_DIM
        self.attrs[render.DONE] = curses.A_DIM
        for name in _BOLD_STYLES:
            self.attrs[name] = curses.A_BOLD
        self.header = curses.A_REVERSE
        if not curses.has_colors():
            return
        curses.start_color()
        try:
            curses.use_default_colors()
            background = -1
        except curses.error:
            background = curses.COLOR_BLACK
        rich = getattr(curses, "COLORS", 8) >= 256
        table = _COLORS_256 if rich else _COLORS_8
        number = 0
        for name, color in table.items():
            number += 1
            try:
                curses.init_pair(number, color, background)
            except curses.error:
                continue
            base = curses.A_BOLD if name in _BOLD_STYLES else curses.A_NORMAL
            if rich and name in (render.DIM, render.QUIET):
                base = curses.A_NORMAL
            self.attrs[name] = base | curses.color_pair(number)
        try:
            number += 1
            curses.init_pair(number, 231 if rich else curses.COLOR_WHITE, 99 if rich else curses.COLOR_MAGENTA)
            self.header = curses.color_pair(number) | curses.A_BOLD
        except curses.error:
            pass

    def text(self, y: int, x: int, text: str, style: str = render.NORMAL, extra: int = 0, limit: int | None = None) -> int:
        """幅（と limit）に収まる分だけ描き、描いた表示幅を返す。"""
        height, width = self.screen.getmaxyx()
        if y < 0 or y >= height or x >= width:
            return 0
        room = width - x - (1 if y == height - 1 else 0)
        if limit is not None:
            room = min(room, limit - x)
        clipped = render.truncate(text, room, ellipsis="")
        try:
            self.screen.addstr(y, x, clipped, self.attrs.get(style, curses.A_NORMAL) | extra)
        except curses.error:
            pass
        return render.text_width(clipped)

    def line(self, y: int, x: int, line: render.Line, extra: int = 0, limit: int | None = None) -> None:
        for text, style in line:
            x += self.text(y, x, text, style, extra, limit)

    def bar(self, y: int, text_parts: list[tuple[str, int]]) -> None:
        """見出しの帯（背景つき）を描く。"""
        height, width = self.screen.getmaxyx()
        try:
            self.screen.addstr(y, 0, " " * (width - (1 if y == height - 1 else 0)), self.header)
        except curses.error:
            pass
        x = 0
        for text, attr in text_parts:
            clipped = render.truncate(text, max(width - x - 1, 0), ellipsis="")
            try:
                self.screen.addstr(y, x, clipped, attr)
            except curses.error:
                pass
            x += render.text_width(clipped)


class BoardApp:
    def __init__(
        self, screen: curses.window, client: WorkClient, view: str, include_resting: bool, url: str
    ) -> None:
        self.screen = screen
        self.client = client
        self.url = url
        self.state = BoardState(view=view, include_resting=include_resting)
        self.painter = Painter(screen)
        self.last_reload = 0.0
        self.load_error: str | None = None
        self.cursor: tuple[int, int] | None = None

    # ---- 仕事 ----

    def reload(self) -> None:
        self.last_reload = time.monotonic()
        try:
            self.state.set_board(self.client.board(self.state.include_resting))
            self.load_error = None
        except BoardError as e:
            self.load_error = str(e)
            self.state.set_message(str(e), ERROR)

    def load_progress(self, activity_id: int) -> None:
        try:
            self.state.set_progress(activity_id, self.client.progress(activity_id))
        except BoardError as e:
            # 読めなかったことを詳細欄に出し、同じ作業で何度も問い合わせない
            self.state.set_progress(activity_id, {"logs": [], "error": str(e)})
            self.state.set_message(f"#{activity_id} の記録を読めなかった: {e}", WARN)

    def do(self, effect: Effect) -> None:
        try:
            if effect.kind == "set_status":
                assert effect.activity_id is not None and effect.status is not None
                result = self.client.set_status(effect.activity_id, effect.status, effect.reason)
            else:
                assert effect.condition_id is not None and effect.state is not None
                result = self.client.resolve_condition(effect.condition_id, effect.state, effect.reason or "")
        except BoardError as e:
            self.state.set_message(f"できなかった: {e}", ERROR)
            return
        if isinstance(result, dict) and "error" in result:
            self.state.set_message(f"できなかった: {result['error'].get('message')}", ERROR)
            return
        self.reload()
        self.state.on_done(effect)

    def check_prs(self, activity_id: int) -> None:
        prs = (self.state.progress.get(activity_id) or {}).get("prs") or []
        self.state.set_message(f"PR {len(prs[:6])}件の状態を gh で調べている…")
        self.draw()
        for pr in prs[:6]:
            self.state.pr_states[pr["url"]] = pr_state(pr["url"])
        self.state.set_message("PRの状態を読んだ（詳細の「ブランチ・PR」に出した）")

    def open_ask_board(self) -> None:
        command = [sys.executable, "-m", "src.ask_board", "--here", "--url", self.url]
        curses.def_prog_mode()
        curses.endwin()
        try:
            subprocess.run(command, check=False)
        except OSError as e:
            self.state.set_message(f"askボードを開けなかった: {e}", ERROR)
        finally:
            curses.reset_prog_mode()
            self.screen.refresh()
        self.reload()

    def run_effects(self, effects: list[Effect]) -> bool:
        """頼まれた仕事をする。終了を頼まれたらFalse。"""
        for effect in effects:
            if effect.kind == "quit":
                return False
            if effect.kind == "reload":
                self.reload()
            elif effect.kind in ("set_status", "resolve"):
                self.do(effect)
            elif effect.kind == "pr_status":
                assert effect.activity_id is not None
                self.check_prs(effect.activity_id)
            elif effect.kind == "ask_board":
                self.open_ask_board()
            # 待っている間に打たれたキーは、画面が変わった後の別の作業に効いてしまうので捨てる
            curses.flushinp()
        return True

    # ---- 描画 ----

    def draw(self) -> None:
        self.screen.erase()
        self.cursor = None
        height, width = self.screen.getmaxyx()
        if height < 10 or width < 50:
            self.painter.text(0, 0, "端末が小さすぎる（50桁×10行以上にして）", "warn")
            self.screen.refresh()
            return
        if self.state.mode == HELP:
            self._draw_help(height, width)
        else:
            self._draw_header(width)
            self._draw_summary(1, width)
            footer = self._footer_lines(width)
            top, bottom = 3, height - len(footer)
            if width >= _WIDE:
                list_width = min(max(width * 11 // 20, 64), width - 48)
                self._draw_list(top, bottom, 0, list_width)
                self._draw_divider_v(top, bottom, list_width)
                self._draw_detail(top, bottom, list_width + 2, width)
            else:
                # 一覧は中身の行数だけ取り、多くても4割。残りを詳細に回す
                rows = max(min(len(self.state.rows) or 1, (bottom - top) * 2 // 5), 3)
                self._draw_list(top, top + rows, 0, width)
                self._draw_divider_h(top + rows, width)
                self._draw_detail(top + rows + 1, bottom, 1, width)
            self._draw_footer(bottom, footer, width)
        try:
            if self.cursor is not None:
                curses.curs_set(1)
                self.screen.move(*self.cursor)
            else:
                curses.curs_set(0)
        except curses.error:
            pass
        self.screen.refresh()

    def _draw_header(self, width: int) -> None:
        state = self.state
        bold = self.painter.header
        parts: list[tuple[str, int]] = [(" ◆ CALM 作業ボード ", bold)]
        for n, view in enumerate(VIEWS, start=1):
            count = state.view_count(view)
            label = f" {n} {VIEW_LABELS[view]}" + (f" {count}" if count is not None else "") + " "
            attr = bold | curses.A_UNDERLINE if view == state.view else (self.painter.header & ~curses.A_BOLD)
            parts.append((" " + label, attr))
        if state.human_total is not None:
            parts.append((f"   本人が答える {state.human_total}件 ", bold))
        self.painter.bar(0, parts)
        hint = " ? ヘルプ  q 終了 "
        x = width - render.text_width(hint) - 1
        if x > 60:
            self.painter.text(0, x, hint, render.NORMAL, self.painter.header & ~curses.A_BOLD)

    def _draw_summary(self, y: int, width: int) -> None:
        """止まり方ごとの数（k9sの上の帯のように、何がどれだけあるかを一目で）。"""
        x = 1
        for kind in KIND_ORDER:
            count = self.state.counts.get(kind)
            if not count:
                continue
            sample = {"stop": {"kind": kind, "holder": _KIND_HOLDER.get(kind, "none")}}
            style = render.stop_style(sample)
            text = f"{render.KIND_GLYPHS.get(kind, '?')} {self.state.kind_label(kind)} {count}"
            if x + render.text_width(text) + 3 > width:
                break
            active = self.state.kind_filter == kind
            x += self.painter.text(y, x, text, style, curses.A_UNDERLINE if active else 0) + 3
        filters = self.state.filter_text()
        line: render.Line = []
        if filters:
            line = [("絞り込み: ", render.DIM), (filters, "warn"), ("  Esc で外す", render.DIM)]
        if self.state.include_resting:
            line.append(("  寝かせも出している", render.DIM))
        self.painter.line(y + 1, 1, line)

    def _draw_list(self, top: int, bottom: int, left: int, right: int) -> None:
        state = self.state
        rows = bottom - top
        state.list_page = max(rows, 1)
        width = right - left
        if not state.rows:
            if not state.loaded and self.load_error:
                self.painter.text(top, left + 2, f"読めなかった: {self.load_error}", "error", limit=right)
                self.painter.text(top + 1, left + 2, "少しずつ読み直している（r ですぐ読み直す）", render.DIM, limit=right)
                return
            empty = "読んでいる…" if not state.loaded else (
                "（絞り込みに合う作業は無い）" if state.filters_active() else "（ここに出す作業は無い）"
            )
            self.painter.text(top, left + 2, empty, render.DIM)
            return
        first = min(max(state.index - rows // 2, 0), max(len(state.rows) - rows, 0))
        tree = state.view == VIEW_TREE
        for offset, row in enumerate(state.rows[first : first + rows]):
            i = first + offset
            item = state.items[row.id]
            selected = i == state.index
            line = render.row_line(item, row, width - 1, tree=tree, labels=state.kind_labels, selected=selected)
            if selected and state.focus == FOCUS_DETAIL:
                line[0] = ("▌", render.DIM)
            self.painter.line(top + offset, left, line, limit=right)
        if len(state.rows) > rows:
            more = f" {state.index + 1}/{len(state.rows)} "
            self.painter.text(bottom - 1, right - render.text_width(more) - 1, more, render.DIM, limit=right)

    def _draw_divider_v(self, top: int, bottom: int, x: int) -> None:
        style = render.FOCUS if self.state.focus == FOCUS_DETAIL else render.DIM
        for y in range(top, bottom):
            self.painter.text(y, x, "│", style)

    def _draw_divider_h(self, y: int, width: int) -> None:
        style = render.FOCUS if self.state.focus == FOCUS_DETAIL else render.DIM
        self.painter.text(y, 0, "─" * width, style)

    def _draw_detail(self, top: int, bottom: int, left: int, right: int) -> None:
        state = self.state
        item = state.current
        rows = bottom - top
        state.page = max(rows, 1)
        if item is None or rows <= 0:
            return
        resolvable = [c["id"] for c in state.resolvable_conditions(item)][:9]
        lines = render.detail_lines(
            item,
            state.items,
            right - left - 1,
            state.kind_labels,
            resolvable,
            progress=state.progress.get(item["id"]),
            pr_states=state.pr_states,
        )
        max_scroll = max(len(lines) - rows, 0)
        state.scroll = min(state.scroll, max_scroll)
        for offset, line in enumerate(lines[state.scroll : state.scroll + rows]):
            self.painter.line(top + offset, left, line, limit=right)
        if max_scroll:
            shown = min(state.scroll + rows, len(lines))
            position = f" {shown}/{len(lines)}行 "
            self.painter.text(bottom - 1, right - render.text_width(position) - 1, position, render.DIM)

    def _footer_lines(self, width: int) -> list[render.Line]:
        state = self.state
        lines: list[render.Line] = []
        if state.mode == INPUT:
            target = state.input_target_label()
            target = f" {target}" if target else ""
            prompt = f" {INPUT_PROMPTS[state.input_kind]}{target}: "
            lines.append([(prompt, "key"), (state.input_text, render.NORMAL)])
            lines.append(_hints([("Enter", "決める"), ("Esc", "やめる"), ("Ctrl+U", "全部消す")]))
            return lines
        if state.mode == PICK:
            verb = "済み" if state.pick_state == "satisfied" else "不要"
            lines.append([(f" どの条件を{verb}にする？ 詳細の [1]〜[{len(state.pick_options)}] を押す", "key")])
            lines.append(_hints([("1-9", "選ぶ"), ("Esc", "やめる")]))
            return lines
        if state.message:
            text, level = state.message
            style = {"warn": "warn", "error": "error"}.get(level, render.DIM)
            lines.extend(render.wrap_segments([(text, style)], width - 2, (" ", render.NORMAL))[:2])
        if state.focus == FOCUS_DETAIL:
            pairs = [("↑↓", "詳細を送る"), ("Tab", "一覧へ"), ("o", "根っこ"), ("u", "親"), ("y/n", "条件"), ("g", "PR"), ("c", "完了")]
        else:
            pairs = [
                ("↑↓", "選ぶ"),
                ("Tab", "詳細へ"),
                ("1-3", "表示"),
                ("⏎", "開閉" if state.view == VIEW_TREE else "ツリーで見る"),
                ("@", "人待ち"),
                ("f", "絞る"),
                ("/", "探す"),
                ("o", "根っこ"),
                ("c", "完了"),
                ("s", "寝かせ"),
                ("y/n", "条件"),
                ("A", "ask"),
            ]
        lines.append(_hints(pairs))
        return lines

    def _draw_footer(self, top: int, lines: list[render.Line], width: int) -> None:
        for offset, line in enumerate(lines):
            self.painter.line(top + offset, 0, line)
        if self.state.mode == INPUT and lines:
            x = sum(render.text_width(t) for t, _ in lines[0])
            self.cursor = (top, min(x, width - 1))

    def _draw_help(self, height: int, width: int) -> None:
        for offset, line in enumerate(render.render_markdown(HELP_TEXT, min(width - 4, 100))[: height - 1]):
            self.painter.line(offset, 2, line)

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
            effects: list[Effect] = []
            # 一度にまとめて届いたキー（貼り付け・日本語入力の確定）は、Enterを決定として扱わない
            pasted = len(batch) > 1
            for raw in batch:
                key = normalize_key(raw)
                if key is not None and key != "RESIZE":
                    effects.extend(self.state.handle_key(key, pasted=pasted))
            wait = AUTO_RELOAD_SECONDS if self.state.loaded else RETRY_SECONDS
            if not effects and self.state.mode == BROWSE and time.monotonic() - self.last_reload >= wait:
                effects.append(Effect("reload"))
            running = self.run_effects(effects)
            # 選んだ作業の記録は、キーが止まったときにだけ読む（↑↓を押し続けている間は読まない）
            if running and not batch:
                pending = self.state.needs_progress()
                if pending is not None:
                    self.load_progress(pending)


# 数の帯で色を決めるための、止まり方ごとのふつうの担い手
_KIND_HOLDER = {
    "ask": "human", "human": "human", "external": "external", "close": "claude", "judge": "claude",
    "settle": "claude", "halted": "external", "unstarted": "claude",
}


def _hints(pairs: list[tuple[str, str]]) -> render.Line:
    line: render.Line = [(" ", render.NORMAL)]
    for key, label in pairs:
        line.append((key, "key"))
        line.append((f" {label}  ", render.DIM))
    return line


def run(client: WorkClient, view: str, include_resting: bool = False, url: str = "") -> None:
    os.environ.setdefault("ESCDELAY", "25")

    def _main(screen: curses.window) -> None:
        BoardApp(screen, client, view, include_resting, url or client.base_url).run()

    curses.wrapper(_main)
