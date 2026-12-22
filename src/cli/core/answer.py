"""askへの回答（取り下げ・見送り・人の作業を済ませる、も同じ形）の入力の流れ。画面に依存しない。

下書きの文そのものは入力欄が持ち、この流れは「いつ送ってよいか」だけを決める。
送る相手は開いた時点のaskにidで留める（一覧が並び替わっても、別のaskへ送らない）。

誤送信を防ぐ仕組み:
- Enter を2回続けて押したときだけ送信に進む。1回目の Enter の後に文字を打てば改行として扱う。
  貼り付けや日本語入力の確定でまとめて届いた Enter は、送信でなく改行として扱う
- 送信に進んでも2秒は待ち、その間に何かキーを押せば取り消して下書きに戻る
- 空の下書きは送らない
- 開いていたaskが他で閉じたら（答えた・取り下げた）、送れなくして下書きは残す
- 読んだ後で問いや背景が書き換わったら、送信待ちを止めて新しい版を出す。行き違いで
  サーバーに断られた（409）ときも同じ
- 下書きはファイルに残し、TUIを開き直しても戻す
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

SEND_DELAY_SECONDS = 2.0

# 何を送るか
ANSWER = "answer"
WITHDRAW = "withdraw"
DISMISS = "dismiss"
SATISFY = "satisfied"
WAIVE = "waived"
KIND_LABELS = {
    ANSWER: "Answer",
    WITHDRAW: "Reason to withdraw",
    DISMISS: "Reason to dismiss",
    SATISFY: "How it was done",
    WAIVE: "Why it is not needed",
}
ASK_KINDS = (ANSWER, WITHDRAW, DISMISS)
CONDITION_KINDS = (SATISFY, WAIVE)

# 入力の段階
EDIT = "edit"
COUNTDOWN = "countdown"
SENDING = "sending"

# Enterを押したときに入力欄がすること
NEWLINE = "newline"
ARMED = "armed"
START = "start"
EMPTY = "empty"
BLOCKED = "blocked"
IGNORED = "ignored"

INFO = "info"
WARN = "warn"
ERROR = "error"

ASK_STATUS_LABELS = {
    "open": "open",
    "answered": "answered",
    "promoted": "promoted",
    "dismissed": "dismissed",
    "withdrawn": "withdrawn",
}


@dataclass(frozen=True)
class Target:
    """送り先。refはaskのid（ASK_KINDS）か条件のid（CONDITION_KINDS）。

    questionとversionは読んだときの問いと版。回答に添えて、サーバーが書き換わりを確かめる。
    """

    kind: str
    ref: int
    question: str = ""
    version: str | None = None
    activity_id: int | None = None

    @property
    def draft_key(self) -> str:
        return f"{self.kind}:{self.ref}"

    @property
    def is_ask(self) -> bool:
        return self.kind in ASK_KINDS


@dataclass(frozen=True)
class Submit:
    """送ってほしい、という外への頼み。"""

    target: Target
    text: str


class DraftStore:
    """下書きをファイルに残す。pathがNoneなら覚えておくだけ（テストや書けない環境向け）。

    読めない・壊れたファイルは空として扱う（下書きのために起動を止めない）。
    """

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self._drafts: dict[str, str] = {}
        if path is not None:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            if isinstance(data, dict):
                self._drafts = {str(k): v for k, v in data.items() if isinstance(v, str) and v}

    def get(self, key: str) -> str:
        return self._drafts.get(key, "")

    def put(self, key: str, text: str) -> None:
        if text.strip():
            if self._drafts.get(key) == text:
                return
            self._drafts[key] = text
        elif key in self._drafts:
            del self._drafts[key]
        else:
            return
        self.save()

    def keys(self) -> list[str]:
        return list(self._drafts)

    def has_any(self) -> bool:
        return any(text.strip() for text in self._drafts.values())

    def prune(self, alive: set[str], keep: set[str] | None = None) -> None:
        """もう送れない下書き（閉じたaskや条件）を捨てる。keepは今開いているもの（他で閉じても残す）。"""
        keep = keep or set()
        dead = [k for k in self._drafts if k not in alive and k not in keep]
        if not dead:
            return
        for k in dead:
            del self._drafts[k]
        self.save()

    def save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".drafts-", dir=self.path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._drafts, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except OSError:
            # 書けなくても入力は続けられる。下書きは開いている間だけ残る
            pass


def default_draft_path() -> Path:
    return Path.home() / ".claude" / ".claude-code-memory" / "tui_drafts.json"


def ask_target(ask: dict, kind: str = ANSWER) -> Target:
    return Target(
        kind=kind,
        ref=int(ask["id_raw"]),
        question=str(ask.get("question") or ""),
        version=ask.get("version"),
        activity_id=_first_blocked(ask),
    )


def condition_target(condition: dict, kind: str, activity_id: int | None) -> Target:
    return Target(kind=kind, ref=int(condition["id"]), question=str(condition.get("statement") or ""), activity_id=activity_id)


def _first_blocked(ask: dict) -> int | None:
    for b in ask.get("blocks") or []:
        if b.get("status") != "completed" and b.get("id_raw") is not None:
            return int(b["id_raw"])
    return None


def can_start(kind: str, ask: dict | None) -> str | None:
    """そのaskにその入力を始めてよいか。だめなら理由の文を返す。"""
    if ask is None:
        return "No ask selected"
    status = str(ask.get("status") or "open")
    if kind in (ANSWER, WITHDRAW) and status != "open":
        verb = "answered" if kind == ANSWER else "withdrawn"
        return f"This ask is {ASK_STATUS_LABELS.get(status, status)}, so it cannot be {verb}"
    if kind == DISMISS and not (status == "answered" and ask.get("triage") is None):
        return "Only an answered ask that is not triaged yet can be dismissed"
    return None


@dataclass
class AnswerFlow:
    """1つの送り先への入力の流れ。"""

    target: Target | None = None
    mode: str = EDIT
    enter_pending: bool = False
    deadline: float | None = None
    sending_text: str = ""
    # 他で閉じた（送れない）ときの理由
    closed: str | None = None
    message: tuple[str, str] | None = None
    history: list[str] = field(default_factory=list)

    # ---- 開く・閉じる ----

    def open(self, target: Target) -> None:
        """送り先を決める。同じ送り先を開き直したときは段階をそのままにする。"""
        if self.target == target:
            return
        self.target = target
        self.mode = EDIT
        self.enter_pending = False
        self.deadline = None
        self.closed = None
        self.message = None

    def clear(self) -> None:
        self.target = None
        self.mode = EDIT
        self.enter_pending = False
        self.deadline = None
        self.closed = None

    def set_message(self, text: str, level: str = INFO) -> None:
        self.message = (text, level)

    @property
    def can_send(self) -> bool:
        return self.target is not None and self.closed is None and self.mode == EDIT

    # ---- キー ----

    def press_enter(self, text: str, now: float, pasted: bool = False) -> str:
        """Enterが届いた。返り値で入力欄がすることを決める（NEWLINEなら改行を入れる）。"""
        if self.mode == COUNTDOWN:
            self.cancel()
            return IGNORED
        if self.mode == SENDING:
            return IGNORED
        if pasted:
            self.enter_pending = False
            return NEWLINE
        if self.target is None:
            return IGNORED
        if self.closed is not None:
            self.enter_pending = False
            self.set_message(f"{self.closed}. Cannot send (the draft is kept)", WARN)
            return BLOCKED
        if not text.strip():
            self.enter_pending = False
            self.set_message("Empty, so nothing is sent", WARN)
            return EMPTY
        if self.enter_pending:
            self.enter_pending = False
            self.mode = COUNTDOWN
            self.deadline = now + SEND_DELAY_SECONDS
            self.sending_text = text.strip()
            self.message = None
            return START
        self.enter_pending = True
        return ARMED

    def typed(self) -> bool:
        """Enter以外のキーで文字を打った。1回目のEnterの後なら、先に改行を入れてほしい（True）。"""
        if self.enter_pending:
            self.enter_pending = False
            return True
        return False

    def drop_pending(self) -> bool:
        """Escなどで1回目のEnterを取り消す。取り消すものがあればTrue。"""
        if self.enter_pending:
            self.enter_pending = False
            return True
        return False

    def cancel(self) -> bool:
        """送信待ちを取り消す。取り消したらTrue。"""
        if self.mode != COUNTDOWN:
            return False
        self.mode = EDIT
        self.deadline = None
        self.enter_pending = False
        self.set_message("Send cancelled. The draft is kept", WARN)
        return True

    def tick(self, now: float) -> Submit | None:
        """時間が進んだ。送信待ちの2秒が過ぎていれば送信を頼む。"""
        if self.mode != COUNTDOWN or self.deadline is None or now < self.deadline:
            return None
        if self.target is None or self.closed is not None:
            self.mode = EDIT
            self.deadline = None
            return None
        self.mode = SENDING
        self.deadline = None
        return Submit(self.target, self.sending_text)

    def remaining(self, now: float) -> float:
        if self.mode != COUNTDOWN or self.deadline is None:
            return 0.0
        return max(self.deadline - now, 0.0)

    # ---- 読み直し・送信の結果 ----

    def refresh(self, latest: dict | None, has_draft: bool) -> Target | None:
        """読み直した一覧で、開いているaskの今を確かめる。latestは同じidのask（一覧に無ければNone）。

        版が変わっていれば新しい版の送り先を返す（呼び出し側が表示を替える）。
        """
        target = self.target
        if target is None or not target.is_ask:
            return None
        if latest is None or str(latest.get("status") or "open") != "open":
            if target.kind != DISMISS and self.closed is None:
                status = str((latest or {}).get("status") or "")
                why = ASK_STATUS_LABELS.get(status) if status else None
                self.closed = f"This ask was {why} elsewhere" if why else "This ask left the open list (answered or withdrawn elsewhere)"
                if self.mode == COUNTDOWN:
                    self.mode = EDIT
                    self.deadline = None
                self.set_message(f"{self.closed}. Cannot send, the draft is kept", WARN)
            return None
        self.closed = None
        if latest.get("version") == target.version:
            return None
        fresh = ask_target(latest, target.kind)
        self.target = fresh
        if self.mode == COUNTDOWN:
            self.mode = EDIT
            self.deadline = None
        self.enter_pending = False
        if has_draft:
            self.set_message("The question or context was rewritten after you read it. Check your draft against the new version, then send", WARN)
        else:
            self.set_message("The question or context was rewritten; showing the new version")
        return fresh

    def on_ok(self, result: dict) -> None:
        target = self.target
        self.mode = EDIT
        self.enter_pending = False
        if target is None:
            return
        if target.kind == ANSWER:
            text = f"Answered #{target.ref}"
        elif target.kind == WITHDRAW:
            text = f"Withdrew #{target.ref}"
        elif target.kind == DISMISS:
            text = f"Dismissed #{target.ref}"
        else:
            text = "done" if target.kind == SATISFY else "not needed"
            text = f"Marked \"{target.question}\" {text}"
        self.history.append(text)
        self.set_message(text)
        self.target = None
        self.closed = None

    def on_error(self, message: str, status: int | None = None) -> None:
        self.mode = EDIT
        self.enter_pending = False
        if status == 409:
            self.set_message("Not sent: the ask was rewritten while you read it. Reloading the new version; check it, then send", WARN)
            return
        self.set_message(f"Could not send: {message} (the draft is kept)", ERROR)


__all__ = [
    "ANSWER",
    "ARMED",
    "BLOCKED",
    "COUNTDOWN",
    "DISMISS",
    "EDIT",
    "EMPTY",
    "NEWLINE",
    "SATISFY",
    "SENDING",
    "START",
    "WAIVE",
    "WITHDRAW",
    "AnswerFlow",
    "DraftStore",
    "Submit",
    "Target",
    "ask_target",
    "can_start",
    "condition_target",
]
