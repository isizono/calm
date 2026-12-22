"""ツリーに親が要るところで、頼まれなくても「[統合]」の作業を自動で立てて束ねる。

check_inの通知を組むときに呼ばれ（checkin_notices_service._build_auto_bundle_section）、
自動クローズの後に2つのことをする。

- 片付ける（settle_with_conn）: 子が閉じたら条件を閉じ（完了はsatisfied、棚上げは
  waived）、条件が全部閉じた束はgoalを判定して閉じる。どの子も完了しないまま開いた子が
  1つになった束は、ツリーとして意味が無くなったので残りを放して閉じる（放した子は、
  ほかの群にまた束ねられる）。
- 束ねる（bundle_with_conn）: 作業同士のつながりから、束の要るところを見つけて束ねる。

つながりの読み方:

- 骨格: goalの条件の親子（親の作業のgoalの条件が子の作業に結ばれている）で作業の木を組み、
  親を持たない作業を「頂点」とする。子孫のつながりは頂点のつながりとして数える。
- 強さ: 開いている作業2つの間で、同じ記録（決定・資材・ログ・閉じた作業）への関連1件ごとに1、
  同じtopicは0.5、作業同士の直接の関連は1、依存（depends_on）は2。開いている作業の
  HUB_LIMIT件より多くから参照される記録は、何にでもつながる記録なので数えない。
- 強さがLINK_STRENGTH以上の組だけを辺にし、辺でつながった頂点の群を束の候補にする。
  STALE_DAYS日以上動いていない作業は辺に入れない。

束の立て方:

- 群に自動の束が1つだけあれば、新しく作らずに、どの条件にも結ばれていない頂点をそこへ足す。
- 群に人や別のセッションが作った「[統合]」がある、または自動の束が2つ以上あるときは触らない
  （束同士は合わせない。つながりは関連のまま残る）。
- 束が無い群では、空いている頂点がCALM_AUTO_BUNDLE_MIN個（既定3）以上、または2個で
  その間に依存があり、群のどれかがCALM_AUTO_BUNDLE_RECENT_DAYS日以内に動いていれば、
  「[統合] …」の作業とgoalを作り、頂点ごとにClaudeの条件を1つ置いて結ぶ。1回に作るのは
  MAX_NEW_BUNDLES個まで。
- 条件のnoteに、その子を束ねた理由（共有した記録・依存）を1行で残す。

束ねる作業は、どのgoalの条件にも結ばれていない（状態を問わない）ものだけにする。
束から外したい子は、その条件をwaivedにすれば、二度と束ねられない。束そのものが
要らなければ、束の作業を棚上げにすれば残りの条件をwaivedにして子を放す。

自動の束はgoalのhandleの頭（AUTO_BUNDLE_HANDLE_PREFIX）と素タグ auto-bundle で
見分ける。orchタグは付けない（orch skillの進め方を走らせないため）。
"""

import sqlite3
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta

from src import config
from src.db import inserted_row_id
from src.services import goal_service
from src.services.oneoff_autoclose_service import AUTO_BUNDLE_HANDLE_PREFIX
from src.services.tag_service import ensure_tag_ids, link_tags

AUTO_BUNDLE_TAG = "auto-bundle"
# 1回の呼び出しで新しく作る束の数。一度に大量の束が生えて一覧が埋まらないように
MAX_NEW_BUNDLES = 2
# 辺にする強さ。1だと記録1件の共有で数珠つなぎに大きな群ができる
LINK_STRENGTH = 2.0
# 開いている作業のこの件数より多くから参照される記録は、つながりに数えない
HUB_LIMIT = 5
# この日数以上動いていない作業は、辺に入れない（止まった群を束ねない）
STALE_DAYS = 30
# 1つの辺の理由に挙げる記録の数
REASON_ITEMS = 3
TITLE_MAX_LEN = 35

_WEIGHT_TOPIC = 0.5
_WEIGHT_RECORD = 1.0
_WEIGHT_DIRECT = 1.0
_WEIGHT_DEPENDENCY = 2.0

_OPEN_STATUSES = ("pending", "in_progress", "snoozed")
_CANDIDATE_STATUSES = ("pending", "in_progress")
_TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
_OPEN_IDS = "SELECT id FROM activities WHERE status IN (?, ?, ?)"
_IS_AUTO_BUNDLE_GOAL = "substr(g.handle, 1, length(:prefix)) = :prefix"
_RECORD_LABEL = {
    "decision": "決定",
    "material": "資材",
    "log": "ログ",
    "activity": "作業",
    "topic": "topic",
}
_RECORD_TABLE = {
    "decision": ("decisions", "title"),
    "material": ("materials", "title"),
    "log": ("discussion_logs", "title"),
    "activity": ("activities", "title"),
    "topic": ("discussion_topics", "title"),
}

_BUNDLE_DESCRIPTION = (
    "同じ記録を使う・依存でつながる作業を、CALMが自動で束ねた統合の作業。"
    "子はgoalの条件に結んであり、束ねた理由は各条件のnoteにある。\n"
    "束ねた理由: {reason}\n"
    "- 違う作業が入っていたら、goalでその条件をwaivedにする（外れて、二度と束ねられない）\n"
    "- 束ごと要らなければ、この作業を棚上げ（shelved）にする（子は放される）\n"
    "- 題と説明は言い直してよい\n"
    "子が全部閉じたら、この作業も自動で閉じる。"
)
_SETTLED_SHELVED_NOTE = "子が完了せずに閉じたので自動で外した"
_RELEASED_NOTE = "束が閉じられたので自動で放した"
_RELEASED_GOAL_NOTE = "束の作業が閉じられたので、束ねた作業を放して閉じた"
_LONELY_NOTE = "ほかの子が完了せずに閉じ、束ねる相手がいなくなったので自動で放した"


def _now_text(now: datetime) -> str:
    return now.astimezone(UTC).strftime(_TIMESTAMP_FORMAT)


def _cutoff(now: datetime, days: int) -> str:
    return _now_text(now - timedelta(days=days))


def _bundle_title(name: str) -> str:
    title = f"[統合] {name}"
    return title if len(title) <= TITLE_MAX_LEN else title[: TITLE_MAX_LEN - 1] + "…"


def _in(ids) -> str:
    return ",".join("?" * len(ids))


def _open_activities(conn: sqlite3.Connection) -> dict[int, dict]:
    """開いている作業。id → {title, status, touched, bundle_like, free_flags...}。"""
    rows = conn.execute(
        f"""
        SELECT a.id, a.title, a.status,
               MAX(a.updated_at, COALESCE(a.last_heartbeat_at, '')) AS touched,
               EXISTS (
                   SELECT 1 FROM activity_tags at JOIN tags t ON t.id = at.tag_id
                   WHERE at.activity_id = a.id AND t.namespace = '' AND t.name IN ('orch', ?)
               ) AS marked,
               EXISTS (
                   SELECT 1 FROM goal_conditions gc
                   WHERE gc.bound_type = 'activity' AND gc.bound_id = a.id
                     AND NOT (gc.state = 'waived' AND gc.note = ?)
               ) AS ever_bound
        FROM activities a
        WHERE a.status IN ({_in(_OPEN_STATUSES)})
        """,
        (AUTO_BUNDLE_TAG, _LONELY_NOTE, *_OPEN_STATUSES),
    ).fetchall()
    return {r["id"]: dict(r) for r in rows}


def _parents(conn: sqlite3.Connection, open_ids: set[int]) -> dict[int, int]:
    """子 → 親。開いている親の未判定goalの、openの条件に結ばれている開いた子だけ。"""
    rows = conn.execute(
        """
        SELECT gc.bound_id AS child, ga.activity_id AS parent
        FROM goal_conditions gc
        JOIN goals g ON g.id = gc.goal_id AND g.closed = 0
        JOIN goal_activities ga ON ga.goal_id = g.id
        WHERE gc.bound_type = 'activity' AND gc.state = 'open'
        ORDER BY ga.activity_id
        """
    ).fetchall()
    parents: dict[int, int] = {}
    for r in rows:
        child, parent = r["child"], r["parent"]
        if child in open_ids and parent in open_ids and child != parent:
            # 親が2つあるときは、先に作られた親の木に置く（もう一方とは関連のまま）
            parents.setdefault(child, parent)
    return parents


def _root(activity_id: int, parents: dict[int, int]) -> int:
    seen = {activity_id}
    current = activity_id
    while current in parents:
        current = parents[current]
        if current in seen:
            break
        seen.add(current)
    return current


def _auto_bundles(conn: sqlite3.Connection) -> dict[int, int]:
    """開いている自動の束。束の作業id → goal id。"""
    rows = conn.execute(
        f"""
        SELECT ga.activity_id, g.id AS goal_id FROM goals g
        JOIN goal_activities ga ON ga.goal_id = g.id
        JOIN activities a ON a.id = ga.activity_id
        WHERE g.closed = 0 AND {_IS_AUTO_BUNDLE_GOAL} AND a.status IN ('pending', 'in_progress', 'snoozed')
        """,
        {"prefix": AUTO_BUNDLE_HANDLE_PREFIX},
    ).fetchall()
    return {r["activity_id"]: r["goal_id"] for r in rows}


def _links(
    conn: sqlite3.Connection, open_ids: set[int], live: set[int]
) -> dict[tuple[int, int], dict]:
    """動いている開いた作業の組 → {"strength", "shared": Counter((type, id)), "depends": bool}。

    記録が何にでもつながるか（HUB_LIMIT）は、動いているかを問わず開いている作業の数で見る。
    """
    if len(live) < 2:
        return {}
    rows = conn.execute(
        f"""
        SELECT source_type, source_id, target_type, target_id FROM relations
        WHERE (source_type = 'activity' AND source_id IN ({_OPEN_IDS}))
           OR (target_type = 'activity' AND target_id IN ({_OPEN_IDS}))
        """,
        (*_OPEN_STATUSES, *_OPEN_STATUSES),
    ).fetchall()
    links: dict[tuple[int, int], dict] = {}

    def link(a: int, b: int) -> dict:
        key = (min(a, b), max(a, b))
        return links.setdefault(
            key, {"strength": 0.0, "shared": Counter(), "depends": False}
        )

    holders: dict[tuple[str, int], set[int]] = defaultdict(set)
    for r in rows:
        ends = [(r["source_type"], r["source_id"]), (r["target_type"], r["target_id"])]
        mine = [e for e in ends if e[0] == "activity" and e[1] in open_ids]
        if len(mine) == 2:
            if mine[0][1] in live and mine[1][1] in live:
                link(mine[0][1], mine[1][1])["strength"] += _WEIGHT_DIRECT
            continue
        owner = mine[0][1]
        other = ends[1] if ends[0] == mine[0] else ends[0]
        if other[0] in _RECORD_TABLE:
            holders[other].add(owner)

    for record, owners in holders.items():
        if len(owners) > HUB_LIMIT:
            continue
        members = sorted(owners & live)
        if len(members) < 2:
            continue
        weight = _WEIGHT_TOPIC if record[0] == "topic" else _WEIGHT_RECORD
        for i, a in enumerate(members):
            for b in members[i + 1 :]:
                entry = link(a, b)
                entry["strength"] += weight
                entry["shared"][record] += 1

    deps = conn.execute(
        f"""
        SELECT dependent_id, dependency_id FROM activity_dependencies
        WHERE dependent_id IN ({_OPEN_IDS}) AND dependency_id IN ({_OPEN_IDS})
        """,
        (*_OPEN_STATUSES, *_OPEN_STATUSES),
    ).fetchall()
    for d in deps:
        if d["dependent_id"] not in live or d["dependency_id"] not in live:
            continue
        entry = link(d["dependent_id"], d["dependency_id"])
        entry["strength"] += _WEIGHT_DEPENDENCY
        entry["depends"] = True
    return links


def _record_titles(conn: sqlite3.Connection, records) -> dict[tuple[str, int], str]:
    titles: dict[tuple[str, int], str] = {}
    by_type: dict[str, list[int]] = defaultdict(list)
    for kind, rid in records:
        if kind in _RECORD_TABLE:
            by_type[kind].append(rid)
    for kind, rids in by_type.items():
        table, column = _RECORD_TABLE[kind]
        for r in conn.execute(
            f"SELECT id, {column} AS t FROM {table} WHERE id IN ({_in(rids)})", rids
        ):
            titles[(kind, r["id"])] = r["t"] or ""
    return titles


def _reason(shared: Counter, depends: bool, titles: dict) -> str:
    parts = []
    if depends:
        parts.append("依存")
    for record, _ in shared.most_common(REASON_ITEMS):
        label = _RECORD_LABEL.get(record[0], record[0])
        name = titles.get(record)
        parts.append(f"{label}「{name}」" if name else f"{label}#{record[1]}")
    return "、".join(parts) if parts else "作業同士の関連"


class _Groups:
    """頂点をつなぐunion-find。"""

    def __init__(self) -> None:
        self.parent: dict[int, int] = {}

    def find(self, x: int) -> int:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


def _still_free(conn: sqlite3.Connection, activity_id: int) -> bool:
    """書き込む直前の見直し: まだどのgoal条件にも結ばれていないか。"""
    return (
        conn.execute(
            "SELECT 1 FROM goal_conditions WHERE bound_type = 'activity' AND bound_id = ? "
            "AND NOT (state = 'waived' AND note = ?)",
            (activity_id, _LONELY_NOTE),
        ).fetchone()
        is None
    )


def _add_condition(
    conn: sqlite3.Connection, goal_id: int, child_id: int, child_title: str, reason: str
) -> None:
    conn.execute(
        """
        INSERT INTO goal_conditions (goal_id, statement, actor, state, note, bound_type, bound_id)
        VALUES (?, ?, 'claude', 'open', ?, 'activity', ?)
        """,
        (goal_id, f"「{child_title}」が閉じている", f"束ねた理由: {reason}", child_id),
    )


def _domain_of(conn: sqlite3.Connection, activity_ids: list[int]) -> str | None:
    rows = conn.execute(
        f"""
        SELECT t.name FROM activity_tags at JOIN tags t ON t.id = at.tag_id
        WHERE at.activity_id IN ({_in(activity_ids)}) AND t.namespace = 'domain'
        """,
        activity_ids,
    ).fetchall()
    counts = Counter(r["name"] for r in rows)
    return min(counts, key=lambda d: (-counts[d], d)) if counts else None


def _create_bundle(
    conn: sqlite3.Connection,
    name: str,
    domain: str,
    reason: str,
    children: list[tuple[int, str, str]],
    now: datetime,
) -> int:
    now_text = _now_text(now)
    cursor = conn.execute(
        "INSERT INTO activities (title, description, status, created_at, updated_at) "
        "VALUES (?, ?, 'pending', ?, ?)",
        (
            _bundle_title(name),
            _BUNDLE_DESCRIPTION.format(reason=reason),
            now_text,
            now_text,
        ),
    )
    activity_id = inserted_row_id(cursor)
    tag_ids = ensure_tag_ids(
        conn, [("domain", domain), ("intent", "discuss"), ("", AUTO_BUNDLE_TAG)]
    )
    link_tags(conn, "activity_tags", "activity_id", activity_id, tag_ids)
    cursor = conn.execute(
        "INSERT INTO goals (handle, statement) VALUES (?, ?)",
        (f"{AUTO_BUNDLE_HANDLE_PREFIX}{activity_id}", "束ねた作業がどれも閉じている"),
    )
    goal_id = inserted_row_id(cursor)
    conn.execute(
        "INSERT INTO goal_activities (activity_id, goal_id) VALUES (?, ?)",
        (activity_id, goal_id),
    )
    for child_id, child_title, child_reason in children:
        _add_condition(conn, goal_id, child_id, child_title, child_reason)
    return activity_id


def find_groups(conn: sqlite3.Connection, now: datetime) -> list[dict]:
    """束ねる候補の群を返す（書き込まない）。

    Returns:
        [{"tops": [頂点id], "bundles": [束の作業id], "free": [空いている頂点id],
          "auto": {束の作業id: goal id}, "fresh": bool, "depends_free": bool,
          "reasons": {頂点id: 理由}, "shared": Counter, "size": int}, ...]
    """
    acts = _open_activities(conn)
    if not acts:
        return []
    open_ids = set(acts)
    parents = _parents(conn, open_ids)
    stale = _cutoff(now, STALE_DAYS)
    recent = _cutoff(now, config.AUTO_BUNDLE_RECENT_DAYS)
    live = {i for i, a in acts.items() if (a["touched"] or "") >= stale}
    links = _links(conn, open_ids, live)

    groups = _Groups()
    edges: list[tuple[int, int, dict, int, int]] = []
    for (a, b), entry in links.items():
        if entry["strength"] < LINK_STRENGTH:
            continue
        ra, rb = _root(a, parents), _root(b, parents)
        if ra == rb:
            continue
        groups.union(ra, rb)
        edges.append((ra, rb, entry, a, b))
    if not edges:
        return []

    auto = _auto_bundles(conn)
    titles = _record_titles(conn, {r for _, _, e, _, _ in edges for r in e["shared"]})
    found: dict[int, dict] = {}
    for ra, rb, entry, a, b in edges:
        g = found.setdefault(
            groups.find(ra),
            {
                "tops": set(),
                "shared": Counter(),
                "fresh": False,
                "best": {},
                "dep_pairs": set(),
            },
        )
        g["tops"].update((ra, rb))
        g["shared"].update(entry["shared"])
        if (acts[a]["touched"] or "") >= recent or (acts[b]["touched"] or "") >= recent:
            g["fresh"] = True
        if entry["depends"]:
            g["dep_pairs"].add((ra, rb))
        for top in (ra, rb):
            best = g["best"].get(top)
            if best is None or entry["strength"] > best[0]["strength"]:
                g["best"][top] = (entry, ra if top == rb else rb)

    result = []
    for g in found.values():
        tops = sorted(g["tops"])
        bundles = [
            t for t in tops if t in auto or acts[t]["title"].startswith("[統合]")
        ]
        free = [
            t
            for t in tops
            if t not in bundles
            and acts[t]["status"] in _CANDIDATE_STATUSES
            and not acts[t]["marked"]
            and not acts[t]["ever_bound"]
        ]
        reasons = {}
        for top, (entry, partner) in g["best"].items():
            partner_title = acts[partner]["title"]
            reasons[top] = (
                f"「{partner_title}」と{_reason(entry['shared'], entry['depends'], titles)}でつながる"
            )
        result.append(
            {
                "tops": tops,
                "bundles": bundles,
                "free": free,
                "auto": {b: auto[b] for b in bundles if b in auto},
                "fresh": g["fresh"],
                "depends_free": any(x in free and y in free for x, y in g["dep_pairs"]),
                "reasons": reasons,
                "shared": g["shared"],
                "titles": titles,
                "size": len(tops),
            }
        )
    result.sort(key=lambda g: (-g["size"], g["tops"][0]))
    return result


def _bundle_name(group: dict, acts_titles: dict[int, str]) -> str:
    """束の名前: いちばん多く共有された記録の題。無ければいちばん若い頂点の題。"""
    for record, _ in group["shared"].most_common():
        name = group["titles"].get(record)
        if name and record[0] != "topic":
            return name
    return acts_titles[group["free"][0]]


def bundle_with_conn(conn: sqlite3.Connection, now: datetime) -> list[dict]:
    """束ねて、作った束・足した束を返す。全部を1つの書き込みで行う。

    Returns:
        [{"id", "title", "reason", "created"(bool), "children": [題, ...]}, ...]
    """
    if not config.AUTO_BUNDLE:
        return []
    groups = find_groups(conn, now)
    if not groups:
        return []
    ids = sorted({t for g in groups for t in g["tops"]})
    titles = {
        r["id"]: r["title"]
        for r in conn.execute(
            f"SELECT id, title FROM activities WHERE id IN ({_in(ids)})", ids
        )
    }

    results: list[dict] = []
    made = 0
    try:
        for g in groups:
            if not g["free"]:
                continue
            if g["bundles"]:
                # 自動の束が1つだけなら、そこへ足す。人が作った統合や、束が2つ以上ある群は触らない
                if len(g["bundles"]) != 1 or not g["auto"]:
                    continue
                [(bundle_id, goal_id)] = g["auto"].items()
                added = []
                for top in g["free"]:
                    if _still_free(conn, top):
                        _add_condition(
                            conn, goal_id, top, titles[top], g["reasons"][top]
                        )
                        added.append(titles[top])
                if added:
                    results.append(
                        {
                            "id": bundle_id,
                            "title": conn.execute(
                                "SELECT title FROM activities WHERE id = ?",
                                (bundle_id,),
                            ).fetchone()["title"],
                            "reason": _reason(g["shared"], False, g["titles"]),
                            "created": False,
                            "children": added,
                        }
                    )
                continue
            if made >= MAX_NEW_BUNDLES or not g["fresh"]:
                continue
            free = [t for t in g["free"] if _still_free(conn, t)]
            if len(free) < config.AUTO_BUNDLE_MIN and not (
                len(free) >= 2 and g["depends_free"]
            ):
                continue
            domain = _domain_of(conn, free)
            if domain is None:
                continue
            reason = _reason(g["shared"], g["depends_free"], g["titles"])
            name = _bundle_name({**g, "free": free}, titles)
            children = [(t, titles[t], g["reasons"][t]) for t in free]
            bundle_id = _create_bundle(conn, name, domain, reason, children, now)
            made += 1
            results.append(
                {
                    "id": bundle_id,
                    "title": _bundle_title(name),
                    "reason": reason,
                    "created": True,
                    "children": [titles[t] for t in free],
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
            lonely = _lonely_condition(conditions) if bundle_open else None
            if lonely is not None:
                # どの子も完了しないまま、開いた子が1つになった: 束ねる相手がいないので放す
                _waive(conn, lonely, _LONELY_NOTE, now_text)
            for c in conditions:
                if c["state"] != "open" or c["id"] == lonely:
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
                    "SELECT state FROM goal_conditions WHERE goal_id = ?",
                    (g["goal_id"],),
                ).fetchall()
            ]
            if "open" in states:
                continue
            if "satisfied" in states:
                result = goal_service.judge_goal_with_conn(
                    conn,
                    g["goal_id"],
                    "achieved",
                    note="束ねた作業がどれも閉じたので自動で閉じた",
                )
                if "error" not in result:
                    closed.append(
                        {
                            "id": g["activity_id"],
                            "title": g["title"],
                            "status": "completed",
                        }
                    )
                continue
            result = goal_service.judge_goal_with_conn(
                conn,
                g["goal_id"],
                "failed",
                note="束ねた作業がどれも完了せずに閉じたので自動で閉じた",
            )
            if "error" in result:
                continue
            conn.execute(
                """
                UPDATE activities
                SET status = 'shelved', closed_by = 'auto', closed_reason = ?, closed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    "束ねた作業がどれも完了せずに閉じたので自動で閉じた",
                    now_text,
                    now_text,
                    g["activity_id"],
                ),
            )
            closed.append(
                {"id": g["activity_id"], "title": g["title"], "status": "shelved"}
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return closed


def _lonely_condition(conditions) -> int | None:
    """どの子も完了しておらず、開いた子が1つだけ残った束の、その子の条件id。"""
    if len(conditions) < 2:
        return None
    if any(
        c["state"] == "satisfied" or c["child_status"] == "completed"
        for c in conditions
    ):
        return None
    still_open = [
        c
        for c in conditions
        if c["state"] == "open" and c["child_status"] in _OPEN_STATUSES
    ]
    return still_open[0]["id"] if len(still_open) == 1 else None


def _waive(
    conn: sqlite3.Connection, condition_id: int, note: str, now_text: str
) -> None:
    conn.execute(
        """
        UPDATE goal_conditions
        SET state = 'waived', note = ?, updated_at = ?, checked_at = ?, checked_by = 'claude'
        WHERE id = ? AND state = 'open'
        """,
        (note, now_text, now_text, condition_id),
    )
