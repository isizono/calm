"""DuetのタスクとCALMのアクティビティを突き合わせ、直す手順を決める（決定的）。

Duetのタスク一覧（list_project_tasksの結果）と、CALMのduet-taskアクティビティ
（説明1行目に「Duetタスク: <id>」）を読み、次の直し方をJSONで出す。
判断はこのスクリプトが全部持ち、呼び出し側（Duetの定期実行）は出てきた
手順をそのままCALMのツールで実行するだけにする。

    missing      開いているタスクにアクティビティが無い → 作る
    closed       タスクが閉じたのにアクティビティが開いている → 閉じる
    duplicate    同じタスクに開いたアクティビティが複数 → 知らせるだけ（本体と分けた子作業のことがあるので閉じない）
    holder       タスクが誰の番かとCALMの止まり方が食い違う → stop_reasonを合わせる

stop_reasonは「Duet: 」で始まるもの（このスクリプトが付けたもの）だけ書き換える。
人や別の仕組みが付けた止まり理由には触らない。

使い方:
    python scripts/duet_reconcile.py tasks.json activities.json > plan.json
手元専用（Duetの運用スクリプト）。製品には入れない。
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any

TASK_RE = re.compile(r"Duetタスク:\s*(u[0-9a-f]{32})")
MANAGED_PREFIX = "Duet: "
OPEN_STATUSES = {"pending", "in_progress", "snoozed"}


def task_id_of(activity: dict) -> str | None:
    m = TASK_RE.search(activity.get("description") or "")
    return m.group(1) if m else None


def wanted_stop(task: dict) -> tuple[str, str] | None:
    """タスクの状態から、CALMに出すべき止まり方（reason, holder）。止まっていなければNone。"""
    if task.get("whose") == "person":
        if task.get("section") == "waiting":
            return (MANAGED_PREFIX + "ほかの人の返事待ち", "external")
        return (MANAGED_PREFIX + "本人の番", "human")
    if task.get("proposed_done"):
        return (MANAGED_PREFIX + "終わったか本人の確認待ち", "human")
    return None


def _keep(acts: list[dict]) -> dict:
    """重複のうち残す1つ。in_progressを優先し、次に新しく更新されたもの、最後に若い番号。"""
    return sorted(
        acts,
        key=lambda a: (a.get("status") != "in_progress", -(_ts(a.get("updated_at"))), a["id"]),
    )[0]


def _ts(value: Any) -> float:
    from datetime import datetime

    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def plan(tasks: list[dict], activities: list[dict]) -> list[dict]:
    open_tasks = {t["id"]: t for t in tasks if not t.get("done")}
    by_task: dict[str, list[dict]] = {}
    for a in activities:
        tid = task_id_of(a)
        if tid and a.get("status") in OPEN_STATUSES:
            by_task.setdefault(tid, []).append(a)

    steps: list[dict] = []
    for tid, task in sorted(open_tasks.items()):
        acts = by_task.get(tid, [])
        if not acts:
            steps.append(
                {
                    "kind": "missing",
                    "task_id": tid,
                    "action": "add_activity",
                    "args": {
                        "title": task["title"][:35],
                        "description": f"Duetタスク: {tid}\n{task['title']}",
                        "tags": ["domain:calm" if task.get("project", "").startswith("CALM") else "domain:duet",
                                 "duet-task", "intent:chore"],
                    },
                    # 作ったアクティビティに続けて付ける止まり方（無ければNone）
                    "then_stop": wanted_stop(task),
                }
            )
            continue
        keep = _keep(acts)
        if len(acts) > 1:
            steps.append(
                {
                    "kind": "duplicate",
                    "task_id": tid,
                    "action": "report",
                    "args": {"activity_ids": sorted(a["id"] for a in acts), "keep": keep["id"]},
                }
            )
        want = wanted_stop(task)
        have = keep.get("stop_reason") or ""
        managed = have.startswith(MANAGED_PREFIX) or not have
        # 作業ボードが既に同じ持ち手で止まって見せている（askなどから導いた止まり）なら書かない
        board_ok = want is not None and keep.get("board_holder") == want[1]
        if want and managed and not board_ok and (have != want[0] or keep.get("stop_holder") != want[1]):
            steps.append(
                {
                    "kind": "holder",
                    "task_id": tid,
                    "action": "update_activity",
                    "args": {"activity_id": keep["id"], "stop_reason": want[0], "stop_holder": want[1]},
                }
            )
        elif not want and have.startswith(MANAGED_PREFIX):
            steps.append(
                {
                    "kind": "holder",
                    "task_id": tid,
                    "action": "update_activity",
                    "args": {"activity_id": keep["id"], "stop_reason": ""},
                }
            )

    for tid, acts in sorted(by_task.items()):
        if tid in open_tasks:
            continue
        for a in acts:
            steps.append(
                {
                    "kind": "closed",
                    "task_id": tid,
                    "action": "update_activity",
                    "args": {
                        "activity_id": a["id"],
                        "status": "completed",
                        "closed_by": "user",
                        "closed_reason": "Duetのタスクが閉じた",
                    },
                }
            )
    return steps


def main(argv: list[str]) -> int:
    tasks_doc = json.load(open(argv[1], encoding="utf-8"))
    tasks = tasks_doc["tasks"] if isinstance(tasks_doc, dict) else tasks_doc
    acts_doc = json.load(open(argv[2], encoding="utf-8"))
    acts = acts_doc["activities"] if isinstance(acts_doc, dict) else acts_doc
    print(json.dumps(plan(tasks, acts), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
