"""vector_retrieve retriever 単体テスト。

embedding サーバー失敗時の None 返却と、共有 conn の使用を確認する。
ハイブリッド検索(FTS+ベクトル+RRF)としての振る舞いは test_hybrid_search 側の
統合テストで担保しているため、ここでは retriever のシグネチャ・null フォールバック・
例外ハンドリングに加え、filter-first KNN の候補集合選定というretriever固有の内部契約
(recall collapse対策)に焦点を当てる。
"""
import hashlib
import math

import numpy as np
import pytest
from sqlite_vec import serialize_float32

import src.services.embedding_service as emb
from src.db import get_connection
from src.services import search_service
from src.services.search_service import _resolve_tag_ids_readonly, vector_retrieve
from src.services.topic_service import add_topic
from tests.helpers import make_search_context as _make_ctx

EMBEDDING_DIM = 384
DEFAULT_TAGS = ["domain:test"]



@pytest.fixture
def mock_embedding_model(monkeypatch):
    def mock_encode_batch(texts, prefix):
        embeddings = []
        for text in texts:
            prefix_str = "検索文書: " if prefix == "document" else "検索クエリ: "
            seed = int(hashlib.sha256((prefix_str + text).encode()).hexdigest(), 16) % (2**32)
            np.random.seed(seed)
            embeddings.append(np.random.rand(EMBEDDING_DIM).astype(np.float32).tolist())
        return embeddings

    monkeypatch.setattr(emb, "_encode_batch", mock_encode_batch)
    monkeypatch.setattr(emb, "_server_initialized", True)
    monkeypatch.setattr(emb, "_backfill_done", True)
    yield


@pytest.fixture
def disable_embedding(monkeypatch):
    monkeypatch.setattr(emb, "_server_initialized", False)
    monkeypatch.setattr(emb, "_backfill_done", True)
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: False)


def test_vector_retrieve_returns_none_when_embedding_disabled(temp_db, disable_embedding):
    """encode_query が None を返すと (= 埋め込みサーバー未稼働) vector_retrieve は None。"""
    add_topic(title="alpha topic", description="hello", tags=DEFAULT_TAGS)

    conn = get_connection()
    try:
        ctx = _make_ctx(keywords=("alpha",), fts_keywords=("alpha",))
        result = vector_retrieve(ctx, conn)
    finally:
        conn.close()

    assert result is None


def test_vector_retrieve_uses_shared_conn(temp_db, mock_embedding_model, monkeypatch):
    """vector_retrieve は共有 conn を使い、自前で get_connection() を呼ばない。"""
    add_topic(title="alpha topic", description="hello world", tags=DEFAULT_TAGS)

    call_count = {"n": 0}
    real_get_connection = search_service.get_connection

    def tracking_get_connection():
        call_count["n"] += 1
        return real_get_connection()

    monkeypatch.setattr(search_service, "get_connection", tracking_get_connection)

    conn = real_get_connection()
    try:
        ctx = _make_ctx(keywords=("alpha",), fts_keywords=("alpha",))
        vector_retrieve(ctx, conn)
    finally:
        conn.close()

    assert call_count["n"] == 0


def test_vector_retrieve_returns_list_when_embedding_available(temp_db, mock_embedding_model):
    """埋め込みサーバー稼働時は AND モードで list を返す（None ではない）。"""
    add_topic(title="alpha topic", description="hello world", tags=DEFAULT_TAGS)

    conn = get_connection()
    try:
        ctx = _make_ctx(keywords=("alpha",), fts_keywords=("alpha",))
        result = vector_retrieve(ctx, conn)
    finally:
        conn.close()

    assert isinstance(result, list)


def test_vector_retrieve_or_mode_merges_per_keyword(temp_db, mock_embedding_model):
    """OR モードでは各キーワードを個別に埋め込み → 結果をマージして返す。"""
    add_topic(title="alpha topic", description="hello", tags=DEFAULT_TAGS)
    add_topic(title="beta topic", description="world", tags=DEFAULT_TAGS)

    conn = get_connection()
    try:
        ctx = _make_ctx(
            keywords=("alpha", "beta"),
            fts_keywords=("alpha", "beta"),
            keyword_mode="or",
        )
        result = vector_retrieve(ctx, conn)
    finally:
        conn.close()

    # OR モードで両 keyword に対応する KNN を回すので None ではないはず
    assert result is not None
    assert isinstance(result, list)


def test_vector_retrieve_or_mode_zero_hits_returns_empty_list_not_none(temp_db, mock_embedding_model):
    """OR モード + 複数キーワードで embedding 取得自体は全キーワードで成功したが
    ヒット0件（vec_index が空）の場合、None ではなく [] を返す。

    「使えたが該当なし」と「使えなかった」を区別する契約を OR + 複数キーワードの
    分岐でも満たすことを確認する（AND / 単一キーワード分岐は既存テストで担保済み）。
    """
    # add_topic を呼ばないため vec_index は空のまま。encode_query 自体は
    # mock_embedding_model によりどのキーワードでも成功する。
    conn = get_connection()
    try:
        ctx = _make_ctx(
            keywords=("alpha", "beta"),
            fts_keywords=("alpha", "beta"),
            keyword_mode="or",
        )
        result = vector_retrieve(ctx, conn)
    finally:
        conn.close()

    assert result == []


def test_vector_retrieve_or_mode_all_embeddings_fail_returns_none(temp_db, disable_embedding):
    """OR モード + 複数キーワードで全キーワードの embedding 取得自体に失敗した場合は None。

    zero-hits ケース（[] を返す）と区別できることを確認する。
    """
    conn = get_connection()
    try:
        ctx = _make_ctx(
            keywords=("alpha", "beta"),
            fts_keywords=("alpha", "beta"),
            keyword_mode="or",
        )
        result = vector_retrieve(ctx, conn)
    finally:
        conn.close()

    assert result is None


def _set_vec_embedding(conn, search_index_id: int, vector: list[float]) -> None:
    conn.execute("DELETE FROM vec_index WHERE rowid = ?", (search_index_id,))
    conn.execute(
        "INSERT INTO vec_index(rowid, embedding) VALUES (?, ?)",
        (search_index_id, serialize_float32(vector)),
    )


def _cosine_distance(a: list[float], b: list[float]) -> float:
    """vec_index(distance_metric=cosine)が返すdistanceと同じ定義(1 - cosine類似度)で計算する。"""
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(x * x for x in b))
    return 1 - dot / (norm_a * norm_b)


def test_vector_retrieve_filter_first_survives_recall_collapse(temp_db, mock_embedding_model, monkeypatch):
    """タグフィルタ付きベクトル検索は、対象がグローバルKNNのtop-fetch_limit圏外でも
    フィルタ集合内であれば取りこぼさない（recall collapse対策、フィルタ集合内の正確なtop-k）。

    グローバルKNN→post-filterの実装に戻すと、fetch_limit件を超えるデコイが全てクエリ
    ベクトルへ極めて近い位置に並んでグローバルtop-fetch_limitを独占するため、対象タグの
    エンティティは1件もそこに現れずフィルタ後0件になって落ちる。
    """
    fetch_limit = 5
    n_decoys = fetch_limit + 3

    for i in range(n_decoys):
        add_topic(title=f"recall collapse decoy {i}", description="filler", tags=["domain:decoy"])
    target = add_topic(title="recall collapse target", description="the real one", tags=["domain:target"])
    target_id = target["topic_id"]

    query_vec = [1.0] + [0.0] * (EMBEDDING_DIM - 1)
    decoy_vec = [1.0 - 1e-4] + [1e-5] * (EMBEDDING_DIM - 1)
    target_vec = [0.0] * (EMBEDDING_DIM - 1) + [1.0]

    conn = get_connection()
    try:
        decoy_rows = conn.execute(
            "SELECT id FROM search_index WHERE source_type = 'topic' AND title LIKE 'recall collapse decoy%'"
        ).fetchall()
        assert len(decoy_rows) == n_decoys
        for row in decoy_rows:
            _set_vec_embedding(conn, row["id"], decoy_vec)

        target_si_id = conn.execute(
            "SELECT id FROM search_index WHERE source_type = 'topic' AND source_id = ?",
            (target_id,),
        ).fetchone()["id"]
        _set_vec_embedding(conn, target_si_id, target_vec)
        conn.commit()

        monkeypatch.setattr(emb, "encode_query", lambda text: query_vec)

        # sanity: グローバルKNN(タグフィルタ無し)ではデコイのみがtop-fetch_limitを占め、
        # targetは現れない（recall collapse repro の前提が成立していることの確認）
        ctx_unfiltered = _make_ctx(keywords=("q",), fts_keywords=("q",), tag_ids=None, fetch_limit=fetch_limit)
        unfiltered_result = vector_retrieve(ctx_unfiltered, conn)
        assert unfiltered_result is not None
        assert len(unfiltered_result) == fetch_limit
        assert all(r["title"].startswith("recall collapse decoy") for r in unfiltered_result)

        # 本題: targetのタグでフィルタすると、グローバルには居ないtargetが返る
        target_tag_id = _resolve_tag_ids_readonly(conn, ["domain:target"])[0]
        ctx_filtered = _make_ctx(
            keywords=("q",), fts_keywords=("q",), tag_ids=(target_tag_id,), fetch_limit=fetch_limit,
        )
        filtered_result = vector_retrieve(ctx_filtered, conn)
    finally:
        conn.close()

    assert len(filtered_result) == 1
    assert filtered_result[0]["type"] == "topic"
    assert filtered_result[0]["id"] == target_id
    assert filtered_result[0]["title"] == "recall collapse target"
    # query_vec=[1,0,...,0] と target_vec=[0,...,0,1] は直交、cosine距離は1.0
    assert filtered_result[0]["distance"] == pytest.approx(1.0, abs=1e-3)


def test_vector_retrieve_or_mode_filter_first_merges_min_distance_across_keywords(
    temp_db, mock_embedding_model, monkeypatch
):
    """ORモード+タグフィルタでも、対象が両キーワードのグローバルKNN圏外なら
    取りこぼさない(recall collapse対策)。かつ、キーワードごとに異なる距離で
    ヒットした場合はrowid単位で最小distanceが採用される
    (merged_distanceによるrowid単位マージの契約)。
    """
    fetch_limit = 5
    n_decoys = fetch_limit + 3

    for i in range(n_decoys):
        add_topic(title=f"or recall decoy {i}", description="filler", tags=["domain:or-decoy"])
    target = add_topic(title="or recall target", description="the real one", tags=["domain:or-target"])
    target_id = target["topic_id"]

    query_vec_a = [1.0, 0.0] + [0.0] * (EMBEDDING_DIM - 2)
    query_vec_b = [0.0, 1.0] + [0.0] * (EMBEDDING_DIM - 2)
    # 両キーワードのベクトルに近く、デコイがグローバルtop-fetch_limitを独占する
    decoy_vec = [0.7, 0.7] + [0.0] * (EMBEDDING_DIM - 2)
    # a/bのどちらからも遠い(デコイより遠くグローバルtop-fetch_limit圏外)が、
    # bへの距離がaへの距離よりわずかに小さくなるよう調整する
    target_vec = [0.0, 0.1, 0.99] + [0.0] * (EMBEDDING_DIM - 3)

    conn = get_connection()
    try:
        decoy_rows = conn.execute(
            "SELECT id FROM search_index WHERE source_type = 'topic' AND title LIKE 'or recall decoy%'"
        ).fetchall()
        assert len(decoy_rows) == n_decoys
        for row in decoy_rows:
            _set_vec_embedding(conn, row["id"], decoy_vec)

        target_si_id = conn.execute(
            "SELECT id FROM search_index WHERE source_type = 'topic' AND source_id = ?",
            (target_id,),
        ).fetchone()["id"]
        _set_vec_embedding(conn, target_si_id, target_vec)
        conn.commit()

        query_vecs = {"kw_a": query_vec_a, "kw_b": query_vec_b}
        monkeypatch.setattr(emb, "encode_query", lambda text: query_vecs[text])

        # sanity: グローバルKNN(タグフィルタ無し)では両キーワードともデコイのみが
        # top-fetch_limitを占め、targetは現れない
        ctx_unfiltered = _make_ctx(
            keywords=("kw_a", "kw_b"), fts_keywords=("kw_a", "kw_b"),
            keyword_mode="or", tag_ids=None, fetch_limit=fetch_limit,
        )
        unfiltered_result = vector_retrieve(ctx_unfiltered, conn)
        assert unfiltered_result is not None
        assert all(r["title"].startswith("or recall decoy") for r in unfiltered_result)

        # 本題: targetのタグでフィルタすると、グローバルには居ないtargetが
        # 両キーワードから取れ、min-distanceマージでbへの距離が採用される
        target_tag_id = _resolve_tag_ids_readonly(conn, ["domain:or-target"])[0]
        ctx_filtered = _make_ctx(
            keywords=("kw_a", "kw_b"), fts_keywords=("kw_a", "kw_b"),
            keyword_mode="or", tag_ids=(target_tag_id,), fetch_limit=fetch_limit,
        )
        filtered_result = vector_retrieve(ctx_filtered, conn)
    finally:
        conn.close()

    distance_to_a = _cosine_distance(query_vec_a, target_vec)
    distance_to_b = _cosine_distance(query_vec_b, target_vec)
    assert distance_to_b < distance_to_a, "テストのベクトル設計が前提(bの方が近い)を満たしていない"

    assert filtered_result == [{
        "type": "topic",
        "id": target_id,
        "title": "or recall target",
        "distance": pytest.approx(distance_to_b, abs=1e-6),
    }]


def test_vector_retrieve_fetch_limit_over_knn_cap_still_returns_hits(temp_db, mock_embedding_model):
    """fetch_limit が sqlite-vec の k の上限(4096)を超えても、エラーにせずヒットを返す。

    大きな offset で fetch_limit = (offset + limit) * 5 が 4096 を超えると、KNN が
    "k value in knn query too large" で失敗し、検索全体が DATABASE_ERROR になっていた。
    """
    add_topic(title="vector item", description="some vector body", tags=DEFAULT_TAGS)

    conn = get_connection()
    try:
        ctx = _make_ctx(keywords=("vector body",), fts_keywords=("vector body",), fetch_limit=4550)
        result = vector_retrieve(ctx, conn)
    finally:
        conn.close()

    assert result is not None
    assert [r["title"] for r in result] == ["vector item"]


def test_search_large_offset_returns_page_instead_of_database_error(temp_db, mock_embedding_model):
    """offset が大きい検索は、該当ページが空でもエラーにならず空ページを返す。"""
    add_topic(title="vector item", description="some vector body", tags=DEFAULT_TAGS)

    result = search_service.search("vector body", limit=10, offset=900)

    assert "error" not in result, result
    assert result["results"] == []


def test_vector_retrieve_returns_none_when_knn_query_fails(temp_db, monkeypatch):
    """KNN の SQL が失敗したとき（埋め込みの次元が索引と食い違う等）は None を返し、縮退させる。

    sqlite3.Error を捕まえずに送出していたため、ベクトル側の失敗で FTS の結果まで失い、
    検索全体が DATABASE_ERROR になっていた。
    """
    add_topic(title="dim topic", description="dimension mismatch body", tags=DEFAULT_TAGS)
    # embedding サーバーが索引と違う次元のベクトルを返す状況（モデル差し替え直後など）
    monkeypatch.setattr(emb, "_encode_batch", lambda texts, prefix: [[0.1] * 8 for _ in texts])
    monkeypatch.setattr(emb, "_server_initialized", True)
    monkeypatch.setattr(emb, "_backfill_done", True)

    conn = get_connection()
    try:
        ctx = _make_ctx(keywords=("dimension",), fts_keywords=("dimension",))
        result = vector_retrieve(ctx, conn)
    finally:
        conn.close()
    assert result is None

    searched = search_service.search("dimension mismatch")
    assert "error" not in searched, searched
    assert searched["degraded"] is True
    assert [r["title"] for r in searched["results"]] == ["dim topic"]
