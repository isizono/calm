"""TUIのテストと画面の見本に使う、作り物の作業・askとクライアント。

サーバーの /api/board と同じ形の辞書を組み立てる。親子・依存・答えると動く数は
ここで計算するので、テストは作業とaskを並べるだけでよい。
"""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

from src.cli.core.client import CalmError

KIND_LABELS = {
    "ask": "人の回答待ち",
    "human": "人の作業待ち",
    "dep": "依存先待ち",
    "external": "外部待ち",
    "close": "閉じ忘れ",
    "judge": "判定待ち",
    "children": "子待ち",
    "stalled": "止まってる",
    "unstarted": "振ったが未着手",
    "live": "作業中",
    "working": "進行中",
    "idle": "未着手",
    "resting": "寝かせ",
    "done": "完了",
}
STUCK = {"ask", "human", "dep", "external", "close", "judge", "children", "stalled", "unstarted"}
HOLDERS = {"ask": "human", "human": "human", "external": "external", "stalled": "claude", "dep": "claude", "children": "claude"}


def utc(minutes_ago: float, now: datetime | None = None) -> str:
    moment = (now or datetime.now(UTC)) - timedelta(minutes=minutes_ago)
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def version_of(question: str, context: str | None, choices: list | None) -> str:
    body = json.dumps([question, context, choices], ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


class World:
    """作業とaskを積んで、スナップショットを作る。"""

    def __init__(self) -> None:
        self.acts: dict[int, dict] = {}
        self.asks: dict[int, dict] = {}
        self.children: dict[int, list[int]] = {}
        self.conditions: dict[int, list[dict]] = {}
        self.goal_links: dict[int, list[int]] = {}
        self._cond_id = 900
        self.session_seq = 0

    def act(
        self,
        id: int,
        title: str,
        kind: str = "idle",
        *,
        parent: int | None = None,
        after: tuple[int, ...] = (),
        orch: bool = False,
        status: str | None = None,
        hours: int = 1,
        host: str | None = None,
        started_min: float = 10,
        reason: str = "",
        tags: tuple[str, ...] = ("domain:calm",),
        harness: str = "claude_code",
        alias: str | None = None,
    ) -> dict:
        if status is None:
            status = "completed" if kind == "done" else ("in_progress" if kind in ("live", "working", "ask", "human") else "pending")
        item = {
            "id": id,
            "title": title,
            "status": status,
            "domains": [t.split(":", 1)[1] for t in tags if t.startswith("domain:")],
            "tags": list(tags),
            "created_at": utc(hours * 60 + 120),
            "last_touch_at": utc(hours * 60),
            "hours_since_touch": hours,
            "closed_at": utc(30) if kind == "done" else None,
            "description": f"{title}の背景。",
            "description_truncated": False,
            "stop": {
                "kind": kind,
                "label": KIND_LABELS.get(kind, kind),
                "reason": reason,
                "holder": HOLDERS.get(kind, "none"),
                "since": utc(hours * 60),
                "root_causes": [],
                "root_cause_count": 0,
                "reason_source": "derived",
                "can_claude_act": None,
            },
            "stuck": kind in STUCK,
            "children_summary": None,
            "parents": [],
            "children": [],
            "depends_on": list(after),
            "blocks": [],
            "asks": [],
            "goal": None,
            "last_log": {"title": f"{title}を進めた", "created_at": utc(hours * 60)},
            "log_days": [0, 1, 0, 2, 1, 0, 3, 1, 0, 0, 2, 1, 0, 1],
            "is_orch": orch,
            "unblocks": 0,
            "session": None,
            "sessions": [],
        }
        if kind == "live":
            item["session"] = {
                "host": host or "Mac mini",
                "harness": harness,
                "cwd": "/Users/me/calm",
                "started_at": utc(started_min),
                "last_heartbeat_at": utc(1),
            }
        if kind in ("live", "working", "ask", "human", "stalled") or host:
            self.session_seq += 1
            sid = f"{self.session_seq:04x}" * 8
            item["sessions"] = [
                {
                    "session_id": f"s-{id}",
                    "short_id": sid[:8],
                    "alias": alias,
                    "harness": harness,
                    "host": host or "Mac mini",
                    "alive": kind != "stalled",
                    "last_checkin_at": utc(min(hours * 60, 600)),
                    "last_heartbeat_at": utc(1 if kind != "stalled" else hours * 60),
                }
            ]
        self.acts[id] = item
        if parent is not None:
            self.children.setdefault(parent, []).append(id)
        return item

    def goal_needs(self, owner: int, activity_id: int) -> None:
        """ownerのゴールに、別の作業（多くは別のゴールを持つ作業）を条件として結ぶ。"""
        self.goal_links.setdefault(owner, []).append(activity_id)

    def human_task(self, activity_id: int, statement: str) -> dict:
        self._cond_id += 1
        cond = {
            "id": self._cond_id,
            "statement": statement,
            "actor": "human",
            "state": "open",
            "note": None,
            "bound_type": None,
            "bound_id": None,
            "bound_title": None,
            "bound_status": None,
            "created_at": utc(300),
            "updated_at": utc(300),
        }
        self.conditions.setdefault(activity_id, []).append(cond)
        return cond

    def ask(
        self,
        id: int,
        question: str,
        blocks: int | None,
        *,
        choices: list[str] | None = None,
        recommended: str | None = None,
        context: str = "",
        minutes: float = 90,
        status: str = "open",
    ) -> dict:
        ask = {
            "id_raw": id,
            "question": question,
            "context": context,
            "choices": choices,
            "recommended": recommended,
            "status": status,
            "kind": "normal",
            "triage": None,
            "first_seen_at": utc(minutes),
            "last_seen_at": utc(minutes),
            "occurrence_count": 1,
            "tags": ["domain:calm"],
            "blocks": [],
            "requesters": [],
            "answer_body": None,
            "_blocks": blocks,
        }
        self.asks[id] = ask
        return ask

    # ---- 組み立て ----

    def snapshot(self) -> dict:
        acts = {i: dict(a) for i, a in self.acts.items()}
        for i in acts:
            acts[i]["parents"] = []
            acts[i]["blocks"] = []
            acts[i]["asks"] = []
        for parent, kids in self.children.items():
            acts[parent]["children"] = list(kids)
            conds = [
                {
                    "id": 500 + k,
                    "statement": acts[k]["title"],
                    "actor": "claude",
                    "state": "satisfied" if acts[k]["status"] == "completed" else "open",
                    "bound_type": "activity",
                    "bound_id": k,
                    "bound_status": acts[k]["status"],
                    "created_at": utc(500),
                    "updated_at": utc(500),
                }
                for k in kids
            ]
            acts[parent]["goal"] = {"goal_id": parent, "statement": f"{acts[parent]['title']}を終える", "closed": False, "verdict": None, "conditions": conds}
            for k in kids:
                acts[k]["parents"].append(parent)
            by_kind: dict[str, int] = {}
            for k in kids:
                kind = acts[k]["stop"]["kind"]
                by_kind[kind] = by_kind.get(kind, 0) + 1
            acts[parent]["children_summary"] = {"total": len(kids), "open": len(kids) - by_kind.get("done", 0), "by_kind": by_kind}
        for owner, conds in self.conditions.items():
            goal = acts[owner].get("goal") or {"goal_id": owner, "statement": "", "closed": False, "verdict": None, "conditions": []}
            goal["conditions"] = list(goal["conditions"]) + conds
            acts[owner]["goal"] = goal
        for owner, linked in self.goal_links.items():
            goal = acts[owner].get("goal") or {"goal_id": owner, "statement": f"{acts[owner]['title']}を終える", "closed": False, "verdict": None, "conditions": []}
            goal["conditions"] = list(goal["conditions"]) + [
                {
                    "id": 700 + k,
                    "statement": acts[k]["title"],
                    "actor": "claude",
                    "state": "satisfied" if acts[k]["status"] == "completed" else "open",
                    "bound_type": "activity",
                    "bound_id": k,
                    "bound_status": acts[k]["status"],
                    "created_at": utc(500),
                    "updated_at": utc(500),
                }
                for k in linked
            ]
            acts[owner]["goal"] = goal
        for i, a in acts.items():
            for d in a["depends_on"]:
                acts[d]["blocks"].append(i)

        def downstream(start: int) -> list[int]:
            found: list[int] = []
            stack = list(acts[start]["blocks"])
            while stack:
                n = stack.pop(0)
                if n in found or n == start:
                    continue
                found.append(n)
                stack.extend(acts[n]["blocks"])
            return found

        for i, a in acts.items():
            a["unblocks"] = len([d for d in downstream(i) if acts[d]["status"] != "completed"])

        def waits_on_you(i: int, seen: set[int]) -> bool:
            for d in acts[i]["depends_on"]:
                if d in seen or acts[d]["status"] == "completed":
                    continue
                seen.add(d)
                if acts[d]["stop"]["kind"] in ("ask", "human") or waits_on_you(d, seen):
                    return True
            return False

        for i, a in acts.items():
            if a["stop"]["kind"] == "dep":
                a["stop"] = dict(a["stop"], holder="human" if waits_on_you(i, set()) else "claude")

        def path(activity_id: int) -> list[dict]:
            chain = []
            current: int | None = activity_id
            while current is not None:
                a = acts[current]
                chain.append({"id": current, "title": a["title"], "is_orch": a["is_orch"]})
                current = (a["parents"] or [None])[0]
            return list(reversed(chain))

        asks = []
        for ask_id, raw in self.asks.items():
            ask = {k: v for k, v in raw.items() if k != "_blocks"}
            blocked = raw["_blocks"]
            if blocked is not None:
                a = acts[blocked]
                ask["blocks"] = [{"id_raw": blocked, "title": a["title"], "status": a["status"]}]
                if raw["status"] == "open":
                    a["asks"].append({"id": ask_id, "question": raw["question"], "first_seen_at": raw["first_seen_at"]})
                moved = [d for d in downstream(blocked) if acts[d]["status"] != "completed"]
                ask["path"] = path(blocked)
            else:
                moved = []
                ask["path"] = []
            ask["unblocks"] = len(moved)
            ask["unblocks_ids"] = moved
            ask["version"] = version_of(raw["question"], raw["context"], raw["choices"])
            if raw["status"] == "open":
                asks.append(ask)
        asks.sort(key=lambda a: (-a["unblocks"], a["first_seen_at"]))
        counts: dict[str, int] = {}
        for a in acts.values():
            if a["status"] != "completed":
                counts[a["stop"]["kind"]] = counts.get(a["stop"]["kind"], 0) + 1
        data = {
            "generated_at": utc(0),
            "activities": [acts[i] for i in sorted(acts)],
            "counts": counts,
            "kind_labels": KIND_LABELS,
            "asks": asks,
            "ask_counts": {"open": len(asks), "triage": len([a for a in self.asks.values() if a["status"] == "answered"])},
        }
        data["version"] = hashlib.sha256(json.dumps(data["asks"], ensure_ascii=False, default=str).encode()).hexdigest()[:16]
        return data


def sample_world() -> World:
    """画面の見本とテストに使う、それらしい作業とask。"""
    w = World()
    w.act(1, "CALMの設計思想を根から見直す", "children", orch=True, hours=1)
    w.act(2, "拾い上げ", "done", parent=1)
    w.act(3, "検証基準を決める", "ask", parent=1, after=(2,))
    w.act(4, "円卓 設計限界の見直し", "live", parent=1, after=(2,), host="Mac mini", started_min=12)
    w.act(5, "履歴の監査", "live", parent=1, after=(2,), host="Mac mini", started_min=60)
    w.act(6, "核の数", "dep", parent=1, after=(3,), reason="検証基準を決める（人の回答待ち）")
    w.act(7, "zoneとのやりとり", "children", parent=1, after=(3,), orch=True)
    w.act(8, "zoneの型を書く", "ask", parent=7)
    w.act(9, "往復の試作", "dep", parent=7, after=(8,))
    w.act(10, "zoneの受け入れテスト", "idle", parent=7, after=(9,))
    w.act(12, "E2Eテストを書く", "dep", parent=1, after=(3,))
    w.act(11, "設計思想のまとめ", "dep", parent=1, after=(6, 7, 4, 5, 12))
    w.act(13, "リリース判定", "dep", parent=1, after=(11,))

    w.act(20, "作業・グラフ・askを一つのTUIに", "children", orch=True, hours=0)
    w.act(21, "画面の見本を作る", "done", parent=20)
    w.act(22, "TUIを組む", "live", parent=20, after=(21,), host="MacBook Air", started_min=35)
    w.act(23, "古い画面を消す", "dep", parent=20, after=(22,))

    w.act(30, "Duetの作業管理をCALMで保証する", "children", orch=True, hours=3)
    w.act(31, "ルーターの設定", "human", parent=30)
    w.act(32, "常時起動の確認", "dep", parent=30, after=(31,))
    w.act(33, "LLMラッパー", "stalled", parent=30, hours=6, reason="6時間記録が無い")
    w.act(34, "自動レビューの鍵", "external", parent=30, hours=20, reason="発行待ち")
    w.act(35, "鍵の置き場", "done", parent=30)
    w.act(36, "通知の配線", "dep", parent=30, after=(32, 33))
    w.human_task(31, "ルーターで固定IPを振る")

    w.act(40, "家計の見直し", "ask", hours=30, tags=("domain:life",))
    # どの統合にも入っていない、最近触った作業（後ろにセッションがいる）
    w.act(50, "検索のrecency boostを試す", "live", hours=0, host="Linux", harness="codex", alias="search-tune", started_min=18)
    w.act(51, "README の誤字を直す", "working", hours=2, host="Mac mini", alias="readme-fix")
    w.act(52, "古いログの掃除", "stalled", hours=9, host="Mac mini", reason="9時間記録が無い")

    # ゴールどうしのつながり: 統合のゴールが、別の統合を条件に持つ
    w.goal_needs(30, 20)
    w.goal_needs(1, 30)

    w.ask(
        101,
        "E2Eの約束を確かめるテスト、どちらの基準で進める？",
        3,
        choices=["A 全経路を通す", "B 主要3経路だけ"],
        recommended="A 全経路を通す",
        context=(
            "E2Eで「書いた記録が次のセッションで読める」約束を確かめたい。\n\n"
            "- **全経路**: 時間はかかるが、漏れが無い\n"
            "- **主要3経路**: 今日中に回せる\n\n"
            "どちらでも核の数とzoneの作業はこの基準を待っている。"
        ),
        minutes=200,
    )
    w.ask(
        102,
        "zoneとのやりとり、どちらの形で進める？",
        8,
        choices=["A 型を先に決める", "B 試作で探る"],
        recommended="B 試作で探る",
        context="zoneとCALMの往復を、型から決めるか、まず動かして探るか。",
        minutes=50,
    )
    w.ask(103, "10万円の使い道", 40, choices=["貯める", "機材を買う"], context="今月の余りの使い道。", minutes=2000)
    return w


class FakeClient:
    """CalmClientの代わり。送ったものを覚え、決めた答え（エラー等）を返す。"""

    def __init__(self, world: World | None = None) -> None:
        self.world = world or sample_world()
        self.sent: list[tuple] = []
        self.fail_next: CalmError | None = None
        self.loads = 0
        self.base_url = "http://fake"

    def snapshot(self, include_resting: bool = False) -> dict:
        self.loads += 1
        return self.world.snapshot()

    def _maybe_fail(self) -> None:
        if self.fail_next is not None:
            error, self.fail_next = self.fail_next, None
            raise error

    def answer(self, ask_id: int, answer_body: str, expected_question: str | None = None, expected_version: str | None = None) -> dict:
        self.sent.append(("answer", ask_id, answer_body, expected_version))
        self._maybe_fail()
        ask = self.world.asks[ask_id]
        if expected_version is not None and expected_version != version_of(ask["question"], ask["context"], ask["choices"]):
            error = CalmError("ask was rewritten")
            error.status = 409
            raise error
        ask["status"] = "answered"
        ask["answer_body"] = answer_body
        return {"id_raw": ask_id, "status": "answered", "blocked_activities": [ask["_blocks"]] if ask["_blocks"] else []}

    def withdraw(self, ask_id: int, reason: str) -> dict:
        self.sent.append(("withdraw", ask_id, reason))
        self._maybe_fail()
        self.world.asks[ask_id]["status"] = "withdrawn"
        return {"id_raw": ask_id, "status": "withdrawn"}

    def dismiss(self, ask_id: int, dismiss_reason: str) -> dict:
        self.sent.append(("dismiss", ask_id, dismiss_reason))
        self._maybe_fail()
        return {"id_raw": ask_id, "status": "dismissed"}

    def resolve_condition(self, condition_id: int, state: str, note: str) -> dict:
        self.sent.append(("resolve", condition_id, state, note))
        self._maybe_fail()
        for conds in self.world.conditions.values():
            for c in conds:
                if c["id"] == condition_id:
                    c["state"] = state
        return {"id": condition_id, "state": state}

    def set_status(self, activity_id: int, status: str, reason: str | None = None) -> dict:
        self.sent.append(("status", activity_id, status, reason))
        self._maybe_fail()
        self.world.acts[activity_id]["status"] = status
        return {"id": activity_id, "status": status}

    def rename(self, activity_id: int, title: str) -> dict:
        self.sent.append(("rename", activity_id, title))
        self._maybe_fail()
        self.world.acts[activity_id]["title"] = title
        return {"activity_id": activity_id, "title": title, "status": self.world.acts[activity_id]["status"]}

    def send_message(self, activity_id: int, text: str, session_id: str | None = None, alias: str | None = None) -> dict:
        self.sent.append(("message", activity_id, text, session_id))
        self._maybe_fail()
        return {"ask_id": 999, "activity_id": activity_id, "delivery": "ask_waiter", "target": {"session_id": session_id}}

    def list_asks(self, view: str) -> dict:
        snap = self.world.snapshot()
        if view == "open":
            return {"asks": snap["asks"], "total_count": len(snap["asks"])}
        answered = [
            {k: v for k, v in a.items() if k != "_blocks"} | {"blocks": [], "path": []}
            for a in self.world.asks.values()
            if a["status"] != "open"
        ]
        return {"asks": answered, "total_count": len(answered)}

    def progress(self, activity_id: int) -> dict:
        title = self.world.acts[activity_id]["title"]
        return {
            "logs": [{"title": f"{title}を進めた", "excerpt": "ここまで進めた。次は残りを片付ける。", "created_at": utc(20)}],
            "decisions": [],
            "materials": [],
            "sessions": [],
            "prs": [],
            "branches": [],
        }


# ---- ふだんの使い手の形 ----
# 統合を作らず（goalの依存も無い）、作業を閉じずに溜めていく使い方。

REGULAR_TITLES = [
    # (id, 題, 止まり方, 最後に触ってからの時間, 機械, 担い手, ドメイン)
    (201, "ログイン画面のバリデーションを直す", "live", 0, "MacBook Pro", "claude_code", "app"),
    (202, "決済APIのリトライを入れる", "live", 0, "dev-linux", "codex", "app"),
    (203, "CIのキャッシュが効かない件", "working", 3, "MacBook Pro", "claude_code", "infra"),
    (204, "READMEのセットアップ手順を更新", "stalled", 20, "MacBook Pro", "claude_code", "docs"),
    (205, "通知メールの文面を見直す", "ask", 5, None, "claude_code", "app"),
    (206, "Terraformのstateを分割する", "ask", 26, None, "claude_code", "infra"),
    (207, "Slack連携のトークン更新", "stalled", 40, "MacBook Pro", "claude_code", "infra"),
    (208, "検索のインデックス再構築", "idle", 50, None, "claude_code", "app"),
    (209, "ダークモードの配色を詰める", "idle", 70, None, "claude_code", "app"),
    (210, "依存パッケージの更新", "stalled", 100, "dev-linux", "codex", "infra"),
    (211, "週報のテンプレを作る", "idle", 150, None, "claude_code", "docs"),
    (212, "E2Eテストのflakyを潰す", "stalled", 200, "dev-linux", "codex", "app"),
    (213, "請求書PDFのレイアウト崩れ", "idle", 260, None, "claude_code", "app"),
    (214, "社内勉強会の資料", "idle", 290, None, "claude_code", "docs"),
    (215, "ステージングのDBを入れ替える", "idle", 330, None, "claude_code", "infra"),
]

# 古いまま開いている作業の題（番号を付けて300件に増やす）
OLD_TITLE_STEMS = [
    "バッチの失敗を調べる", "画面の文言を直す", "管理画面の権限を整理", "ログの出し方を揃える",
    "APIの型を書き直す", "テストを足す", "設定ファイルの整理", "古いブランチの掃除",
    "パフォーマンス計測", "エラーメッセージの改善", "ドキュメントの誤字", "監視のアラート調整",
]


def regular_world(old: int = 0, seed: int = 7) -> World:
    """ふだんの使い手のデータ。統合もgoalの依存も無い、ふつうの作業が15件ほど。

    oldを渡すと、1〜12か月触られていない pending・in_progress の作業をその数だけ足す
    （閉じずに溜まった作業）。"""
    import random

    rng = random.Random(seed)
    w = World()
    for id, title, kind, hours, host, harness, domain in REGULAR_TITLES:
        alias = None
        w.act(
            id, title, kind, hours=hours, host=host, harness=harness, alias=alias,
            started_min=25 if harness == "codex" else 8, tags=(f"domain:{domain}", "intent:build"),
            reason="in_progressのまま触られていない" if kind == "stalled" else "",
        )
        if host is None:
            # askで止まっているだけの作業は、後ろのセッションを持たない
            w.acts[id]["sessions"] = []
    for n in range(old):
        id = 1000 + n
        hours = rng.randint(24 * 30, 24 * 365)
        status = rng.choice(("pending", "pending", "in_progress"))
        kind = "stalled" if status == "in_progress" else "idle"
        title = f"{OLD_TITLE_STEMS[n % len(OLD_TITLE_STEMS)]} その{n // len(OLD_TITLE_STEMS) + 1}"
        w.act(id, title, kind, status=status, hours=hours, tags=(f"domain:{rng.choice(('app', 'infra', 'docs'))}", "intent:build"),
              reason="in_progressのまま触られていない" if kind == "stalled" else "")
        w.acts[id]["sessions"] = []
        w.acts[id]["log_days"] = [0] * 14
    w.ask(
        301,
        "通知メールの件名、どちらにする？",
        205,
        choices=["A 【重要】を付ける", "B 付けない"],
        recommended="B 付けない",
        context="開封率を上げたいが、毎回【重要】だと埋もれる。",
        minutes=5 * 60,
    )
    w.ask(302, "stateの分け方、環境ごと？サービスごと？", 206, choices=["環境ごと", "サービスごと"], context="今は1つのstateに全部入っている。", minutes=26 * 60)
    return w
