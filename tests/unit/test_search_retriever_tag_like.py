"""tag_like_retrieve retriever 単体テスト。

キーワードを含むタグ名のエンティティが返ること、共有 conn が使われることを
直接シグネチャ経由で検証する。
"""

import pytest

import src.services.embedding_service as emb
from src.db import get_connection
from src.services import search_service
from src.services.search_service import tag_like_retrieve
from src.services.topic_service import add_topic
from tests.helpers import make_search_context as _make_ctx


@pytest.fixture(autouse=True)
def disable_embedding(monkeypatch):
    monkeypatch.setattr(emb, "_server_initialized", False)
    monkeypatch.setattr(emb, "_backfill_done", True)
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: False)



def test_tag_like_retrieve_uses_shared_conn(temp_db, monkeypatch):
    """tag_like_retrieve は共有 conn を使い、自前で get_connection() を呼ばない。"""
    add_topic(title="x", description="x", tags=["domain:alpha-test"])

    call_count = {"n": 0}
    real_get_connection = search_service.get_connection

    def tracking_get_connection():
        call_count["n"] += 1
        return real_get_connection()

    monkeypatch.setattr(search_service, "get_connection", tracking_get_connection)

    conn = real_get_connection()
    try:
        ctx = _make_ctx(keywords=("alpha",), fts_keywords=("alpha",))
        tag_like_retrieve(ctx, conn)
    finally:
        conn.close()

    assert call_count["n"] == 0


def test_tag_like_retrieve_finds_entity_by_tag_substring(temp_db):
    """キーワードがタグ名 (namespace:name) の一部として含まれるエンティティを返す。"""
    add_topic(title="topicA", description="x", tags=["domain:alpha-design"])
    add_topic(title="topicB", description="x", tags=["domain:other"])

    conn = get_connection()
    try:
        ctx = _make_ctx(keywords=("alpha",), fts_keywords=("alpha",))
        results = tag_like_retrieve(ctx, conn)
    finally:
        conn.close()

    titles = {r["title"] for r in results}
    assert "topicA" in titles
    assert "topicB" not in titles


def test_tag_like_retrieve_returns_empty_for_no_matching_tags(temp_db):
    """キーワードに該当するタグが 1 つも無ければ空リストを返す。"""
    add_topic(title="topicA", description="x", tags=["domain:other"])

    conn = get_connection()
    try:
        ctx = _make_ctx(keywords=("zzz",), fts_keywords=("zzz",))
        results = tag_like_retrieve(ctx, conn)
    finally:
        conn.close()

    assert results == []


def test_tag_like_retrieve_and_mode_requires_single_tag_containing_all(temp_db):
    """AND モードでは 1 つのタグ名が全キーワードを含む必要がある。"""
    # "alpha-beta" は alpha と beta 両方を含むので AND でヒット
    add_topic(title="topicAB", description="x", tags=["alpha-beta"])
    # "alpha" タグと "beta" タグが別々だと AND ではヒットしない
    add_topic(title="topicSep", description="x", tags=["alpha", "beta"])

    conn = get_connection()
    try:
        ctx = _make_ctx(keywords=("alpha", "beta"), fts_keywords=("alpha", "beta"), keyword_mode="and")
        results = tag_like_retrieve(ctx, conn)
    finally:
        conn.close()

    titles = {r["title"] for r in results}
    assert "topicAB" in titles
    assert "topicSep" not in titles


def test_tag_like_retrieve_or_mode_matches_any_keyword(temp_db):
    """OR モードでは「いずれかのキーワードを含むタグ」を持つエンティティが返る。"""
    add_topic(title="topicA", description="x", tags=["alpha-tag"])
    add_topic(title="topicB", description="x", tags=["beta-tag"])
    add_topic(title="topicC", description="x", tags=["gamma-tag"])

    conn = get_connection()
    try:
        ctx = _make_ctx(keywords=("alpha", "beta"), fts_keywords=("alpha", "beta"), keyword_mode="or")
        results = tag_like_retrieve(ctx, conn)
    finally:
        conn.close()

    titles = {r["title"] for r in results}
    assert "topicA" in titles
    assert "topicB" in titles
    assert "topicC" not in titles


def _tag_ids(conn, *tag_strs: str) -> tuple[int, ...]:
    ids = []
    for tag_str in tag_strs:
        ns, _, name = tag_str.rpartition(":")
        row = conn.execute(
            "SELECT id FROM tags WHERE namespace = ? AND name = ?", (ns, name)
        ).fetchone()
        ids.append(row["id"])
    return tuple(ids)


def test_tag_like_retrieve_excludes_entity_missing_a_filter_tag(temp_db):
    """タグ絞り込み(AND)を満たさない記録は、キーワードに一致するタグを持っていても返らない。

    tags=[zebra, domain:needed] のとき、zebra だけを持ち domain:needed を持たない topic は
    絞り込みの外なので返ってはいけない。
    """
    add_topic(title="only zebra", description="x", tags=["domain:other", "zebra"])
    add_topic(title="zebra and needed", description="x", tags=["domain:needed", "zebra"])

    conn = get_connection()
    try:
        tag_ids = _tag_ids(conn, "zebra", "domain:needed")
        ctx = _make_ctx(keywords=("zebra",), fts_keywords=("zebra",), tag_ids=tag_ids)
        results = tag_like_retrieve(ctx, conn)
    finally:
        conn.close()

    assert {r["title"] for r in results} == {"zebra and needed"}


def test_tag_like_retrieve_matches_tag_outside_filter_when_entity_satisfies_filter(temp_db):
    """キーワードに一致するタグが絞り込みタグと別でも、絞り込みを満たす記録は返る。

    tags=[domain:needed] でキーワード "zebra" のとき、zebra と domain:needed の両方を持つ
    topic は返り、domain:needed を持たない topic は返らない。
    """
    add_topic(title="both tags", description="x", tags=["domain:needed", "zebra"])
    add_topic(title="zebra elsewhere", description="x", tags=["domain:other", "zebra"])

    conn = get_connection()
    try:
        tag_ids = _tag_ids(conn, "domain:needed")
        ctx = _make_ctx(keywords=("zebra",), fts_keywords=("zebra",), tag_ids=tag_ids)
        results = tag_like_retrieve(ctx, conn)
    finally:
        conn.close()

    assert {r["title"] for r in results} == {"both tags"}


def test_tag_like_retrieve_alias_name_matches_entities_of_canonical(temp_db):
    """別名タグの名前に一致したときは、canonical 側のタグが付いた記録を返す。

    別名に統合すると記録の紐付けは canonical 側へ付け替わるため、別名の tag_id のままでは
    どの記録にも当たらない。
    """
    from src.services.tag_service import update_tag

    add_topic(title="canon holder", description="x", tags=["domain:al", "canonword"])
    add_topic(title="alias creator", description="x", tags=["domain:al", "quokkaalias"])
    assert "error" not in update_tag("quokkaalias", canonical="canonword")

    conn = get_connection()
    try:
        ctx = _make_ctx(keywords=("quokka",), fts_keywords=("quokka",))
        results = tag_like_retrieve(ctx, conn)
    finally:
        conn.close()

    assert {r["title"] for r in results} == {"canon holder", "alias creator"}
