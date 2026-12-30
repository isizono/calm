"""decision_supersedes を辿って chain / superseded_by を算出するヘルパー。

decision_supersedes(source_id, target_id): source が target を supersede する。
source が新しい / target が古い。多対多。

decision が「いまも有効か」を決める判定（未決の印・生きた置き換え）もここに集める。
"""
import sqlite3

from src import config

# 未決の論点を decision として残していた旧運用の印。新しくは作らせず（add_decisions が拒否）、
# 既存のものは判例の配信から外す。未決は goal の人の条件に置く。
OPEN_QUESTION_PREFIX = "[議論中]"
# 印の前に付いていても見ない空白（半角・タブ・改行・全角）。Python と SQL で同じ集合にする
_LEADING_SPACE = " \t\n\r\u3000"
_LEADING_SPACE_SQL = "' ' || char(9, 10, 13, 12288)"

_IN_CHUNK = 500


def is_open_question_decision(title: str | None, decision: str | None) -> bool:
    """題か本文が未決の印（OPEN_QUESTION_PREFIX）で始まるかを返す（頭の空白は見ない）。"""
    return (title or "").lstrip(_LEADING_SPACE).startswith(OPEN_QUESTION_PREFIX) or (
        decision or ""
    ).lstrip(_LEADING_SPACE).startswith(OPEN_QUESTION_PREFIX)


def open_question_decision_sql(alias: str) -> str:
    """is_open_question_decision と同じ判定の SQL 式（alias は decisions の別名）。"""
    return (
        f"(LTRIM(COALESCE({alias}.title, ''), {_LEADING_SPACE_SQL}) LIKE '{OPEN_QUESTION_PREFIX}%'"
        f" OR LTRIM(COALESCE({alias}.decision, ''), {_LEADING_SPACE_SQL}) LIKE '{OPEN_QUESTION_PREFIX}%')"
    )


# 「生きた置き換え」: kind='replaces' の辺のうち、置き換えた側（source）が取り下げられて
# いないもの。decision が置き換え済みか（is_superseded・superseded_by・方向性の件数・goal の
# 束縛先の判定）は、すべてこの辺だけで決める。誤りとして取り下げた後継は古い decision を
# 置き換えていない扱いになる（古い方がまた有効に戻る）。chain の表示は取り下げ済みも含めて辿る。
def living_replacement_exists_sql(target_expr: str) -> str:
    """target_expr の decision に生きた置き換えがあるかの SQL 式（EXISTS 句）を返す。"""
    return (
        "EXISTS (SELECT 1 FROM decision_supersedes lrs"
        " JOIN decisions lrn ON lrn.id = lrs.source_id"
        f" WHERE lrs.target_id = {target_expr} AND lrs.kind = 'replaces'"
        " AND lrn.retracted_at IS NULL)"
    )


def _bfs_related(
    conn: sqlite3.Connection,
    start_id: int,
    direction: str,
) -> set[int]:
    """direction 方向に BFS で decision_supersedes を辿り、到達可能な decision_id を返す。

    Args:
        direction: "older" なら source_id=x → target_id を辿る (古い方向)、
                   "newer" なら target_id=x → source_id を辿る (新しい方向)。

    Returns:
        start_id を含まない、到達可能な decision_id の集合。
    """
    if direction == "older":
        query = "SELECT target_id AS next_id FROM decision_supersedes WHERE source_id = ? AND kind = 'replaces'"
    elif direction == "newer":
        query = "SELECT source_id AS next_id FROM decision_supersedes WHERE target_id = ? AND kind = 'replaces'"
    else:
        raise ValueError(f"invalid direction: {direction}")

    reached: set[int] = set()
    visited: set[int] = {start_id}
    queue: list[int] = [start_id]
    while queue:
        current = queue.pop(0)
        rows = conn.execute(query, (current,)).fetchall()
        for r in rows:
            nid = r["next_id"]
            if nid not in visited:
                visited.add(nid)
                reached.add(nid)
                queue.append(nid)
    return reached


def compute_supersede_info(
    conn: sqlite3.Connection,
    decision_id: int,
) -> dict:
    """単一 decision の supersede chain / is_superseded を算出する。

    supersede_chain は decision_id 自身 + 古い方向で到達できる decision + 新しい方向で
    到達できる decision の全体を、created_at 昇順 (同時刻は id 昇順) で並べた id 配列。
    未 supersede でかつ何も supersede していない場合は [decision_id] のみを返す。

    is_superseded は生きた置き換え（取り下げられていない後継からの replaces の辺）が
    あるかで判定する（get_superseded_by_batch と同じ規則）。chain は取り下げ済みの
    decision も含めて辿る。
    """
    older = _bfs_related(conn, decision_id, direction="older")
    newer = _bfs_related(conn, decision_id, direction="newer")

    is_superseded = get_superseded_by_batch(conn, [decision_id])[decision_id] is not None

    all_ids = older | newer | {decision_id}
    if len(all_ids) == 1:
        return {
            "is_superseded": is_superseded,
            "supersede_chain": [decision_id],
        }

    placeholders = ",".join("?" * len(all_ids))
    rows = conn.execute(
        f"SELECT id FROM decisions WHERE id IN ({placeholders}) "
        f"ORDER BY created_at ASC, id ASC",
        tuple(all_ids),
    ).fetchall()
    chain = [r["id"] for r in rows]
    return {
        "is_superseded": is_superseded,
        "supersede_chain": chain,
    }


def _reach_in_memory(start_id: int, adjacency: dict[int, list[int]]) -> set[int]:
    """メモリ上の隣接リストを BFS で辿り、start_id から到達可能な id を返す (start 自身は含まない)。"""
    reached: set[int] = set()
    visited: set[int] = {start_id}
    queue: list[int] = [start_id]
    while queue:
        current = queue.pop(0)
        for nid in adjacency.get(current, ()):
            if nid not in visited:
                visited.add(nid)
                reached.add(nid)
                queue.append(nid)
    return reached


def compute_supersede_info_batch(
    conn: sqlite3.Connection,
    decision_ids: list[int],
) -> dict[int, dict]:
    """複数 decision に対して supersede chain / is_superseded を一括算出する。

    decision_supersedes を全件1クエリで読み、方向別の隣接リストをメモリ上に構築してから
    各 decision の到達可能集合を辿る。supersede 関係は疎なため全件読みでも軽量で、decision
    数に比例した追加クエリ (N+1) を避けられる。chain 内 id の created_at も1クエリで一括取得
    してソートに使う。

    is_superseded は compute_supersede_info と同じく生きた置き換えの有無で決める。

    Returns:
        {decision_id: {"is_superseded": bool, "supersede_chain": [ids...]}}
    """
    if not decision_ids:
        return {}
    superseded_by_map = get_superseded_by_batch(conn, decision_ids)

    # source が target を supersede する。older 方向は source→target、newer 方向は target→source。
    # kind='replaces' のみを辿る（kind='destabilizes' は別関数 compute_destabilization_info_batch の管轄）。
    older_adj: dict[int, list[int]] = {}
    newer_adj: dict[int, list[int]] = {}
    for r in conn.execute(
        "SELECT source_id, target_id FROM decision_supersedes WHERE kind = 'replaces'"
    ).fetchall():
        s, t = r["source_id"], r["target_id"]
        older_adj.setdefault(s, []).append(t)
        newer_adj.setdefault(t, []).append(s)

    chain_ids_by_decision: dict[int, set[int]] = {}
    is_superseded_by_decision: dict[int, bool] = {}
    all_chain_ids: set[int] = set()
    for did in decision_ids:
        older = _reach_in_memory(did, older_adj)
        newer = _reach_in_memory(did, newer_adj)
        chain_ids = older | newer | {did}
        chain_ids_by_decision[did] = chain_ids
        is_superseded_by_decision[did] = superseded_by_map[did] is not None
        all_chain_ids |= chain_ids

    # chain を created_at 昇順 (同時刻は id 昇順) に並べるためのソートキーを一括取得する
    order_key: dict[int, tuple] = {}
    placeholders = ",".join("?" * len(all_chain_ids))
    for r in conn.execute(
        f"SELECT id, created_at FROM decisions WHERE id IN ({placeholders})",
        tuple(all_chain_ids),
    ).fetchall():
        order_key[r["id"]] = (r["created_at"], r["id"])

    result: dict[int, dict] = {}
    for did in decision_ids:
        chain = sorted(
            (i for i in chain_ids_by_decision[did] if i in order_key),
            key=lambda i: order_key[i],
        )
        result[did] = {
            "is_superseded": is_superseded_by_decision[did],
            "supersede_chain": chain,
        }
    return result


def compute_destabilization_info_batch(
    conn: sqlite3.Connection, decision_ids: list[int]
) -> dict[int, dict]:
    """複数 decision に対して未resolveな destabilization 情報を一括算出する。

    decision_supersedes の kind='destabilizes' エッジのうち、source が取り下げられておらず、
    decision_destabilization_resolutions に該当行が無い（未resolve）ものだけを target
    decision 単位で集計する。destabilizes エッジが1本も無い、または全て resolve 済みの
    decision は返り値dictにキー自体を含めない（呼び出し側は `if did in result` で判定する）。

    Returns:
        {decision_id: {
            "destabilized_by": [source_id, ...],       # created_at 昇順
            "unresolved_count": int,
            "latest_source": source_id | None,          # created_at が最も新しい source
            "sources": [{"decision_id", "title", "created_at", "kind_reason"}, ...],
        }}
    """
    if not decision_ids:
        return {}

    placeholders = ",".join("?" * len(decision_ids))
    edge_rows = conn.execute(
        # 取り下げた揺らぎ元は数えない（置き換えの「生きた置き換え」と同じく、誤りとして
        # 取り下げた起点の揺らぎは消える。取り下げを戻せばまた数える）
        f"SELECT ds.source_id, ds.target_id, ds.created_at FROM decision_supersedes ds "
        f"JOIN decisions s ON s.id = ds.source_id AND s.retracted_at IS NULL "
        f"WHERE ds.kind = 'destabilizes' AND ds.target_id IN ({placeholders})",
        tuple(decision_ids),
    ).fetchall()
    if not edge_rows:
        return {}

    resolved_pairs = {
        (r["source_id"], r["target_id"])
        for r in conn.execute(
            "SELECT source_id, target_id FROM decision_destabilization_resolutions "
            f"WHERE target_id IN ({placeholders})",
            tuple(decision_ids),
        ).fetchall()
    }

    unresolved_by_target: dict[int, list[tuple[int, str]]] = {}
    for r in edge_rows:
        if (r["source_id"], r["target_id"]) in resolved_pairs:
            continue
        unresolved_by_target.setdefault(r["target_id"], []).append(
            (r["source_id"], r["created_at"])
        )

    if not unresolved_by_target:
        return {}

    source_ids = {sid for pairs in unresolved_by_target.values() for sid, _ in pairs}
    title_placeholders = ",".join("?" * len(source_ids))
    source_rows = {
        r["id"]: r
        for r in conn.execute(
            f"SELECT id, title, decision, reason FROM decisions WHERE id IN ({title_placeholders})",
            tuple(source_ids),
        ).fetchall()
    }
    titles = {
        sid: r["title"] or (r["decision"] or "")[:50]
        for sid, r in source_rows.items()
    }
    kind_reasons = {
        sid: (r["reason"] or "")[:200]
        for sid, r in source_rows.items()
    }

    result: dict[int, dict] = {}
    for did, pairs in unresolved_by_target.items():
        pairs_sorted = sorted(pairs, key=lambda p: p[1])  # created_at昇順
        latest = pairs_sorted[-1][0] if pairs_sorted else None
        result[did] = {
            "destabilized_by": [sid for sid, _ in pairs_sorted],
            "unresolved_count": len(pairs_sorted),
            "latest_source": latest,
            "sources": [
                {
                    "decision_id": sid,
                    "title": titles.get(sid, ""),
                    "created_at": ca,
                    "kind_reason": kind_reasons.get(sid, ""),
                }
                for sid, ca in pairs_sorted
            ],
        }
    return result


def get_superseded_by_batch(
    conn: sqlite3.Connection,
    decision_ids: list[int],
) -> dict[int, int | None]:
    """各 decision_id について、それを生きた置き換えで supersede している最新の source_id を返す。

    「置き換え済みか」の判定の正本（is_superseded はこれが None でないこと）。取り下げ
    られた後継からの辺は数えない。複数 superseder が存在する場合は
    decision_supersedes.created_at が最新の1件を採用する。superseder が無ければ None。

    Returns:
        {decision_id: latest_superseder_id or None}
    """
    result: dict[int, int | None] = {did: None for did in decision_ids}
    unique_ids = list(result)
    # SQLite のバインド変数の上限に当たらないよう、IN 句を区切って問い合わせる
    for start in range(0, len(unique_ids), _IN_CHUNK):
        chunk = unique_ids[start:start + _IN_CHUNK]
        placeholders = ",".join("?" * len(chunk))
        rows = conn.execute(
            f"SELECT s.target_id, s.source_id FROM decision_supersedes s "
            f"JOIN decisions n ON n.id = s.source_id "
            f"WHERE s.target_id IN ({placeholders}) AND s.kind = 'replaces' "
            f"AND n.retracted_at IS NULL "
            f"ORDER BY s.target_id, s.created_at DESC, s.source_id DESC",
            tuple(chunk),
        ).fetchall()
        for r in rows:
            tid = r["target_id"]
            if result[tid] is None:
                result[tid] = r["source_id"]
    return result


def get_current_heads(conn: sqlite3.Connection, decision_ids: list[int]) -> dict[int, dict]:
    """置き換え済みの decision について、置き換えを辿った先の現行の decision を返す。

    置き換えの判定は get_superseded_by_batch（生きた置き換えのみ）に合わせる。置き換えた側が
    さらに置き換えられていれば最後まで辿る。置き換えられていない id は返り値に含めない。

    Returns:
        {decision_id: {"id": 現行のdecisionのid, "title": その題（短く切る）}}
    """
    heads: dict[int, int] = {}
    visited = {did: {did} for did in decision_ids}
    pending = {did: did for did in decision_ids}
    while pending:
        newer = get_superseded_by_batch(conn, list(set(pending.values())))
        following: dict[int, int] = {}
        for origin, current in pending.items():
            next_id = newer[current]
            if next_id is None or next_id in visited[origin]:
                continue
            visited[origin].add(next_id)
            heads[origin] = following[origin] = next_id
        pending = following
    if not heads:
        return {}
    head_ids = list(set(heads.values()))
    titles: dict[int, str] = {}
    for start in range(0, len(head_ids), _IN_CHUNK):
        chunk = head_ids[start:start + _IN_CHUNK]
        placeholders = ",".join("?" * len(chunk))
        for r in conn.execute(
            f"SELECT id, COALESCE(title, decision) AS title FROM decisions WHERE id IN ({placeholders})",
            tuple(chunk),
        ):
            titles[r["id"]] = (r["title"] or "")[:config.RELATED_RECORDS_TITLE_MAX_LEN]
    return {origin: {"id": head, "title": titles[head]} for origin, head in heads.items()}
