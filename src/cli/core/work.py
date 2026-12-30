"""一覧タブの状態とキー操作（画面に依存しない状態機械）。

キーはTUIが文字列に揃えて渡す: 印字できる文字はその1文字、それ以外は "UP" "DOWN"
"LEFT" "RIGHT" "PGUP" "PGDN" "HOME" "END" "ENTER" "BACKSPACE" "ESC" "CTRL_U"。

handle_key は外に出す仕事（読み直し・状態変更・条件の解決・PRの状態・グラフ・ask）を
Effect の並びで返す。状態機械自身は通信しない。
"""
from __future__ import annotations

from dataclasses import dataclass, field

# 表示（絞り込みの札）
VIEW_STUCK = "stuck"
VIEW_RUNNING = "running"
VIEW_ALL = "all"
VIEW_RESTING = "resting"
VIEWS = (VIEW_STUCK, VIEW_RUNNING, VIEW_ALL, VIEW_RESTING)
VIEW_LABELS = {VIEW_STUCK: "Stuck", VIEW_RUNNING: "Running", VIEW_ALL: "All", VIEW_RESTING: "Resting"}

# モード
BROWSE = "browse"
INPUT = "input"
PICK = "pick"

# 入力の種類
INPUT_QUERY = "query"
INPUT_COMPLETE = "complete"
INPUT_SATISFY = "satisfied"
INPUT_WAIVE = "waived"
INPUT_PROMPTS = {
    INPUT_QUERY: "Filter by words",
    INPUT_COMPLETE: "Why it is done (optional)",
    INPUT_SATISFY: "How it was done (required)",
    INPUT_WAIVE: "Why it is not needed (required)",
}

INFO = "info"
WARN = "warn"
ERROR = "error"

# 止まり方の画面での並び（サーバーのKIND_LABELSと同じ順）。未知の種類は最後。
KIND_ORDER = (
    "ask", "human", "dep", "external", "halted", "close", "judge", "children",
    "stalled", "unstarted", "live", "working", "idle", "resting", "done",
)
# 止まり方の英語の名前（画面の札に出す）
KIND_LABELS = {
    "ask": "Your answer",
    "human": "Your task",
    "dep": "Blocked",
    "external": "External",
    "halted": "Session ended",
    "close": "Close it",
    "judge": "To judge",
    "children": "Children",
    "stalled": "Stalled",
    "unstarted": "Not picked up",
    "live": "Live",
    "working": "Working",
    "idle": "Idle",
    "resting": "Resting",
    "done": "Done",
}
STUCK_KINDS = frozenset(
    {"ask", "human", "dep", "external", "halted", "close", "judge", "children", "stalled", "unstarted"}
)
RUNNING_KINDS = frozenset({"live", "working"})
HOLDER_ORDER = ("human", "external", "claude", "none")
HOLDER_LABELS = {"human": "You", "external": "External", "claude": "Claude", "none": "Nobody"}
STATUS_LABELS = {
    "completed": "Done",
    "snoozed": "Snoozed",
    "shelved": "Shelved",
    "pending": "Pending",
    "in_progress": "In progress",
}
# 人が済み・不要にできる条件の担い手（Claudeの条件はClaudeが閉じる）
RESOLVABLE_ACTORS = ("human", "external")
# 人が一覧から済み・不要にしない束縛（子の作業や記録が済めば済む）。サーバーも同じ範囲を断る
_UNRESOLVABLE_BOUND_TYPES = ("activity", "decision", "log", "material")
RESTING_STATUSES = ("snoozed", "shelved")
# これだけ触られていない作業は、一覧の終わりの1行（畳んだ行）にまとめる
STALE_DAYS = 14
STALE_HOURS = STALE_DAYS * 24
# 畳んだ行の行のid（作業のidは正の数）
FOLD_ROW = -1
# 畳む表示（寝かせは自分で寝かせたものなので畳まない。動いているものは古くならない）
FOLDING_VIEWS = (VIEW_STUCK, VIEW_ALL)
# 状態を変えるキー。まとめて届いたときは受け付けない
_WRITE_KEYS = frozenset({"s", "S", "p", "U"})


@dataclass(frozen=True)
class Effect:
    """kind: reload | set_status | resolve | pr_status | graph | answer

    answer は activity_id を止めているaskへ回答しに行く（ask_id にそのask）。"""

    kind: str
    activity_id: int | None = None
    status: str | None = None
    reason: str | None = None
    condition_id: int | None = None
    state: str | None = None
    # set_status のときの元のstatus（U で戻すため）。戻すときの Effect では None
    prev_status: str | None = None
    ask_id: int | None = None


@dataclass
class Row:
    id: int


def _kind_rank(kind: str) -> int:
    return KIND_ORDER.index(kind) if kind in KIND_ORDER else len(KIND_ORDER)


def _holder_rank(holder: str) -> int:
    return HOLDER_ORDER.index(holder) if holder in HOLDER_ORDER else len(HOLDER_ORDER)


def _age(item: dict) -> int:
    hours = item.get("hours_since_touch")
    return hours if isinstance(hours, int) else -1


def is_stale(item: dict, items: dict[int, dict] | None = None, _seen: frozenset[int] = frozenset()) -> bool:
    """しばらく（STALE_HOURS）触られていない、閉じていない作業か。

    人の番（ask・人の作業）と動いているものは古くても畳まない。統合は、子に新しいものが
    あれば畳まない（子が動いている統合を隠さない）。"""
    if item.get("status") == "completed":
        return False
    hours = item.get("hours_since_touch")
    if not isinstance(hours, int) or hours <= STALE_HOURS:
        return False
    if (item.get("stop") or {}).get("kind") in ("ask", "human", *RUNNING_KINDS):
        return False
    if items is not None:
        seen = _seen | {item["id"]}
        for kid in item.get("children") or []:
            child = items.get(kid)
            if kid in seen or child is None or child.get("status") == "completed":
                continue
            if not is_stale(child, items, seen):
                return False
    return True


def fold_text(count: int, shown: bool) -> str:
    """畳んだ行の文。"""
    mark = "▾" if shown else "▸"
    action = "O to fold" if shown else "O or Enter to show"
    return f"{mark} {count} untouched for {STALE_DAYS}+ days · {action}"


def stuck_sort_key(item: dict) -> tuple:
    """人が持っているものを先に。人の番の中はサーバーが付けた大事な順（rank）、ほかは同じ担い手なら
    止まり方の順、その中では長く止まっている順。"""
    stop = item.get("stop") or {}
    return (_holder_rank(stop.get("holder", "none")), stop.get("rank") or 0, _kind_rank(stop.get("kind", "")), -_age(item), item["id"])


def all_sort_key(item: dict) -> tuple:
    stop = item.get("stop") or {}
    return (_kind_rank(stop.get("kind", "")), -_age(item), item["id"])


def stale_sort_key(item: dict) -> tuple:
    """畳んだ作業の中は、最後に触ったのが新しい順。"""
    return (_age(item), item["id"])



def running_sort_key(item: dict) -> tuple:
    """作業中（セッションが触っている）を先に、その中では最後に動いたのが新しい順。"""
    stop = item.get("stop") or {}
    return (0 if stop.get("kind") == "live" else 1, _age(item), item["id"])


@dataclass
class ListState:
    view: str = VIEW_STUCK
    items: dict[int, dict] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    # 本人が答える件数（サーバーが数える。askボード・全体の一覧と同じ数）。古いサーバーならNone
    human_total: int | None = None
    rows: list[Row] = field(default_factory=list)
    index: int = 0
    selected_id: int | None = None
    list_page: int = 10
    mode: str = BROWSE
    input_kind: str = INPUT_QUERY
    input_text: str = ""
    input_target: int | None = None
    pick_options: list[int] = field(default_factory=list)
    pick_state: str = INPUT_SATISFY
    kind_filter: str | None = None
    holder_filter: str | None = None
    domain_filter: str | None = None
    query: str = ""
    include_resting: bool = False
    show_done: bool = False
    message: tuple[str, str] | None = None
    loaded: bool = False
    kind_labels: dict[str, str] = field(default_factory=dict)
    # 作業ごとの「どこまでやったか」（/progress の結果）。読み直すたびに捨てる。
    progress: dict[int, dict] = field(default_factory=dict)
    # PRのURL → 状態の文字列（gh で調べた結果）。読み直しても捨てない（P でだけ調べ直す）
    pr_states: dict[str, str] = field(default_factory=dict)
    # 最後に一覧から変えたstatus（activity_id, 元のstatus）。U で1回だけ戻せる
    last_change: tuple[int, str] | None = None
    # o で根っこへ飛んだ元の作業と、何番目の根っこにいるか。続けて o を押すと次の根っこへ
    root_hop: tuple[int, int, int] | None = None
    # しばらく触られていない作業を畳んだ行の下に開いているか（O か畳んだ行のEnterで切り替え）
    show_stale: bool = False
    # 今の表示で畳んだ作業の数
    folded: int = 0

    # ---- 参照 ----

    @property
    def current(self) -> dict | None:
        if 0 <= self.index < len(self.rows):
            return self.items.get(self.rows[self.index].id)
        return None

    @property
    def on_fold_row(self) -> bool:
        return 0 <= self.index < len(self.rows) and self.rows[self.index].id == FOLD_ROW

    @property
    def selected_activity(self) -> int | None:
        """選んでいる作業のid（畳んだ行を選んでいればNone）。"""
        return None if self.selected_id == FOLD_ROW else self.selected_id

    def stale(self, item: dict) -> bool:
        return is_stale(item, self.items)

    def domains(self) -> list[str]:
        found: set[str] = set()
        for item in self.items.values():
            if item.get("status") != "completed":
                found.update(item.get("domains") or [])
        return sorted(found)

    def filters_active(self) -> bool:
        return bool(self.kind_filter or self.holder_filter or self.domain_filter or self.query)

    def filter_text(self) -> str:
        parts = []
        if self.holder_filter:
            parts.append(f"holder={HOLDER_LABELS.get(self.holder_filter, self.holder_filter)}")
        if self.kind_filter:
            parts.append(f"kind={self.kind_label(self.kind_filter)}")
        if self.domain_filter:
            parts.append(f"domain={self.domain_filter}")
        if self.query:
            parts.append(f"words={self.query}")
        return "  ".join(parts)

    def kind_label(self, kind: str) -> str:
        return self.kind_labels.get(kind, kind)

    def view_count(self, view: str) -> int:
        """表示の札に出す数。畳む表示では畳んだ作業を数えない（畳んだ行がその数を出す）。"""
        pool = self._pool(view)
        if view in FOLDING_VIEWS:
            pool = [i for i in pool if not self.stale(i)]
        return len(pool)

    def folds(self) -> bool:
        """今の表示で古い作業を畳むか。語で絞っているときは、古いものも探せるよう畳まない。"""
        return self.view in FOLDING_VIEWS and not self.query

    def _hidden_in_all(self) -> set[str]:
        """全部の表示に出さないstatus。寝かせた作業は、寝かせを出していないときも親・子としては届く。"""
        hidden = {"completed"} if not self.show_done else set()
        return hidden if self.include_resting else {*hidden, *RESTING_STATUSES}

    def set_message(self, text: str, level: str = INFO) -> None:
        self.message = (text, level)

    # ---- 中身の入れ替え ----

    def set_board(self, board: dict) -> None:
        self.items = {item["id"]: item for item in board.get("activities", [])}
        self.counts = dict(board.get("counts") or {})
        self.human_total = (board.get("human_waiting") or {}).get("total")
        # 画面の部品は英語にそろえる（サーバーの日本語の名前は使わない）
        self.kind_labels = dict(KIND_LABELS)
        self.progress = {}
        self.loaded = True
        if self.domain_filter and self.domain_filter not in self.domains():
            self.domain_filter = None
        self.rebuild()

    def _matches(self, item: dict) -> bool:
        stop = item.get("stop") or {}
        if self.kind_filter and stop.get("kind") != self.kind_filter:
            return False
        if self.holder_filter and stop.get("holder") != self.holder_filter:
            return False
        if self.domain_filter and self.domain_filter not in (item.get("domains") or []):
            return False
        if self.query:
            needle = self.query.lower()
            hay = " ".join(
                [str(item["id"]), item.get("title") or "", stop.get("reason") or "", " ".join(item.get("tags") or [])]
            ).lower()
            if needle not in hay and f"#{item['id']}" != needle:
                return False
        return True

    def _pool(self, view: str) -> list[dict]:
        if view == VIEW_STUCK:
            return [i for i in self.items.values() if i.get("stuck")]
        if view == VIEW_RUNNING:
            return [i for i in self.items.values() if (i.get("stop") or {}).get("kind") in RUNNING_KINDS]
        if view == VIEW_RESTING:
            return [i for i in self.items.values() if i.get("status") in RESTING_STATUSES]
        hidden = self._hidden_in_all()
        return [i for i in self.items.values() if i.get("status") not in hidden]

    def rebuild(self) -> None:
        """表示・絞り込みから行を作り直す。選んでいたアクティビティは選んだままにする。"""
        keep = self.selected_id
        key = {VIEW_STUCK: stuck_sort_key, VIEW_RUNNING: running_sort_key}.get(self.view, all_sort_key)
        pool = [i for i in self._pool(self.view) if self._matches(i)]
        old: list[dict] = []
        if self.folds():
            old = [i for i in pool if self.stale(i)]
            pool = [i for i in pool if not self.stale(i)]
        self.folded = len(old)
        self.rows = [Row(id=i["id"]) for i in sorted(pool, key=key)]
        if old:
            self.rows.append(Row(id=FOLD_ROW))
            if self.show_stale:
                self.rows.extend(Row(id=i["id"]) for i in sorted(old, key=stale_sort_key))
        # 選んでいた作業が見えなくなったら、先頭へ飛ばず同じ位置（はみ出すなら最後）の行を選ぶ
        if keep is not None:
            for n, row in enumerate(self.rows):
                if row.id == keep:
                    self.index = n
                    break
        self._sync_selected()

    def _sync_selected(self) -> None:
        if not self.rows:
            self.index = 0
            self.selected_id = None
            return
        self.index = min(max(self.index, 0), len(self.rows) - 1)
        self.selected_id = self.rows[self.index].id

    # ---- 移動 ----

    def select_index(self, index: int) -> None:
        self.index = index
        self._sync_selected()

    def _move(self, delta: int) -> None:
        if not self.rows:
            return
        self.index = min(max(self.index + delta, 0), len(self.rows) - 1)
        self._sync_selected()

    def jump_to(self, activity_id: int) -> bool:
        """そのアクティビティを選ぶ。今の表示に無ければ全部に切り替え、絞り込みを外して探す。"""
        if activity_id not in self.items:
            self.set_message(f"#{activity_id} is not on the list", WARN)
            return False
        for n, row in enumerate(self.rows):
            if row.id == activity_id:
                self.index = n
                self._sync_selected()
                return True
        if self.folds() and not self.show_stale and self._matches(self.items[activity_id]) and self.items[activity_id] in self._pool(self.view):
            # 今の表示で畳んだ行の下にある: 開いてそれを選ぶ
            self.show_stale = True
            self.selected_id = activity_id
            self.rebuild()
            return self.current is not None and self.current["id"] == activity_id
        self.view = VIEW_ALL
        self.kind_filter = self.holder_filter = self.domain_filter = None
        self.query = ""
        status = self.items[activity_id].get("status")
        if status == "completed":
            self.show_done = True
        if status in RESTING_STATUSES:
            self.view = VIEW_RESTING
        if self.stale(self.items[activity_id]):
            self.show_stale = True
        self.selected_id = activity_id
        self.rebuild()
        if self.current is None or self.current["id"] != activity_id:
            self.set_message(f"Could not find #{activity_id} on the list", WARN)
            return False
        return True

    def switch_view(self, view: str) -> list[Effect]:
        """表示を替える。寝かせは読み込みに寝かせた作業を含めないと出ないので、読み直しを頼む。"""
        if view == self.view:
            return []
        self.view = view
        # 選んでいた作業が新しい表示に無ければ先頭から
        self.index = 0
        effects: list[Effect] = []
        if view == VIEW_RESTING and not self.include_resting:
            self.include_resting = True
            effects.append(Effect("reload"))
        self.rebuild()
        return effects

    # ---- キー ----

    def handle_key(self, key: str, pasted: bool = False) -> list[Effect]:
        if self.mode == INPUT:
            return self._handle_input_key(key, pasted)
        if self.mode == PICK:
            return self._handle_pick_key(key)
        if pasted and key in _WRITE_KEYS:
            # 貼り付けや日本語入力の確定でまとめて届いた文字を、状態を変える操作として扱わない
            self.set_message("Keys that arrive in a burst do not change status. Press them one by one", WARN)
            return []
        return self._handle_browse_key(key)

    def _handle_browse_key(self, key: str) -> list[Effect]:
        self.message = None
        item = self.current
        if key in ("DOWN", "j"):
            self._move(1)
        elif key in ("UP", "k"):
            self._move(-1)
        elif key == "PGDN":
            self._move(max(self.list_page - 1, 1))
        elif key == "PGUP":
            self._move(-max(self.list_page - 1, 1))
        elif key == "HOME":
            self._move(-len(self.rows))
        elif key == "END":
            self._move(len(self.rows))
        elif key == "RIGHT":
            return self.switch_view(VIEWS[(VIEWS.index(self.view) + 1) % len(VIEWS)])
        elif key == "LEFT":
            return self.switch_view(VIEWS[(VIEWS.index(self.view) - 1) % len(VIEWS)])
        elif key == "O" or (key == "ENTER" and self.on_fold_row):
            self.toggle_stale()
        elif key == "ENTER":
            if item is not None and item.get("asks"):
                return [Effect("answer", activity_id=item["id"], ask_id=item["asks"][0]["id"])]
            if item is not None:
                return [Effect("graph", activity_id=item["id"])]
        elif key == "f":
            self._cycle_kind(1)
        elif key == "F":
            self._cycle_kind(-1)
        elif key == "H":
            self._cycle_holder()
        elif key == "@":
            self.holder_filter = None if self.holder_filter == "human" else "human"
            self.rebuild()
            self.set_message("Only what you hold" if self.holder_filter else "Holder filter cleared")
        elif key == "P":
            if item is not None:
                progress = self.progress.get(item["id"])
                prs = (progress or {}).get("prs") or []
                if progress is None:
                    # 記録は選んだ後で読むので、選んだ直後はまだ分からない
                    self.set_message("Still reading the records. Press P again once they load")
                elif progress.get("error"):
                    self.set_message("Could not read the records, so the PRs are unknown (r to reload)", WARN)
                elif not prs:
                    self.set_message("No PR URL in this work's records", WARN)
                else:
                    return [Effect("pr_status", activity_id=item["id"])]
        elif key == "d":
            self._cycle_domain()
        elif key == "/":
            self._start_input(INPUT_QUERY, None, self.query)
        elif key == "ESC":
            if self.filters_active():
                self.kind_filter = self.holder_filter = self.domain_filter = None
                self.query = ""
                self.rebuild()
                self.set_message("Filters cleared")
        elif key == "z":
            self.include_resting = not self.include_resting
            self.set_message("Showing snoozed and shelved" if self.include_resting else "Hiding snoozed and shelved")
            return [Effect("reload")]
        elif key == "x":
            self.show_done = not self.show_done
            self.rebuild()
            self.set_message("All now shows done work" if self.show_done else "All now hides done work")
        elif key == "o":
            self._go_root_cause(item)
        elif key == "u":
            self._go_parent(item)
        elif key == "c":
            if item is not None and self._can_change(item):
                self._start_input(INPUT_COMPLETE, item["id"], "")
        elif key in ("s", "S", "p"):
            status = {"s": "snoozed", "S": "shelved", "p": "pending"}[key]
            if item is not None and item.get("status") == status:
                self.set_message(f"#{item['id']} is already {STATUS_LABELS[status]}", WARN)
            elif item is not None:
                return [Effect("set_status", activity_id=item["id"], status=status, prev_status=item.get("status"))]
        elif key == "U":
            if self.last_change is None:
                self.set_message("Nothing to undo", WARN)
            else:
                activity_id, previous = self.last_change
                self.last_change = None
                return [Effect("set_status", activity_id=activity_id, status=previous)]
        elif key in ("y", "n"):
            self._start_resolve(item, INPUT_SATISFY if key == "y" else INPUT_WAIVE)
        return []

    def toggle_stale(self) -> None:
        """しばらく触られていない作業を、畳んだ行の下に出す・畳む。"""
        if not self.folds() or not any(self.stale(i) for i in self._pool(self.view) if self._matches(i)):
            self.set_message(f"Nothing here is untouched for {STALE_DAYS}+ days")
            return
        self.show_stale = not self.show_stale
        if not self.show_stale and self.current is not None and self.stale(self.current):
            # 開いた中の作業を選んだまま畳んだ: 畳んだ行を選ぶ
            self.selected_id = FOLD_ROW
        self.rebuild()

    def _can_change(self, item: dict | None) -> bool:
        if item is None:
            return False
        if item.get("status") == "completed":
            self.set_message(f"#{item['id']} is already done (p sets it back to pending)", WARN)
            return False
        return True

    def _cycle_kind(self, step: int) -> None:
        present = [k for k in KIND_ORDER if self.counts.get(k)]
        options: list[str | None] = [None, *present]
        current = self.kind_filter if self.kind_filter in options else None
        self.kind_filter = options[(options.index(current) + step) % len(options)]
        if self.kind_filter and self.view == VIEW_STUCK and self.kind_filter not in STUCK_KINDS:
            self.view = VIEW_ALL
        elif self.kind_filter and self.view == VIEW_RUNNING and self.kind_filter not in RUNNING_KINDS:
            self.view = VIEW_ALL
        self.rebuild()

    def filter_choices(self) -> list[tuple[str, str | None, str]]:
        """絞り込みの窓に並べる選択肢: (種類, 値, 表示)。今ある止まり方とドメインだけを出す。"""
        choices: list[tuple[str, str | None, str]] = [("clear", None, "Everything")]
        choices.append(("holder", "human", "Only what you hold"))
        for kind in KIND_ORDER:
            if self.counts.get(kind):
                choices.append(("kind", kind, f"{self.kind_label(kind)}  {self.counts[kind]}"))
        for domain in self.domains():
            choices.append(("domain", domain, f"domain: {domain}"))
        return choices

    def apply_filter(self, field: str, value: str | None) -> None:
        """絞り込みの窓で選んだ1つに絞る（前の絞り込みは外す。語での絞り込みは残す）。"""
        self.kind_filter = self.holder_filter = self.domain_filter = None
        if field == "kind":
            self.kind_filter = value
            if value and self.view == VIEW_STUCK and value not in STUCK_KINDS:
                self.view = VIEW_ALL
            elif value and self.view == VIEW_RUNNING and value not in RUNNING_KINDS:
                self.view = VIEW_ALL
        elif field == "holder":
            self.holder_filter = value
        elif field == "domain":
            self.domain_filter = value
        self.rebuild()

    def _cycle_holder(self) -> None:
        options: list[str | None] = [None, "human", "external", "claude", "none"]
        self.holder_filter = options[(options.index(self.holder_filter) + 1) % len(options)]
        self.rebuild()

    def _cycle_domain(self) -> None:
        options: list[str | None] = [None, *self.domains()]
        current = self.domain_filter if self.domain_filter in options else None
        self.domain_filter = options[(options.index(current) + 1) % len(options)]
        self.rebuild()

    def _go_root_cause(self, item: dict | None) -> None:
        if item is None:
            return
        origin_id, n = item["id"], 0
        if self.root_hop is not None and self.root_hop[2] == item["id"] and self.root_hop[0] in self.items:
            # 根っこへ飛んだ直後にもう一度押した: 元の作業の次の根っこへ
            origin_id, n = self.root_hop[0], self.root_hop[1] + 1
        roots = (self.items[origin_id].get("stop") or {}).get("root_causes") or []
        if not roots:
            self.root_hop = None
            self.set_message("No root cause (this work is where it stops)")
            return
        n %= len(roots)
        self.root_hop = (origin_id, n, roots[n])
        self.jump_to(roots[n])
        if len(roots) > 1:
            self.set_message(f"Root cause {n + 1}/{len(roots)} of #{origin_id} (o for the next)")

    def _go_parent(self, item: dict | None) -> None:
        if item is None:
            return
        parents = [p for p in item.get("parents") or [] if p in self.items]
        if not parents:
            self.set_message("No parent")
            return
        self.jump_to(parents[0])

    # ---- 入力 ----

    def resolvable_conditions(self, item: dict | None) -> list[dict]:
        return resolvable_conditions(item)

    def _start_resolve(self, item: dict | None, state: str) -> None:
        conditions = self.resolvable_conditions(item)
        if item is None or not conditions:
            self.set_message("No open condition held by you or an outside party", WARN)
            return
        if len(conditions) == 1:
            self._start_input(state, conditions[0]["id"], "")
            return
        self.mode = PICK
        self.pick_state = state
        self.pick_options = [c["id"] for c in conditions[:9]]

    def _handle_pick_key(self, key: str) -> list[Effect]:
        if key.isdigit() and 1 <= int(key) <= len(self.pick_options):
            self._start_input(self.pick_state, self.pick_options[int(key) - 1], "")
            return []
        if key == "ESC":
            self.mode = BROWSE
        return []

    def _start_input(self, kind: str, target: int | None, text: str) -> None:
        self.mode = INPUT
        self.input_kind = kind
        self.input_target = target
        self.input_text = text

    def _handle_input_key(self, key: str, pasted: bool) -> list[Effect]:
        if key == "ESC":
            self.mode = BROWSE
            if self.input_kind == INPUT_QUERY:
                self.set_message("Word filter kept")
            else:
                self.set_message("Cancelled")
            return []
        if key == "ENTER":
            if pasted:
                # まとめて届いたEnter（貼り付け・日本語入力の確定）では決めない
                return []
            return self._finish_input()
        if key == "BACKSPACE":
            self.input_text = self.input_text[:-1]
        elif key == "CTRL_U":
            self.input_text = ""
        elif len(key) == 1:
            self.input_text += key
        if self.input_kind == INPUT_QUERY:
            self.set_query(self.input_text)
        return []

    def set_query(self, text: str) -> None:
        self.input_text = text
        self.query = text.strip()
        self.rebuild()

    def finish_input(self, text: str) -> list[Effect]:
        """入力欄で決めた文で入力を終える（TUIの入力欄から呼ぶ）。"""
        self.input_text = text
        return self._finish_input()

    def _finish_input(self) -> list[Effect]:
        text = self.input_text.strip()
        kind = self.input_kind
        self.mode = BROWSE
        if kind == INPUT_QUERY:
            self.query = text
            self.rebuild()
            return []
        target = self.input_target
        assert target is not None
        if kind == INPUT_COMPLETE:
            previous = (self.items.get(target) or {}).get("status")
            return [Effect("set_status", activity_id=target, status="completed", reason=text, prev_status=previous)]
        if not text:
            self.set_message("Not sent: the reason is empty", WARN)
            return []
        return [Effect("resolve", condition_id=target, state=kind, reason=text)]

    # ---- 結果 ----

    def input_target_label(self) -> str:
        """入力欄に出す、何に対する入力か（作業は #番号、条件はその文）。"""
        if self.input_kind == INPUT_QUERY or self.input_target is None:
            return ""
        if self.input_kind == INPUT_COMPLETE:
            return f"#{self.input_target}"
        for item in self.items.values():
            for c in ((item.get("goal") or {}).get("conditions") or []):
                if c.get("id") == self.input_target:
                    return f"\"{c.get('statement')}\""
        return ""

    def needs_progress(self) -> int | None:
        """詳細欄に要る「どこまでやったか」がまだ無ければ、その作業のid。"""
        item = self.current
        if item is None or item["id"] in self.progress:
            return None
        return item["id"]

    def set_progress(self, activity_id: int, progress: dict) -> None:
        self.progress[activity_id] = progress

    def on_done(self, effect: Effect) -> None:
        if effect.kind == "set_status":
            label = STATUS_LABELS.get(effect.status or "", effect.status)
            if effect.prev_status == "completed" and effect.status != "completed":
                # 完了へ戻すと、誰がなぜ閉じたかの記録を「一覧から」で上書きしてしまうので戻させない
                self.last_change = None
                self.set_message(f"#{effect.activity_id} set to {label} (U cannot reopen done work; c closes it again)")
            elif effect.prev_status and effect.activity_id is not None and effect.prev_status != effect.status:
                self.last_change = (effect.activity_id, effect.prev_status)
                self.set_message(f"#{effect.activity_id} set to {label} (U back to {STATUS_LABELS.get(effect.prev_status, effect.prev_status)})")
            else:
                self.set_message(f"#{effect.activity_id} back to {label}")
        elif effect.kind == "resolve":
            label = "done" if effect.state == INPUT_SATISFY else "not needed"
            self.set_message(f"Condition marked {label}")


def resolvable_conditions(item: dict | None) -> list[dict]:
    """人か外部が持っていて、人が済み・不要にできる開いた条件。"""
    goal = (item or {}).get("goal") or {}
    if goal.get("closed"):
        return []
    return [
        c
        for c in goal.get("conditions") or []
        if c.get("state") == "open"
        and c.get("actor") in RESOLVABLE_ACTORS
        and c.get("bound_type") not in _UNRESOLVABLE_BOUND_TYPES
        and not (c.get("bound_type") == "ask" and c.get("bound_status") == "open")
    ]
