"""本人が答える番の数え方と並べ方。作業ボード・受け箱（askの一覧）・全体の一覧が同じものを使う。

数えるもの（human_waiting）:
- asks: 開いている問い。聞かずにおすすめで決めた問い（ask_lines）は答え済みなので入らない
- conditions: 判定前のgoalの、開いている人の条件のうち、問いにも記録にも結ばれていないもの。
  問いに結ばれた条件は問いの側で1件と数える。作業に結ばれた条件は、その作業が未着手（人がやる作業。
  盤でも人の番）のときだけ数える。作業が全部閉じた・棚上げされたgoalの条件は、
  答えても動く作業が無いので数えない

並べ方（order_key）は、上から順に比べる:
1. 期限が過ぎた・DUE_SOON_DAYS日以内のもの（近い順）
2. 止めている作業の数が多い順。問いが止める作業に加え、依存で待つ作業と上の計画までたどって数える
3. 取り消せないもの（問いを積む時の risks に irreversible があるもの）
4. 期限のあるもの（近い順）
5. 本人に聞いた問いのあるもの（作業ボードだけで効く。askの一覧は全部が問い）。問いの無い人の番は、
   「急がない」「話が出たら再開」のような書かれた理由だけのものが多く、待った日数が長くても
   答えれば進む問いより先に出さないため
6. 待った日数の長い順

作業ボードは、問いのある作業をaskの一覧の並び（rank_open_asks）のまま並べる。

件数で順が決まる理由は order_reason が短い言葉にする。
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime

from src.services import wait_evidence_service

DUE_SOON_DAYS = 3
# 並べた理由を付ける件数（上から）
REASON_TOP = 3
_MOVING_STATUSES = ("pending", "in_progress")


@dataclass(frozen=True)
class Wait:
    """人の番1件。activity_ids は直接止めている作業。"""

    activity_ids: tuple[int, ...]
    since: str | None
    irreversible: bool = False
    due_on: str | None = None
    repeats: int = 1
    asked: bool = False


@dataclass(frozen=True)
class RankedAsk:
    """人に見せる順に並べた問い1件。position は並びの中の位置（0から）。"""

    id: int
    position: int
    key: tuple
    reason: str


def parse_due_on(value: object) -> str | None:
    """add_askのdue_on（YYYY-MM-DD）を確かめる。渡されなければNone、不正ならValueError。"""
    if value is None:
        return None
    if isinstance(value, str) and _date(value) is not None and len(value) == 10:
        return value
    raise ValueError("due_on must be a date in YYYY-MM-DD")


def is_irreversible(risks: str | None) -> bool:
    """asks.risks（JSON配列の文字列）に「戻せない」があるか。"""
    return '"irreversible"' in (risks or "")


def _date(text: str | None) -> date | None:
    try:
        return date.fromisoformat(text) if text else None
    except ValueError:
        return None


def days_waited(since: str | None, now: datetime) -> int:
    try:
        start = datetime.strptime((since or "")[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return 0
    return max((now - start).days, 0)


class BlockedCounts:
    """作業ごとに、それが止まると待たされる開いた作業（自分を含む）を数える。"""

    def __init__(self, conn: sqlite3.Connection):
        marks = ",".join("?" * len(_MOVING_STATUSES))
        self._open = {
            r[0] for r in conn.execute(f"SELECT id FROM activities WHERE status IN ({marks})", _MOVING_STATUSES)
        }
        self._waiters: dict[int, set[int]] = {}
        for blocker, waiter in conn.execute(
            """
            SELECT dependency_id, dependent_id FROM activity_dependencies
            UNION
            SELECT gc.bound_id, ga.activity_id FROM goal_conditions gc
            JOIN goals g ON g.id = gc.goal_id AND g.closed = 0
            JOIN goal_activities ga ON ga.goal_id = gc.goal_id
            WHERE gc.bound_type = 'activity' AND gc.state = 'open'
            """
        ):
            self._waiters.setdefault(blocker, set()).add(waiter)

    def count(self, activity_ids: Iterable[int]) -> int:
        seen: set[int] = set()
        stack = [i for i in activity_ids if i in self._open]
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            stack.extend(w for w in self._waiters.get(node, ()) if w in self._open)
        return len(seen)


def order_key(wait: Wait, blocked: int, now: datetime) -> tuple:
    due = _date(wait.due_on)
    left = (due - now.astimezone().date()).days if due else None
    urgent = left is not None and left <= DUE_SOON_DAYS
    return (
        (0, left) if urgent else (1, 0),
        -blocked,
        not wait.irreversible,
        (1, 0) if left is None else (0, left),
        not wait.asked,
        -days_waited(wait.since, now),
        -wait.repeats,
    )


def order_reason(wait: Wait, blocked: int, now: datetime) -> str:
    """なぜ上に来たか。「期限12/31・4件を止めている・取り消せない・5日待ち」。"""
    parts = []
    due = _date(wait.due_on)
    if due is not None:
        late = due < now.astimezone().date()
        parts.append(f"期限{due.month}/{due.day}" + ("を過ぎた" if late else ""))
    if blocked > 1:
        parts.append(f"{blocked}件を止めている")
    if wait.irreversible:
        parts.append("取り消せない")
    days = days_waited(wait.since, now)
    if days:
        parts.append(f"{days}日待ち")
    return "・".join(parts)


def human_waiting(conn: sqlite3.Connection) -> dict:
    """本人が答える件数。total = asks + conditions。"""
    asks = conn.execute("SELECT COUNT(*) FROM asks WHERE status = 'open'").fetchone()[0]
    conditions = conn.execute(
        f"""
        SELECT COUNT(*) FROM goal_conditions gc JOIN goals g ON g.id = gc.goal_id
        WHERE {wait_evidence_service.HUMAN_WAIT_CONDITION_WHERE}
          AND COALESCE(gc.bound_type, '') NOT IN ('decision', 'log', 'material')
          AND (COALESCE(gc.bound_type, '') != 'activity' OR (
              EXISTS (SELECT 1 FROM activities child WHERE child.id = gc.bound_id AND child.status = 'pending')
              AND NOT EXISTS (
                  SELECT 1 FROM ask_blocks ab JOIN asks k ON k.id = ab.ask_id
                  WHERE ab.activity_id = gc.bound_id AND k.status = 'open'
              )
          ))
          AND NOT (COALESCE(gc.bound_type, '') = 'ask' AND EXISTS (SELECT 1 FROM asks WHERE id = gc.bound_id AND status = 'open'))
          AND EXISTS (
              SELECT 1 FROM goal_activities ga JOIN activities a ON a.id = ga.activity_id
              WHERE ga.goal_id = gc.goal_id AND a.status NOT IN ('completed', 'shelved')
          )
        """
    ).fetchone()[0]
    return {"total": asks + conditions, "asks": asks, "conditions": conditions}


def rank_asks(conn: sqlite3.Connection, rows: list[sqlite3.Row], now: datetime | None = None) -> list[tuple[int, str]]:
    """askの行を人に見せる順に並べ、(id, 並べた理由) を返す。

    行には id・risks・due_on・first_seen_at・last_seen_at・occurrence_count が要る。
    """
    return [(r.id, r.reason) for r in _rank(conn, rows, BlockedCounts(conn), now or datetime.now(UTC))]


def rank_open_asks(conn: sqlite3.Connection, counts: BlockedCounts, now: datetime) -> dict[int, RankedAsk]:
    """openの問い全部を rank_asks と同じ順に並べ、問いのidから引けるようにして返す。"""
    rows = conn.execute(
        "SELECT id, risks, due_on, first_seen_at, last_seen_at, occurrence_count FROM asks WHERE status = 'open'"
    ).fetchall()
    return {r.id: r for r in _rank(conn, rows, counts, now)}


def _rank(conn: sqlite3.Connection, rows: list[sqlite3.Row], counts: BlockedCounts, now: datetime) -> list[RankedAsk]:
    blocks: dict[int, list[int]] = {}
    for ask_id, activity_id in conn.execute("SELECT ask_id, activity_id FROM ask_blocks"):
        blocks.setdefault(ask_id, []).append(activity_id)
    ranked = []
    for r in rows:
        wait = Wait(
            activity_ids=tuple(blocks.get(r["id"], ())),
            since=r["first_seen_at"],
            irreversible=is_irreversible(r["risks"]),
            due_on=r["due_on"],
            repeats=r["occurrence_count"] or 1,
            asked=True,
        )
        blocked = counts.count(wait.activity_ids)
        ranked.append((order_key(wait, blocked, now), r["last_seen_at"] or "", r["id"], order_reason(wait, blocked, now)))
    # 同じ重さなら、これまでどおり最後に積まれたものから
    ranked.sort(key=lambda x: (x[1], x[2]), reverse=True)
    ranked.sort(key=lambda x: x[0])
    return [RankedAsk(ask_id, n, key, reason) for n, (key, _, ask_id, reason) in enumerate(ranked)]
