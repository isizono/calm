"""ボードの状態とキー操作（cursesに依存しない状態機械）。

キーは app.py が文字列に揃えて渡す: 印字できる文字はその1文字、それ以外は
"UP" "DOWN" "LEFT" "RIGHT" "PGUP" "PGDN" "HOME" "END" "ENTER" "BACKSPACE" "ESC"
"TAB" "CTRL_U" "CTRL_E" "CTRL_D" "RESIZE" のいずれか。

handle_key と tick は、外に出す仕事（読み直し・送信・外部エディタ・終了）を Effect の
並びで返す。状態機械自身は通信しない。

誤送信を防ぐ仕組み:
- 回答・理由の入力は Enter を2回続けて押したときだけ送信に進む。1回目の Enter の後に
  文字を打てば改行として扱う。空の下書きは送らない
- 送信に進んでも2秒は待ち、その間に何かキーを押せば取り消して下書きに戻る
- 下書きが残っているときの q は、もう一度 q を押すまで終了しない
"""
from __future__ import annotations

from dataclasses import dataclass, field

from src.ask_board.client import VIEW_LABELS, VIEW_OPEN, VIEW_TRIAGE, VIEWS

SEND_DELAY_SECONDS = 2.0

# モード
BROWSE = "browse"
INPUT = "input"
COUNTDOWN = "countdown"
SENDING = "sending"
HELP = "help"

# 入力の種類（何を送るか）
ANSWER = "answer"
WITHDRAW = "withdraw"
DISMISS = "dismiss"

INPUT_LABELS = {
    ANSWER: "回答",
    WITHDRAW: "取り下げ理由",
    DISMISS: "見送り理由",
}

STATUS_LABELS = {
    "open": "回答待ち",
    "answered": "回答済み",
    "promoted": "決定にした",
    "dismissed": "見送り",
    "withdrawn": "取り下げ",
}

# 表示用のメッセージの種類
INFO = "info"
WARN = "warn"
ERROR = "error"


@dataclass(frozen=True)
class Effect:
    """状態機械が外に頼む仕事。kind: reload | submit | edit_external | quit。"""

    kind: str
    input_kind: str | None = None
    ask_id: int | None = None
    text: str | None = None


@dataclass
class BoardState:
    view: str = VIEW_OPEN
    asks: list[dict] = field(default_factory=list)
    index: int = 0
    scroll: int = 0
    page: int = 10
    mode: str = BROWSE
    input_kind: str = ANSWER
    input_ask_id: int | None = None
    drafts: dict[tuple[str, int], str] = field(default_factory=dict)
    enter_pending: bool = False
    deadline: float | None = None
    quit_armed: bool = False
    counts: dict[str, int | None] = field(default_factory=dict)
    human_waiting: dict = field(default_factory=dict)
    # 受け箱に入らなかったと分かっている問いの数
    not_in_inbox: int = 0
    message: tuple[str, str] | None = None

    # ---- 参照 ----

    @property
    def current(self) -> dict | None:
        if 0 <= self.index < len(self.asks):
            return self.asks[self.index]
        return None

    @property
    def draft(self) -> str:
        if self.input_ask_id is None:
            return ""
        return self.drafts.get((self.input_kind, self.input_ask_id), "")

    def _set_draft(self, text: str) -> None:
        if self.input_ask_id is None:
            return
        key = (self.input_kind, self.input_ask_id)
        if text:
            self.drafts[key] = text
        else:
            self.drafts.pop(key, None)

    def has_draft(self, ask_id: int) -> bool:
        return any(key[1] == ask_id and text.strip() for key, text in self.drafts.items())

    # ---- 一覧の入れ替え ----

    def set_asks(self, asks: list[dict]) -> None:
        """一覧を入れ替える。選んでいたaskが残っていれば選んだままにする。"""
        previous = self.current["id_raw"] if self.current else None
        self.asks = asks
        if previous is not None:
            for i, ask in enumerate(asks):
                if ask.get("id_raw") == previous:
                    self.index = i
                    return
            self.scroll = 0
        self.index = min(self.index, max(len(asks) - 1, 0))

    def set_message(self, text: str, level: str = INFO) -> None:
        self.message = (text, level)

    # ---- キー操作 ----

    def handle_key(self, key: str, now: float, pasted: bool = False) -> list[Effect]:
        """keyはapp.normalize_keyの名前。送信待ちの間は、どんなキー（名前の無いキーは
        "OTHER"）でも取り消す。pastedは貼り付け等でまとめて届いたキーで、そのEnterは
        送信の操作でなく改行として扱う。"""
        if key == "RESIZE":
            return []
        if self.mode == HELP:
            self.mode = BROWSE
            return []
        if self.mode == COUNTDOWN:
            self.mode = INPUT
            self.deadline = None
            self.enter_pending = False
            self.set_message("送信を取り消した。下書きはそのまま", WARN)
            return []
        if self.mode == SENDING:
            return []
        if self.mode == INPUT:
            return self._handle_input_key(key, now, pasted)
        return self._handle_browse_key(key)

    def tick(self, now: float) -> list[Effect]:
        """時間が進んだときに呼ぶ。送信待ちの2秒が過ぎていれば送信を頼む。"""
        if self.mode == COUNTDOWN and self.deadline is not None and now >= self.deadline:
            self.mode = SENDING
            self.deadline = None
            return [Effect("submit", self.input_kind, self.input_ask_id, self.draft.strip())]
        return []

    def remaining(self, now: float) -> float:
        if self.mode != COUNTDOWN or self.deadline is None:
            return 0.0
        return max(self.deadline - now, 0.0)

    def _handle_browse_key(self, key: str) -> list[Effect]:
        if key != "q":
            self.quit_armed = False
        ask = self.current
        if key in ("UP", "k"):
            self._move(-1)
        elif key in ("DOWN", "j"):
            self._move(1)
        elif key == "HOME":
            self._move(-len(self.asks))
        elif key == "END":
            self._move(len(self.asks))
        elif key in ("PGDN", " ", "CTRL_D"):
            self.scroll += max(self.page - 2, 1)
        elif key in ("PGUP", "b"):
            self.scroll = max(self.scroll - max(self.page - 2, 1), 0)
        elif key in ("RIGHT", "TAB", "l"):
            return self._switch_view(1)
        elif key in ("LEFT", "h"):
            return self._switch_view(-1)
        elif key == "r":
            return [Effect("reload")]
        elif key == "?":
            self.mode = HELP
        elif key == "q":
            if self.drafts and not self.quit_armed:
                self.quit_armed = True
                self.set_message("送っていない下書きがある。もう一度 q で終了（下書きは消える）", WARN)
                return []
            return [Effect("quit")]
        elif key in ("a", "i", "ENTER"):
            self._start_input(ANSWER)
        elif key in ("1", "2", "3"):
            self._pick_choice(int(key))
        elif key == "e":
            if self._start_input(ANSWER) and ask is not None:
                return [Effect("edit_external", ANSWER, ask["id_raw"], self.draft)]
        elif key == "w":
            self._start_input(WITHDRAW)
        elif key == "d":
            self._start_input(DISMISS)
        return []

    def _move(self, delta: int) -> None:
        if not self.asks:
            return
        new_index = min(max(self.index + delta, 0), len(self.asks) - 1)
        if new_index != self.index:
            self.index = new_index
            self.scroll = 0

    def _switch_view(self, step: int) -> list[Effect]:
        position = VIEWS.index(self.view)
        self.view = VIEWS[(position + step) % len(VIEWS)]
        self.index = 0
        self.scroll = 0
        self.asks = []
        self.set_message(f"表示: {VIEW_LABELS[self.view]}")
        return [Effect("reload")]

    def _can_input(self, kind: str) -> bool:
        ask = self.current
        if ask is None:
            self.set_message("askが選ばれていない", WARN)
            return False
        status = str(ask.get("status"))
        if kind in (ANSWER, WITHDRAW) and status != "open":
            verb = "回答" if kind == ANSWER else "取り下げ"
            self.set_message(f"このaskは{STATUS_LABELS.get(status, status)}なので{verb}できない", WARN)
            return False
        if kind == DISMISS and not (status == "answered" and ask.get("triage") is None):
            self.set_message("見送りにできるのは、回答済みで振り分け前のaskだけ", WARN)
            return False
        return True

    def _start_input(self, kind: str) -> bool:
        if not self._can_input(kind):
            return False
        ask = self.current
        assert ask is not None
        self.mode = INPUT
        self.input_kind = kind
        self.input_ask_id = ask["id_raw"]
        self.enter_pending = False
        self.message = None
        return True

    def _pick_choice(self, number: int) -> None:
        ask = self.current
        choices = (ask or {}).get("choices") or []
        if number > len(choices):
            self.set_message(f"選択肢{number}は無い", WARN)
            return
        if not self._start_input(ANSWER):
            return
        self._set_draft(choices[number - 1])
        self.set_message("選択肢を下書きに入れた。足すことがあれば続けて打って、Enter2回で送信")

    def _handle_input_key(self, key: str, now: float, pasted: bool = False) -> list[Effect]:
        text = self.draft
        if key == "ENTER" and pasted:
            self.enter_pending = False
            self._set_draft(text + "\n")
            return []
        if key == "ENTER":
            if not text.strip():
                self.enter_pending = False
                self.set_message("空なので送らない", WARN)
                return []
            if self.enter_pending:
                self.enter_pending = False
                self.mode = COUNTDOWN
                self.deadline = now + SEND_DELAY_SECONDS
                return []
            self.enter_pending = True
            return []
        if key == "ESC":
            if self.enter_pending:
                self.enter_pending = False
                return []
            self.mode = BROWSE
            if text.strip():
                self.set_message("下書きは残してある（同じaskで a を押すと続きから）")
            return []
        if key == "BACKSPACE":
            if self.enter_pending:
                self.enter_pending = False
            else:
                self._set_draft(text[:-1])
            return []
        if key == "CTRL_U":
            self.enter_pending = False
            self._set_draft("")
            return []
        if key == "CTRL_E":
            self.enter_pending = False
            return [Effect("edit_external", self.input_kind, self.input_ask_id, text)]
        if len(key) == 1 and key.isprintable():
            if self.enter_pending:
                text += "\n"
                self.enter_pending = False
            self._set_draft(text + key)
            return []
        return []

    # ---- 外の仕事の結果 ----

    def apply_external_edit(self, input_kind: str, ask_id: int, text: str) -> None:
        """外部エディタで書いた文を下書きにする。送信はEnter2回で（自動では送らない）。"""
        self.mode = INPUT
        self.input_kind = input_kind
        self.input_ask_id = ask_id
        self.enter_pending = False
        self._set_draft(text.rstrip("\n"))
        self.set_message("エディタの内容を下書きに入れた。Enter2回で送信")

    def on_submit_ok(self, result: dict) -> list[Effect]:
        kind = self.input_kind
        ask_id = self.input_ask_id
        if ask_id is not None:
            self.drafts.pop((kind, ask_id), None)
        self.mode = BROWSE
        self.enter_pending = False
        if kind == ANSWER:
            blocked = result.get("blocked_activities") or []
            tail = f"（止めていた作業 {len(blocked)} 件に届く）" if blocked else ""
            self.set_message(f"#{ask_id} に回答した{tail}")
        elif kind == WITHDRAW:
            self.set_message(f"#{ask_id} を取り下げた")
        else:
            self.set_message(f"#{ask_id} を見送りにした")
        return [Effect("reload")]

    def on_submit_error(self, message: str) -> None:
        self.mode = INPUT
        self.enter_pending = False
        self.set_message(f"送れなかった: {message}（下書きは残してある）", ERROR)

    def view_label(self) -> str:
        return VIEW_LABELS[self.view]

    def human_label(self) -> str:
        """本人が答える件数（作業ボードと同じ数）。問いにしていない作業の条件があれば、その数を分けて添える。"""
        if not self.human_waiting:
            return ""
        text = f"本人が答える {self.human_waiting['total']}件"
        conditions = self.human_waiting.get("conditions")
        return text + (f"（うち作業の条件{conditions}）" if conditions else "")

    def count_label(self, view: str) -> str:
        value = self.counts.get(view)
        return "?" if value is None else str(value)


__all__ = [
    "ANSWER",
    "BROWSE",
    "COUNTDOWN",
    "DISMISS",
    "HELP",
    "INPUT",
    "SENDING",
    "WITHDRAW",
    "BoardState",
    "Effect",
    "VIEW_OPEN",
    "VIEW_TRIAGE",
]
