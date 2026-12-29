"""askを「止めている作業を今担っている者」へ差し出すための読み取りクエリ。

check_inの応答枠、UserPromptSubmit hookの知らせ、update_activity(completed)の
応答が共有する。いずれもread-onlyで、回答本文（answer_body）は返さない。

「隣の作業」は、対象activityとgoalの親子関係（goal_conditionsがactivityを束縛する
関係）にある作業と、activity_dependenciesでつながる作業（向きは問わない）。
「待ち」の判定はaskのstatusで行う（ask_blocksはtriage後も残る）。
"""
from __future__ import annotations

import sqlite3

from src.infra.session_manager import read_liveness_timeout_sec
from src.services.ask_constants import strip_auto_head
from src.services.readable_id import strip_entity_id_inplace

RECENT_SETTLED_DAYS = 7
QUESTION_PREVIEW_CHARS = 80
SETTLED_DETAIL_CHARS = 80
# 拾い手のいない回答を引き取る手順
ORPHAN_STEPS = (
    "get_asks(ids=[...], status=null)で回答を読み、"
    "続きをやるなら止めている作業にcheck_inして進め、残さないならresolve_ask(action='triage')で閉じる"
    "（止めている作業が閉じていれば、続ける作業へupdate_activity(move_asks_to)で付け替えてから）"
)


def _preview(text: str | None, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def get_neighbor_activity_ids(conn: sqlite3.Connection, activity_id: int) -> list[int]:
    """goalの親子とdepends_onでつながる作業のid一覧（自身は含まない、id昇順）。"""
    rows = conn.execute(
        """
        SELECT gc.bound_id AS id
          FROM goal_activities ga
          JOIN goal_conditions gc ON gc.goal_id = ga.goal_id
         WHERE ga.activity_id = :a AND gc.bound_type = 'activity'
        UNION
        SELECT ga.activity_id
          FROM goal_conditions gc
          JOIN goal_activities ga ON ga.goal_id = gc.goal_id
         WHERE gc.bound_type = 'activity' AND gc.bound_id = :a
        UNION
        SELECT dependency_id FROM activity_dependencies WHERE dependent_id = :a
        UNION
        SELECT dependent_id FROM activity_dependencies WHERE dependency_id = :a
        """,
        {"a": activity_id},
    ).fetchall()
    return sorted({r["id"] for r in rows if r["id"] != activity_id})


# 統合の作業（goalの条件でこの作業を子に持つ作業）をたどる段数の上限。循環に備えた歯止め
LINE_MAX_DEPTH = 6


def _walk_up(
    conn: sqlite3.Connection, seeds: list[int], max_depth: int = LINE_MAX_DEPTH
) -> list[tuple[int, int, int]]:
    """seedsそれぞれから上の統合の作業をたどった (seed, 統合の作業のid, 最も近い段) の一覧。

    親は「goalの条件でその作業を子に結んでいる作業」（同じgoalを共有する作業同士は親子に
    数えない）。seed自身は含めない。段数はmax_depthで打ち切る（循環への歯止め）。
    hookの読み取り専用接続（row_factory無し）からも呼ぶので、列は位置で読む。
    """
    seeds = sorted({int(a) for a in seeds})
    if not seeds:
        return []
    rows = conn.execute(
        f"""
        WITH RECURSIVE up(seed, id, depth) AS (
            SELECT id, id, 0 FROM activities WHERE id IN ({_in_clause(seeds)})
            UNION
            SELECT up.seed, ga.activity_id, up.depth + 1
              FROM up
              JOIN goal_conditions gc ON gc.bound_type = 'activity' AND gc.bound_id = up.id
              JOIN goal_activities ga ON ga.goal_id = gc.goal_id
             WHERE up.depth < ?
               AND ga.activity_id != up.id
               AND up.id NOT IN (SELECT activity_id FROM goal_activities WHERE goal_id = gc.goal_id)
        )
        SELECT seed, id, MIN(depth) FROM up WHERE id != seed GROUP BY seed, id
        """,
        (*seeds, int(max_depth)),
    ).fetchall()
    return [(int(r[0]), int(r[1]), int(r[2])) for r in rows]


def _levels_of(walk: list[tuple[int, int, int]], seeds: set[int]) -> list[list[int]]:
    """_walk_upの結果から、seedsの上の統合の作業を近い段から段ごとに並べる。"""
    depth: dict[int, int] = {}
    for seed, aid, d in walk:
        if seed in seeds and aid not in seeds:
            depth[aid] = min(d, depth.get(aid, d))
    levels: dict[int, list[int]] = {}
    for aid, d in depth.items():
        levels.setdefault(d, []).append(aid)
    return [sorted(levels[d]) for d in sorted(levels)]


def get_ancestor_levels(
    conn: sqlite3.Connection, activity_ids: list[int], max_depth: int = LINE_MAX_DEPTH
) -> list[list[int]]:
    """activity_idsの上にある統合の作業を、近い段から順に段ごとのid一覧で返す。

    複数の段に現れる作業は近い段にだけ入れる。activity_ids自身は含まない。
    """
    seeds = {int(a) for a in activity_ids}
    return _levels_of(_walk_up(conn, list(seeds), max_depth), seeds)


def get_ancestor_levels_by_ask(
    conn: sqlite3.Connection, blocks_by_ask: dict[int, list[int]], max_depth: int = LINE_MAX_DEPTH
) -> dict[int, list[list[int]]]:
    """askごとの止めている作業から、get_ancestor_levelsと同じ段の一覧をまとめて引く（たどりは1回）。"""
    walk = _walk_up(conn, [b for bs in blocks_by_ask.values() for b in bs], max_depth)
    return {ask_id: _levels_of(walk, {int(b) for b in bs}) for ask_id, bs in blocks_by_ask.items()}


def get_descendant_activity_ids(
    conn: sqlite3.Connection, activity_id: int, max_depth: int = LINE_MAX_DEPTH
) -> list[int]:
    """activityの下にある作業（goalの条件で結んだ子・孫…）のid一覧（自身は含まない、id昇順）。

    列は位置で読む（get_ancestor_levelsと同じ）。
    """
    rows = conn.execute(
        """
        WITH RECURSIVE down(id, depth) AS (
            SELECT ?, 0
            UNION
            SELECT gc.bound_id, down.depth + 1
              FROM down
              JOIN goal_activities ga ON ga.activity_id = down.id
              JOIN goal_conditions gc ON gc.goal_id = ga.goal_id AND gc.bound_type = 'activity'
             WHERE down.depth < ?
               AND gc.bound_id IS NOT NULL
               AND gc.bound_id != down.id
               AND gc.bound_id NOT IN (SELECT activity_id FROM goal_activities WHERE goal_id = ga.goal_id)
        )
        SELECT DISTINCT id FROM down
        """,
        (int(activity_id), int(max_depth)),
    ).fetchall()
    return sorted({int(r[0]) for r in rows if int(r[0]) != int(activity_id)})


def get_line_activity_ids(conn: sqlite3.Connection, activity_id: int) -> list[int]:
    """activityと同じ線（goalの親子でつながる木）にある、終わっていない作業のid一覧（自身は含まない）。

    いちばん上の統合の作業から下をたどる。木の外の作業（依存関係だけでつながる作業）は含めない。
    """
    levels = get_ancestor_levels(conn, [activity_id])
    root = levels[-1][0] if levels else activity_id
    ids = {root, *get_descendant_activity_ids(conn, root)} - {activity_id}
    if not ids:
        return []
    rows = conn.execute(
        f"SELECT id FROM activities WHERE id IN ({_in_clause(sorted(ids))}) AND status IN ('pending', 'in_progress')",
        sorted(ids),
    ).fetchall()
    return sorted(int(r[0]) for r in rows)


def live_session_rows(conn: sqlite3.Connection) -> list:
    """生きているセッションの (session_id, last_checkin_activity_id, mode)。

    閉じていないセッションのうち、起動器の心拍が途絶えたまま台帳の失効が追いついて
    いないものは除く。心拍の無いつなぎ方（リモート接続）は、最後のツール呼び出しから台帳の
    失効（IDLE_TIMEOUT_SEC）までは生きているとみなす（閉じる掃除は次のツール呼び出しまで走らない）。
    """
    from src.services.session_ledger_service import IDLE_TIMEOUT_SEC

    timeout = read_liveness_timeout_sec()
    beat_cutoff = f"-{int(timeout)} seconds" if timeout > 0 else None
    return conn.execute(
        """
        SELECT session_id, last_checkin_activity_id, mode FROM sessions
         WHERE ended_at IS NULL
           AND (? IS NULL OR last_heartbeat_at IS NULL OR last_heartbeat_at > datetime('now', ?))
           AND (last_heartbeat_at IS NOT NULL OR last_tool_call_at IS NULL OR last_tool_call_at >= datetime('now', ?))
        """,
        (beat_cutoff, beat_cutoff, f"-{IDLE_TIMEOUT_SEC} seconds"),
    ).fetchall()


def _asked_by(conn: sqlite3.Connection, ask_ids: list[int], sessions: set) -> set[int]:
    if not ask_ids or not sessions:
        return set()
    return {
        int(r[0])
        for r in conn.execute(
            f"SELECT ask_id, requester_session_id FROM ask_requesters WHERE ask_id IN ({_in_clause(ask_ids)})",
            [int(i) for i in ask_ids],
        ).fetchall()
        if r[1] in sessions
    }


def get_asks_with_live_requester(conn: sqlite3.Connection, ask_ids: list[int]) -> set[int]:
    """ask_idsのうち、質問したセッションが生きているもののid。列は位置で読む。"""
    return _asked_by(conn, ask_ids, {r[0] for r in live_session_rows(conn)})


def get_orphaned_ask_ids(
    conn: sqlite3.Connection,
    grace_sec: int,
    *,
    ask_ids: list[int] | None = None,
    exclude_session_ids: list[str] | None = None,
) -> set[int]:
    """回答済み未triageのaskのうち、回答から`grace_sec`秒以上たち、拾い手が誰も生きていないもののid。

    拾い手は、質問したセッションと、askが止めている作業かその上の統合の作業に最後に
    check_inした対話のセッション（無人実行のheadlessは起こされないので数えない）。生死は
    セッション台帳で見る（閉じておらず、起動器の心拍があるなら途絶えていない）。blocksの無い
    メタaskや、止めている作業の線に誰もいないaskは、質問したセッションが閉じればここに入る。
    ask_idsを渡すとその中だけを見る。exclude_session_idsのセッション（今check_inしている
    呼び出し元など）は作業の線にいる拾い手に数えない。質問したセッションとしては数える
    （自分の出したaskを「拾い手なし」と見せないため）。
    列は位置で読む（hookの読み取り専用接続からも呼べるように）。
    """
    params: list = [f"-{int(grace_sec)} seconds"]
    where_ids = ""
    if ask_ids is not None:
        if not ask_ids:
            return set()
        where_ids = f" AND a.id IN ({_in_clause(list(ask_ids))})"
        params.extend(int(i) for i in ask_ids)
    candidates = [
        int(r[0])
        for r in conn.execute(
            f"""
            SELECT a.id FROM asks a
             WHERE a.status = 'answered' AND a.triage IS NULL
               AND a.answered_at <= datetime('now', ?){where_ids}
            """,
            params,
        ).fetchall()
    ]
    if not candidates:
        return set()
    excluded = {s for s in (exclude_session_ids or []) if s}
    live_rows = live_session_rows(conn)
    live_sessions = {r[0] for r in live_rows}
    live_on: set[int] = {
        int(r[1])
        for r in live_rows
        if r[1] is not None and r[0] not in excluded and r[2] != "headless"
    }
    marks = _in_clause(candidates)
    asked_by_live = _asked_by(conn, candidates, live_sessions)
    blocks_by_ask: dict[int, set[int]] = {}
    for r in conn.execute(
        f"SELECT ask_id, activity_id FROM ask_blocks WHERE ask_id IN ({marks})", candidates
    ).fetchall():
        blocks_by_ask.setdefault(int(r[0]), set()).add(int(r[1]))
    ancestors: dict[int, set[int]] = {}
    if live_on:
        for seed, aid, _ in _walk_up(conn, [b for bs in blocks_by_ask.values() for b in bs]):
            ancestors.setdefault(seed, set()).add(aid)
    orphaned: set[int] = set()
    for ask_id in candidates:
        if ask_id in asked_by_live:
            continue
        line = set(blocks_by_ask.get(ask_id, ()))
        for b in list(line):
            line |= ancestors.get(b, set())
        if line & live_on:
            continue
        orphaned.add(ask_id)
    return orphaned


def caller_takes_orphans(conn: sqlite3.Connection, session_id: str | None) -> bool:
    """呼び出し元に拾い手のいないaskを引き取らせてよいか。

    範囲の決まった仕事を任された呼び出し元（サブエージェント・無人実行のheadless）には
    別のaskを拾わせない。
    """
    from src.infra import session_identity

    if session_identity.current_agent_id() is not None:
        return False
    if session_id:
        row = conn.execute("SELECT mode FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if row is not None and row[0] == "headless":
            return False
    return True


def get_subtree_orphaned_rows(
    conn: sqlite3.Connection,
    activity_id: int,
    grace_sec: int,
    *,
    exclude_session_ids: list[str] | None = None,
) -> list:
    """activityの下の作業を止めていたaskのうち、回答済みのまま拾い手のいないものの行（新しい回答順）。

    activity自身を止めているaskは含めない（自分の枠に出るため）。
    行の列: id, question, answer_body, activity_id（止めている作業のうち最小のid）, title。
    """
    below = get_descendant_activity_ids(conn, activity_id)
    if not below:
        return []
    rows = conn.execute(
        f"""
        SELECT a.id, a.question, a.answer_body, MIN(act.id) AS activity_id, -- 単一のMINと並べた裸のカラムは最小行の値になる（SQLite）
               act.title AS title
          FROM asks a
          JOIN ask_blocks ab ON ab.ask_id = a.id
          JOIN activities act ON act.id = ab.activity_id
         WHERE ab.activity_id IN ({_in_clause(below)})
           AND a.status = 'answered' AND a.triage IS NULL
           AND a.answered_at <= datetime('now', ?)
           AND a.id NOT IN (SELECT ask_id FROM ask_blocks WHERE activity_id = ?)
         GROUP BY a.id
         ORDER BY a.answered_at DESC, a.id DESC
        """,
        (*below, f"-{int(grace_sec)} seconds", activity_id),
    ).fetchall()
    if not rows:
        return []
    orphaned = get_orphaned_ask_ids(
        conn, grace_sec, ask_ids=[r["id"] for r in rows], exclude_session_ids=exclude_session_ids
    )
    return [r for r in rows if r["id"] in orphaned]


def format_orphaned_rows(rows: list, limit: int, *, answer_chars: int) -> tuple[list[dict], int, list[int]]:
    """get_subtree_orphaned_rowsの行をcheck_inの枠の形にする。

    要素: {"id_raw", "question", "answer_body"(answer_chars字まで), "activity": 作業の題}。
    Returns: (limit件までの要素, 超過件数, 超過したaskが止めている作業のid一覧)
    """
    items = []
    for r in rows[:limit]:
        body = r["answer_body"] or ""
        item = {
            "id": r["id"],
            "question": _preview(strip_auto_head(r["question"]), QUESTION_PREVIEW_CHARS),
            "answer_body": body[:answer_chars],
            "activity": r["title"],
        }
        if len(body) > answer_chars:
            item["answer_truncated"] = True
        strip_entity_id_inplace(item)
        items.append(item)
    return items, max(len(rows) - limit, 0), list(dict.fromkeys(r["activity_id"] for r in rows[limit:]))


def get_subtree_orphaned_asks(
    conn: sqlite3.Connection,
    activity_id: int,
    grace_sec: int,
    limit: int,
    *,
    answer_chars: int,
    exclude_session_ids: list[str] | None = None,
) -> tuple[list[dict], int, list[int]]:
    """get_subtree_orphaned_rowsとformat_orphaned_rowsを続けて呼ぶ。"""
    rows = get_subtree_orphaned_rows(conn, activity_id, grace_sec, exclude_session_ids=exclude_session_ids)
    return format_orphaned_rows(rows, limit, answer_chars=answer_chars)


def _in_clause(ids: list[int]) -> str:
    return ",".join("?" * len(ids))


def get_pending_asks_blocking(conn: sqlite3.Connection, activity_id: int) -> list[dict]:
    """activityを止めている未決着のask（openまたはanswered未triage）。

    要素: {"id_raw", "question", "status"}。回答本文は含まない。openのaskで、ほかに止めている
    作業がすべて閉じている（このactivityが最後の1件）ときは "no_open_work_left": True を付ける。
    完了の応答でこれが付いたaskは、後続の作業へ付け替えるか、要らなければ取り下げる判断どき。
    """
    rows = conn.execute(
        """
        SELECT a.id, a.question, a.status,
               a.status = 'open' AND NOT EXISTS (
                   SELECT 1 FROM ask_blocks ob JOIN activities oa ON oa.id = ob.activity_id
                    WHERE ob.ask_id = a.id AND ob.activity_id != ab.activity_id
                      AND oa.status != 'completed'
               ) AS no_open_work_left
          FROM asks a JOIN ask_blocks ab ON ab.ask_id = a.id
         WHERE ab.activity_id = ?
           AND (a.status = 'open' OR (a.status = 'answered' AND a.triage IS NULL))
         ORDER BY a.id
        """,
        (activity_id,),
    ).fetchall()
    items = []
    for r in rows:
        item = {"id": r["id"], "question": _preview(strip_auto_head(r["question"]), QUESTION_PREVIEW_CHARS), "status": r["status"]}
        if r["no_open_work_left"]:
            item["no_open_work_left"] = True
        strip_entity_id_inplace(item)
        items.append(item)
    return items


def get_neighbor_pending_asks(
    conn: sqlite3.Connection, activity_id: int, limit: int, *, exclude_ask_ids: list[int] | None = None
) -> tuple[list[dict], int, list[int]]:
    """隣の作業を止めている未決・回答済み（未triage）のask。

    activity自身も止めているaskは含めない（自分の枠に出るため）。exclude_ask_idsのask
    （拾い手なしとして別の枠に出すものなど）も含めない。
    要素: {"id_raw", "question", "status", "activity": 作業の題}。
    Returns: (limit件までの要素, 超過件数, 超過したaskが止めている作業のid一覧)
    """
    neighbors = get_neighbor_activity_ids(conn, activity_id)
    if not neighbors:
        return [], 0, []
    rows = conn.execute(
        f"""
        SELECT a.id, a.question, a.status, MIN(act.id) AS activity_id, -- 単一のMINと並べた裸のカラムは最小行の値になる（SQLite）

               act.title AS title
          FROM asks a
          JOIN ask_blocks ab ON ab.ask_id = a.id
          JOIN activities act ON act.id = ab.activity_id
         WHERE ab.activity_id IN ({_in_clause(neighbors)})
           AND (a.status = 'open' OR (a.status = 'answered' AND a.triage IS NULL))
           AND a.id NOT IN (SELECT ask_id FROM ask_blocks WHERE activity_id = ?)
         GROUP BY a.id
         ORDER BY a.last_seen_at DESC, a.id DESC
        """,
        (*neighbors, activity_id),
    ).fetchall()
    if exclude_ask_ids:
        skip = {int(i) for i in exclude_ask_ids}
        rows = [r for r in rows if r["id"] not in skip]
    items = []
    for r in rows[:limit]:
        item = {
            "id": r["id"],
            "question": _preview(strip_auto_head(r["question"]), QUESTION_PREVIEW_CHARS),
            "status": r["status"],
            "activity": r["title"],
        }
        strip_entity_id_inplace(item)
        items.append(item)
    return items, max(len(rows) - limit, 0), list(dict.fromkeys(r["activity_id"] for r in rows[limit:]))


def get_recent_settled_asks(
    conn: sqlite3.Connection, activity_id: int, limit: int, days: int = RECENT_SETTLED_DAYS
) -> tuple[list[dict], int, list[int]]:
    """activityと隣の作業を止めていたaskのうち、triageから`days`日以内のもの。

    要素: {"id_raw", "question", "activity": 作業の題, "outcome": "promoted"|"dismissed",
    "detail": promoteなら昇格先decisionの見出し・dismissなら却下理由}。
    Returns: (limit件までの要素, 超過件数, 超過したaskが止めている作業のid一覧)
    """
    scope = [activity_id, *get_neighbor_activity_ids(conn, activity_id)]
    rows = conn.execute(
        f"""
        SELECT a.id, a.question, a.status, a.triage_reason,
               d.title AS decision_title, d.decision AS decision_text,
               MIN(act.id) AS activity_id, -- 単一のMINと並べた裸のカラムは最小行の値になる（SQLite）

               act.title AS title
          FROM asks a
          JOIN ask_blocks ab ON ab.ask_id = a.id
          JOIN activities act ON act.id = ab.activity_id
          LEFT JOIN decisions d ON d.id = a.promoted_decision_id
         WHERE ab.activity_id IN ({_in_clause(scope)})
           AND a.status IN ('promoted', 'dismissed')
           AND a.triaged_at >= datetime('now', ?)
         GROUP BY a.id
         ORDER BY a.triaged_at DESC, a.id DESC
        """,
        (*scope, f"-{days} days"),
    ).fetchall()
    items = []
    for r in rows[:limit]:
        if r["status"] == "promoted":
            detail = r["decision_title"] or r["decision_text"]
        else:
            detail = r["triage_reason"]
        item = {
            "id": r["id"],
            "question": _preview(strip_auto_head(r["question"]), QUESTION_PREVIEW_CHARS),
            "activity": r["title"],
            "outcome": r["status"],
            "detail": _preview(detail, SETTLED_DETAIL_CHARS),
        }
        strip_entity_id_inplace(item)
        items.append(item)
    return items, max(len(rows) - limit, 0), list(dict.fromkeys(r["activity_id"] for r in rows[limit:]))


def get_asks_answered_since(
    conn: sqlite3.Connection, activity_id: int, since: str
) -> list[dict]:
    """activityと隣の作業・下の作業（子・孫…）を止めていたaskのうち、`since`（UTCの`YYYY-MM-DD HH:MM:SS`）以降に
    回答されたもの（秒精度のため、同一秒の回答を取りこぼさないよう境界を含める）（回答後にtriage済みのものも含む）。回答本文は含まない。

    要素: {"id_raw", "question", "status", "activity": 作業の題}。回答の新しい順。
    """
    scope = sorted(
        {
            activity_id,
            *get_neighbor_activity_ids(conn, activity_id),
            *get_descendant_activity_ids(conn, activity_id),
        }
    )
    rows = conn.execute(
        f"""
        SELECT a.id, a.question, a.status, MIN(act.title) AS title
          FROM asks a
          JOIN ask_blocks ab ON ab.ask_id = a.id
          JOIN activities act ON act.id = ab.activity_id
         WHERE ab.activity_id IN ({_in_clause(scope)})
           AND a.status IN ('answered', 'promoted', 'dismissed')
           AND a.answered_at >= ?
         GROUP BY a.id
         ORDER BY a.answered_at DESC, a.id DESC
        """,
        (*scope, since),
    ).fetchall()
    items = []
    for r in rows:
        item = {
            "id": r["id"],
            "question": _preview(strip_auto_head(r["question"]), QUESTION_PREVIEW_CHARS),
            "status": r["status"],
            "activity": r["title"],
        }
        strip_entity_id_inplace(item)
        items.append(item)
    return items


def move_pending_asks_with_conn(
    conn: sqlite3.Connection,
    from_activity_id: int,
    to_activity_id: int,
    ask_ids: list[int] | None = None,
) -> dict:
    """from_activityを止めている未決着ask（openまたはanswered未triage）を
    to_activityへ付け替える（from側のblockは外す）。commitは呼び出し側。

    ask_idsを渡すとそのaskだけを動かす。from_activityを止めている未決着askでない
    idが含まれていれば何も動かさずエラーにする。省略時は未決着askを全件動かす。
    to_activityが存在しない・完了済み・from_activityと同じ場合もエラー。

    Returns:
        成功時: {"moved": [{"id_raw", "question", "status"}, ...]}（動かすaskが無ければ空リスト）
        失敗時: {"error": {"code": "VALIDATION_ERROR", "message": ...}}
    """
    def _err(message: str) -> dict:
        return {"error": {"code": "VALIDATION_ERROR", "message": message}}

    if to_activity_id == from_activity_id:
        return _err("move_asks_to must differ from the activity being updated")
    target = conn.execute("SELECT status FROM activities WHERE id = ?", (to_activity_id,)).fetchone()
    if target is None:
        return _err(f"move_asks_to references nonexistent activity id: {to_activity_id}")
    if target["status"] == "completed":
        return _err("move_asks_to must be an activity that is not completed")

    pending = get_pending_asks_blocking(conn, from_activity_id)
    if ask_ids is not None:
        pending_ids = {a["id_raw"] for a in pending}
        invalid = [i for i in ask_ids if i not in pending_ids]
        if invalid:
            return _err(
                f"move_ask_ids contains ask(s) not pending on this activity: {invalid}"
            )
        wanted = set(ask_ids)
        pending = [a for a in pending if a["id_raw"] in wanted]

    for a in pending:
        a.pop("no_open_work_left", None)  # 付け替え先が開いた作業なので、もう当たらない
        conn.execute(
            "INSERT OR IGNORE INTO ask_blocks (ask_id, activity_id) VALUES (?, ?)",
            (a["id_raw"], to_activity_id),
        )
        conn.execute(
            "DELETE FROM ask_blocks WHERE ask_id = ? AND activity_id = ?",
            (a["id_raw"], from_activity_id),
        )
    return {"moved": pending}
