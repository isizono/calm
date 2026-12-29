"""作業ボードの状態とキー操作（cursesに依存しない状態機械）。

キーは app.py が文字列に揃えて渡す（askボードと同じ名前: 印字できる文字はその1文字、
それ以外は "UP" "DOWN" "LEFT" "RIGHT" "PGUP" "PGDN" "HOME" "END" "ENTER"
"BACKSPACE" "ESC" "TAB" "BTAB" "CTRL_U" "RESIZE"）。

handle_key は外に出す仕事（読み直し・状態変更・条件の解決・askボード起動・終了）を
Effect の並びで返す。状態機械自身は通信しない。
"""
from __future__ import annotations

from dataclasses import dataclass, field

# 表示
VIEW_STUCK = "stuck"
VIEW_TREE = "tree"
VIEW_ALL = "all"
VIEWS = (VIEW_STUCK, VIEW_TREE, VIEW_ALL)
VIEW_LABELS = {VIEW_STUCK: "止まってる所", VIEW_TREE: "ツリー", VIEW_ALL: "全部"}

# モード
BROWSE = "browse"
INPUT = "input"
PICK = "pick"
HELP = "help"

# 入力の種類
INPUT_QUERY = "query"
INPUT_COMPLETE = "complete"
INPUT_SATISFY = "satisfied"
INPUT_WAIVE = "waived"
INPUT_PROMPTS = {
    INPUT_QUERY: "語で絞る",
    INPUT_COMPLETE: "完了にする理由（空でもよい）",
    INPUT_SATISFY: "どう済んだか（必須）",
    INPUT_WAIVE: "なぜ要らないか（必須）",
}

INFO = "info"
WARN = "warn"
ERROR = "error"

# 止まり方の画面での並び（サーバーのKIND_LABELSと同じ順）。未知の種類は最後。
KIND_ORDER = (
    "ask", "human", "dep", "external", "halted", "close", "judge", "settle", "children",
    "stalled", "unstarted", "live", "working", "idle", "resting", "done",
)
STUCK_KINDS = frozenset(
    {"ask", "human", "dep", "external", "halted", "close", "judge", "settle", "children", "stalled", "unstarted"}
)
HOLDER_ORDER = ("human", "external", "claude", "none")
HOLDER_LABELS = {"human": "人", "external": "外部", "claude": "Claude", "none": "なし"}
STATUS_LABELS = {
    "completed": "完了",
    "snoozed": "寝かせ",
    "shelved": "棚上げ",
    "pending": "未着手",
    "in_progress": "進行中",
}
# 人が済み・不要にできる条件の担い手（Claudeの条件はClaudeが閉じる）
RESOLVABLE_ACTORS = ("human", "external")
# 人がボードから済み・不要にしない束縛（子の作業や記録が済めば済む）。サーバーも同じ範囲を断る
_UNRESOLVABLE_BOUND_TYPES = ("activity", "decision", "log", "material")
RESTING_STATUSES = ("snoozed", "shelved")
# 状態を変えるキー。まとめて届いたときは受け付けない
_WRITE_KEYS = frozenset({"s", "S", "p", "U"})
# 詳細を末尾まで送るときのscroll。描画側が行数に合わせて詰める
_SCROLL_END = 1 << 30


FOCUS_LIST = "list"
FOCUS_DETAIL = "detail"


@dataclass(frozen=True)
class Effect:
    """kind: reload | set_status | resolve | ask_board | pr_status | quit"""

    kind: str
    activity_id: int | None = None
    status: str | None = None
    reason: str | None = None
    condition_id: int | None = None
    state: str | None = None
    # set_status のときの元のstatus（U で戻すため）。戻すときの Effect では None
    prev_status: str | None = None


@dataclass
class Row:
    id: int
    depth: int = 0
    expandable: bool = False
    expanded: bool = False
    last: bool = True
    guides: tuple[bool, ...] = ()


def _kind_rank(kind: str) -> int:
    return KIND_ORDER.index(kind) if kind in KIND_ORDER else len(KIND_ORDER)


def _holder_rank(holder: str) -> int:
    return HOLDER_ORDER.index(holder) if holder in HOLDER_ORDER else len(HOLDER_ORDER)


def _age(item: dict) -> int:
    hours = item.get("hours_since_touch")
    return hours if isinstance(hours, int) else -1


def stuck_sort_key(item: dict) -> tuple:
    """人が持っているものを先に。人の番の中はサーバーが付けた大事な順（rank）、ほかは同じ担い手なら
    止まり方の順、その中では長く止まっている順。"""
    stop = item.get("stop") or {}
    return (_holder_rank(stop.get("holder", "none")), stop.get("rank") or 0, _kind_rank(stop.get("kind", "")), -_age(item), item["id"])


def all_sort_key(item: dict) -> tuple:
    stop = item.get("stop") or {}
    return (_kind_rank(stop.get("kind", "")), -_age(item), item["id"])


@dataclass
class BoardState:
    view: str = VIEW_STUCK
    items: dict[int, dict] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    # 本人が答える件数（サーバーが数える。askボード・全体の一覧と同じ数）。古いサーバーならNone
    human_total: int | None = None
    rows: list[Row] = field(default_factory=list)
    index: int = 0
    selected_id: int | None = None
    scroll: int = 0
    page: int = 10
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
    collapsed: set[int] = field(default_factory=set)
    message: tuple[str, str] | None = None
    loaded: bool = False
    kind_labels: dict[str, str] = field(default_factory=dict)
    focus: str = FOCUS_LIST
    # 作業ごとの「どこまでやったか」（/progress の結果）。読み直すたびに捨てる。
    progress: dict[int, dict] = field(default_factory=dict)
    # PRのURL → 状態の文字列（gh で調べた結果）。読み直しても捨てない（g でだけ調べ直す）
    pr_states: dict[str, str] = field(default_factory=dict)
    # 最後にボードから変えたstatus（activity_id, 元のstatus）。U で1回だけ戻せる
    last_change: tuple[int, str] | None = None
    # o で根っこへ飛んだ元の作業と、何番目の根っこにいるか。続けて o を押すと次の根っこへ
    root_hop: tuple[int, int, int] | None = None

    # ---- 参照 ----

    @property
    def current(self) -> dict | None:
        if 0 <= self.index < len(self.rows):
            return self.items.get(self.rows[self.index].id)
        return None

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
            parts.append(f"担い手={HOLDER_LABELS.get(self.holder_filter, self.holder_filter)}")
        if self.kind_filter:
            parts.append(f"止まり方={self.kind_label(self.kind_filter)}")
        if self.domain_filter:
            parts.append(f"ドメイン={self.domain_filter}")
        if self.query:
            parts.append(f"語={self.query}")
        return "  ".join(parts)

    def kind_label(self, kind: str) -> str:
        return self.kind_labels.get(kind, kind)

    def view_count(self, view: str) -> int | None:
        if view == VIEW_STUCK:
            return sum(1 for i in self.items.values() if i.get("stuck"))
        if view == VIEW_ALL:
            hidden = self._hidden_in_all()
            return sum(1 for i in self.items.values() if i.get("status") not in hidden)
        return None

    def _hidden_in_all(self) -> set[str]:
        """全部の表示に出さないstatus。寝かせた作業は、寝かせを出していないときも親・子としては届く。"""
        return {"completed"} if self.include_resting else {"completed", *RESTING_STATUSES}

    def set_message(self, text: str, level: str = INFO) -> None:
        self.message = (text, level)

    # ---- 中身の入れ替え ----

    def set_board(self, board: dict) -> None:
        self.items = {item["id"]: item for item in board.get("activities", [])}
        self.counts = dict(board.get("counts") or {})
        self.human_total = (board.get("human_waiting") or {}).get("total")
        self.kind_labels = dict(board.get("kind_labels") or {})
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

    def rebuild(self) -> None:
        """表示・絞り込み・畳み方から行を作り直す。選んでいたアクティビティは選んだままにする。"""
        keep = self.selected_id
        if self.view == VIEW_TREE:
            self.rows = self._tree_rows()
        else:
            if self.view == VIEW_STUCK:
                pool = [i for i in self.items.values() if i.get("stuck")]
                key = stuck_sort_key
            else:
                hidden = self._hidden_in_all()
                pool = [i for i in self.items.values() if i.get("status") not in hidden]
                key = all_sort_key
            self.rows = [Row(id=i["id"]) for i in sorted((i for i in pool if self._matches(i)), key=key)]
        # 選んでいた作業が見えなくなったら、先頭へ飛ばず同じ位置（はみ出すなら最後）の行を選ぶ
        if keep is not None:
            for n, row in enumerate(self.rows):
                if row.id == keep:
                    self.index = n
                    break
        self._sync_selected()

    def _visible_in_tree(self, item: dict) -> bool:
        return item.get("status") != "completed" or self.show_done

    def _children_of(self, parent_id: int) -> list[int]:
        kids = [k for k in (self.items[parent_id].get("children") or []) if k in self.items]
        kids = [k for k in kids if self._visible_in_tree(self.items[k]) or self._has_open_descendant(k, set())]
        return sorted(kids, key=lambda k: all_sort_key(self.items[k]))

    def _has_open_descendant(self, node: int, seen: set[int]) -> bool:
        if node in seen:
            return False
        seen.add(node)
        for kid in self.items[node].get("children") or []:
            if kid in self.items and (self.items[kid].get("status") != "completed" or self._has_open_descendant(kid, seen)):
                return True
        return False

    def _leading_to_matches(self, children: dict[int, list[int]]) -> set[int]:
        """絞り込みに合う作業と、ツリーでそこへ下りていける作業（祖先）の集まり。

        合う作業から子→親の向きに1回だけ辿る（作業ごとに部分木を辿り直さない）。"""
        parents: dict[int, list[int]] = {}
        for node, kids in children.items():
            for kid in kids:
                parents.setdefault(kid, []).append(node)
        found = {node for node in children if self._matches(self.items[node])}
        stack = list(found)
        while stack:
            for parent in parents.get(stack.pop(), []):
                if parent not in found:
                    found.add(parent)
                    stack.append(parent)
        return found

    def _tree_rows(self) -> list[Row]:
        rows: list[Row] = []
        roots = []
        for item in self.items.values():
            parents = [p for p in (item.get("parents") or []) if p in self.items]
            if parents:
                continue
            if item.get("status") == "completed" and not self._has_open_descendant(item["id"], set()) and not self.show_done:
                continue
            roots.append(item["id"])
        roots.sort(key=lambda i: all_sort_key(self.items[i]))
        filtering = self.filters_active()
        children: dict[int, list[int]] = {}
        shown: set[int] = set()
        if filtering:
            children = {node: self._children_of(node) for node in self.items}
            shown = self._leading_to_matches(children)

        def walk(node: int, depth: int, guides: tuple[bool, ...], last: bool, path: frozenset[int]) -> None:
            if filtering and node not in shown:
                return
            kids = [k for k in (children[node] if filtering else self._children_of(node)) if k not in path]
            if filtering:
                kids = [k for k in kids if k in shown]
            expanded = node not in self.collapsed
            rows.append(Row(id=node, depth=depth, expandable=bool(kids), expanded=expanded, last=last, guides=guides))
            if not expanded:
                return
            for n, kid in enumerate(kids):
                walk(kid, depth + 1, (*guides, not last) if depth > 0 else guides, n == len(kids) - 1, path | {kid})

        roots = [r for r in roots if not filtering or r in shown]
        for root in roots:
            walk(root, 0, (), True, frozenset({root}))
        return rows

    def _sync_selected(self) -> None:
        if not self.rows:
            self.index = 0
            self.selected_id = None
            return
        self.index = min(max(self.index, 0), len(self.rows) - 1)
        new_id = self.rows[self.index].id
        if new_id != self.selected_id:
            self.scroll = 0
        self.selected_id = new_id

    # ---- 移動 ----

    def _move(self, delta: int) -> None:
        if not self.rows:
            return
        self.index = min(max(self.index + delta, 0), len(self.rows) - 1)
        self._sync_selected()

    def jump_to(self, activity_id: int) -> bool:
        """そのアクティビティを選ぶ。今の表示に無ければツリーに切り替え、絞り込みを外して探す。"""
        if activity_id not in self.items:
            self.set_message(f"#{activity_id} はボードに載っていない", WARN)
            return False
        for n, row in enumerate(self.rows):
            if row.id == activity_id:
                self.index = n
                self._sync_selected()
                return True
        self.view = VIEW_TREE
        self.kind_filter = self.holder_filter = self.domain_filter = None
        self.query = ""
        if self.items[activity_id].get("status") == "completed":
            self.show_done = True
        # 祖先を開く
        stack = [activity_id]
        seen: set[int] = set()
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            for parent in self.items[node].get("parents") or []:
                if parent in self.items:
                    self.collapsed.discard(parent)
                    stack.append(parent)
        self.selected_id = activity_id
        self.rebuild()
        if self.current is None or self.current["id"] != activity_id:
            self.set_message(f"#{activity_id} をツリーで見つけられなかった", WARN)
            return False
        return True

    def _switch_view(self, view: str) -> None:
        if view == self.view:
            return
        self.view = view
        # 選んでいた作業が新しい表示に無ければ先頭から
        self.index = 0
        self.rebuild()

    def _open_in_tree(self, activity_id: int) -> None:
        """ツリーに切り替えて、その作業を選ぶ。絞り込みは外す（親子の並びの中で見るため）。"""
        self.view = VIEW_TREE
        self.kind_filter = self.holder_filter = self.domain_filter = None
        self.query = ""
        self.index = 0
        self.rebuild()
        self.jump_to(activity_id)

    # ---- キー ----

    def handle_key(self, key: str, pasted: bool = False) -> list[Effect]:
        if self.mode == HELP:
            self.mode = BROWSE
            return []
        if self.mode == INPUT:
            return self._handle_input_key(key, pasted)
        if self.mode == PICK:
            return self._handle_pick_key(key)
        if pasted and key in _WRITE_KEYS:
            # 貼り付けや日本語入力の確定でまとめて届いた文字を、状態を変える操作として扱わない
            self.set_message("まとめて届いたキーでは状態を変えない。1つずつ押して", WARN)
            return []
        return self._handle_browse_key(key)

    def _handle_browse_key(self, key: str) -> list[Effect]:
        self.message = None
        item = self.current
        if key in ("q",):
            return [Effect("quit")]
        if key == "?":
            self.mode = HELP
            return []
        if self.focus == FOCUS_DETAIL and key in ("DOWN", "j", "UP", "k", "PGDN", "PGUP", "HOME", "END"):
            step = {"DOWN": 1, "j": 1, "UP": -1, "k": -1}.get(key, max(self.page - 2, 1))
            if key in ("PGUP", "UP", "k"):
                step = -abs(step)
            if key == "HOME":
                self.scroll = 0
            elif key == "END":
                self.scroll = _SCROLL_END
            else:
                self.scroll = max(self.scroll + step, 0)
            return []
        if key in ("DOWN", "j"):
            self._move(1)
        elif key in ("UP", "k"):
            self._move(-1)
        elif key == "PGDN":
            self._move(max(self.list_page - 1, 1))
        elif key == "PGUP":
            self._move(-max(self.list_page - 1, 1))
        elif key in ("HOME",):
            self._move(-len(self.rows))
        elif key in ("END",):
            self._move(len(self.rows))
        elif key in (" ",):
            self.scroll += max(self.page - 2, 1)
        elif key == "b":
            self.scroll = max(self.scroll - max(self.page - 2, 1), 0)
        elif key in ("TAB", "BTAB"):
            self.focus = FOCUS_DETAIL if self.focus == FOCUS_LIST else FOCUS_LIST
        elif key == "]":
            self._switch_view(VIEWS[(VIEWS.index(self.view) + 1) % len(VIEWS)])
        elif key == "[":
            self._switch_view(VIEWS[(VIEWS.index(self.view) - 1) % len(VIEWS)])
        elif key in ("1", "2", "3"):
            self._switch_view(VIEWS[int(key) - 1])
        elif key in ("RIGHT", "l"):
            self._expand(True)
        elif key in ("LEFT", "h"):
            self._expand(False)
        elif key == "ENTER":
            if item is not None:
                if self.view == VIEW_TREE:
                    self._toggle()
                else:
                    self._open_in_tree(item["id"])
        elif key == "f":
            self._cycle_kind(1)
        elif key == "F":
            self._cycle_kind(-1)
        elif key == "H":
            self._cycle_holder()
        elif key == "@":
            self.holder_filter = None if self.holder_filter == "human" else "human"
            self.rebuild()
            self.set_message("人が持っている所だけ" if self.holder_filter else "担い手の絞り込みを外した")
        elif key == "g":
            if item is not None:
                progress = self.progress.get(item["id"])
                prs = (progress or {}).get("prs") or []
                if progress is None:
                    # 記録はキーが止まったときに読むので、選んだ直後はまだ分からない
                    self.set_message("記録をまだ読んでいる。読めてからもう一度 g を押して")
                elif progress.get("error"):
                    self.set_message("記録を読めなかったのでPRが分からない（r で読み直す）", WARN)
                elif not prs:
                    self.set_message("この作業の記録にPRのURLが無い", WARN)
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
                self.set_message("絞り込みを外した")
        elif key == "z":
            self.include_resting = not self.include_resting
            self.set_message("寝かせ・棚上げも出す" if self.include_resting else "寝かせ・棚上げを隠す")
            return [Effect("reload")]
        elif key == "x":
            self.show_done = not self.show_done
            self.rebuild()
            self.set_message("ツリーに完了した子も出す" if self.show_done else "ツリーの完了した子を隠す")
        elif key == "o":
            self._go_root_cause(item)
        elif key == "u":
            self._go_parent(item)
        elif key == "r":
            return [Effect("reload")]
        elif key == "A":
            return [Effect("ask_board")]
        elif key == "c":
            if item is not None and self._can_change(item):
                self._start_input(INPUT_COMPLETE, item["id"], "")
        elif key in ("s", "S", "p"):
            status = {"s": "snoozed", "S": "shelved", "p": "pending"}[key]
            if item is not None and item.get("status") == status:
                self.set_message(f"#{item['id']} はもう{STATUS_LABELS[status]}", WARN)
            elif item is not None:
                return [Effect("set_status", activity_id=item["id"], status=status, prev_status=item.get("status"))]
        elif key == "U":
            if self.last_change is None:
                self.set_message("戻せる変更は無い", WARN)
            else:
                activity_id, previous = self.last_change
                self.last_change = None
                return [Effect("set_status", activity_id=activity_id, status=previous)]
        elif key in ("y", "n"):
            self._start_resolve(item, INPUT_SATISFY if key == "y" else INPUT_WAIVE)
        return []

    def _can_change(self, item: dict | None) -> bool:
        if item is None:
            return False
        if item.get("status") == "completed":
            self.set_message(f"#{item['id']} はもう完了している（p で未着手に戻せる）", WARN)
            return False
        return True

    def _expand(self, open_: bool) -> None:
        if self.view != VIEW_TREE or not self.rows:
            # ツリー以外では ←→ で表示を切り替える
            if self.view != VIEW_TREE:
                step = 1 if open_ else -1
                self._switch_view(VIEWS[(VIEWS.index(self.view) + step) % len(VIEWS)])
            return
        row = self.rows[self.index]
        if open_:
            if row.expandable and not row.expanded:
                self.collapsed.discard(row.id)
                self.rebuild()
            elif row.expandable:
                self._move(1)
        else:
            if row.expandable and row.expanded:
                self.collapsed.add(row.id)
                self.rebuild()
            elif row.depth > 0:
                for n in range(self.index - 1, -1, -1):
                    if self.rows[n].depth < row.depth:
                        self.index = n
                        self._sync_selected()
                        break

    def _toggle(self) -> None:
        row = self.rows[self.index]
        if not row.expandable:
            return
        if row.expanded:
            self.collapsed.add(row.id)
        else:
            self.collapsed.discard(row.id)
        self.rebuild()

    def _cycle_kind(self, step: int) -> None:
        present = [k for k in KIND_ORDER if self.counts.get(k)]
        options: list[str | None] = [None, *present]
        current = self.kind_filter if self.kind_filter in options else None
        self.kind_filter = options[(options.index(current) + step) % len(options)]
        if self.kind_filter and self.view == VIEW_STUCK and self.kind_filter not in STUCK_KINDS:
            self.view = VIEW_ALL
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
            self.set_message("根っこは無い（この作業そのものが止まり場所）")
            return
        n %= len(roots)
        self.root_hop = (origin_id, n, roots[n])
        self.jump_to(roots[n])
        if len(roots) > 1:
            self.set_message(f"#{origin_id} の根っこ {n + 1}/{len(roots)}（o で次へ）")

    def _go_parent(self, item: dict | None) -> None:
        if item is None:
            return
        parents = [p for p in item.get("parents") or [] if p in self.items]
        if not parents:
            self.set_message("親は無い")
            return
        self.jump_to(parents[0])

    # ---- 入力 ----

    def resolvable_conditions(self, item: dict | None) -> list[dict]:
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

    def _start_resolve(self, item: dict | None, state: str) -> None:
        conditions = self.resolvable_conditions(item)
        if item is None or not conditions:
            self.set_message("人か外部が持っている開いた条件が無い", WARN)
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
                self.set_message("語の絞り込みはそのまま")
            else:
                self.set_message("取りやめた")
            return []
        if key == "ENTER":
            if pasted:
                # まとめて届いたEnter（貼り付け・日本語入力の確定）では送らない
                return []
            return self._finish_input()
        if key == "BACKSPACE":
            self.input_text = self.input_text[:-1]
        elif key == "CTRL_U":
            self.input_text = ""
        elif len(key) == 1:
            self.input_text += key
        if self.input_kind == INPUT_QUERY:
            self.query = self.input_text.strip()
            self.rebuild()
        return []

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
            self.set_message("理由が空なので送らなかった", WARN)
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
                    return f"「{c.get('statement')}」"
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
                # 完了へ戻すと、誰がなぜ閉じたかの記録を「ボードから」で上書きしてしまうので戻させない
                self.last_change = None
                self.set_message(f"#{effect.activity_id} を{label}にした（完了には U で戻せない。閉じ直すなら c）")
            elif effect.prev_status and effect.activity_id is not None and effect.prev_status != effect.status:
                self.last_change = (effect.activity_id, effect.prev_status)
                self.set_message(f"#{effect.activity_id} を{label}にした（U で{STATUS_LABELS.get(effect.prev_status, effect.prev_status)}に戻す）")
            else:
                self.set_message(f"#{effect.activity_id} を{label}に戻した")
        elif effect.kind == "resolve":
            label = "済み" if effect.state == INPUT_SATISFY else "不要"
            self.set_message(f"条件を{label}にした")
