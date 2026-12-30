"""FTS5 + ベクトル ハイブリッド検索サービス"""
import dataclasses
import json
import logging
import math
import re
import sqlite3
import textwrap
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, cast

from sqlite_vec import serialize_float32

from src import config
from src.db import execute_query, get_connection, get_db_path, row_to_dict
from src.infra.session_identity import delivery_key, evict_for_new_key
from src.services import embedding_service, precedent_pure, research_service
from src.services.alias_words import AliasWords
from src.services.readable_id import strip_entity_id_inplace
from src.services.supersede_service import (
    compute_destabilization_info_batch,
    get_current_heads,
    get_superseded_by_batch,
)
from src.services.tag_service import (
    get_archived_tags_for_strings,
    get_effective_tags,
    get_effective_tags_batch_by_ids,
    get_entity_tags,
    get_entity_tags_batch,
    parse_tag,
)

logger = logging.getLogger(__name__)

SEARCHABLE_TYPES = {'topic', 'decision', 'activity', 'log', 'material'}
VALID_TYPES = SEARCHABLE_TYPES

# 記録=クエリ添付でadd_logs/add_materialが使う候補type（全種別からtopicを除く）
RELATED_RECORDS_CROSS_TYPES = ['decision', 'activity', 'material', 'log']

GET_BY_IDS_MAX = 20

TYPE_TO_TABLE = {
    'topic': 'discussion_topics',
    'decision': 'decisions',
    'activity': 'activities',
    'log': 'discussion_logs',
    'material': 'materials',
}

# snippetソースの対応表: type → (テーブル名, カラム名)
SNIPPET_SOURCE = {
    'topic': ('discussion_topics', 'description'),
    'decision': ('decisions', 'decision'),
    'activity': ('activities', 'description'),
    'log': ('discussion_logs', 'content'),
    'material': ('materials', 'content'),
}

SNIPPET_MAX_LEN = 200

# details付与パラメータ
DETAILS_MAX_RESULTS = 10

DETAILS_DESCRIPTION_MAX = 500
# RRFパラメータ
RRF_K = 60
RRF_W_FTS = 1.0
RRF_W_VEC = 1.0
RRF_W_TAG = 0.5

# Adaptive RRF: FTS/ベクトルのヒット数比率に応じて重みを動的調整
ADAPTIVE_RRF_ENABLED = True
ADAPTIVE_RRF_THRESHOLDS: tuple[tuple[float, float, float], ...] = (
    # (ratio上限, w_fts, w_vec) — ratioが小さい順に評価
    (0.2, 0.5, 1.5),
    (0.5, 0.8, 1.2),
)
assert all(
    ADAPTIVE_RRF_THRESHOLDS[i][0] < ADAPTIVE_RRF_THRESHOLDS[i + 1][0]
    for i in range(len(ADAPTIVE_RRF_THRESHOLDS) - 1)
), "ADAPTIVE_RRF_THRESHOLDS must be sorted in ascending order of threshold"

from src.config import (  # noqa: E402
    ARCHIVED_DEMOTION_FACTOR,
    RECENCY_DECAY_FLOOR,
    RECENCY_DECAY_FLOOR_DECISION_LIVE,
    RECENCY_DECAY_RATE,
)

# Query Expansion パラメータ
QE_DISTANCE_THRESHOLD = 0.3   # コサイン距離。これ未満のタグを拡張候補とする
QE_MAX_EXPANSIONS = 5          # 全キーワード合計での最大拡張タグ数
QE_EXCLUDE_NAMESPACES = True   # namespace付きタグを除外するか

# nearby_tags パラメータ
NEARBY_TAGS_LIMIT = 5          # 返却するnearby_tagsの最大件数

# sqlite-vec の KNN クエリで指定できる k の上限
VEC_KNN_MAX_K = 4096

# RRF / recency boost 後に offset+limit で切り詰めるための拡大係数。
# search() が retriever に渡す fetch_limit = (offset + limit) * FETCH_LIMIT_MULTIPLIER
FETCH_LIMIT_MULTIPLIER = 5

# search() のlimitの上限
SEARCH_LIMIT_MAX = 50


@dataclass(frozen=True)
class SearchContext:
    """search() のステージ間で受け渡す検索パラメータコンテキスト。

    フィールドは Validate / Normalize / Expand 完了後の確定値を保持する。
    frozen のため後段ステージで書き換える場合は dataclasses.replace を使う。

    fields:
        keywords: 正規化済み元キーワード（QE 拡張を含まない）
        fts_keywords: FTS5 用キーワード（QE 拡張済みの場合がある）
        original_keyword_count: QE 拡張時の元キーワード件数。未拡張時は None
        tag_ids: タグフィルタ用に解決済みの tag_id（未指定時は None）
        entity_type: 検索対象 entity_type フィルタ（未指定時は None）
        limit: 最終 limit（1..50）
        offset: ページネーション offset
        fetch_limit: 各 retriever に渡す多めの取得件数
        keyword_mode: "and" / "or"
        include_details: details 添付フラグ
        date_after: 日付フィルタ下限（補完なし）
        date_before: 日付フィルタ上限（日付のみ指定時は 23:59:59 補完済）
        domain: telemetry 用に保持する元 domain 引数
    """
    keywords: tuple[str, ...]
    fts_keywords: tuple[str, ...]
    original_keyword_count: int | None
    tag_ids: tuple[int, ...] | None
    entity_type: str | None
    limit: int
    offset: int
    fetch_limit: int
    keyword_mode: Literal["and", "or"]
    include_details: bool
    date_after: str | None
    date_before: str | None
    domain: str | None
    # 元キーワードごとの、登録済みの別名での言い方（keywords と同じ並び。FTSだけが使う）
    alias_forms: tuple[tuple[str, ...], ...] = ()


def build_common_where(
    ctx: SearchContext,
    *,
    si_alias: str = "si",
) -> tuple[str, list]:
    """3 retriever で共通する WHERE 句（entity_type / date 範囲）を組み立てる。

    Args:
        ctx: SearchContext
        si_alias: 参照するテーブルエイリアス。空文字列の場合はカラム prefix なし
            （例: _vector_search の "FROM search_index ..." のような無エイリアス参照用）

    Returns:
        (sql_fragment, params)
        sql_fragment は "AND ..." で始まる WHERE 連結用フラグメント（複数 AND 句を
        改行で連結）。呼び出し元で SQL テンプレート内のインデントに合わせて
        textwrap.indent で字下げする想定。
        params は ? の順序に沿ったパラメータリスト。

    retract フィルタは search_index / FTS5 / vec_index からの物理削除モデルへ移行済の
    ため含めない。
    """
    prefix = f"{si_alias}." if si_alias else ""
    parts: list[str] = [f"AND (? IS NULL OR {prefix}source_type = ?)"]
    params: list = [ctx.entity_type, ctx.entity_type]

    if ctx.date_after:
        parts.append(f"AND {prefix}created_at >= ?")
        params.append(ctx.date_after)

    if ctx.date_before:
        parts.append(f"AND {prefix}created_at <= ?")
        params.append(ctx.date_before)

    return "\n".join(parts), params


def _exec_select(conn: sqlite3.Connection, query: str, params=()) -> list[sqlite3.Row]:
    """共有 conn 上で SELECT を実行する内部ヘルパ。

    旧 ``execute_query`` (自前で conn を開閉する版) と同じ ``sqlite3.Error`` ラップ規約
    (``"クエリ実行エラー: {e}"``) を維持するため、retriever 群はこのヘルパを使う。
    """
    try:
        return conn.execute(query, params).fetchall()
    except sqlite3.Error as e:
        raise sqlite3.Error(f"クエリ実行エラー: {e}") from e


def _escape_fts5_query(keyword: str) -> str:
    """FTS5クエリ用のエスケープ処理。ダブルクォートで囲む。"""
    # ダブルクォート内のダブルクォートは2つ重ねてエスケープ
    escaped = keyword.replace('"', '""')
    return f'"{escaped}"'


def _keyword_forms(ctx: SearchContext) -> list[list[str]]:
    """元キーワードごとの、FTSで引ける言い方（元の語と登録済みの別名）。"""
    aliases = ctx.alias_forms or ((),) * len(ctx.keywords)
    return [
        [f for f in dict.fromkeys((kw, *forms)) if len(f) >= 3]
        for kw, forms in zip(ctx.keywords, aliases, strict=True)
    ]


def _any_form(forms: list[str]) -> str:
    """どの言い方でも合うFTSの式。"""
    parts = [_escape_fts5_query(f) for f in forms]
    return parts[0] if len(parts) == 1 else f"({' OR '.join(parts)})"


def _fts_usable(ctx: SearchContext) -> bool:
    """FTSで引けるか。AND時は全キーワード、OR時はどれか1つに、3文字以上の言い方があればよい。"""
    usable = [bool(forms) for forms in _keyword_forms(ctx)]
    if ctx.keyword_mode == "or":
        return any(usable) or any(len(kw) >= 3 for kw in ctx.fts_keywords)
    return all(usable)


def _expand_query_with_tags(keywords: list[str]) -> list[str]:
    """キーワードをtag_vec KNN検索で拡張する。

    各キーワードでtag_vecをKNN検索し、距離がQE_DISTANCE_THRESHOLD未満の
    素タグ（QE_EXCLUDE_NAMESPACES=True時はnamespace付きを除外）を
    FTSクエリに追加する拡張キーワードリストを返す。

    拡張されたキーワードは元のキーワードの末尾に追加される。
    元のキーワードと重複するタグは除外される。

    Args:
        keywords: 元のキーワードリスト

    Returns:
        拡張後のキーワードリスト（元のキーワード + 拡張タグ名）
    """
    expanded = list(keywords)
    existing = {kw.lower() for kw in keywords}
    expansion_count = 0

    try:
        # 全キーワードの類似タグ候補を収集
        candidate_tag_ids: list[tuple[int, float]] = []
        for kw in keywords:
            similar = embedding_service.search_similar_tags(kw, k=10)
            for tag_id, distance in similar:
                if distance < QE_DISTANCE_THRESHOLD:
                    candidate_tag_ids.append((tag_id, distance))

        if not candidate_tag_ids:
            return expanded

        # 候補タグのIDを一括で取得
        unique_ids = list({tid for tid, _ in candidate_tag_ids})
        placeholders = ",".join("?" * len(unique_ids))
        rows = execute_query(
            f"SELECT id, namespace, name FROM tags WHERE id IN ({placeholders})",
            tuple(unique_ids),
        )
        tag_info_map: dict[int, tuple[str, str]] = {}
        for row in rows:
            tag_info_map[row["id"]] = (row["namespace"], row["name"])

        # 距離順でソートして拡張タグを選定
        candidate_tag_ids.sort(key=lambda x: x[1])
        for tag_id, _distance in candidate_tag_ids:
            if expansion_count >= QE_MAX_EXPANSIONS:
                break

            info = tag_info_map.get(tag_id)
            if not info:
                continue

            namespace, name = info

            # namespace付きタグを除外
            if QE_EXCLUDE_NAMESPACES and namespace:
                continue

            # 元のキーワードとの重複チェック
            if name.lower() in existing:
                continue

            expanded.append(name)
            existing.add(name.lower())
            expansion_count += 1
    except Exception:
        logger.warning("Query expansion failed, using original keywords", exc_info=True)

    return expanded


# decision本文の先頭からtitleを除いたあと、続きの頭に残る区切りとして読み飛ばす文字
_TITLE_SEPARATOR_CHARS = " \t\r\n　。、．，.,:：;；-‐—―・"


def _strip_repeated_title(body: str, title: str) -> str:
    """decision本文がtitleと同じかtitleで始まるとき、繰り返し分を除いた残りを返す。

    titleを省いたdecisionはtitleが本文そのもの（COALESCE(title, decision)）になり、
    titleと同じ文で本文を書き出すdecisionも多いため、snippetが同じ文を二度運ばないようにする。
    titleが本文の先頭と一致しなければ本文をそのまま返す。
    """
    if not title or not body.startswith(title):
        return body
    return body[len(title):].lstrip(_TITLE_SEPARATOR_CHARS)


def _attach_snippets(results: list[dict]) -> None:
    """検索結果にsnippetを付与する（in-place）。

    typeごとにバッチクエリでsnippetソースを取得し、先頭SNIPPET_MAX_LEN文字を
    snippetフィールドとして付与する。titleは結果に別に付くので、snippetには繰り返さない
    （decisionは本文の頭がtitleと同じならその分を除く。titleの無いdecisionはtitleが
    本文そのものなのでsnippetは空になる）。
    logのtitleが空の場合はcontentの先頭50文字をフォールバック表示する。
    """
    # typeごとにグループ化
    by_type: dict[str, list[dict]] = {}
    for item in results:
        by_type.setdefault(item["type"], []).append(item)

    for type_name, items in by_type.items():
        if type_name not in SNIPPET_SOURCE:
            for item in items:
                item["snippet"] = ""
            continue
        table, column = SNIPPET_SOURCE[type_name]
        ids = [item["id"] for item in items]
        placeholders = ",".join("?" * len(ids))
        rows = execute_query(
            f"SELECT id, {column} FROM {table} WHERE id IN ({placeholders})",
            tuple(ids),
        )
        if type_name == "decision":
            title_map = {item["id"]: item.get("title") or "" for item in items}
            snippet_map = {
                r["id"]: _strip_repeated_title(r[column] or "", title_map.get(r["id"], ""))[:SNIPPET_MAX_LEN]
                for r in rows
            }
        else:
            snippet_map = {r["id"]: (r[column] or "")[:SNIPPET_MAX_LEN] for r in rows}
        for item in items:
            item["snippet"] = snippet_map.get(item["id"], "")

        if type_name == "material":
            content_map = {r["id"]: r[column] for r in rows}
            for item in items:
                research_service.attach_age(item, content_map.get(item["id"]))

        # log: titleが空の場合にcontentの先頭50文字をフォールバック
        if type_name == "log":
            for item in items:
                if not item["title"]:
                    item["title"] = snippet_map.get(item["id"], "")[:50]


def _attach_details(results: list[dict]) -> None:
    """検索結果にdetailsを付与する（in-place）。

    typeごとにバッチクエリで詳細情報を取得し、detailsフィールドとして付与する。
    - topic: description(500文字制限) + recent_decisions最大3件（取り下げ済みの決定は除く）
    - activity: description(500文字制限) + status
    - decision: decision + reason全文
    - log: content先頭500文字
    - material: detailsは付与しない（snippetのまま）
    """
    if not results:
        return

    # typeごとにグループ化
    by_type: dict[str, list[dict]] = {}
    for item in results:
        by_type.setdefault(item["type"], []).append(item)

    for type_name, items in by_type.items():
        ids = [item["id"] for item in items]
        placeholders = ",".join("?" * len(ids))

        if type_name == "topic":
            # description取得
            rows = execute_query(
                f"SELECT id, description FROM discussion_topics WHERE id IN ({placeholders})",
                tuple(ids),
            )
            desc_map = {r["id"]: (r["description"] or "")[:DETAILS_DESCRIPTION_MAX] for r in rows}

            # recent_decisions取得（各topicの最新3件）
            # topicごとにまとめてクエリし、ROW_NUMBERで上位3件に絞る
            decision_rows = execute_query(
                f"""
                SELECT r.target_id AS topic_id, d.decision, d.reason,
                       ROW_NUMBER() OVER (PARTITION BY r.target_id ORDER BY d.id DESC) AS rn
                FROM decisions d
                JOIN relations r ON r.source_type='decision' AND r.source_id=d.id
                                AND r.target_type='topic' AND r.relation_type='belongs_to'
                WHERE r.target_id IN ({placeholders})
                  AND d.retracted_at IS NULL
                """,
                tuple(ids),
            )
            decisions_map: dict[int, list[dict]] = {}
            for r in decision_rows:
                if r["rn"] <= 3:
                    decisions_map.setdefault(r["topic_id"], []).append({
                        "decision": r["decision"],
                        "reason": r["reason"],
                    })

            for item in items:
                item["details"] = {
                    "description": desc_map.get(item["id"], ""),
                    "recent_decisions": decisions_map.get(item["id"], []),
                }

        elif type_name == "activity":
            rows = execute_query(
                f"SELECT id, description, status FROM activities WHERE id IN ({placeholders})",
                tuple(ids),
            )
            detail_map = {
                r["id"]: {
                    "description": (r["description"] or "")[:DETAILS_DESCRIPTION_MAX],
                    "status": r["status"],
                }
                for r in rows
            }
            for item in items:
                item["details"] = detail_map.get(item["id"], {"description": "", "status": ""})

        elif type_name == "decision":
            rows = execute_query(
                f"SELECT id, decision, reason FROM decisions WHERE id IN ({placeholders})",
                tuple(ids),
            )
            detail_map = {
                r["id"]: {
                    "decision": r["decision"],
                    "reason": r["reason"],
                }
                for r in rows
            }
            for item in items:
                item["details"] = detail_map.get(item["id"], {"decision": "", "reason": ""})

        elif type_name == "log":
            rows = execute_query(
                f"SELECT id, content FROM discussion_logs WHERE id IN ({placeholders})",
                tuple(ids),
            )
            detail_map = {
                r["id"]: {
                    "content": (r["content"] or "")[:DETAILS_DESCRIPTION_MAX],
                }
                for r in rows
            }
            for item in items:
                item["details"] = detail_map.get(item["id"], {"content": ""})

        # material: detailsは付与しない（snippetのまま）


def _attach_tags(results: list[dict]) -> None:
    """検索結果にtagsを付与する（in-place）。

    typeごとに適切な方法でタグを取得する:
    - topic/activity: get_entity_tags_batch でバッチ取得
    - decision/log: get_effective_tags_batch_by_ids でバッチ取得（UNION継承）
    """
    if not results:
        return

    by_type: dict[str, list[dict]] = {}
    for item in results:
        by_type.setdefault(item["type"], []).append(item)

    conn = get_connection()
    try:
        for type_name, items in by_type.items():
            if type_name == "topic":
                ids = [item["id"] for item in items]
                tag_map = get_entity_tags_batch(conn, "topic_tags", "topic_id", ids)
                for item in items:
                    item["tags"] = tag_map.get(item["id"], [])
            elif type_name == "activity":
                ids = [item["id"] for item in items]
                tag_map = get_entity_tags_batch(conn, "activity_tags", "activity_id", ids)
                for item in items:
                    item["tags"] = tag_map.get(item["id"], [])
            elif type_name in ("decision", "log"):
                ids = [item["id"] for item in items]
                tags_map = get_effective_tags_batch_by_ids(conn, type_name, ids)
                for item in items:
                    item["tags"] = tags_map.get(item["id"], [])
            elif type_name == "material":
                # material: material_tagsから直接取得
                ids = [item["id"] for item in items]
                tag_map = get_entity_tags_batch(conn, "material_tags", "material_id", ids)
                for item in items:
                    item["tags"] = tag_map.get(item["id"], [])
            else:
                for item in items:
                    item["tags"] = []
    finally:
        conn.close()


# 共起テーブル定義: (テーブル名, エンティティIDカラム名)
_CO_OCCURRENCE_TABLES = [
    ("topic_tags", "topic_id"),
    ("decision_tags", "decision_id"),
    ("log_tags", "log_id"),
    ("activity_tags", "activity_id"),
    ("material_tags", "material_id"),
]


def _compute_nearby_tags(
    results: list[dict],
    query_tag_ids: list[int] | None,
    offset: int,
) -> list[dict]:
    """検索結果のタグ共起から関連タグを計算する。

    5タグテーブルのself-joinで共起関係を集計し、結果に含まれないタグを
    co_count降順で返す。namespace付きタグ(domain:/intent:)は除外。

    Args:
        results: _attach_tags済みの検索結果
        query_tag_ids: 検索フィルタに使用されたtag_id（除外用）
        offset: ページネーションオフセット

    Returns:
        [{"tag": "tag_name", "co_count": N}, ...]
    """
    if offset > 0 or not results:
        return []

    # resultsからタグ文字列を収集
    all_tag_strings: set[str] = set()
    for item in results:
        all_tag_strings.update(item.get("tags", []))

    if not all_tag_strings:
        return []

    conn = get_connection()
    try:
        # タグ文字列→tag_id解決（エイリアスも考慮）
        result_tag_ids = set(_resolve_tag_ids_readonly(conn, list(all_tag_strings)))

        if not result_tag_ids:
            return []

        # 除外セット: 結果タグ + クエリフィルタタグ
        exclude_ids = set(result_tag_ids)
        if query_tag_ids:
            exclude_ids.update(query_tag_ids)

        result_ids_list = list(result_tag_ids)
        exclude_ids_list = list(exclude_ids)

        ph_in = ",".join("?" * len(result_ids_list))
        ph_not = ",".join("?" * len(exclude_ids_list))

        # 各テーブルでself-join → テーブル単位でGROUP BY → UNION ALL
        unions = []
        params: list = []
        for table, id_col in _CO_OCCURRENCE_TABLES:
            unions.append(f"""
                SELECT t2.tag_id, COUNT(DISTINCT t1.{id_col}) AS co_count
                FROM {table} t1
                JOIN {table} t2 ON t1.{id_col} = t2.{id_col}
                WHERE t1.tag_id IN ({ph_in})
                  AND t2.tag_id NOT IN ({ph_not})
                GROUP BY t2.tag_id
            """)
            params.extend(result_ids_list)
            params.extend(exclude_ids_list)

        union_sql = " UNION ALL ".join(unions)
        query = f"""
            SELECT t.name, SUM(sub.co_count) AS total_co_count
            FROM ({union_sql}) sub
            JOIN tags t ON t.id = sub.tag_id
            WHERE t.namespace = ''
            GROUP BY sub.tag_id, t.name
            ORDER BY total_co_count DESC
            LIMIT ?
        """
        params.append(NEARBY_TAGS_LIMIT)

        rows = conn.execute(query, tuple(params)).fetchall()
        return [{"tag": row["name"], "co_count": row["total_co_count"]} for row in rows]
    finally:
        conn.close()


def _resolve_tag_ids_readonly(conn, tag_strings: list[str]) -> list[int]:
    """タグ文字列からtag_idを取得（SELECT ONLY、新規作成しない）。

    存在しないタグが含まれる場合、そのタグは無視される。
    全タグが存在しない場合は空リストを返す。
    エイリアスタグの場合はcanonical側のIDを返す。
    """
    tag_ids = []
    for tag_str in tag_strings:
        ns, name = parse_tag(tag_str)
        row = conn.execute(
            "SELECT id, canonical_id FROM tags WHERE namespace = ? AND name = ?",
            (ns, name)
        ).fetchone()
        if row:
            effective_id = row["canonical_id"] if row["canonical_id"] is not None else row["id"]
            tag_ids.append(effective_id)
    return tag_ids


def _build_tag_filter_body(tag_ids: list[int]) -> tuple[str, list]:
    """タグ一致エンティティの集合を表す "tag_filtered AS (...)" CTE本体を組み立てる。

    WITHキーワードは含まない(単体では未完成のSQL断片)。単独CTEとして使う
    _build_tag_filter_cte と、他のCTEと1つのWITH句に連結する
    _build_vector_candidates_cte の両方が、文字列操作に頼らずこの本体を共有する。

    Returns:
        (cte_body, params) のタプル。cte_body は "tag_filtered AS (...)" の形式。
    """
    n_tags = len(tag_ids)
    placeholders = ",".join("?" * n_tags)

    # topic 経由の継承は CROSS JOIN で topic_tags（指定タグの索引）を外側に固定する。
    # 普通の JOIN だと統計の無い DB で relations の belongs_to を全走査する順になる。

    cte_body = f"""tag_filtered AS (
        -- topic (直接タグ)
        SELECT 'topic' AS source_type, topic_id AS source_id FROM (
            SELECT tt.topic_id, tt.tag_id
            FROM topic_tags tt
            WHERE tt.tag_id IN ({placeholders})
        ) GROUP BY topic_id HAVING COUNT(DISTINCT tag_id) = ?

        UNION ALL
        -- activity (直接タグ)
        SELECT 'activity', activity_id FROM (
            SELECT at.activity_id, at.tag_id
            FROM activity_tags at
            WHERE at.tag_id IN ({placeholders})
        ) GROUP BY activity_id HAVING COUNT(DISTINCT tag_id) = ?

        UNION ALL
        -- decision (UNION継承)
        SELECT 'decision', decision_id FROM (
            SELECT d.id AS decision_id, tt.tag_id
            FROM topic_tags tt
            CROSS JOIN relations r ON r.target_type='topic' AND r.target_id = tt.topic_id
                            AND r.source_type='decision' AND r.relation_type='belongs_to'
            CROSS JOIN decisions d ON d.id = r.source_id
            WHERE tt.tag_id IN ({placeholders})
            UNION
            SELECT dt.decision_id, dt.tag_id
            FROM decision_tags dt WHERE dt.tag_id IN ({placeholders})
        ) GROUP BY decision_id HAVING COUNT(DISTINCT tag_id) = ?

        UNION ALL
        -- log (UNION継承)
        SELECT 'log', log_id FROM (
            SELECT dl.id AS log_id, tt.tag_id
            FROM topic_tags tt
            CROSS JOIN relations r ON r.target_type='topic' AND r.target_id = tt.topic_id
                            AND r.source_type='log' AND r.relation_type='belongs_to'
            CROSS JOIN discussion_logs dl ON dl.id = r.source_id
            WHERE tt.tag_id IN ({placeholders})
            UNION
            SELECT lt.log_id, lt.tag_id
            FROM log_tags lt WHERE lt.tag_id IN ({placeholders})
        ) GROUP BY log_id HAVING COUNT(DISTINCT tag_id) = ?

        UNION ALL
        -- material (直接タグ)
        SELECT 'material', material_id FROM (
            SELECT mt.material_id, mt.tag_id
            FROM material_tags mt
            WHERE mt.tag_id IN ({placeholders})
        ) GROUP BY material_id HAVING COUNT(DISTINCT tag_id) = ?
    )"""

    # パラメータ: 各セクションに tag_ids + n_tags を渡す
    params: list = []
    # topic
    params.extend(tag_ids)
    params.append(n_tags)
    # activity
    params.extend(tag_ids)
    params.append(n_tags)
    # decision (2つのIN句)
    params.extend(tag_ids)
    params.extend(tag_ids)
    params.append(n_tags)
    # log (2つのIN句)
    params.extend(tag_ids)
    params.extend(tag_ids)
    params.append(n_tags)
    # material (1つのIN句)
    params.extend(tag_ids)
    params.append(n_tags)

    return cte_body, params


def _build_tag_filter_cte(tag_ids: list[int]) -> tuple[str, list]:
    """タグフィルタ用のCTE SQLとパラメータを構築する。

    Returns:
        (cte_sql, params) のタプル。cte_sqlは "WITH tag_filtered AS (...)" の形式。
    """
    cte_body, params = _build_tag_filter_body(tag_ids)
    return f"\n    WITH {cte_body}\n    ", params


def _build_vector_candidates_cte(
    tag_ids: list[int] | None, common_where: str, common_params: list,
) -> tuple[str, list]:
    """filter-first KNN の候補集合(candidates CTE)を組み立てる。

    タグ/型/日付フィルタをKNN実行前に確定させ、グローバルKNN→post-filterで
    フィルタ集合外にターゲットが落ちる recall collapse を避ける。tag_ids 未指定時も
    候補集合を search_index 全体に絞ることで、孤児 vec_index 行(対応する
    search_index 行を持たない)がKNN候補スロットを消費しない副次効果を得る。

    Args:
        tag_ids: タグフィルタ対象のtag_id群。Noneまたは空なら候補集合をsearch_index
            全体から選ぶ(タグによる絞り込みをしない)。
        common_where: build_common_where() の戻り値("AND ..." フラグメント)。
        common_params: 同上の params。

    Returns:
        (cte_sql, params)。cte_sql は "WITH ... candidates AS (...)" 形式で終端に
        SELECTを含まない。呼び出し側は続けて "SELECT rowid, distance FROM vec_index
        WHERE embedding MATCH ? AND rowid IN (SELECT id FROM candidates) AND k = ?"
        を連結する。
    """
    common_where_indented = textwrap.indent(common_where, " " * 10).lstrip()
    if tag_ids:
        tag_cte_body, tag_params = _build_tag_filter_body(tag_ids)
        cte_sql = f"""
        WITH {tag_cte_body},
        candidates AS (
            SELECT si.id
            FROM search_index si
            JOIN tag_filtered tf ON tf.source_type = si.source_type AND tf.source_id = si.source_id
            WHERE 1=1
              {common_where_indented}
        )
        """
        return cte_sql, [*tag_params, *common_params]

    cte_sql = f"""
    WITH candidates AS (
        SELECT si.id
        FROM search_index si
        WHERE 1=1
          {common_where_indented}
    )
    """
    return cte_sql, list(common_params)


def _resolve_vec_rowids(conn: sqlite3.Connection, rowids: list[int]) -> dict[int, dict]:
    """candidates CTE を通過済みの vec_index rowid 群を search_index の行へ解決する。

    filter-first KNN で既にフィルタ確定済みの rowid のみを渡す前提のため、ここでの
    追加フィルタは不要。戻り値は search_index.id をキーにした dict。
    """
    if not rowids:
        return {}
    placeholders = ",".join("?" * len(rowids))
    rows = _exec_select(
        conn,
        f"SELECT id, source_type, source_id, title FROM search_index WHERE id IN ({placeholders})",
        tuple(rowids),
    )
    return {row_to_dict(row)["id"]: row_to_dict(row) for row in rows}


def fts_retrieve(ctx: SearchContext, conn: sqlite3.Connection) -> list[dict]:
    """FTS5 retriever。bm25 ランク順の結果リストを返す。

    retract 時に search_index / search_index_fts / vec_index から物理削除されるため、
    取り消し済みエンティティは検索対象に現れない。

    Args:
        ctx: SearchContext。ctx.fts_keywords / ctx.keyword_mode /
            ctx.original_keyword_count / ctx.tag_ids / ctx.entity_type /
            ctx.fetch_limit / ctx.date_after / ctx.date_before を参照する。
        conn: 呼出元 (orchestrator) が開いた共有 SQLite コネクション。
    """
    keywords = list(ctx.fts_keywords)
    # 元キーワードと、その別名での言い方のうち、3文字以上（trigramで引ける）のもの
    originals = _keyword_forms(ctx)

    # OR時: 3文字以上のキーワードだけでFTS5クエリを組む（2文字はフィルタ除外）
    if ctx.keyword_mode == "or":
        fts_keywords = [kw for kw in keywords if len(kw) >= 3]
        fts_keywords += [f for forms in originals for f in forms if f not in fts_keywords]
        if not fts_keywords:
            return []
        escaped_parts = [_escape_fts5_query(kw) for kw in fts_keywords]
        escaped_keyword = " OR ".join(escaped_parts)
    else:
        original_kw_count = ctx.original_keyword_count
        original_parts = [_any_form(forms or [kw]) for kw, forms in zip(ctx.keywords, originals, strict=True)]
        if original_kw_count is not None and original_kw_count < len(keywords):
            # QE拡張あり: 元キーワードをAND結合し、拡張タグをOR追加
            expanded_parts = [_escape_fts5_query(kw) for kw in keywords[original_kw_count:]]
            original_query = " AND ".join(original_parts)
            # (元kw1 AND 元kw2) OR 拡張1 OR 拡張2
            all_parts = [f"({original_query})"] + expanded_parts
            escaped_keyword = " OR ".join(all_parts)
        else:
            escaped_keyword = " AND ".join(original_parts)

    common_where, common_params = build_common_where(ctx, si_alias="si")
    common_where_indented = textwrap.indent(common_where, " " * 10).lstrip()
    tag_ids = list(ctx.tag_ids) if ctx.tag_ids else None

    if tag_ids:
        cte_sql, cte_params = _build_tag_filter_cte(tag_ids)
        query = f"""
        {cte_sql}
        SELECT
          si.source_type AS type,
          si.source_id AS id,
          si.title
        FROM search_index_fts
        JOIN search_index si ON si.id = search_index_fts.rowid
        JOIN tag_filtered tf ON tf.source_type = si.source_type AND tf.source_id = si.source_id
        WHERE search_index_fts MATCH ?
          {common_where_indented}
        ORDER BY bm25(search_index_fts, 5.0, 1.0)
        LIMIT ?
        """
        params = (*cte_params, escaped_keyword, *common_params, ctx.fetch_limit)
    else:
        query = f"""
        SELECT
          si.source_type AS type,
          si.source_id AS id,
          si.title
        FROM search_index_fts
        JOIN search_index si ON si.id = search_index_fts.rowid
        WHERE search_index_fts MATCH ?
          {common_where_indented}
        ORDER BY bm25(search_index_fts, 5.0, 1.0)
        LIMIT ?
        """
        params = (escaped_keyword, *common_params, ctx.fetch_limit)

    rows = _exec_select(conn, query, params)
    results = []
    for row in rows:
        r = row_to_dict(row)
        results.append({
            "type": r["type"],
            "id": r["id"],
            "title": r["title"],
        })
    return results


def vector_retrieve(ctx: SearchContext, conn: sqlite3.Connection) -> list[dict] | None:
    """ベクトル retriever。ベクトル検索が無効/失敗時は None を返す。

    OR + 複数キーワード時も含め、embedding 取得に1つでも成功していれば
    ヒット0件でも `[]` を返す（None は全キーワードで embedding 取得自体に
    失敗した場合のみ）。「使えたが該当なし」と「使えなかった」を区別する契約。

    タグ / 型 / 日付フィルタは candidates CTE (`_build_vector_candidates_cte`) で
    KNN 実行前に確定させる（filter-first KNN）。フィルタ付き検索の返却は
    「フィルタ集合内の正確な top-k」になり、recall がフィルタ集合サイズと無関係な
    グローバル top-fetch_limit に落ちる構造（recall collapse）を持たない。
    retract 時に vec_index から物理削除されるため、取り消し済みエンティティも
    候補集合に現れない。

    Args:
        ctx: SearchContext。ベクトル検索は元の ctx.keywords を使用し、
            QE 拡張済みの ctx.fts_keywords は参照しない。
        conn: 呼出元 (orchestrator) が開いた共有 SQLite コネクション。
    """
    keywords = list(ctx.keywords)
    # sqlite-vec の KNN は k の上限が決まっており、超えると SQL エラーになる
    fetch_limit = min(ctx.fetch_limit, VEC_KNN_MAX_K)
    tag_ids = list(ctx.tag_ids) if ctx.tag_ids else None

    try:
        common_where, common_params = build_common_where(ctx, si_alias="si")
        candidates_cte, candidates_params = _build_vector_candidates_cte(tag_ids, common_where, common_params)
        knn_query = f"""
        {candidates_cte}
        SELECT rowid, distance FROM vec_index
        WHERE embedding MATCH ?
          AND rowid IN (SELECT id FROM candidates)
          AND k = ?
        ORDER BY distance
        """

        if ctx.keyword_mode == "or" and len(keywords) > 1:
            # OR時: 各キーワードで個別にベクトル検索し、rowid単位で最小distanceにマージ。
            # candidates部分のSQL/paramsはキーワードに依存しないため使い回す。
            merged_distance: dict[int, float] = {}
            # embedding取得に1つでも成功したかを別管理する。
            # 「全キーワードでembedding取得自体に失敗」(=ベクトル検索利用不可、None)と
            # 「embeddingは取れたが該当キーワードでヒット0件」(=有効だが0件、[])を区別するため。
            any_embedding_succeeded = False
            for kw in keywords:
                query_embedding = embedding_service.encode_query(kw)
                if query_embedding is None:
                    continue
                any_embedding_succeeded = True

                blob = serialize_float32(query_embedding)
                vec_rows = _exec_select(conn, knn_query, (*candidates_params, blob, fetch_limit))
                for row in vec_rows:
                    r = row_to_dict(row)
                    rowid, distance = r["rowid"], r["distance"]
                    if rowid not in merged_distance or distance < merged_distance[rowid]:
                        merged_distance[rowid] = distance

            if not any_embedding_succeeded:
                return None
            if not merged_distance:
                return []

            resolved = _resolve_vec_rowids(conn, list(merged_distance.keys()))
            results = []
            for rowid, distance in merged_distance.items():
                hit = resolved.get(rowid)
                if hit is None:
                    continue
                results.append({
                    "type": hit["source_type"],
                    "id": hit["source_id"],
                    "title": hit["title"],
                    "distance": distance,
                })
            results.sort(key=lambda x: x["distance"])
            return results
        else:
            # AND時: 従来通り（スペース結合して1 embedding）
            combined_keyword = " ".join(keywords)
            query_embedding = embedding_service.encode_query(combined_keyword)
            if query_embedding is None:
                return None

            blob = serialize_float32(query_embedding)
            vec_rows = _exec_select(conn, knn_query, (*candidates_params, blob, fetch_limit))
            if not vec_rows:
                return []

            vec_data = {}
            for row in vec_rows:
                r = row_to_dict(row)
                vec_data[r["rowid"]] = r["distance"]

            resolved = _resolve_vec_rowids(conn, list(vec_data.keys()))
            results = []
            for rowid, distance in vec_data.items():
                hit = resolved.get(rowid)
                if hit is None:
                    continue
                results.append({
                    "type": hit["source_type"],
                    "id": hit["source_id"],
                    "title": hit["title"],
                    "distance": distance,
                })

            # distance順でソート（小さいほど類似度が高い）
            results.sort(key=lambda x: x["distance"])
            return results

    except (ValueError, RuntimeError, OSError, sqlite3.Error):
        # sqlite3.Error: vec_index と埋め込みの次元の食い違い等。ベクトル側の失敗で
        # 検索全体を落とさず、FTS / タグの結果だけで返す（縮退）
        logger.warning("Vector search failed, falling back to FTS-only", exc_info=True)
        return None


def find_similar_topics(
    text: str,
    exclude_id: int,
    limit: int = 3,
    embedding: list[float] | None = None,
) -> list[dict]:
    """テキストに類似するトピックをベクトル検索で取得する（自身を除外）。

    add_topic のレスポンスに含めるサジェスト用。
    embedding サーバー未起動時は空リストを返す。

    Args:
        text: 検索テキスト（title + description）
        exclude_id: 除外するトピックID（新規作成された自身）
        limit: 最大取得件数
        embedding: 事前生成済みのembeddingベクトル（指定時はencode_queryをスキップ）

    Returns:
        類似トピックのリスト [{id, title, distance}, ...]
    """
    try:
        query_embedding = embedding if embedding is not None else embedding_service.encode_query(text)
        if query_embedding is None:
            return []

        blob = serialize_float32(query_embedding)
        # filter-first KNN: candidates を「topic かつ自身以外」に絞ってからKNNするため、
        # グローバル top-k 圏外のトピックも取りこぼさない。over-fetch は不要。
        query = """
        WITH candidates AS (
            SELECT id FROM search_index
            WHERE source_type = 'topic' AND source_id != ?
        )
        SELECT rowid, distance FROM vec_index
        WHERE embedding MATCH ?
          AND rowid IN (SELECT id FROM candidates)
          AND k = ?
        ORDER BY distance
        """
        vec_rows = execute_query(query, (exclude_id, blob, limit))
        if not vec_rows:
            return []

        vec_data = {}
        for row in vec_rows:
            r = row_to_dict(row)
            vec_data[r["rowid"]] = r["distance"]

        rowids = list(vec_data.keys())
        rowid_placeholders = ",".join("?" * len(rowids))

        resolved_rows = execute_query(
            f"SELECT id, source_id, title FROM search_index WHERE id IN ({rowid_placeholders})",
            tuple(rowids),
        )

        results = []
        for row in resolved_rows:
            r = row_to_dict(row)
            results.append({
                "id": r["source_id"],
                "title": r["title"],
                "distance": round(vec_data[r["id"]], 4),
            })

        results.sort(key=lambda x: x["distance"])
        return results

    except (ValueError, RuntimeError, OSError, sqlite3.Error):
        logger.warning("find_similar_topics failed", exc_info=True)
        return []


def find_similar_decisions(
    exclude_id: int | None = None,
    topic_id: int | None = None,
    text: str | None = None,
    embedding: list[float] | None = None,
    limit: int = 3,
) -> list[dict]:
    """テキスト/embeddingに類似するdecisionをベクトル検索で取得する。

    add_decisions のレスポンスに含める「関連decision」サジェスト用。
    既存decisionのembedding（decision+reason+tagsで生成済み・vec_index格納済み）を
    KNNし、search_index経由でsource_type='decision'に絞り込む。
    矛盾・重複への気づきを促す導線であり、embeddingサーバー未起動時は空リストを返す。

    Args:
        exclude_id: 除外するdecision ID（新規作成された自身）。Noneなら除外しない
            （呼び出し元がdecision自体ではない場合、例: add_askのsimilar_precedents）
        topic_id: 関連decisionを絞り込む対象topic ID。Noneなら全topic横断で検索する
        text: 検索テキスト（embedding未指定時のみ使う）
        embedding: 事前生成済みのembeddingベクトル（指定時はencode_queryをスキップ）
        limit: 最大取得件数

    Returns:
        類似decisionのリスト [{id, title, distance}, ...]
        title は title優先・decision本文fallback（COALESCE(title, decision)）。
        distance は小さいほど類似度が高い。
    """
    try:
        query_embedding = embedding if embedding is not None else (
            embedding_service.encode_query(text) if text else None
        )
        if query_embedding is None:
            return []

        blob = serialize_float32(query_embedding)

        # filter-first KNN: decision型 + (指定時)同一topic + (指定時)自身除外 + retract除外を
        # candidates として先に確定してからKNNする。同一topicのdecisionがグローバル上位に
        # 居ない配置でも取りこぼさない。
        joins = "JOIN decisions d ON d.id = si.source_id"
        conditions = [
            "si.source_type = 'decision'",
            "d.retracted_at IS NULL",
        ]
        candidate_params: list = []
        if exclude_id is not None:
            conditions.append("si.source_id != ?")
            candidate_params.append(exclude_id)
        if topic_id is not None:
            joins += (
                " JOIN relations r ON r.source_type='decision' AND r.source_id=d.id"
                " AND r.target_type='topic' AND r.relation_type='belongs_to'"
            )
            conditions.append("r.target_id = ?")
            candidate_params.append(topic_id)

        query = f"""
        WITH candidates AS (
            SELECT si.id
            FROM search_index si
            {joins}
            WHERE {' AND '.join(conditions)}
        )
        SELECT rowid, distance FROM vec_index
        WHERE embedding MATCH ?
          AND rowid IN (SELECT id FROM candidates)
          AND k = ?
        ORDER BY distance
        """
        vec_rows = execute_query(query, (*candidate_params, blob, limit))
        if not vec_rows:
            return []

        vec_data = {}
        for row in vec_rows:
            r = row_to_dict(row)
            vec_data[r["rowid"]] = r["distance"]

        rowids = list(vec_data.keys())
        rowid_placeholders = ",".join("?" * len(rowids))

        resolved_rows = execute_query(
            f"""
            SELECT si.id, si.source_id, COALESCE(d.title, d.decision) AS title
            FROM search_index si
            JOIN decisions d ON d.id = si.source_id
            WHERE si.id IN ({rowid_placeholders})
            """,
            tuple(rowids),
        )

        results = []
        for row in resolved_rows:
            r = row_to_dict(row)
            results.append({
                "id": r["source_id"],
                "title": r["title"],
                "distance": round(vec_data[r["id"]], 4),
            })

        results.sort(key=lambda x: x["distance"])
        return results

    except (ValueError, RuntimeError, OSError, sqlite3.Error):
        logger.warning("find_similar_decisions failed", exc_info=True)
        return []


def find_related_records(
    embedding: list[float],
    entity_types: list[str],
    exclude: set[tuple[str, int]],
    topic_id: int | None = None,
    limit: int = 10,
) -> list[dict]:
    """事前生成済みembeddingに類似する既存記録を複数typeにまたがってベクトル検索する。

    記録=クエリ添付（add_logs/add_decisions/add_materialのbuilder）専用のKNN。
    find_similar_decisions/find_similar_topicsと違い、type絞り込みが単一ではなく
    entity_typesで複数指定できる点と、自身以外に「同じ呼び出しで作った他の記録」も
    excludeでまとめて除外できる点が異なる。

    Args:
        embedding: 事前生成済みのembeddingベクトル（呼び出し元が生成済みのものを渡す。
            本関数はencode_queryを呼ばない）
        entity_types: 候補とするsource_typeのリスト（例: ["decision"]、
            ["decision", "activity", "material", "log"]）
        exclude: 候補から除外する (type, id) の集合。新規作成された自身、および
            同一バッチで作られた他の記録を渡す
        topic_id: 指定時はdecisionのbelongs_to関係でそのtopicに絞る。entity_typesに
            'decision'以外を含む場合はtopic_idを指定しないこと（join対象がdecisionの
            belongs_to relationに限定されるため、他typeの候補が誤って絞り込まれる）
        limit: KNNのk（over-fetch用。呼び出し元が閾値・既出除外・上位N件選抜を
            後段で行う前提のため、最終的な採用件数より広めに取ること）

    Returns:
        [{"type": str, "id": int, "title": str, "distance": float}, ...] distance昇順。
        embeddingサーバー未起動時等、embedding自体がNoneの場合やKNN失敗時は空リスト。
    """
    if not entity_types:
        return []
    try:
        blob = serialize_float32(embedding)
        type_placeholders = ",".join("?" * len(entity_types))
        params: list = list(entity_types)

        joins = ""
        topic_clause = ""
        if topic_id is not None:
            joins = (
                " JOIN relations r ON r.source_type = si.source_type AND r.source_id = si.source_id"
                " AND r.target_type = 'topic' AND r.relation_type = 'belongs_to'"
            )
            topic_clause = " AND r.target_id = ?"
            params.append(topic_id)

        exclude_clause = ""
        for exclude_type, exclude_id in exclude:
            exclude_clause += " AND NOT (si.source_type = ? AND si.source_id = ?)"
            params.extend([exclude_type, exclude_id])

        query = f"""
        WITH candidates AS (
            SELECT si.id
            FROM search_index si
            {joins}
            WHERE si.source_type IN ({type_placeholders})
              {topic_clause}
              {exclude_clause}
        )
        SELECT rowid, distance FROM vec_index
        WHERE embedding MATCH ?
          AND rowid IN (SELECT id FROM candidates)
          AND k = ?
        ORDER BY distance
        """
        vec_rows = execute_query(query, (*params, blob, limit))
        if not vec_rows:
            return []

        vec_data = {}
        for row in vec_rows:
            r = row_to_dict(row)
            vec_data[r["rowid"]] = r["distance"]

        rowids = list(vec_data.keys())
        rowid_placeholders = ",".join("?" * len(rowids))
        resolved_rows = execute_query(
            f"SELECT id, source_type, source_id, title FROM search_index WHERE id IN ({rowid_placeholders})",
            tuple(rowids),
        )

        results = []
        for row in resolved_rows:
            r = row_to_dict(row)
            results.append({
                "type": r["source_type"],
                "id": r["source_id"],
                "title": r["title"],
                "distance": round(vec_data[r["id"]], 4),
            })

        results.sort(key=lambda x: x["distance"])
        return results

    except (ValueError, RuntimeError, OSError, sqlite3.Error):
        logger.warning("find_related_records failed", exc_info=True)
        return []


def find_similar_asks(
    text: str | None = None,
    exclude_id: int | None = None,
    embedding: list[float] | None = None,
    limit: int = 3,
) -> list[dict]:
    """questionのテキスト/embeddingに類似するaskをベクトル検索で取得する。

    add_askのレスポンスに含める「近傍ask」サジェスト用。ask_vec（migration 0062）は
    topic_vecと同型のask専用vec0仮想テーブルでask_id自体をrowidに持つため、
    find_similar_topics/find_similar_decisionsのようなsearch_index経由の型post-filterは
    不要。embeddingサーバー未起動時は空リストを返す。

    Args:
        text: 検索テキスト（embedding未指定時のみ使う）
        exclude_id: 除外するask ID（新規作成・dedupされた自身）
        embedding: 事前生成済みのembeddingベクトル（指定時はencode_queryをスキップ）
        limit: 最大取得件数

    Returns:
        類似askのリスト [{id, question, status, answer_body, distance}, ...]
        （distance昇順。answer_bodyはanswered/promoted/dismissed済みの過去askを
        参照する導線のため常に含める）
    """
    try:
        query_embedding = embedding if embedding is not None else (
            embedding_service.encode_query(text) if text else None
        )
        if query_embedding is None:
            return []

        blob = serialize_float32(query_embedding)
        vec_rows = execute_query(
            "SELECT rowid, distance FROM ask_vec WHERE embedding MATCH ? AND k = ?",
            (blob, limit + 5),
        )
        if not vec_rows:
            return []

        distance_by_id = {}
        for row in vec_rows:
            r = row_to_dict(row)
            distance_by_id[r["rowid"]] = r["distance"]

        ids = [i for i in distance_by_id if i != exclude_id]
        if not ids:
            return []
        placeholders = ",".join("?" * len(ids))

        rows = execute_query(
            f"SELECT id, question, status, answer_body FROM asks WHERE id IN ({placeholders})",
            tuple(ids),
        )

        results = []
        for row in rows:
            r = row_to_dict(row)
            results.append({
                "id": r["id"],
                "question": r["question"],
                "status": r["status"],
                "answer_body": r["answer_body"],
                "distance": round(distance_by_id[r["id"]], 4),
            })

        results.sort(key=lambda x: x["distance"])
        return results[:limit]

    except (ValueError, RuntimeError, OSError, sqlite3.Error):
        logger.warning("find_similar_asks failed", exc_info=True)
        return []


def tag_like_retrieve(ctx: SearchContext, conn: sqlite3.Connection) -> list[dict]:
    """タグ名 LIKE retriever。キーワードにマッチするタグを持つエンティティを返す。

    entity_tags の各中間テーブルからタグ名 LIKE 検索し、search_index 経由で結果を返す。

    AND モードでは「全キーワードを名前に含む単一タグ」を探す。
    FTS/ベクトルの AND（複数語を含む文書）とは異なる意味論であり、
    マッチするのは "domain:api-design" のような複合タグ名に限られる。

    Args:
        ctx: SearchContext。タグ LIKE 検索は元の ctx.keywords を使用し、
            QE 拡張済みの ctx.fts_keywords は参照しない。
        conn: 呼出元 (orchestrator) が開いた共有 SQLite コネクション。
    """
    keywords = list(ctx.keywords)
    tag_ids = list(ctx.tag_ids) if ctx.tag_ids else None

    # LIKEワイルドカード文字をエスケープ
    def _escape_like(s: str) -> str:
        return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    # 全キーワードのLIKEパターンを作成
    like_patterns = [f"%{_escape_like(kw)}%" for kw in keywords]

    # タグテーブルからキーワードにマッチするtag_idsを取得
    # name単体 or namespace:name の結合文字列に対してLIKE検索する
    tag_full_expr = "CASE WHEN namespace != '' THEN namespace || ':' || name ELSE name END"
    single_cond = f"(name LIKE ? ESCAPE '\\' OR {tag_full_expr} LIKE ? ESCAPE '\\')"
    if ctx.keyword_mode == "or":
        # OR: いずれかのキーワードにマッチするタグ
        conditions = " OR ".join([single_cond] * len(like_patterns))
        params: list = []
        for p in like_patterns:
            params.extend([p, p])
    else:
        # AND: すべてのキーワードにマッチするタグ（1つのタグ名が全キーワードを含む）
        conditions = " AND ".join([single_cond] * len(like_patterns))
        params = []
        for p in like_patterns:
            params.extend([p, p])

    common_where, common_params = build_common_where(ctx, si_alias="si")
    common_where_indented = textwrap.indent(common_where, " " * 6).lstrip()

    # 候補(type, id)をタグ中間テーブル側（tag_id インデックス）から集めてから search_index へ
    # 結合する。search_index を全走査して行ごとに相関 EXISTS を評価する形だと、統計の無い
    # DB では全件走査になり数秒かかる。
    # matched: LIKE に一致したタグ。別名タグは記録の紐付けが canonical 側へ付け替わって
    # いるため canonical の id に読み替える。件数に上限を設けず SQL 内で受け渡すので、
    # パラメータ数の上限も気にしなくてよい。
    # topic 経由の2本は CROSS JOIN で topic_tags を外側に固定する。普通の JOIN だと
    # 統計の無い DB で relations の belongs_to を全走査してから topic_tags を引く順に
    # なり、一致したタグが数件しかない普通の検索でも毎回数十ミリ秒かかる。
    # タグ絞り込み(tag_ids)があるときは、FTS / ベクトルと同じ tag_filtered（全指定タグを
    # 持つ記録の集合）で候補を絞る。一致したタグが指定タグに含まれるかどうかでは絞らない。
    ctes = [
        f"""matched(tag_id) AS MATERIALIZED (
        SELECT DISTINCT COALESCE(canonical_id, id) FROM tags WHERE {conditions}
    )""",
        """cand(source_type, source_id) AS (
        SELECT 'topic', topic_id FROM topic_tags WHERE tag_id IN matched
        UNION
        SELECT 'activity', activity_id FROM activity_tags WHERE tag_id IN matched
        UNION
        SELECT 'decision', decision_id FROM decision_tags WHERE tag_id IN matched
        UNION
        SELECT 'log', log_id FROM log_tags WHERE tag_id IN matched
        UNION
        SELECT 'material', material_id FROM material_tags WHERE tag_id IN matched
        UNION
        SELECT 'decision', r2.source_id
        FROM topic_tags tt2
        CROSS JOIN relations r2 ON r2.target_type = 'topic' AND r2.target_id = tt2.topic_id
                         AND r2.source_type = 'decision' AND r2.relation_type = 'belongs_to'
        WHERE tt2.tag_id IN matched
          AND EXISTS (SELECT 1 FROM decisions d WHERE d.id = r2.source_id)
        UNION
        SELECT 'log', r3.source_id
        FROM topic_tags tt3
        CROSS JOIN relations r3 ON r3.target_type = 'topic' AND r3.target_id = tt3.topic_id
                         AND r3.source_type = 'log' AND r3.relation_type = 'belongs_to'
        WHERE tt3.tag_id IN matched
          AND EXISTS (SELECT 1 FROM discussion_logs dl WHERE dl.id = r3.source_id)
    )""",
    ]
    query_params: list = list(params)
    tag_filter_join = ""
    if tag_ids:
        tag_cte_body, tag_params = _build_tag_filter_body(tag_ids)
        ctes.append(tag_cte_body)
        query_params.extend(tag_params)
        tag_filter_join = (
            "JOIN tag_filtered tf ON tf.source_type = c.source_type AND tf.source_id = c.source_id"
        )

    query = f"""
    WITH {", ".join(ctes)}
    SELECT DISTINCT si.source_type AS type, si.source_id AS id, si.title
    FROM cand c
    JOIN search_index si ON si.source_type = c.source_type AND si.source_id = c.source_id
    {tag_filter_join}
    WHERE 1=1
      {common_where_indented}
    ORDER BY si.id DESC
    LIMIT ?
    """
    # パラメータ: LIKE パターン + (tag_filtered) + common_params + fetch_limit
    query_params.extend(common_params)
    query_params.append(ctx.fetch_limit)

    rows = _exec_select(conn, query, tuple(query_params))
    results = []
    for row in rows:
        r = row_to_dict(row)
        results.append({
            "type": r["type"],
            "id": r["id"],
            "title": r["title"],
        })
    return results


def _apply_recency_boost(results: list[dict], now: datetime | None = None) -> None:
    """RRFスコアにrecency boost（指数減衰）を適用する（in-place）。

    recency_factor = max(exp(-age_days * RECENCY_DECAY_RATE), floor)
    を score_breakdown.rrf_normalized に乗算して final_score を確定する。
    floorは既定でRECENCY_DECAY_FLOORだが、supersedeされていないdecision（現役の
    判例）だけはRECENCY_DECAY_FLOOR_DECISION_LIVEを使う。supersede済みdecisionと
    他の型は既定floorのまま。
    各結果に以下を付与する:
    - score_breakdown.recency_factor: 適用された減衰係数（created_at取得不可時は1.0）
    - final_score: rrf_normalized * recency_factor
    - score: final_score と同値（旧 API 互換のため残置）
    - superseded_by（decisionのみ）: floor判定のために引いたsupersede情報。
      後段の`_attach_superseded_by`が同じdecision集合に対して再クエリしないよう、
      ここで確定した値をそのまま結果へ持ち回す

    確定後、final_score 降順で再ソートする。
    """
    if not results:
        return

    if now is None:
        now = datetime.now(UTC)

    # 初期値: score_breakdown が無い場合は score を rrf_normalized 相当として扱い、
    # recency_factor=1.0 で初期化。score_breakdown はあるが個別キーが欠ける場合も
    # 各キーを setdefault で補完する（_rrf_merge 経由なら既に全キー揃っている）。
    for item in results:
        bd = item.setdefault("score_breakdown", {})
        bd.setdefault("fts", 0.0)
        bd.setdefault("vec", 0.0)
        bd.setdefault("tag", 0.0)
        bd.setdefault("rrf_normalized", item.get("score", 0.0))
        bd.setdefault("recency_factor", 1.0)

    # decisionはsupersede状態でfloorを分けるため、対象idのsuperseded_byを先に引く。
    # ベクトル検索は使わないためload_vec=Falseでsqlite-vec拡張ロードを省く
    decision_ids = [item["id"] for item in results if item["type"] == "decision"]
    superseded_by_map: dict[int, int | None] = {}
    if decision_ids:
        conn = get_connection(load_vec=False)
        try:
            superseded_by_map = get_superseded_by_batch(conn, decision_ids)
        finally:
            conn.close()
        for item in results:
            if item["type"] == "decision":
                item["superseded_by"] = superseded_by_map.get(item["id"])

    # typeごとにcreated_atをバッチ取得
    by_type: dict[str, list[dict]] = {}
    for item in results:
        by_type.setdefault(item["type"], []).append(item)

    for type_name, items in by_type.items():
        table = TYPE_TO_TABLE.get(type_name)
        if not table:
            continue
        ids = [item["id"] for item in items]
        placeholders = ",".join("?" * len(ids))
        rows = execute_query(
            f"SELECT id, created_at FROM {table} WHERE id IN ({placeholders})",
            tuple(ids),
        )
        created_map = {r["id"]: r["created_at"] for r in rows}
        for item in items:
            created_str = created_map.get(item["id"])
            if created_str:
                created = datetime.fromisoformat(created_str).replace(tzinfo=UTC)
                age_days = max(0, (now - created).days)
                if type_name == "decision" and superseded_by_map.get(item["id"]) is None:
                    floor = RECENCY_DECAY_FLOOR_DECISION_LIVE
                else:
                    floor = RECENCY_DECAY_FLOOR
                recency_factor = max(math.exp(-age_days * RECENCY_DECAY_RATE), floor)
                item["score_breakdown"]["recency_factor"] = recency_factor

    # final_score = rrf_normalized * recency_factor を確定
    for item in results:
        bd = item["score_breakdown"]
        final_score = bd["rrf_normalized"] * bd["recency_factor"]
        item["final_score"] = final_score
        item["score"] = final_score

    # final_score 降順で再ソート
    results.sort(key=lambda x: x["final_score"], reverse=True)


def _apply_archived_demotion(results: list[dict]) -> dict[str, str | None]:
    """archived タグしか付いていないアイテムを下位表示に降格する（in-place）。

    各結果の item["tags"]（_attach_tags 済み前提）を見て、1つでも非 archived タグを
    持てば対象外（archived_factor=1.0）。タグを1つも持たないアイテムも対象外
    （空リストに対する all() の真値化を避けるため明示的にガードする）。
    全タグが archived の場合のみ final_score に ARCHIVED_DEMOTION_FACTOR を乗算し、
    archived / archived_tags / score_breakdown.archived_factor を付与する。
    確定後、final_score 降順で再ソートする。

    Returns:
        archived_lookup: results から集めた全タグ文字列のうち archived なものだけを
            tag -> archived_reason で引ける dict。呼出元がこれを再利用すれば、
            offset/limit 切り出し後のトップレベル archived_tags サマリを
            同じテーブルへの再クエリなしで組み立てられる。
    """
    if not results:
        return {}

    all_tag_strings: set[str] = set()
    for item in results:
        all_tag_strings.update(item.get("tags", []))

    archived_lookup: dict[str, str | None] = {}
    if all_tag_strings:
        conn = get_connection()
        try:
            archived_rows = get_archived_tags_for_strings(conn, list(all_tag_strings))
        finally:
            conn.close()
        archived_lookup = {row["tag"]: row["archived_reason"] for row in archived_rows}

    for item in results:
        tags = item.get("tags") or []
        bd = item.setdefault("score_breakdown", {})
        if tags and all(t in archived_lookup for t in tags):
            bd["archived_factor"] = ARCHIVED_DEMOTION_FACTOR
            item["final_score"] = item["final_score"] * ARCHIVED_DEMOTION_FACTOR
            item["score"] = item["final_score"]
            item["archived"] = True
            item["archived_tags"] = sorted(tags)
        else:
            bd["archived_factor"] = 1.0
            item["archived"] = False
            item["archived_tags"] = []

    results.sort(key=lambda x: x["final_score"], reverse=True)
    return archived_lookup


def _compute_adaptive_weights(fts_count: int, vec_count: int) -> tuple[float, float]:
    """FTS/ベクトルのヒット数比率に応じてRRF重みを動的に算出する。

    ADAPTIVE_RRF_ENABLED=Falseまたはvec_count=0のときはデフォルト重みを返す。
    fts_count=0かつvec_count>0の場合はratio=0.0となり最もベクトル寄りの重みが適用される。
    タグLIKEの重み(RRF_W_TAG)は適応対象外。

    Returns:
        (w_fts, w_vec) のタプル
    """
    if not ADAPTIVE_RRF_ENABLED or vec_count == 0:
        return RRF_W_FTS, RRF_W_VEC
    ratio = fts_count / vec_count
    for threshold, w_fts, w_vec in ADAPTIVE_RRF_THRESHOLDS:
        if ratio < threshold:
            return w_fts, w_vec
    return RRF_W_FTS, RRF_W_VEC


def _rrf_merge(
    fts_results: list[dict],
    vec_results: list[dict],
    limit: int,
    tag_results: list[dict] | None = None,
    adaptive_weights: tuple[float, float] | None = None,
) -> list[dict]:
    """RRF（Reciprocal Rank Fusion）でFTS5・ベクトル・タグLIKE結果を統合する。

    各結果に以下のスコア内訳フィールドを付与する:
    - score_breakdown.fts: FTS5由来のRRF寄与（Adaptive RRF重み w_fts 適用後、理論最大値による正規化前）
    - score_breakdown.vec: ベクトル由来のRRF寄与（Adaptive RRF重み w_vec 適用後、理論最大値による正規化前）
    - score_breakdown.tag: タグLIKE由来のRRF寄与（RRF_W_TAG 適用後、理論最大値による正規化前）
    - score_breakdown.rrf_normalized: 3寄与の合計を理論最大値で割った正規化済みスコア（0〜1）

    重要: fts/vec の重みは `_compute_adaptive_weights` がヒット数比率で動的に決めるため、
    同一ランクでも検索ごとに値の絶対値が異なりうる。クロス検索での絶対比較には向かない。

    recency_factor / final_score は後段の `_apply_recency_boost` で付与される。
    既存 score フィールドは互換のため最終的な final_score と同値で残置する。

    前提: 各ソース (fts_results / vec_results / tag_results) 内に同一 (type, id) の重複は無い
    ことを呼出元が保証する。重複があると `+=` により寄与が二重に加算され rrf_normalized が
    1.0 を超える可能性がある。現状の `_fts_search` / `_vector_search` / `_tag_like_search` は
    重複を返さない実装になっている。

    ``adaptive_weights`` が渡された場合はそれを (w_fts, w_vec) として使い、内部の
    `_compute_adaptive_weights` 再計算を省く。同一 search 呼出内で diagnostics 側と
    重みを共有し二重計算を避けるための入口。None のときは従来通り自前で算出する。
    """
    scores: dict[tuple, dict] = {}  # key: (type, id)

    # Adaptive RRF: ヒット数比率に応じてFTS/ベクトルの重みを動的調整
    if adaptive_weights is None:
        w_fts, w_vec = _compute_adaptive_weights(len(fts_results), len(vec_results))
    else:
        w_fts, w_vec = adaptive_weights

    def _ensure_entry(item: dict) -> dict:
        key = (item["type"], item["id"])
        if key not in scores:
            scores[key] = {
                "type": item["type"],
                "id": item["id"],
                "title": item["title"],
                "score_breakdown": {"fts": 0.0, "vec": 0.0, "tag": 0.0},
            }
        return scores[key]

    # FTS5結果にRRFスコアを付与（1始まりランク）
    for rank, item in enumerate(fts_results, start=1):
        entry = _ensure_entry(item)
        entry["score_breakdown"]["fts"] += w_fts / (RRF_K + rank)

    # ベクトル結果のRRFスコアを加算（1始まりランク）
    for rank, item in enumerate(vec_results, start=1):
        entry = _ensure_entry(item)
        entry["score_breakdown"]["vec"] += w_vec / (RRF_K + rank)

    # タグLIKE結果のRRFスコアを加算（1始まりランク）
    if tag_results:
        for rank, item in enumerate(tag_results, start=1):
            entry = _ensure_entry(item)
            entry["score_breakdown"]["tag"] += RRF_W_TAG / (RRF_K + rank)

    # 理論最大値で正規化（全ソース1位の場合のスコア）
    max_score = (w_fts + w_vec) / (RRF_K + 1)
    if tag_results:
        max_score += RRF_W_TAG / (RRF_K + 1)
    for entry in scores.values():
        bd = entry["score_breakdown"]
        # 注: rrf_normalized は丸め前の生 raw_sum から算出する。
        # 公開フィールド fts/vec/tag は表示用に round(.,6) するため、
        # それらを足して max_score で割っても rrf_normalized と微小（≤1e-6 程度）にずれる。
        raw_sum = bd["fts"] + bd["vec"] + bd["tag"]
        rrf_normalized = round(raw_sum / max_score, 4) if max_score > 0 else 0.0
        bd["fts"] = round(bd["fts"], 6)
        bd["vec"] = round(bd["vec"], 6)
        bd["tag"] = round(bd["tag"], 6)
        bd["rrf_normalized"] = rrf_normalized
        # recency boost 前のスコアを score にセット (旧 API 互換)。
        # _apply_recency_boost で recency_factor 乗算後に final_score を確定する。
        entry["score"] = rrf_normalized

    # RRFスコア降順でソートし、上位limit件を返す
    merged = sorted(scores.values(), key=lambda x: x["score"], reverse=True)
    return merged[:limit]


class _SearchEarlyReturn(Exception):
    """search パイプラインのステージから早期 return を要求するための内部 sentinel。

    バリデーションエラーやタグ未登録などで途中ステージが「ここで終了して
    特定のレスポンスを返したい」と判断したとき、orchestrator まで例外で抜けて
    レスポンス dict を組み立てる。
    """

    def __init__(self, response: dict):
        self.response = response
        super().__init__()


def _validate(
    keyword: str | list[str],
    keyword_mode: str,
    entity_type: str | None,
    domain: str | None,
    date_after: str | None,
    date_before: str | None,
) -> tuple[list[str], str | None, str | None, str | None, str | None]:
    """search 引数のバリデーションと表層的な正規化 (空文字 → None, strip) を行う。

    Returns:
        (keywords, entity_type, domain, date_after, date_before) — 検証後の値。

    Raises:
        _SearchEarlyReturn: バリデーションエラー時、対応する error dict を載せて投げる。
    """
    if keyword_mode not in ("and", "or"):
        raise _SearchEarlyReturn({
            "error": {
                "code": "INVALID_KEYWORD_MODE",
                "message": f"Invalid keyword_mode: {keyword_mode}. Must be 'and' or 'or'",
            }
        })

    if isinstance(keyword, str):
        keywords = [keyword.strip()]
    else:
        keywords = [k.strip() for k in keyword]

    if not keywords:
        raise _SearchEarlyReturn({
            "error": {
                "code": "KEYWORD_TOO_SHORT",
                "message": "keyword must be at least 2 characters",
            }
        })

    for kw in keywords:
        if len(kw) < 2:
            raise _SearchEarlyReturn({
                "error": {
                    "code": "KEYWORD_TOO_SHORT",
                    "message": "keyword must be at least 2 characters",
                }
            })

    if entity_type == "":
        entity_type = None
    if domain == "":
        domain = None
    if date_after == "":
        date_after = None
    if date_before == "":
        date_before = None

    if entity_type is not None and entity_type not in SEARCHABLE_TYPES:
        raise _SearchEarlyReturn({
            "error": {
                "code": "INVALID_ENTITY_TYPE",
                "message": f"Invalid entity_type: {entity_type}. Must be one of {sorted(SEARCHABLE_TYPES)}",
            }
        })

    date_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}( \d{2}:\d{2}:\d{2})?$")
    for param_name, param_value in [("date_after", date_after), ("date_before", date_before)]:
        if param_value is None:
            continue
        if not date_pattern.match(param_value):
            raise _SearchEarlyReturn({
                "error": {
                    "code": "INVALID_PARAMETER",
                    "message": f"{param_name} must be ISO date format (YYYY-MM-DD or YYYY-MM-DD HH:MM:SS), got '{param_value}'",
                }
            })
        try:
            fmt = "%Y-%m-%d %H:%M:%S" if len(param_value) > 10 else "%Y-%m-%d"
            datetime.strptime(param_value, fmt)
        except ValueError as exc:
            raise _SearchEarlyReturn({
                "error": {
                    "code": "INVALID_PARAMETER",
                    "message": f"{param_name} contains invalid date value: '{param_value}'",
                }
            }) from exc

    return keywords, entity_type, domain, date_after, date_before


def _normalize(
    keywords: list[str],
    tags: list[str] | None,
    entity_type: str | None,
    domain: str | None,
    date_after: str | None,
    date_before: str | None,
    limit: int,
    offset: int,
    keyword_mode: str,
    include_details: bool,
    conn: sqlite3.Connection,
) -> tuple[SearchContext, list[int] | None, list[str] | None]:
    """SearchContext を組み立てるステージ。

    - domain → tags マージ (元 list があれば破壊的更新、None なら新規生成)
    - date_before に時刻が無ければ " 23:59:59" 補完
    - limit / offset の範囲補正
    - fetch_limit = (offset + limit) * FETCH_LIMIT_MULTIPLIER を計算
    - tag_ids を DB 解決 (一部が見つからなければ早期 return = 空結果)

    Returns:
        (ctx, query_tag_ids, effective_tags) — effective_tags は domain 補完後の tags
        (telemetry parameters 用に保持)。

    Raises:
        _SearchEarlyReturn: 指定タグの一部が DB に存在しないとき、空結果 dict を載せて投げる。
    """
    if domain:
        domain_tag = f"domain:{domain}"
        if tags is None:
            tags = [domain_tag]
        elif domain_tag not in tags:
            tags.append(domain_tag)

    if date_before is not None and len(date_before) == 10:
        date_before = date_before + " 23:59:59"

    limit = max(1, min(limit, SEARCH_LIMIT_MAX))
    offset = max(0, offset)

    tag_ids: list[int] | None = None
    if tags:
        tag_ids = _resolve_tag_ids_readonly(conn, tags)
        # 指定タグの一部でも DB に存在しない場合、AND フィルタは必ず空結果
        if len(tag_ids) < len(tags):
            raise _SearchEarlyReturn({
                "results": [],
                "total_count": 0,
                "search_methods_used": [],
            })
        # 同じタグの重複指定や、別名と canonical の併記は同じ tag_id になる。タグ絞り込みは
        # 「異なる tag_id の数 = 指定数」で判定するため、重複を残すと必ず0件になる
        tag_ids = list(dict.fromkeys(tag_ids))

    fetch_limit = (offset + limit) * FETCH_LIMIT_MULTIPLIER

    ctx = SearchContext(
        keywords=tuple(keywords),
        fts_keywords=tuple(keywords),
        original_keyword_count=None,
        tag_ids=tuple(tag_ids) if tag_ids is not None else None,
        entity_type=entity_type,
        limit=limit,
        offset=offset,
        fetch_limit=fetch_limit,
        # _validate で "and" / "or" 以外は弾いている
        keyword_mode=cast(Literal["and", "or"], keyword_mode),
        include_details=include_details,
        date_after=date_after,
        date_before=date_before,
        domain=domain,
    )
    return ctx, tag_ids, tags


def _expand(ctx: SearchContext, conn: sqlite3.Connection) -> SearchContext:
    """Query Expansion: tag_vec KNN で fts_keywords を、登録済みの別名で alias_forms を構築した新 ctx を返す。

    元キーワードは ctx.keywords に保持されたまま。ベクトル検索・タグ LIKE 検索は
    元キーワードを使い、FTS のみが拡張済み fts_keywords を使う。
    """
    fts_keywords = _expand_query_with_tags(list(ctx.keywords))
    original_kw_count: int | None = None
    if len(fts_keywords) > len(ctx.keywords):
        logger.info(
            "Query expanded: %s -> %s",
            ctx.keywords,
            fts_keywords[len(ctx.keywords):],
        )
        original_kw_count = len(ctx.keywords)

    try:
        aliases = AliasWords.load(conn)
        alias_forms = tuple(aliases.other_forms(kw) for kw in ctx.keywords)
    except sqlite3.Error:
        logger.warning("Alias expansion failed, using original keywords", exc_info=True)
        alias_forms = ()

    return dataclasses.replace(
        ctx,
        fts_keywords=tuple(fts_keywords),
        original_keyword_count=original_kw_count,
        alias_forms=alias_forms,
    )


def _retrieve(ctx: SearchContext, conn: sqlite3.Connection) -> dict:
    """3 retriever (fts / vector / tag_like) を逐次呼び出して結果を集約する。

    Returns:
        {"fts": list[dict], "vec": list[dict] | None, "tag": list[dict],
         "methods_used": list[str]}

    Raises:
        _SearchEarlyReturn: 2 文字以下キーワード + ベクトル無効 + tag_like 空、で
            ハイブリッド検索が成立しないとき KEYWORD_TOO_SHORT を投げる。
    """
    methods_used: list[str] = []

    fts_results: list[dict] = []
    # QE 拡張分はAND時には OR 結合で追加されるので、元キーワードの側で引けるかを判定する
    fts_available = _fts_usable(ctx)
    if fts_available:
        fts_results = fts_retrieve(ctx, conn)
        methods_used.append("fts5")

    vec_results = vector_retrieve(ctx, conn)
    if vec_results is not None:
        methods_used.append("vector")

    tag_like_results = tag_like_retrieve(ctx, conn)
    if tag_like_results:
        methods_used.append("tag_like")

    if not fts_available and vec_results is None and not tag_like_results:
        raise _SearchEarlyReturn({
            "error": {
                "code": "KEYWORD_TOO_SHORT",
                "message": "keyword must be at least 3 characters when vector search is unavailable",
            },
            "degraded": True,
        })

    return {
        "fts": fts_results,
        "vec": vec_results,
        "tag": tag_like_results,
        "methods_used": methods_used,
    }


def _build_diagnostics(
    ctx: SearchContext, retrieval: dict, adaptive_weights: tuple[float, float],
) -> dict:
    """telemetry 用の retriever 内訳を組み立てる。

    ``_retrieve`` の戻り値と ``ctx``（QE 拡張後）だけから計算できる範囲に留める。
    ``adaptive_weights`` は呼出元 (``search``) が 1 回だけ算出した (w_fts, w_vec) を
    そのまま受け取る。RRF 統合 (`_rrf_merge`) と同じ重みを共有し、同一 search 呼出内で
    `_compute_adaptive_weights` が二重に走るのを避ける。

    Returns:
        {"fts_hits": int, "vec_hits": int | None, "tag_hits": int,
         "methods_used": list[str], "candidate_set_size": None,
         "qe_expansions": list[str], "adaptive_weights": {"w_fts": float, "w_vec": float},
         "degraded": bool}

        vec_hits はベクトル検索自体が無効（embedding サーバー未起動等）のとき None、
        有効だがヒット 0 件のとき 0 になる（`retrieval["vec"] is None` で区別する）。
        degraded は vec_hits is None と等価な bool 表現で、search() の戻り値にも
        同じキー・同じ意味で転記される。
        candidate_set_size は未計装のため常に None。
        qe_expansions は Query Expansion で追加されたキーワードのみ（元キーワードは含まない）。
    """
    vec_results = retrieval["vec"]
    qe_expansions: list[str] = []
    if ctx.original_keyword_count is not None:
        qe_expansions = list(ctx.fts_keywords[ctx.original_keyword_count:])
    w_fts, w_vec = adaptive_weights
    return {
        "fts_hits": len(retrieval["fts"]),
        "vec_hits": len(vec_results) if vec_results is not None else None,
        "tag_hits": len(retrieval["tag"]),
        "methods_used": retrieval["methods_used"],
        "candidate_set_size": None,
        "qe_expansions": qe_expansions,
        "adaptive_weights": {"w_fts": w_fts, "w_vec": w_vec},
        "degraded": vec_results is None,
    }


def _merge(
    ctx: SearchContext, retrieval: dict, adaptive_weights: tuple[float, float],
) -> list[dict]:
    """RRF 統合ステージ。各 result に score_breakdown.{fts,vec,tag,rrf_normalized} を付与する。

    ``adaptive_weights`` は呼出元 (``search``) が 1 回だけ算出した (w_fts, w_vec)。
    diagnostics 側と同じ重みを共有し `_compute_adaptive_weights` の二重計算を避ける。
    """
    effective_vec = retrieval["vec"] if retrieval["vec"] is not None else []
    return _rrf_merge(
        retrieval["fts"],
        effective_vec,
        ctx.fetch_limit,
        tag_results=retrieval["tag"],
        adaptive_weights=adaptive_weights,
    )


def _rerank(ctx: SearchContext, merged: list[dict]) -> list[dict]:
    """recency boost ステージ。score_breakdown.recency_factor / final_score を確定し、final_score 降順に再ソートする。

    ``ctx`` は他ステージとシグネチャを揃えるために受け取るが、現状の recency 減衰は
    created_at と type/supersede 状態（RECENCY_DECAY_RATE / RECENCY_DECAY_FLOOR /
    RECENCY_DECAY_FLOOR_DECISION_LIVE）のみで決まるため、本関数内では ``ctx`` を
    参照しない。ctx 依存のブースト (domain 別重み付け等) を後段で追加する余地を
    残しておく。
    """
    _apply_recency_boost(merged)
    return merged


def _demote_archived(merged: list[dict]) -> tuple[list[dict], dict[str, str | None]]:
    """archived 降格ステージ。tags を付与した上で降格判定・再ソートする。

    降格判定には各アイテムのタグ集合が要る。tags 付与（`_attach_tags`）を
    offset/limit 切り出し（`_slice`）より前のこの段階で行う理由は、降格で
    final_score が変わった結果が切り出しに反映される必要があるため
    （切り出し後に降格すると、切り出し境界をまたぐ入れ替わりが起こらない）。
    以降の `_decorate` は tags が付与済みの前提で動く。

    Returns:
        (merged, archived_lookup) — archived_lookup は `_apply_archived_demotion` が
        構築した tag -> archived_reason の dict をそのまま呼出元に返す。
    """
    _attach_tags(merged)
    archived_lookup = _apply_archived_demotion(merged)
    return merged, archived_lookup


def _slice(ctx: SearchContext, results: list[dict]) -> tuple[list[dict], int]:
    """offset + limit で切り出す。total_count は切り出し前の件数。"""
    total_count = len(results)
    sliced = results[ctx.offset:ctx.offset + ctx.limit]
    return sliced, total_count


def _build_results_snapshot(sliced: list[dict]) -> list[dict]:
    """telemetry 用に返却ページから (type, id, final_score) だけを抜き出す。

    `_decorate` が in-place で `id` を `id_raw` に退避する前（`_slice` 直後）の
    `sliced` を受け取る想定。
    """
    return [
        {"type": item["type"], "id": item["id"], "final_score": item.get("final_score")}
        for item in sliced
    ]


def _attach_superseded_by(results: list[dict]) -> None:
    """decision タイプの結果に superseded_by を付与する (in-place)。

    supersede されている decision の最新 superseder id を「早期警告」として乗せる軽量
    マーカー。詳細な chain は get_decisions 側で取り直す前提のため、supersede されて
    いなければ None、複数 superseder があれば最新1件のみ返す。

    `_apply_recency_boost`がrerank段で既に同じ値を付与済みの場合（`superseded_by`
    キーが既に存在する）はそのdecisionを再クエリしない。search()経路ではrerankが
    decorateより先に走るため、これで同一リクエスト内の重複クエリを避けられる。
    """
    decision_ids = [
        item["id"] for item in results
        if item["type"] == "decision" and "superseded_by" not in item
    ]
    if not decision_ids:
        return
    conn = get_connection(load_vec=False)
    try:
        superseded_by_map = get_superseded_by_batch(conn, decision_ids)
    finally:
        conn.close()
    for item in results:
        if item["type"] == "decision" and "superseded_by" not in item:
            item["superseded_by"] = superseded_by_map.get(item["id"])


def _decorate(
    ctx: SearchContext,
    sliced: list[dict],
    query_tag_ids: list[int] | None,
) -> tuple[list[dict], list[dict]]:
    """検索結果に snippet / details / superseded_by / readable_id を付与し、nearby_tags を計算する。

    tags は `_demote_archived` で切り出し前に付与済みの前提で、ここでは再付与しない。

    ``sliced`` は in-place で書き換わるが、データフローを明示するため戻り値にも含める。
    呼出元 (orchestrator) は ``decorated, nearby_tags = _decorate(...)`` のパターンで
    両方を受け取る。

    Returns:
        (decorated, nearby_tags)
        decorated: 引数 sliced と同一の list (in-place 装飾済)。
        nearby_tags: [{"tag": "...", "co_count": N}, ...]。offset>0 の場合は空リスト。
    """
    _attach_snippets(sliced)
    _attach_superseded_by(sliced)
    if ctx.include_details:
        _attach_details(sliced[:DETAILS_MAX_RESULTS])

    nearby_tags = _compute_nearby_tags(sliced, query_tag_ids, ctx.offset)

    # id を削除し、整数 id を id_raw に退避する
    for item in sliced:
        strip_entity_id_inplace(item)

    return sliced, nearby_tags


def search(
    keyword: str | list[str],
    tags: list[str] | None = None,
    entity_type: str | None = None,
    limit: int = 10,
    offset: int = 0,
    keyword_mode: str = "and",
    include_details: bool = False,
    domain: str | None = None,
    date_after: str | None = None,
    date_before: str | None = None,
    caller_session_id: str | None = None,
) -> dict:
    """
    キーワードで横断検索する。

    FTS5 trigramとベクトル検索のハイブリッド。RRFスコアで統合・ランキング。
    2文字以上のキーワードを指定する。
    配列で複数キーワードを渡すとAND検索（すべてを含む結果のみ返す）。
    keyword_mode="or"でOR検索（いずれかを含む結果を返す）。
    3文字以上: FTS5 + ベクトル検索のハイブリッド。
    2文字: ベクトル検索のみ（ベクトル検索無効時はエラー）。
    tagsでフィルタリング可能（AND結合）。未指定で全件検索。
    詳細情報が必要な場合は get_by_ids(items=[{"type": ..., "id": ...}, ...]) で取得する。

    Args:
        keyword: 検索キーワード（2文字以上）。配列で複数指定時はAND検索
        tags: タグフィルタ（AND条件。未指定=全件検索）
        entity_type: 検索対象の絞り込み（'topic', 'decision', 'activity', 'log', 'material'。未指定で全種類）
        limit: 取得件数上限（デフォルト10件、最大50件）
        offset: スキップ件数（デフォルト0）。ページネーション用
        keyword_mode: キーワード結合モード（"and" または "or"。デフォルト "and"）
        include_details: Trueのとき上位DETAILS_MAX_RESULTS件にdetailsを自動添付する（デフォルトFalse）
        domain: ドメインフィルタ。内部でtags=["domain:{domain}"]にマージされる
        date_after: 日付フィルタ（以降）。YYYY-MM-DD or YYYY-MM-DD HH:MM:SS形式
        date_before: 日付フィルタ（以前）。YYYY-MM-DD or YYYY-MM-DD HH:MM:SS形式
        caller_session_id: 呼出セッションの相関キー。telemetry に記録し fetch_telemetry と
            突合するために使う。MCP context 外の直接呼出では None（記録は NULL）。

    Returns:
        検索結果一覧（type, id, title, score, final_score, score_breakdown, snippet, tags）。
        final_score は 0〜1 に正規化された関連度スコア（RRF理論最大値基準 × recency減衰）。
        score_breakdown は以下のサブフィールドを持つ:
          - fts / vec / tag: 各ソースのRRF生寄与（正規化前、recency適用前）
          - rrf_normalized: 3寄与の合計を理論最大値で割った正規化済み値（0〜1、recency適用前）
          - recency_factor: created_atに基づく指数減衰係数（0〜1）
          - archived_factor: 全タグがarchivedのアイテムに適用した降格係数（それ以外は1.0）
        既存 score フィールドは final_score と同値で互換のため残置されている（MCPのsearchツールは
        final_scoreを落とし、scoreを小数3桁に丸めて返す）。
        snippetは各typeの対応するソースカラムの先頭200文字（titleと重なる頭は除く）。
        tagsはエンティティに紐づくタグ文字列のリスト。
        archived（bool）とarchived_tags（配列）は全アイテムに常に付く。全タグがarchivedの
        アイテムのみarchived: True・archived_tagsにそのタグ一覧が入り、final_scoreが
        archived_factor分減衰する（下位表示。除外はしない）。1つでも非archivedタグを
        持つアイテム、タグを持たないアイテムはarchived: False・archived_tags: []になる。
        include_details=Trueの場合、上位DETAILS_MAX_RESULTS件にdetailsが追加される。

        search_methods_used は実際に使われた検索手法のリスト（"fts5" / "vector" / "tag_like" の
        部分集合）。"vector" が含まれないときはベクトル検索（embeddingサーバー）が利用不可だった
        ことを意味する。
        degraded は bool。True はこの呼び出し時点でベクトル検索が利用不可だったことを表す明示
        フラグで、search_methods_used に "vector" が無いことと等価だが判定の手間なく直接参照
        できる。embeddingサーバーのコールドスタート（起動待ち最大30秒がタイムアウト）や障害時に
        True になる。False のときはベクトル検索が実行されたことを示し、ヒット件数が0件だった
        場合も False のままである（「使えたが該当なし」と「使えなかった」を区別する）。
        タグ指定の一部がDB未登録で空結果が確定するケースなど、ベクトル検索を試す前に結果が
        確定する場合は degraded キー自体がレスポンスに存在しない。エラー時も同様で、
        error.code が "KEYWORD_TOO_SHORT" であっても degraded の有無は発生条件により異なる
        （ベクトル検索を実際に試した上で利用不可だった場合のみ degraded: True が付く。1文字
        以下キーワードなど、ベクトル検索を試す前に確定するバリデーションエラーには degraded
        キーが無い）。

        archived_tags: この応答の results に含まれる全アイテムのタグのうちarchivedなものの
        集約（{tag, archived_reason}の配列。該当なしでも空配列で常に付く）。バリデーション
        エラー等の早期returnではキー自体が無い。
    """
    try:
        keywords, entity_type, domain, date_after, date_before = _validate(
            keyword, keyword_mode, entity_type, domain, date_after, date_before,
        )

        conn = get_connection()
        try:
            ctx, query_tag_ids, effective_tags = _normalize(
                keywords, tags, entity_type, domain, date_after, date_before,
                limit, offset, keyword_mode, include_details, conn,
            )
            ctx = _expand(ctx, conn)
            retrieval = _retrieve(ctx, conn)
            vec_hits = len(retrieval["vec"]) if retrieval["vec"] is not None else 0
            adaptive_weights = _compute_adaptive_weights(len(retrieval["fts"]), vec_hits)
            diagnostics = _build_diagnostics(ctx, retrieval, adaptive_weights)
            degraded = diagnostics["degraded"]
            merged = _merge(ctx, retrieval, adaptive_weights)
            merged = _rerank(ctx, merged)
            merged, archived_lookup = _demote_archived(merged)
            sliced, total_count = _slice(ctx, merged)
            results_snapshot = _build_results_snapshot(sliced)
            sliced, nearby_tags = _decorate(ctx, sliced, query_tag_ids)
        finally:
            conn.close()

        sliced_tags = sorted({t for item in sliced for t in item.get("tags", [])})
        archived_tags_summary = [
            {"tag": t, "archived_reason": archived_lookup[t]}
            for t in sliced_tags if t in archived_lookup
        ]

        _record_search_telemetry_async(
            query=keyword,
            parameters={
                "tags": effective_tags,
                "entity_type": entity_type,
                "limit": ctx.limit,
                "offset": ctx.offset,
                "keyword_mode": keyword_mode,
                "include_details": include_details,
                "domain": domain,
                "date_after": date_after,
                "date_before": date_before,
            },
            result_count=total_count,
            results=results_snapshot,
            diagnostics=diagnostics,
            caller_session_id=caller_session_id,
        )

        return {
            "results": sliced,
            "total_count": total_count,
            "search_methods_used": retrieval["methods_used"],
            "degraded": degraded,
            "nearby_tags": nearby_tags,
            "archived_tags": archived_tags_summary,
        }

    except _SearchEarlyReturn as early:
        return early.response
    except Exception as e:
        return {
            "error": {
                "code": "DATABASE_ERROR",
                "message": str(e),
            }
        }


def _telemetry_get_connection() -> sqlite3.Connection:
    """telemetry 書込専用の軽量コネクション。

    telemetry テーブル（`search_telemetry` / `fetch_telemetry`）への INSERT は
    sqlite-vec 拡張を必要としないため、
    `db.get_connection()` の `enable_load_extension(True)` → 拡張ロード →
    `enable_load_extension(False)` のオーバーヘッドや拡張ロード失敗時の
    warning ログを避ける目的で、最小構成（WAL + busy_timeout）のみ設定する。
    daemon thread から呼ばれることを想定。
    """
    conn = sqlite3.connect(get_db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


class _JsonCol:
    """`_record_telemetry_async` の payload 内で「json.dumps してから bind する」列を示すマーカー。

    通常の str/int 値は素通しで bind される一方、このクラスで包んだ値は書込 thread の
    中で `json.dumps` される。素の str/list を型で判別すると「search_telemetry.query
    は str が来ても常に JSON エンコードする（配列と同じ形にして呼出側の parse を統一する）」
    という既存仕様を表現できないため、型ではなく明示マーカーで判別する。
    """
    __slots__ = ("value",)

    def __init__(self, value) -> None:
        self.value = value


# telemetry テーブルごとに書込を許す列の allowlist。
# `_record_telemetry_async` は table / column 名を検証なしで SQL に埋め込むため、
# ここに載っていない table / column の書込は組立前に弾く（f-string 埋込前の安全弁）。
_TELEMETRY_WRITABLE_COLUMNS: dict[str, frozenset[str]] = {
    "search_telemetry": frozenset(
        {"query", "parameters", "result_count", "results_json",
         "diagnostics_json", "caller_session_id"}
    ),
    "fetch_telemetry": frozenset({"tool", "items_json", "caller_session_id"}),
    "injection_telemetry": frozenset(
        {"caller_session_id", "trigger_tool", "source_type", "source_id",
         "attached_type", "attached_id", "rank", "similarity", "diagnostics_json"}
    ),
}


def _record_telemetry_async(table: str, payload: dict) -> threading.Thread | None:
    """telemetry テーブルへの 1 行 INSERT を daemon thread で非同期に行う共通ヘルパ。

    `search_telemetry` / `fetch_telemetry` 共通の書込方針（呼出元のレスポンスタイムに
    影響しない・書込失敗は logger.warning に出して握りつぶし呼出元を絶対に壊さない）を
    一本化したもの。`payload` の組立（dict の構築）自体は呼出元の同期コードで行われるが、
    値が実際に SQL にバインドされる形へ変換される処理（`_JsonCol` の json.dumps 展開を
    含む）は全て `_write` 内、すなわち daemon thread 側で行う。呼出元スレッドで例外が
    発生する余地を残さないため。

    table / column 名は SQL に f-string で埋め込まれる。呼出元がハードコードした定数を
    渡す前提だが、`_TELEMETRY_WRITABLE_COLUMNS` の allowlist に対して同期部分で assert し、
    想定外の table / column が混入した場合は SQL 組立前に開発時点で気付けるようにする。

    Args:
        table: 書込先テーブル名。allowlist に載っている定数文字列のみ許す
            （ユーザー入力を渡さないこと）。
        payload: カラム名 → 値 の dict。JSON エンコードが必要な値は `_JsonCol` で包む。

    Returns:
        起動した daemon Thread。起動に失敗した場合と、記録が無効な場合は None。
    """
    if not config.telemetry_enabled():
        return None
    allowed = _TELEMETRY_WRITABLE_COLUMNS.get(table)
    assert allowed is not None, f"unknown telemetry table: {table!r}"
    unknown_columns = set(payload) - allowed
    assert not unknown_columns, (
        f"unknown telemetry columns for {table!r}: {sorted(unknown_columns)}"
    )

    def _write() -> None:
        columns = list(payload.keys())
        try:
            values = [
                json.dumps(v.value, ensure_ascii=False) if isinstance(v, _JsonCol) else v
                for v in payload.values()
            ]
        except (TypeError, ValueError) as e:
            logger.warning("%s serialize failed: %s", table, e)
            return

        column_sql = ", ".join(columns)
        placeholder_sql = ", ".join("?" * len(columns))
        try:
            conn = _telemetry_get_connection()
            try:
                conn.execute(
                    f"INSERT INTO {table} ({column_sql}) VALUES ({placeholder_sql})",
                    values,
                )
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            logger.warning("%s write failed: %s", table, e)

    try:
        thread = threading.Thread(target=_write, daemon=True)
        thread.start()
    except Exception as e:
        logger.warning("%s thread start failed: %s", table, e)
        return None
    return thread


def _record_search_telemetry_async(
    query: str | list[str],
    parameters: dict,
    result_count: int,
    results: list[dict] | None = None,
    diagnostics: dict | None = None,
    caller_session_id: str | None = None,
) -> threading.Thread | None:
    """search 呼出の telemetry を別スレッドで非同期書込する。

    search() のレスポンスタイムに影響しないよう daemon thread で走らせる。
    書込中の例外は logger.warning に出して握りつぶし、search 本体を壊さない。
    Thread 生成や start 自体が失敗（e.g. ``RuntimeError: can't start new thread``）
    した場合も、呼出元 search() の外側 try で DATABASE_ERROR 化されないよう
    ここで握って warning + None 返却にする。

    書込は `_telemetry_get_connection()` 経由で sqlite-vec 拡張を
    ロードしない軽量コネクションを使う。

    Args:
        query: 検索キーワード（str または list[str]）。JSON エンコードして保存する。
        parameters: telemetry 用パラメータ snapshot。
        result_count: 返却件数（total_count）。
        results: 返却ページの [{"type", "id", "final_score"}, ...]。省略時は空リストとして記録する。
        diagnostics: retriever 内訳（`_build_diagnostics` の戻り値）。省略時は空 dict として記録する。
        caller_session_id: 呼出セッションの相関キー。fetch_telemetry と突合するために記録する。
            None のとき NULL で記録する（MCP context 外の呼出）。

    Returns:
        起動した daemon Thread。起動に失敗した場合は None。
    """
    return _record_telemetry_async(
        "search_telemetry",
        {
            "query": _JsonCol(query),
            "parameters": _JsonCol(parameters),
            "result_count": result_count,
            "results_json": _JsonCol(results if results is not None else []),
            "diagnostics_json": _JsonCol(diagnostics if diagnostics is not None else {}),
            "caller_session_id": caller_session_id,
        },
    )


def _record_fetch_telemetry_async(
    tool: str,
    items: list[dict],
    caller_session_id: str | None = None,
) -> threading.Thread | None:
    """取得系ツール呼出（get_by_ids 等）を fetch_telemetry へ非同期書込する。

    search_telemetry の results_json と突合することで、検索結果が実際に後続取得
    されたか（pull hit 率のプロキシ）を後から算出できるようにするための生データ記録。
    caller_session_id を両テーブルに持たせ、同一セッションにスコープして突合する。
    書込方針は `_record_search_telemetry_async` と同じ（非同期・失敗握りつぶし）。

    Args:
        tool: 計装元ツール名（例: 'get_by_ids'）。
        items: 取得対象の [{"type": str, "id": int}, ...]。
        caller_session_id: 呼出セッションの相関キー。None のとき NULL で記録する。

    Returns:
        起動した daemon Thread。起動に失敗した場合は None。
    """
    return _record_telemetry_async(
        "fetch_telemetry",
        {
            "tool": tool,
            "items_json": _JsonCol(items),
            "caller_session_id": caller_session_id,
        },
    )


def record_material_fetch_telemetry(
    material_id: int,
    caller_session_id: str | None = None,
) -> threading.Thread | None:
    """get_material 呼出を fetch_telemetry へ非同期書込する（追随カウンタの fetch 側計装）。

    get_by_ids / search と異なり get_material はこれまで telemetry を記録していなかった
    ため、記録=クエリ添付の追随判定に載らなかった。`main.py` の `get_material` ツール
    ラッパーから呼ぶための公開エントリポイント（`_record_fetch_telemetry_async` は
    module-private のため、他 module からは本関数経由で呼ぶ）。

    Args:
        material_id: 取得された資材のID。
        caller_session_id: 呼出セッションの相関キー。None のとき NULL で記録する。

    Returns:
        起動した daemon Thread。起動に失敗した場合は None。
    """
    return _record_fetch_telemetry_async(
        "get_material",
        [{"type": "material", "id": material_id}],
        caller_session_id=caller_session_id,
    )


def _record_injection_telemetry_async(
    trigger_tool: str,
    source_type: str,
    source_id: int,
    attachments: list[dict],
    caller_session_id: str | None = None,
) -> list[threading.Thread]:
    """記録系ツールの top3 添付（記録=クエリ添付）を injection_telemetry へ非同期書込する。

    「提示された記録が同セッションで実際に読まれたか」を計測する追随カウンタの
    present側（添付を返した瞬間）の書込ヘルパ。書込方針は既存 telemetry と同じ
    （daemon thread・失敗握りつぶし・呼出元のレスポンスタイムに影響しない）。

    attachments が空リストのときは何も書かず空リストを返す（第3層添付が未実装/
    ゼロ件のケースで無駄な書込を発生させない）。

    attachments 各要素の dict アクセス（"type"/"id"/"rank" 等）も、値の変換・SQL バインドと
    同じ理由で全て daemon thread 側（`_write` 内）で `.get()` により行う。呼出元スレッドで
    KeyError 等の例外が発生する余地を残さないため（`_record_telemetry_async` と同じ設計方針）。
    また、N件の attachments を N本の thread / N個の connection に分けず、1本の thread が
    1つの connection で全件を書いて最後に1回だけ commit する。attachments の並び（= rank順）
    と書込順・コミット順を一致させ、書込順が OS スケジューリングに左右されないようにするため。

    Args:
        trigger_tool: 'add_logs' | 'add_decisions' | 'add_material'
        source_type: 新規作成された側（添付を提示する記録）の種別
        source_id: 新規作成された側のID
        attachments: 実際にレスポンスへ返却された添付のみ
            [{"type": str, "id": int, "rank": int,
              "similarity": Optional[float], "diagnostics": Optional[dict]}, ...]
        caller_session_id: 呼出セッションの相関キー。fetch_telemetry / search_telemetry
            と突合するために記録する。None のとき NULL で記録する。

    Returns:
        起動した daemon Thread を含むリスト（記録が有効で attachments が空でなければ要素数は常に1、
        全件をまとめて書く1本の thread を指す）。attachments が空、記録が無効、または
        thread の起動自体に失敗した場合は空リスト。
    """
    if not attachments or not config.telemetry_enabled():
        return []

    columns = (
        "caller_session_id", "trigger_tool", "source_type", "source_id",
        "attached_type", "attached_id", "rank", "similarity", "diagnostics_json",
    )
    allowed = _TELEMETRY_WRITABLE_COLUMNS["injection_telemetry"]
    unknown_columns = set(columns) - allowed
    assert not unknown_columns, (
        f"unknown telemetry columns for 'injection_telemetry': {sorted(unknown_columns)}"
    )

    def _write() -> None:
        rows = []
        for attachment in attachments:
            diagnostics = attachment.get("diagnostics")
            try:
                diagnostics_json = (
                    json.dumps(diagnostics, ensure_ascii=False)
                    if diagnostics is not None else None
                )
            except (TypeError, ValueError) as e:
                logger.warning("injection_telemetry serialize failed: %s", e)
                return
            rows.append((
                caller_session_id,
                trigger_tool,
                source_type,
                source_id,
                attachment.get("type"),
                attachment.get("id"),
                attachment.get("rank"),
                attachment.get("similarity"),
                diagnostics_json,
            ))

        column_sql = ", ".join(columns)
        placeholder_sql = ", ".join("?" * len(columns))
        try:
            conn = _telemetry_get_connection()
            try:
                conn.executemany(
                    f"INSERT INTO injection_telemetry ({column_sql}) VALUES ({placeholder_sql})",
                    rows,
                )
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            logger.warning("injection_telemetry write failed: %s", e)

    try:
        thread = threading.Thread(target=_write, daemon=True)
        thread.start()
    except Exception as e:
        logger.warning("injection_telemetry thread start failed: %s", e)
        return []
    return [thread]


# 記録=クエリ添付のmanifest用スニペットソース対応表。materialも他の型と同じく本文列だけを
# 引く（manifestはtitle/snippetを別フィールドで持つため、titleを前置すると文字予算の重複になる）。
_RELATED_RECORDS_SNIPPET_SOURCE: dict[str, tuple[str, str]] = dict(SNIPPET_SOURCE)


def _fetch_related_records_snippets(keys: list[tuple[str, int]]) -> dict[tuple[str, int], str]:
    """(type, id) 群から記録=クエリ添付manifest用のsnippetを一括取得する。

    RELATED_RECORDS_SNIPPET_MAX_LEN文字で切り詰める。titleは呼び出し元
    （search_index.title由来）が別途持つため、ここでは本文列のみを返す。
    """
    by_type: dict[str, list[int]] = {}
    for type_, id_ in keys:
        by_type.setdefault(type_, []).append(id_)

    snippets: dict[tuple[str, int], str] = {}
    for type_, ids in by_type.items():
        source = _RELATED_RECORDS_SNIPPET_SOURCE.get(type_)
        if source is None:
            continue
        table, column = source
        placeholders = ",".join("?" * len(ids))
        rows = execute_query(
            f"SELECT id, {column} FROM {table} WHERE id IN ({placeholders})",
            tuple(ids),
        )
        for row in rows:
            r = row_to_dict(row)
            snippets[(type_, r["id"])] = (r[column] or "")[:config.RELATED_RECORDS_SNIPPET_MAX_LEN]
    return snippets


def _fetch_superseding_decisions(decision_ids: list[int]) -> dict[int, dict]:
    """get_current_heads を自前の接続で呼ぶ。"""
    if not decision_ids:
        return {}
    conn = get_connection(load_vec=False)
    try:
        return get_current_heads(conn, decision_ids)
    finally:
        conn.close()


# 記録=クエリ添付: セッション内で既に提示済みの (type, id) を追跡し、同一セッション内での
# 再提示を防ぐ（重複排除はDB同期読みではなくメモリ内集合で行う設計判断による）。
# tag_service._injected_tagsと同じ形（lock + 上限超過時の最古セッション追い出し）。
# セッション終了はこのモジュールに通知されないため、追い出されたセッションは同じ記録を
# 再度受け取るだけで実害はない。
_presented_records: dict[str, set[tuple[str, int]]] = {}
_presented_records_lock = threading.Lock()
_PRESENTED_RECORDS_MAX_SESSIONS = 256


def _presented_records_contains(session_id: str | None, key: tuple[str, int]) -> bool:
    """session_idスコープで(type, id)が提示済みかを調べる。session_id=Noneは常にFalse
    （識別できない呼び出しは除外判定の対象外として扱う契約）。"""
    dkey = delivery_key(session_id)
    if dkey is None:
        return False
    with _presented_records_lock:
        return key in _presented_records.get(dkey, ())


def _presented_records_register(session_id: str | None, keys: list[tuple[str, int]]) -> None:
    """実際にmanifestへ採用した(type, id)群をsession_idスコープの既出集合へ登録する。
    session_id=Noneまたはkeysが空のときは何もしない。"""
    dkey = delivery_key(session_id)
    if dkey is None or not keys:
        return
    with _presented_records_lock:
        if dkey not in _presented_records:
            evict_for_new_key(_presented_records, _PRESENTED_RECORDS_MAX_SESSIONS)
        _presented_records.setdefault(dkey, set()).update(keys)


def build_related_records_manifest(
    trigger_tool: str,
    created_items: list[dict],
    entity_types: list[str],
    caller_session_id: str | None = None,
) -> list[dict]:
    """記録=クエリ添付: 記録系ツールの応答に載せる関連既存記録manifestを組み立てる。

    add_logs/add_decisions/add_materialから呼び出しあたり1回だけ呼ぶ（作成物ごとではない。
    予算・上位N件は呼び出し全体で共有する単位A）。処理順: (1) created_items各要素の
    embeddingでKNN over-fetch（自身・同一バッチの他記録は候補から除外） (2) distanceを
    similarity=max(0, 1-distance)へ変換し閾値未満を足切り (3) セッション内の既出を除外
    (4) 同じ既存記録が複数のcreated_itemsにヒットしたら類似度最大の1行にまとめる
    (5) 呼び出し全体で上位RELATED_RECORDS_TOP_N件に絞る (6) title/snippetを切り詰める
    (7) 実際に採用した分だけ既出登録し、injection_telemetryへpresent行を非同期書込する。

    Args:
        trigger_tool: 'add_logs' | 'add_decisions' | 'add_material'
        created_items: 今回作成された記録の一覧。各要素は
            {"source_type": str, "source_id": int, "embedding": Optional[list[float]],
             "topic_id": Optional[int]}。embeddingがNone（embedding生成失敗/サーバー未起動）
             の要素はKNN対象から静かにスキップされる。topic_idはentity_types=["decision"]の
             同topic限定検索でのみ使う
        entity_types: 候補とするsource_typeのリスト。add_decisionsは同topic内decisionのみに
            絞るため通常["decision"]、add_logs/add_materialは全種別（topic除く）を渡す想定
        caller_session_id: 呼出セッションの相関キー。セッション内重複排除と
            injection_telemetryの記録に使う。Noneのとき重複排除は働かず記録もNULLになる

    Returns:
        [{"type": str, "id": int, "title": str, "snippet": str}, ...]（最大
        RELATED_RECORDS_TOP_N件、similarity降順）。候補が無ければ空リスト。置き換え済みの
        decisionは外さずに、superseded_by {"id", "title"}（置き換えを辿った先の現行の
        decision）を足す。
    """
    if not created_items:
        return []

    own_batch_exclude = {
        (item["source_type"], item["source_id"]) for item in created_items
    }

    # key(type,id) -> {"similarity": float, "source_id": int, "title": str}
    # 同じ既存記録が複数のcreated_itemsにヒットした場合は類似度最大の1件に絞る。
    candidates: dict[tuple[str, int], dict] = {}
    for item in created_items:
        embedding = item.get("embedding")
        if embedding is None:
            continue
        raw = find_related_records(
            embedding=embedding,
            entity_types=entity_types,
            exclude=own_batch_exclude,
            topic_id=item.get("topic_id"),
            limit=config.RELATED_RECORDS_CANDIDATE_LIMIT,
        )
        for r in raw:
            similarity = max(0.0, 1.0 - r["distance"])
            if similarity < config.RELATED_RECORDS_SIMILARITY_THRESHOLD:
                continue
            key = (r["type"], r["id"])
            if _presented_records_contains(caller_session_id, key):
                continue
            existing = candidates.get(key)
            if existing is None or similarity > existing["similarity"]:
                candidates[key] = {
                    "similarity": similarity,
                    "source_id": item["source_id"],
                    "title": r["title"],
                }

    if not candidates:
        return []

    top = sorted(
        candidates.items(), key=lambda kv: kv[1]["similarity"], reverse=True
    )[:config.RELATED_RECORDS_TOP_N]

    snippets = _fetch_related_records_snippets([key for key, _ in top])
    # 呼び出し元は書き込みのcommit後にここへ来る。印が引けないだけで書き込みを失敗扱いにしない
    try:
        superseded_by = _fetch_superseding_decisions(
            [id_ for (type_, id_), _ in top if type_ == "decision"]
        )
    except sqlite3.Error:
        logger.warning("superseded mark lookup failed", exc_info=True)
        superseded_by = {}

    manifest: list[dict] = []
    by_source: dict[int, list[dict]] = {}
    for rank, (key, info) in enumerate(top, start=1):
        type_, id_ = key
        title = (info["title"] or "")[:config.RELATED_RECORDS_TITLE_MAX_LEN]
        snippet = snippets.get(key, "")
        entry = {"type": type_, "id": id_, "title": title, "snippet": snippet}
        if type_ == "decision" and id_ in superseded_by:
            entry["superseded_by"] = superseded_by[id_]
        manifest.append(entry)
        by_source.setdefault(info["source_id"], []).append({
            "type": type_,
            "id": id_,
            "rank": rank,
            "similarity": round(info["similarity"], 4),
            "diagnostics": None,
        })

    _presented_records_register(caller_session_id, [key for key, _ in top])

    source_type = created_items[0]["source_type"]
    threads: list[threading.Thread] = []
    for source_id, attachments in by_source.items():
        threads.extend(_record_injection_telemetry_async(
            trigger_tool=trigger_tool,
            source_type=source_type,
            source_id=source_id,
            attachments=attachments,
            caller_session_id=caller_session_id,
        ))
    # add_decisions/add_logs/add_material はSAVEPOINTベースの遅延トランザクションで
    # 書込を行う呼び出し元であり、その直後に同じ呼び出し元が連続してadd_*を呼ぶことがある。
    # present書込を検出不能なまま次の書込と競走させると、WALスナップショットが
    # 古くなった側が busy_timeout を待たずに即座に database is locked になりうる
    # （PR #760が診断したembeddingバックフィルスレッドと同型のレース）。ここで
    # 短時間joinしておくことで、通常時（書込は数ms程度で終わる）はレース窓をほぼ塞ぐ。
    # 失敗握りつぶし規約は変えない: join自体は例外を投げず、timeout超過時は
    # threadを残したまま制御を返す（既存telemetryと同じ「投げっぱなし」のまま）。
    for t in threads:
        t.join(timeout=2.0)

    return manifest


def _format_row(
    type_name: str,
    data: dict,
    tags: list[str],
    conn: sqlite3.Connection,
    superseded_by_map: dict[int, int | None] | None = None,
    destabilization_map: dict[int, dict] | None = None,
) -> dict:
    """typeに応じたレスポンス整形

    conn: decision 分岐で is_superseded / superseded_by / destabilization を引くための DB 接続。
    superseded_by_map: 事前に一括算出した {decision_id: 最新superseder id or None}。
        渡された場合は decision 分岐で本マップを引き、conn への追加問い合わせを行わない
        (複数 decision をまとめて整形する呼出元が N+1 を避けるための経路)。None のときは
        対象 decision を単独で conn へ問い合わせる。
    destabilization_map: 事前に一括算出した {decision_id: destabilization情報dict}
        (compute_destabilization_info_batch の結果)。渡された場合は decision 分岐で
        本マップを引く。None のときは対象 decision を単独で算出する。未resolveな
        destabilizes エッジを持たない対象はキー自体が存在しないため、destabilization
        キーは付与されない。
    """
    if type_name == 'topic':
        result = {
            "id": data["id"],
            "title": data["title"],
            "description": data["description"],
            "tags": tags,
            "created_at": data["created_at"],
        }
        strip_entity_id_inplace(result)
        return result
    elif type_name == 'decision':
        display_title = data.get("title") or (data["decision"] or "")[:50]
        result = {
            "id": data["id"],
            "topic_id": data["topic_id"],
            "title": display_title,
            "decision": data["decision"],
            "reason": data["reason"],
            "tags": tags,
            "created_at": data["created_at"],
        }
        if data.get("retracted_at"):
            result["retracted_at"] = data["retracted_at"]
        if superseded_by_map is not None:
            superseded_by = superseded_by_map.get(data["id"])
        else:
            superseded_by = get_superseded_by_batch(conn, [data["id"]]).get(data["id"])
        result["is_superseded"] = superseded_by is not None
        result["superseded_by"] = superseded_by
        if destabilization_map is not None:
            destab_info = destabilization_map.get(data["id"])
        else:
            destab_info = compute_destabilization_info_batch(conn, [data["id"]]).get(data["id"])
        if destab_info is not None:
            result["destabilization"] = destab_info
        precedent_pure.attach_precedent(result, data.get("reason"))
        # decision_serviceとの循環import回避のため関数内import。add_decisions/get_decisionsと
        # 同じnudgeをget_by_idsの読み出し面にも再現する。
        from src.services.decision_service import _apply_adjacent_check_warning
        _apply_adjacent_check_warning(result, tags)
        strip_entity_id_inplace(result)
        return result
    elif type_name == 'activity':
        result = {
            "id": data["id"],
            "title": data["title"],
            "description": data["description"],
            "status": data["status"],
            "tags": tags,
            "created_at": data["created_at"],
            "updated_at": data["updated_at"],
        }
        strip_entity_id_inplace(result)
        return result
    elif type_name == 'log':
        title = data["title"]
        if not title:
            title = data["content"][:50]
        result = {
            "id": data["id"],
            "topic_id": data["topic_id"],
            "title": title,
            "content": data["content"],
            "tags": tags,
            "created_at": data["created_at"],
        }
        if data.get("retracted_at"):
            result["retracted_at"] = data["retracted_at"]
        strip_entity_id_inplace(result)
        return result
    elif type_name == 'material':
        result = {
            "material_id": data["id"],
            "title": data["title"],
            "content": data["content"],
            "source": data["source"],
            "tags": tags,
            "created_at": data["created_at"],
        }
        research_service.attach_age(result, data["content"])
        if data.get("retracted_at"):
            result["retracted_at"] = data["retracted_at"]
        strip_entity_id_inplace(result, id_key="material_id")
        return result
    return data


def get_by_id(type: str, id: int, conn=None, superseded_by_map=None, destabilization_map=None) -> dict:
    """
    search結果の詳細情報を取得する。

    searchツールで得られたtype + idの組み合わせを指定して、
    元データの完全な情報を取得する。

    Args:
        type: データ種別（'topic', 'decision', 'activity', 'log', 'material'）
        id: データのID
        conn: 既存のDB接続（省略時は内部で新規作成・クローズ）
        superseded_by_map: 事前に一括算出した {decision_id: 最新superseder id or None}。
            複数件をまとめて取得する呼出元が decision ごとの N+1 問い合わせを避けるために渡す。
            省略時は decision を単独で問い合わせる。
        destabilization_map: 事前に一括算出した {decision_id: destabilization情報dict}
            (supersede_service.compute_destabilization_info_batch の結果)。複数件を
            まとめて取得する呼出元が decision ごとの N+1 問い合わせを避けるために渡す。
            省略時は decision を単独で算出する。

    Returns:
        指定した種別に応じた詳細情報。type='decision' のとき is_superseded（bool）と
        superseded_by（最新1hopのsupersede元id、無ければNone）が常に付く。未resolveな
        destabilizes エッジを持つときのみ destabilization キーが付く。
    """
    if type not in VALID_TYPES:
        return {
            "error": {
                "code": "INVALID_TYPE",
                "message": f"Invalid type: {type}. Must be one of {sorted(VALID_TYPES)}"
            }
        }

    table = TYPE_TO_TABLE[type]

    own_conn = conn is None
    if own_conn:
        conn = get_connection()
    try:
        row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (id,)).fetchone()
        if not row:
            return {
                "error": {
                    "code": "NOT_FOUND",
                    "message": f"{type} with id {id} not found"
                }
            }

        # タグ取得: topic/activityはget_entity_tags、decision/logはget_effective_tags、materialはactivity_tags継承
        if type == 'topic':
            tags = get_entity_tags(conn, "topic_tags", "topic_id", id)
        elif type == 'activity':
            tags = get_entity_tags(conn, "activity_tags", "activity_id", id)
        elif type == 'decision':
            tags = get_effective_tags(conn, "decision", id)
        elif type == 'log':
            tags = get_effective_tags(conn, "log", id)
        elif type == 'material':
            # material: material_tagsから直接取得
            tags = get_entity_tags(conn, "material_tags", "material_id", id)
        else:
            tags = []

        data = row_to_dict(row)
        # decision/log の親 topic は relations.belongs_to 経由で解決し data に詰める
        # (DB カラムから物理削除済みのため、_format_row が data["topic_id"] を参照できるよう補完)
        if type in ('decision', 'log'):
            r = conn.execute(
                "SELECT target_id FROM relations WHERE source_type=? AND source_id=? "
                "AND target_type='topic' AND relation_type='belongs_to' LIMIT 1",
                (type, id),
            ).fetchone()
            data["topic_id"] = r["target_id"] if r else None

        return {
            "type": type,
            "data": _format_row(
                type, data, tags, conn,
                superseded_by_map=superseded_by_map,
                destabilization_map=destabilization_map,
            ),
        }

    except Exception as e:
        return {
            "error": {
                "code": "DATABASE_ERROR",
                "message": str(e),
            }
        }
    finally:
        if own_conn:
            conn.close()


def _coerce_item_id(value) -> int | None:
    """get_by_ids の id を整数に揃える。整数または整数を表す文字列だけを受け付け、それ以外は None。

    bool は int のサブクラスだが id としては受け付けない。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit():
            return int(text)
    return None


def get_by_ids(items: list[dict], caller_session_id: str | None = None) -> dict:
    """
    複数のtype+idペアをバッチ取得する。

    呼出内容は fetch_telemetry に非同期で記録される（search_telemetry の
    results_json と突合し、検索結果が実際に取得されたかを後から算出するための生データ）。

    Args:
        items: [{type: str, id: int}, ...] のリスト（最大20件）
        caller_session_id: 呼出セッションの相関キー。telemetry に記録し search_telemetry と
            突合するために使う。MCP context 外の直接呼出では None（記録は NULL）。

    Returns:
        {"results": [get_by_idの結果, ...]}
    """
    if not items:
        return {"results": []}

    if len(items) > GET_BY_IDS_MAX:
        return {
            "error": {
                "code": "TOO_MANY_ITEMS",
                "message": f"Maximum {GET_BY_IDS_MAX} items allowed, got {len(items)}"
            }
        }

    _record_fetch_telemetry_async(
        "get_by_ids",
        [{"type": item.get("type"), "id": item.get("id")} for item in items],
        caller_session_id=caller_session_id,
    )

    # id は整数に揃えてから使う。数字の文字列のまま渡すと、supersede 判定の結果(int キー)を
    # 引き当てられず KeyError で落ちる
    item_ids = [_coerce_item_id(item.get("id")) for item in items]

    conn = get_connection()
    try:
        # decision の superseded_by / destabilization は decision id を一括収集して1クエリで
        # 解決する (decision ごとに get_superseded_by_batch 等を呼ぶと N+1 になるため)
        decision_ids = [
            item_id
            for item, item_id in zip(items, item_ids, strict=True)
            if item.get("type") == "decision" and item_id is not None
        ]
        superseded_by_map = get_superseded_by_batch(conn, decision_ids)
        destabilization_map = compute_destabilization_info_batch(conn, decision_ids)

        results = []
        for item, item_id in zip(items, item_ids, strict=True):
            item_type = item.get("type")
            if item_type is None or item.get("id") is None:
                results.append({
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "Each item must have 'type' and 'id' fields"
                    }
                })
                continue
            if item_id is None:
                results.append({
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": f"'id' must be an integer, got {item.get('id')!r}"
                    }
                })
                continue
            result = get_by_id(
                item_type, item_id, conn=conn,
                superseded_by_map=superseded_by_map,
                destabilization_map=destabilization_map,
            )
            results.append(result)

        return {"results": results}
    finally:
        conn.close()
