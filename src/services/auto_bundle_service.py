"""同じテーマの作業を、頼まれなくても「[統合]」の作業へ自動で束ねる。

check_inの通知を組むときに呼ばれ、2つのことをする。

- 束ねる（bundle_with_conn）: 同じdomainの中で同じ素タグを持つ未完了の作業が
  CALM_AUTO_BUNDLE_MIN件（既定3）以上あれば、「[統合] <タグ>」の作業とgoalを作り、
  子ごとにClaudeの条件を1つ置いて子に結ぶ。同じdomain・同じタグの自動の束が開いて
  いれば、新しく作らずにそこへ足す。
- 片付ける（settle_with_conn）: 子が閉じたら条件を閉じ（完了はsatisfied、棚上げは
  waived）、条件が全部閉じた束はgoalを判定して閉じる。

束ねる作業は、どのgoalの条件にも結ばれていない（状態を問わない）ものだけにする。
束から外したい子は、その条件をwaivedにすれば、二度と束ねられない。束そのものが
要らなければ、束の作業を棚上げにすれば残りの条件をwaivedにして子を放す。

自動の束はgoalのhandleの頭（AUTO_BUNDLE_HANDLE_PREFIX）と素タグ auto-bundle で
見分ける。orchタグは付けない（orch skillの進め方を走らせないため）。
"""
import sqlite3
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from src import config
from src.db import inserted_row_id
from src.services import goal_service
from src.services.oneoff_autoclose_service import AUTO_BUNDLE_HANDLE_PREFIX
from src.services.tag_service import ensure_tag_ids, link_tags

AUTO_BUNDLE_TAG = "auto-bundle"
# 1回の呼び出しで新しく作る束の数。一度に大量の束が生えて一覧が埋まらないように
MAX_NEW_BUNDLES = 2
# 素タグがそのdomainの未完了の作業のこの割合を超えるなら、テーマとしては広すぎるので束ねない
MAX_TAG_SHARE = 1 / 3
TITLE_MAX_LEN = 35

_OPEN_STATUSES = ("pending", "in_progress", "snoozed")
_CANDIDATE_STATUSES = ("pending", "in_progress")
# 束ねる理由にしない素タグ（束そのものの目印・統合の目印）
_IGNORED_TAGS = frozenset({AUTO_BUNDLE_TAG, "orch"})
_TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
_LAST_TOUCH = "MAX(a.updated_at, COALESCE(a.last_heartbeat_at, ''))"
_IS_AUTO_BUNDLE_GOAL = "substr(g.handle, 1, length(:prefix)) = :prefix"

_BUNDLE_DESCRIPTION = (
    "同じタグ「{tag}」が付いた作業を、CALMが自動で束ねた統合の作業。"
    "子はgoalの条件に結んである。\n"
    "- 違う作業が入っていたら、goalでその条件をwaivedにする（外れて、二度と束ねられない）\n"
    "- 束ごと要らなければ、この作業を棚上げ（shelved）にする（子は放される）\n"
    "- 題と説明は言い直してよい\n"
    "子が全部閉じたら、この作業も自動で閉じる。"
)
_SETTLED_SHELVED_NOTE = "子が完了せずに閉じたので自動で外した"
_RELEASED_NOTE = "束が閉じられたので自動で放した"
_RELEASED_GOAL_NOTE = "束の作業が閉じられたので、束ねた作業を放して閉じた"


def _now_text(now: datetime) -> str:
    return now.astimezone(UTC).strftime(_TIMESTAMP_FORMAT)


def _cutoff(now: datetime, days: int) -> str:
    return _now_text(now - timedelta(days=days))


def _bundle_title(tag: str) -> str:
    title = f"[統合] {tag}"
    return title if len(title) <= TITLE_MAX_LEN else title[: TITLE_MAX_LEN - 1] + "…"


def _candidates(conn: sqlite3.Connection, now: datetime) -> list[sqlite3.Row]:
    """束ねてよい作業（どの束・goal条件にも入っていない、最近動いた未完了の作業）。"""
    placeholders = ",".join("?" * len(_CANDIDATE_STATUSES))
    return conn.execute(
        f"""
        SELECT a.id, a.title FROM activities a
        WHERE a.status IN ({placeholders})
          AND {_LAST_TOUCH} >= ?
          AND a.title NOT LIKE '[統合]%'
          AND NOT EXISTS (
              SELECT 1 FROM activity_tags at JOIN tags t ON t.id = at.tag_id
              WHERE at.activity_id = a.id AND t.namespace = '' AND t.name IN ('orch', ?)
          )
          AND NOT EXISTS (
              SELECT 1 FROM goal_conditions gc
              WHERE gc.bound_type = 'activity' AND gc.bound_id = a.id
          )
        ORDER BY a.id
        """,
        (*_CANDIDATE_STATUSES, _cutoff(now, config.AUTO_BUNDLE_RECENT_DAYS), AUTO_BUNDLE_TAG),
    ).fetchall()


def _tag_rows(conn: sqlite3.Connection, activity_ids: list[int]) -> dict[int, dict]:
    """activity id → {"domains": {名前}, "themes": {名前}}（themesはarchivedでない素タグ）。"""
    found: dict[int, dict] = {i: {"domains": set(), "themes": set()} for i in activity_ids}
    if not activity_ids:
        return found
    placeholders = ",".join("?" * len(activity_ids))
    rows = conn.execute(
        f"""
        SELECT at.activity_id, t.namespace, t.name, t.archived_at
        FROM activity_tags at JOIN tags t ON t.id = at.tag_id
        WHERE at.activity_id IN ({placeholders}) AND t.namespace IN ('', 'domain')
        """,
        activity_ids,
    ).fetchall()
    for r in rows:
        if r["namespace"] == "domain":
            found[r["activity_id"]]["domains"].add(r["name"])
        elif r["archived_at"] is None and r["name"] not in _IGNORED_TAGS:
            found[r["activity_id"]]["themes"].add(r["name"])
    return found


def _open_counts(conn: sqlite3.Connection) -> tuple[dict[str, int], dict[tuple[str, str], int]]:
    """domainごとの未完了の作業数と、(domain, 素タグ)ごとの未完了の作業数。"""
    placeholders = ",".join("?" * len(_OPEN_STATUSES))
    rows = conn.execute(
        f"""
        SELECT a.id, t.namespace, t.name FROM activities a
        JOIN activity_tags at ON at.activity_id = a.id JOIN tags t ON t.id = at.tag_id
        WHERE a.status IN ({placeholders}) AND t.namespace IN ('', 'domain')
        """,
        _OPEN_STATUSES,
    ).fetchall()
    domains: dict[int, set[str]] = defaultdict(set)
    themes: dict[int, set[str]] = defaultdict(set)
    for r in rows:
        (domains if r["namespace"] == "domain" else themes)[r["id"]].add(r["name"])
    per_domain: dict[str, int] = defaultdict(int)
    per_pair: dict[tuple[str, str], int] = defaultdict(int)
    for activity_id, names in domains.items():
        for d in names:
            per_domain[d] += 1
            for t in themes.get(activity_id, ()):
                per_pair[(d, t)] += 1
    return per_domain, per_pair


def _open_bundles(conn: sqlite3.Connection) -> dict[tuple[str, str], dict]:
    """開いている自動の束。(domain, テーマのタグ) → {"activity_id", "goal_id"}。"""
    rows = conn.execute(
        f"""
        SELECT a.id AS activity_id, g.id AS goal_id, t.namespace, t.name
        FROM goals g
        JOIN goal_activities ga ON ga.goal_id = g.id
        JOIN activities a ON a.id = ga.activity_id
        JOIN activity_tags at ON at.activity_id = a.id JOIN tags t ON t.id = at.tag_id
        WHERE g.closed = 0 AND {_IS_AUTO_BUNDLE_GOAL}
          AND a.status IN ('pending', 'in_progress', 'snoozed')
          AND t.namespace IN ('', 'domain')
        ORDER BY a.id
        """,
        {"prefix": AUTO_BUNDLE_HANDLE_PREFIX},
    ).fetchall()
    by_activity: dict[int, dict] = {}
    for r in rows:
        entry = by_activity.setdefault(
            r["activity_id"],
            {"activity_id": r["activity_id"], "goal_id": r["goal_id"], "domains": set(), "themes": set()},
        )
        if r["namespace"] == "domain":
            entry["domains"].add(r["name"])
        elif r["name"] not in _IGNORED_TAGS:
            entry["themes"].add(r["name"])
    bundles: dict[tuple[str, str], dict] = {}
    for entry in by_activity.values():
        for d in entry["domains"]:
            for t in entry["themes"]:
                bundles.setdefault((d, t), entry)
    return bundles


def _still_free(conn: sqlite3.Connection, activity_id: int) -> bool:
    """書き込む直前の見直し: まだどのgoal条件にも結ばれていないか。"""
    return (
        conn.execute(
            "SELECT 1 FROM goal_conditions WHERE bound_type = 'activity' AND bound_id = ?",
            (activity_id,),
        ).fetchone()
        is None
    )


def _add_condition(conn: sqlite3.Connection, goal_id: int, child_id: int, child_title: str) -> None:
    conn.execute(
        """
        INSERT INTO goal_conditions (goal_id, statement, actor, state, bound_type, bound_id)
        VALUES (?, ?, 'claude', 'open', 'activity', ?)
        """,
        (goal_id, f"「{child_title}」が閉じている", child_id),
    )


def _create_bundle(
    conn: sqlite3.Connection, domain: str, tag: str, children: list[sqlite3.Row], now: datetime
) -> int:
    now_text = _now_text(now)
    cursor = conn.execute(
        "INSERT INTO activities (title, description, status, created_at, updated_at) "
        "VALUES (?, ?, 'pending', ?, ?)",
        (_bundle_title(tag), _BUNDLE_DESCRIPTION.format(tag=tag), now_text, now_text),
    )
    activity_id = inserted_row_id(cursor)
    tag_ids = ensure_tag_ids(
        conn, [("domain", domain), ("intent", "discuss"), ("", tag), ("", AUTO_BUNDLE_TAG)]
    )
    link_tags(conn, "activity_tags", "activity_id", activity_id, tag_ids)
    cursor = conn.execute(
        "INSERT INTO goals (handle, statement) VALUES (?, ?)",
        (f"{AUTO_BUNDLE_HANDLE_PREFIX}{activity_id}", f"タグ「{tag}」の束ねた作業がどれも閉じている"),
    )
    goal_id = inserted_row_id(cursor)
    conn.execute(
        "INSERT INTO goal_activities (activity_id, goal_id) VALUES (?, ?)", (activity_id, goal_id)
    )
    for child in children:
        _add_condition(conn, goal_id, child["id"], child["title"])
    return activity_id


def bundle_with_conn(conn: sqlite3.Connection, now: datetime) -> list[dict]:
    """束ねて、作った束・足した束を返す。全部を1つの書き込みで行う。

    Returns:
        [{"id", "title", "tag", "created"(bool), "children": [題, ...]}, ...]
    """
    if not config.AUTO_BUNDLE:
        return []
    candidates = _candidates(conn, now)
    if not candidates:
        return []
    by_id = {c["id"]: c for c in candidates}
    tags = _tag_rows(conn, list(by_id))
    per_domain, per_pair = _open_counts(conn)
    open_bundles = _open_bundles(conn)

    groups: dict[tuple[str, str], list[int]] = defaultdict(list)
    for activity_id, t in tags.items():
        for d in t["domains"]:
            for theme in t["themes"]:
                groups[(d, theme)].append(activity_id)

    results: list[dict] = []
    assigned: set[int] = set()

    # 1. 開いている自動の束と同じテーマの作業は、その束へ足す
    additions: dict[int, dict] = {}
    for key in sorted(groups, key=lambda k: (-len(groups[k]), k)):
        bundle = open_bundles.get(key)
        if bundle is None:
            continue
        for activity_id in groups[key]:
            if activity_id in assigned:
                continue
            assigned.add(activity_id)
            entry = additions.setdefault(
                bundle["activity_id"], {"bundle": bundle, "tag": key[1], "children": []}
            )
            entry["children"].append(activity_id)

    # 2. 残りから、件数の多いテーマ順に新しい束を作る
    new_groups: list[tuple[tuple[str, str], list[int]]] = []
    while len(new_groups) < MAX_NEW_BUNDLES:
        best = None
        for key, members in groups.items():
            if key in open_bundles:
                continue
            remaining = [m for m in members if m not in assigned]
            if len(remaining) < config.AUTO_BUNDLE_MIN:
                continue
            if per_pair[key] > per_domain[key[0]] * MAX_TAG_SHARE:
                continue
            rank = (-len(remaining), key)
            if best is None or rank < best[0]:
                best = (rank, key, remaining)
        if best is None:
            break
        _, key, remaining = best
        assigned.update(remaining)
        new_groups.append((key, remaining))

    if not additions and not new_groups:
        return []

    try:
        for bundle_id, entry in additions.items():
            added = []
            for child_id in entry["children"]:
                if _still_free(conn, child_id):
                    _add_condition(conn, entry["bundle"]["goal_id"], child_id, by_id[child_id]["title"])
                    added.append(by_id[child_id]["title"])
            if added:
                title = conn.execute(
                    "SELECT title FROM activities WHERE id = ?", (bundle_id,)
                ).fetchone()["title"]
                results.append(
                    {"id": bundle_id, "title": title, "tag": entry["tag"], "created": False, "children": added}
                )
        for (domain, tag), members in new_groups:
            children = [by_id[m] for m in members if _still_free(conn, m)]
            if len(children) < config.AUTO_BUNDLE_MIN:
                continue
            bundle_id = _create_bundle(conn, domain, tag, children, now)
            results.append(
                {
                    "id": bundle_id,
                    "title": _bundle_title(tag),
                    "tag": tag,
                    "created": True,
                    "children": [c["title"] for c in children],
                }
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return results


def settle_with_conn(
    conn: sqlite3.Connection, now: datetime, *, exclude_id: int | None = None
) -> list[dict]:
    """閉じた子の条件を閉じ、子が全部閉じた束を閉じる。閉じた束を返す。

    束の作業が手で閉じられていたら（完了・棚上げ）、残りの条件をwaivedにして子を放し、
    goalをfailedで閉じる（束の作業の閉じ方はそのまま）。exclude_id（いまcheck_inしている作業）が束なら閉じない。

    Returns:
        [{"id", "title", "status"}, ...]（閉じた束）
    """
    goals = conn.execute(
        f"""
        SELECT g.id AS goal_id, a.id AS activity_id, a.title, a.status
        FROM goals g
        JOIN goal_activities ga ON ga.goal_id = g.id
        JOIN activities a ON a.id = ga.activity_id
        WHERE g.closed = 0 AND {_IS_AUTO_BUNDLE_GOAL}
        ORDER BY g.id
        """,
        {"prefix": AUTO_BUNDLE_HANDLE_PREFIX},
    ).fetchall()
    if not goals:
        return []

    now_text = _now_text(now)
    closed: list[dict] = []
    try:
        for g in goals:
            bundle_open = g["status"] in _OPEN_STATUSES
            conditions = conn.execute(
                """
                SELECT c.id, c.state, a.status AS child_status
                FROM goal_conditions c
                LEFT JOIN activities a ON c.bound_type = 'activity' AND a.id = c.bound_id
                WHERE c.goal_id = ?
                """,
                (g["goal_id"],),
            ).fetchall()
            for c in conditions:
                if c["state"] != "open":
                    continue
                if not bundle_open:
                    _waive(conn, c["id"], _RELEASED_NOTE, now_text)
                elif c["child_status"] == "completed":
                    conn.execute(
                        """
                        UPDATE goal_conditions
                        SET state = 'satisfied', last_satisfied_at = ?, updated_at = ?,
                            checked_at = ?, checked_by = 'claude'
                        WHERE id = ? AND state = 'open'
                        """,
                        (now_text, now_text, now_text, c["id"]),
                    )
                elif c["child_status"] in (None, "shelved"):
                    _waive(conn, c["id"], _SETTLED_SHELVED_NOTE, now_text)
            if not bundle_open:
                # 手で閉じられた束: 子は放したので、goalも閉じる。judge_goalは紐づく作業を
                # completedにするので使わず、束の作業の閉じ方には触れない
                conn.execute(
                    """
                    UPDATE goals
                    SET closed = 1, verdict = 'failed', judged_by = 'session',
                        judged_at = ?, judge_note = ?
                    WHERE id = ? AND closed = 0
                    """,
                    (now_text, _RELEASED_GOAL_NOTE, g["goal_id"]),
                )
                continue
            if g["activity_id"] == exclude_id:
                continue
            states = [
                r["state"]
                for r in conn.execute(
                    "SELECT state FROM goal_conditions WHERE goal_id = ?", (g["goal_id"],)
                ).fetchall()
            ]
            if "open" in states:
                continue
            if "satisfied" in states:
                result = goal_service.judge_goal_with_conn(
                    conn, g["goal_id"], "achieved", note="束ねた作業がどれも閉じたので自動で閉じた"
                )
                if "error" not in result:
                    closed.append({"id": g["activity_id"], "title": g["title"], "status": "completed"})
                continue
            result = goal_service.judge_goal_with_conn(
                conn, g["goal_id"], "failed", note="束ねた作業がどれも完了せずに閉じたので自動で閉じた"
            )
            if "error" in result:
                continue
            conn.execute(
                """
                UPDATE activities
                SET status = 'shelved', closed_by = 'auto', closed_reason = ?, closed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                ("束ねた作業がどれも完了せずに閉じたので自動で閉じた", now_text, now_text, g["activity_id"]),
            )
            closed.append({"id": g["activity_id"], "title": g["title"], "status": "shelved"})
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return closed


def _waive(conn: sqlite3.Connection, condition_id: int, note: str, now_text: str) -> None:
    conn.execute(
        """
        UPDATE goal_conditions
        SET state = 'waived', note = ?, updated_at = ?, checked_at = ?, checked_by = 'claude'
        WHERE id = ? AND state = 'open'
        """,
        (note, now_text, now_text, condition_id),
    )
