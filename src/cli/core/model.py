"""/api/board のスナップショットから、各タブが使う並び・まとまりを作る（画面に依存しない）。

- あなたの番: 開いたaskと、人の作業待ちの条件。答えると動く作業の多い順、同じなら古い順
- Claude・外部の番で止まってる: 止まっている作業のうち、人の番（ask・人の作業）でも統合でもないもの
- 動いている: 作業中（セッションが触っている）を先に、進行中を後に
- 単発の作業: どの統合にも入っていない、閉じていない、最近触った作業（新しい順）
- 統合を使っていないとき（統合もgoalの条件も無い）の、最近の作業と、しばらく触られていない作業
- 統合ごとの子の並び（依存の深さ順）と、それを1行にした鎖
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from src.cli.core import glyphs
from src.cli.core.text import parse_utc, plain_title, summarize
from src.cli.core.work import (
    KIND_LABELS,
    RESTING_STATUSES,
    RUNNING_KINDS,
    STALE_DAYS,
    is_stale,
    resolvable_conditions,
    stale_sort_key,
    stuck_sort_key,
)

# 止まり方 → 画面の様式の名前（描画側が色にする）
YOU = "you"
RUN = "run"
BAD = "bad"
EXTERNAL = "external"
CLAUDE = "claude"
QUIET = "quiet"
DONE = "done"
ORCH = "orch"
GOAL = "goal"
KIND_STYLES = {
    "ask": YOU,
    "human": YOU,
    "external": EXTERNAL,
    "live": RUN,
    "working": RUN,
    "stalled": BAD,
    "halted": BAD,
    "done": DONE,
    "dep": CLAUDE,
    "children": CLAUDE,
    "close": CLAUDE,
    "judge": CLAUDE,
    "unstarted": QUIET,
    "idle": QUIET,
    "resting": QUIET,
}
YOUR_KINDS = frozenset({"ask", "human"})
NO_ORCH = "Not in any orchestration"
STANDALONE_HOURS = 24
STANDALONE_CAP = 10


def node_kind(activity: dict) -> str:
    if activity.get("status") == "completed":
        return "done"
    return str((activity.get("stop") or {}).get("kind") or "idle")


def node_style(activity: dict) -> str:
    return KIND_STYLES.get(node_kind(activity), CLAUDE)


def display_title(activity: dict | None, *, mark: bool = False) -> str:
    """表示用の題。頭の「[統合]」は外す。markなら、ほかの作業と混ざって並ぶ場所用に、統合の頭へ ✷ を付ける。"""
    activity = activity or {}
    title = plain_title(activity.get("title"))
    if mark and activity.get("is_orch"):
        return f"{glyphs.NESTED} {title}"
    return title


def node_glyph(activity: dict) -> str:
    """作業の記号。統合は入れ子の印（✷）、それ以外は止まり方の記号。"""
    if activity.get("is_orch"):
        return glyphs.NESTED
    return glyphs.kind_glyph(node_kind(activity))


def elapsed_text(utc_text: str | None, now: datetime | None = None) -> str:
    """経った時間を「12m」「1h」「3d」にする。読めなければ空文字。"""
    moment = parse_utc(utc_text)
    if moment is None:
        return ""
    seconds = max(((now or datetime.now(UTC)) - moment).total_seconds(), 0)
    if seconds < 60:
        return "<1m"
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


def stop_label(activity: dict) -> str:
    """グラフや行の下に出す、短い止まり方。"""
    kind = node_kind(activity)
    stop = activity.get("stop") or {}
    if kind == "done":
        return "done"
    if kind == "live":
        session = activity.get("session") or {}
        host = session.get("host") or ""
        took = elapsed_text(session.get("started_at"))
        return " ".join(p for p in (host, took) if p) or "live"
    if kind == "ask":
        return "your answer"
    if kind == "human":
        return "your task"
    if kind == "dep":
        return "blocked"
    if kind == "halted":
        return "session ended"
    if kind == "stalled":
        hours = activity.get("hours_since_touch")
        return f"stalled {hours}h" if isinstance(hours, int) else "stalled"
    return (KIND_LABELS.get(kind) or str(stop.get("label") or kind)).lower()


@dataclass
class QueueItem:
    """あなたの番の1件。askか、人の作業待ちの条件。"""

    kind: str  # "ask" | "human"
    title: str
    unblocks: int
    age: str
    ask: dict | None = None
    activity: dict | None = None
    condition: dict | None = None
    path: list[dict] = field(default_factory=list)

    @property
    def key(self) -> str:
        if self.ask is not None:
            return f"ask:{self.ask['id_raw']}"
        return f"cond:{(self.condition or {}).get('id')}"


@dataclass
class Cell:
    """鎖や行の1こま。activity_idがあればクリックでその作業へ。"""

    text: str
    style: str
    activity_id: int | None = None


class Snapshot:
    """読み込んだスナップショット。並び・まとまりを引く入口。"""

    def __init__(self, data: dict | None = None) -> None:
        data = data or {}
        self.data = data
        self.activities: dict[int, dict] = {a["id"]: a for a in data.get("activities") or []}
        self.asks: list[dict] = list(data.get("asks") or [])
        self.asks_by_id: dict[int, dict] = {int(a["id_raw"]): a for a in self.asks if a.get("id_raw") is not None}
        self.ask_counts: dict = dict(data.get("ask_counts") or {})
        self.kind_labels: dict = dict(data.get("kind_labels") or {})
        self.version: str | None = data.get("version")
        # /api/board を持たない前の版のサーバーから組み立てたもの（題の付け直し・一言は使えない）
        self.legacy: bool = bool(data.get("legacy_server"))
        self.generated_at: str | None = data.get("generated_at")
        self._queue: list[QueueItem] | None = None
        self._integrated: bool | None = None
        self._stale: dict[int, bool] = {}

    # ---- 道（統合からその作業まで） ----

    def path_of(self, activity_id: int) -> list[dict]:
        """いちばん上の統合からその作業までの道。親が複数あれば統合の親を選ぶ。"""
        chain: list[dict] = []
        seen: set[int] = set()
        current: int | None = activity_id
        while current is not None and current in self.activities and current not in seen:
            seen.add(current)
            act = self.activities[current]
            chain.append({"id": current, "title": act.get("title"), "is_orch": bool(act.get("is_orch"))})
            parents = [p for p in act.get("parents") or [] if p in self.activities]
            orch = [p for p in parents if self.activities[p].get("is_orch")]
            current = (orch or parents or [None])[0]
        chain.reverse()
        return chain

    def nearest_orch(self, activity_id: int) -> int | None:
        """その作業を束ねている統合（その作業自身が統合ならそれ）。"""
        for node in reversed(self.path_of(activity_id)):
            if node["is_orch"]:
                return int(node["id"])
        return None

    def top_orch(self, activity_id: int) -> int | None:
        for node in self.path_of(activity_id):
            if node["is_orch"]:
                return int(node["id"])
        return None

    def ask_activity(self, ask: dict) -> int | None:
        for b in ask.get("blocks") or []:
            raw = b.get("id_raw")
            if raw is not None and b.get("status") != "completed" and int(raw) in self.activities:
                return int(raw)
        return None

    def ask_path(self, ask: dict) -> list[dict]:
        path = ask.get("path")
        if path:
            return list(path)
        activity_id = self.ask_activity(ask)
        return self.path_of(activity_id) if activity_id is not None else []

    # ---- あなたの番・止まってる・動いている ----

    def home_queue(self) -> list[QueueItem]:
        if self._queue is None:
            self._queue = self._build_queue()
        return list(self._queue)

    def _build_queue(self) -> list[QueueItem]:
        items: list[QueueItem] = []
        for ask in self.asks:
            if str(ask.get("status") or "open") != "open":
                continue
            activity_id = self.ask_activity(ask)
            items.append(
                QueueItem(
                    kind="ask",
                    title=summarize(str(ask.get("question") or "")),
                    unblocks=int(ask.get("unblocks") or 0),
                    age=str(ask.get("first_seen_at") or ""),
                    ask=ask,
                    activity=self.activities.get(activity_id) if activity_id is not None else None,
                    path=self.ask_path(ask),
                )
            )
        for act in self.activities.values():
            if node_kind(act) != "human" or act.get("status") in RESTING_STATUSES:
                continue
            for cond in resolvable_conditions(act):
                if cond.get("actor") != "human":
                    continue
                items.append(
                    QueueItem(
                        kind="human",
                        title=str(cond.get("statement") or display_title(act, mark=True)),
                        unblocks=int(act.get("unblocks") or 0),
                        age=str(cond.get("created_at") or act.get("last_touch_at") or ""),
                        activity=act,
                        condition=cond,
                        path=self.path_of(act["id"]),
                    )
                )
        # 答えると動く作業の多い順、同じなら古い順
        items.sort(key=lambda q: (-q.unblocks, q.age or "9999", q.key))
        return items

    def your_asks(self) -> list[QueueItem]:
        return [q for q in self.home_queue() if q.kind == "ask"]

    def your_tasks(self) -> list[QueueItem]:
        """あなたの作業待ちの条件を、新しく積まれた順に。"""
        tasks = [q for q in self.home_queue() if q.kind == "human"]
        tasks.sort(key=lambda q: (_invert(q.age or ""), q.key))
        return tasks

    def split_tasks(self, now: datetime | None = None) -> tuple[list[QueueItem], list[QueueItem]]:
        """あなたの作業待ちを、STALE_DAYS以内に積まれたものと、それより古いものに分ける（どちらも新しい順）。

        古いものはDashboardで畳む。いつ積まれたか読めないものは新しい側に置く。"""
        cutoff = (now or datetime.now(UTC)) - timedelta(days=STALE_DAYS)
        recent: list[QueueItem] = []
        old: list[QueueItem] = []
        for q in self.your_tasks():
            moment = parse_utc(q.age)
            (old if moment is not None and moment < cutoff else recent).append(q)
        return recent, old

    def is_standalone(self, activity_id: int) -> bool:
        """どの統合にも入っていない（自分も統合でない）作業か。"""
        act = self.activities.get(activity_id) or {}
        if act.get("is_orch"):
            return False
        return not any(node["is_orch"] for node in self.path_of(activity_id))

    def standalone_recent(self, hours: int = STANDALONE_HOURS, cap: int = STANDALONE_CAP) -> tuple[list[dict], int]:
        """どの統合にも入っていない、閉じていない、hours以内に触った作業を新しい順に。

        capまでを返し、残りの数を添える。"""
        found = []
        for act in self.activities.values():
            if act.get("status") == "completed" or not self.is_standalone(act["id"]):
                continue
            touched = act.get("hours_since_touch")
            if not isinstance(touched, int) or touched > hours:
                continue
            found.append(act)
        found.sort(key=lambda a: (_invert(str(a.get("last_touch_at") or "")), a["id"]))
        return found[:cap], max(len(found) - cap, 0)

    @property
    def integrated(self) -> bool:
        """統合を使っているか: 開いた統合か、条件の付いた開いたgoalが1つでもある。

        無ければ（ふつうの作業だけ）、画面は統合の鎖・人の作業待ちの欄を出さず、最近の作業を主に出す。"""
        if self._integrated is None:
            self._integrated = self._find_integration()
        return self._integrated

    def _find_integration(self) -> bool:
        for a in self.activities.values():
            if a.get("status") == "completed" or a.get("status") in RESTING_STATUSES:
                continue
            if a.get("is_orch"):
                return True
            goal = a.get("goal") or {}
            if goal.get("conditions") and not goal.get("closed"):
                return True
        return False

    def stale(self, activity: dict) -> bool:
        """しばらく（14日）触られていない作業か（src.cli.core.work.is_stale）。"""
        key = activity.get("id")
        if not isinstance(key, int):
            return is_stale(activity, self.activities)
        if key not in self._stale:
            self._stale[key] = is_stale(activity, self.activities)
        return self._stale[key]

    def open_work(self) -> tuple[list[dict], list[dict]]:
        """閉じていない・寝かせていない作業を、最近のもの（新しい順）と、しばらく触られていないもの
        （その中も新しい順）に分ける。統合を使っていないときのDashboardの主な欄。"""
        recent: list[dict] = []
        old: list[dict] = []
        for act in self.activities.values():
            if act.get("status") == "completed" or act.get("status") in RESTING_STATUSES or act.get("is_orch"):
                continue
            (old if self.stale(act) else recent).append(act)

        def key(a: dict) -> tuple:
            # 作業中を先に、その中・残りは最後に触ったのが新しい順
            return (0 if node_kind(a) == "live" else 1, _invert(str(a.get("last_touch_at") or "")), a["id"])

        return sorted(recent, key=key), sorted(old, key=stale_sort_key)

    def stuck_elsewhere(self) -> list[dict]:
        """止まっている作業のうち、人の番でも統合でもないもの（Claudeか外部が持っている）。

        しばらく（14日）触られていないものは数えない（一覧で畳んである）。"""
        found = [
            a
            for a in self.activities.values()
            if a.get("stuck")
            and not self.stale(a)
            and node_kind(a) not in YOUR_KINDS
            and (a.get("stop") or {}).get("holder") != "human"
            and not a.get("is_orch")
            and a.get("status") not in RESTING_STATUSES
            and a.get("status") != "completed"
        ]
        return sorted(found, key=stuck_sort_key)

    def running(self) -> list[dict]:
        found = [a for a in self.activities.values() if node_kind(a) in RUNNING_KINDS]

        def key(a: dict) -> tuple:
            session = a.get("session") or {}
            started = str(session.get("started_at") or "")
            # 作業中を先に、その中では動き始めが新しい順
            return (0 if node_kind(a) == "live" else 1, "" if not started else _invert(started), a["id"])

        return sorted(found, key=key)

    def counts(self) -> dict[str, int]:
        queue = self.home_queue()
        return {
            "yours": len(queue),
            "asks": len([q for q in queue if q.kind == "ask"]),
            "tasks": len([q for q in queue if q.kind == "human"]),
            "running": len([a for a in self.activities.values() if node_kind(a) in RUNNING_KINDS]),
            "stuck": len(self.stuck_elsewhere()),
        }

    # ---- 統合 ----

    def orchs(self, *, top_only: bool = True) -> list[dict]:
        """開いた統合。top_onlyなら、他の統合の下に入っていないものだけ。

        あなたの番が下にある統合を先に、その中では最近触った順。"""
        found = []
        for act in self.activities.values():
            if not act.get("is_orch") or act.get("status") == "completed" or act.get("status") in RESTING_STATUSES:
                continue
            if top_only and any(self.activities.get(p, {}).get("is_orch") for p in act.get("parents") or []):
                continue
            found.append(act)
        waiting = self._yours_under_orch()

        def key(a: dict) -> tuple:
            hours = a.get("hours_since_touch")
            return (-waiting.get(a["id"], 0), hours if isinstance(hours, int) else 10**9, a["id"])

        return sorted(found, key=key)

    def _yours_under_orch(self) -> dict[int, int]:
        counts: dict[int, int] = {}
        for q in self.home_queue():
            for node in q.path:
                if node.get("is_orch"):
                    counts[int(node["id"])] = counts.get(int(node["id"]), 0) + 1
        return counts

    def children_in_order(self, orch_id: int) -> list[dict]:
        """統合の子を、依存の深さ（前の作業が多いほど後）の順に。同じ深さなら結んだ順。"""
        orch = self.activities.get(orch_id) or {}
        kids = [k for k in orch.get("children") or [] if k in self.activities]
        layer = layers(kids, {k: [d for d in self.activities[k].get("depends_on") or [] if d in kids] for k in kids})
        position = {k: n for n, k in enumerate(kids)}
        return [self.activities[k] for k in sorted(kids, key=lambda k: (layer[k], position[k]))]

    def chain(self, orch_id: int, here: int | None = None) -> list[Cell]:
        """統合の子を1行の記号にした鎖。最後にゴール（◎）。hereの後ろに「◀ここ」を付ける。"""
        cells: list[Cell] = []
        for kid in self.children_in_order(orch_id):
            cells.append(Cell(node_glyph(kid), node_style(kid), kid["id"]))
            if here is not None and kid["id"] == here:
                cells.append(Cell(glyphs.HERE, YOU))
        cells.append(Cell("─", QUIET))
        orch = self.activities.get(orch_id) or {}
        cells.append(Cell(glyphs.GOAL, DONE if orch.get("status") == "completed" else GOAL, orch_id))
        return cells

    def orch_for_ask_group(self, ask: dict) -> tuple[int | None, str]:
        """askを束ねる見出し: いちばん上の統合（無ければ「どの統合にも入っていない」）。"""
        for node in self.ask_path(ask):
            if node.get("is_orch"):
                return int(node["id"]), str(node.get("title") or "")
        return None, NO_ORCH

    def child_toward(self, orch_id: int, activity_id: int) -> int | None:
        """統合の直下の子のうち、activity_idへの道の上にあるもの（hereに使う）。"""
        path = [int(n["id"]) for n in self.path_of(activity_id)]
        if orch_id in path:
            index = path.index(orch_id)
            if index + 1 < len(path):
                return path[index + 1]
        return None


def group_asks(snapshot: Snapshot, asks: list[dict]) -> list[tuple[int | None, str, list[dict]]]:
    """askを統合ごとにまとめる。まとまりの中は答えると動く数の多い順（数は画面に出さない）。

    まとまりの並びは、中のいちばん大きい「動く数」の多い順。統合に入っていないものは最後。"""
    groups: dict[int | None, tuple[str, list[dict]]] = {}
    for ask in asks:
        orch_id, title = snapshot.orch_for_ask_group(ask)
        groups.setdefault(orch_id, (title, []))[1].append(ask)
    result = []
    for orch_id, (title, members) in groups.items():
        members.sort(key=lambda a: (-int(a.get("unblocks") or 0), str(a.get("first_seen_at") or ""), int(a.get("id_raw") or 0)))
        result.append((orch_id, title, members))
    result.sort(key=lambda g: (g[0] is None, -max(int(a.get("unblocks") or 0) for a in g[2]), g[1]))
    return result


def layers(nodes: list[int], depends_on: dict[int, list[int]]) -> dict[int, int]:
    """依存のいちばん長い道で段を決める（前の作業が無ければ0）。輪になっていても止まる。"""
    result: dict[int, int] = {}
    visiting: set[int] = set()

    def depth(n: int) -> int:
        if n in result:
            return result[n]
        if n in visiting:
            return 0
        visiting.add(n)
        deps = [d for d in depends_on.get(n, []) if d in node_set]
        value = 1 + max((depth(d) for d in deps), default=-1)
        visiting.discard(n)
        result[n] = value
        return value

    node_set = set(nodes)
    for n in nodes:
        depth(n)
    return result


def _invert(text: str) -> str:
    """文字列の並びを逆にするための鍵（新しい時刻ほど前に）。"""
    return "".join(chr(0x10FFFF - ord(c)) for c in text)
