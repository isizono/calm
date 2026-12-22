"""/api/board を持たない前の版のCALMサーバーにつないだときの読み替え。

前の版のサーバーにも作業の一覧（/api/activities/board）とaskの一覧（/api/asks）はあるので、
その2つからTUIが読むスナップショットを手元で組み立てる。サーバーが足すはずの項目のうち、
一覧の中身から決まるもの（統合か・答えると動く作業の数・統合からの道・問いの版）は
サーバーと同じ規則でここで計算する。セッションの情報（session・sessions）は前の版の一覧に
無いので空にする。組み立てたスナップショットには ``legacy_server: True`` を付け、画面は
前の版にない操作（題の付け直し・セッションへの一言）を出さない。

計算の規則は src/services/work_board_service.py（_is_orch・_downstream・_ask_path・
build_snapshot_with_conn）と src/services/ask_service.py（ask_version）に合わせる。
TUIはサーバーのモジュールを読み込まずに動くよう、ここに小さく書き直している。
"""
from __future__ import annotations

import hashlib
import json

LEGACY_KEY = "legacy_server"


def is_orch(activity: dict) -> bool:
    """統合（まとめ役）か。`orch` タグか「[統合]」で始まる題で見分ける。"""
    return "orch" in (activity.get("tags") or []) or str(activity.get("title") or "").startswith("[統合]")


def downstream(start: int, blocks: dict[int, list[int]]) -> list[int]:
    """startの完了を（依存をたどって）待っている作業。start自身は含めない。並びはたどった順。"""
    found: list[int] = []
    seen = {start}
    stack = list(reversed(blocks.get(start, [])))
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        found.append(node)
        stack.extend(reversed(blocks.get(node, [])))
    return found


def ask_path(activity_id: int, by_id: dict[int, dict]) -> list[dict]:
    """いちばん上の統合からその作業までの道（上から順）。親が複数あれば統合の親を先に選ぶ。"""
    path = [activity_id]
    seen = {activity_id}
    node = activity_id
    while True:
        parents = [p for p in (by_id.get(node) or {}).get("parents") or [] if p in by_id and p not in seen]
        if not parents:
            break
        parents.sort(key=lambda p: (not by_id[p]["is_orch"], p))
        node = parents[0]
        seen.add(node)
        path.append(node)
    return [{"id": i, "title": by_id[i]["title"], "is_orch": by_id[i]["is_orch"]} for i in reversed(path) if i in by_id]


def ask_version(question: str | None, context: str | None, choices: object) -> str:
    """人が読んだ問いの版。問い・背景・選択肢のどれかが変われば変わる短い文字列。"""
    if isinstance(choices, str):
        try:
            choices = json.loads(choices)
        except ValueError:
            pass
    payload = json.dumps([question or "", context or "", choices or []], ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def build_snapshot(board: dict, asks: dict, triage_count: int) -> dict:
    """作業の一覧とaskの一覧から、/api/board と同じ形のスナップショットを組み立てる。

    board: /api/activities/board の応答。asks: /api/asks?status=open の応答。
    triage_count: 回答済みで振り分け前のaskの数。
    """
    activities = [dict(a) for a in board.get("activities") or []]
    by_id = {a["id"]: a for a in activities}
    blocks_map = {a["id"]: list(a.get("blocks") or []) for a in activities}
    for act in activities:
        act["is_orch"] = is_orch(act)
        act["unblocks"] = len(
            [d for d in downstream(act["id"], blocks_map) if (by_id.get(d) or {}).get("status") != "completed"]
        )
        act.setdefault("session", None)
        act.setdefault("sessions", [])
    listed = [dict(q) for q in asks.get("asks") or []]
    for ask in listed:
        blocked = [b.get("id_raw") for b in ask.get("blocks") or [] if b.get("status") != "completed"]
        moved: list[int] = []
        for b in blocked:
            for d in downstream(b, blocks_map):
                if d not in moved and d not in blocked and (by_id.get(d) or {}).get("status") != "completed":
                    moved.append(d)
        ask["unblocks"] = len(moved)
        ask["unblocks_ids"] = moved
        ask["path"] = ask_path(blocked[0], by_id) if blocked and blocked[0] in by_id else []
        ask["version"] = ask_version(ask.get("question"), ask.get("context"), ask.get("choices"))
    snapshot = {
        "generated_at": board.get("generated_at"),
        "activities": activities,
        "counts": board.get("counts") or {},
        "kind_labels": board.get("kind_labels") or {},
        "asks": listed,
        "ask_counts": {"open": int(asks.get("total_count") or len(listed)), "triage": int(triage_count)},
    }
    body = json.dumps(
        {k: v for k, v in snapshot.items() if k != "generated_at"}, ensure_ascii=False, sort_keys=True, default=str
    )
    snapshot["version"] = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    snapshot[LEGACY_KEY] = True
    return snapshot
