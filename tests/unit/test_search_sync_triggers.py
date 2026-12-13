"""検索同期トリガー（trg_search_*_update）と取り下げ時の索引削除のテスト

検証項目:
1. 取り下げ済み（search_index の行が無い）記録の本文を UPDATE しても、
   search_index_fts に対応行の無い行ができず、後から作った別の記録が
   取り下げた記録の語で検索に当たらない
2. 本文以外の列（activities.status など）の UPDATE は FTS を書き直さない。
   本文の列の UPDATE は FTS を新しい値に入れ替える
3. 題付きの decision を取り下げると、FTS から本文の語も題の語も消える
   （削除に挿入時と同じ値を渡している）
"""
from src.db import get_connection
from src.services.activity_service import add_activity
from src.services.decision_service import add_decisions
from src.services.material_service import add_material
from src.services.retract_service import retract
from src.services.topic_service import add_topic

DEFAULT_TAGS = ["domain:test"]


def _fts_hits(conn, term: str) -> list[int]:
    return [r[0] for r in conn.execute(
        "SELECT rowid FROM search_index_fts WHERE search_index_fts MATCH ?", (term,)
    ).fetchall()]


def _orphan_fts_rowids(conn) -> list[int]:
    return [r[0] for r in conn.execute(
        "SELECT f.rowid FROM search_index_fts f "
        "WHERE NOT EXISTS (SELECT 1 FROM search_index s WHERE s.id = f.rowid)"
    ).fetchall()]


def test_update_of_retracted_material_body_leaves_no_orphan(temp_db):
    add_material(title="m1", content="m1 body", tags=DEFAULT_TAGS, source="test")
    m2 = add_material(title="m2", content="m2 body", tags=DEFAULT_TAGS, source="test")["material_id"]
    retract("material", [m2])

    conn = get_connection()
    try:
        # インポートの更新と同じ形の UPDATE（本文・題・更新時刻）
        conn.execute(
            "UPDATE materials SET title = ?, content = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            ("m2 new", "zqxmarker after retract", m2),
        )
        conn.commit()
        assert _orphan_fts_rowids(conn) == []
    finally:
        conn.close()

    m3 = add_material(title="m3", content="vvbmarker m3", tags=DEFAULT_TAGS, source="test")["material_id"]

    conn = get_connection()
    try:
        # 取り下げた m2 の新しい語で、後から作った m3 が当たらない
        assert _fts_hits(conn, "zqxmarker") == []
        m3_si = conn.execute(
            "SELECT id FROM search_index WHERE source_type = 'material' AND source_id = ?", (m3,)
        ).fetchone()["id"]
        assert _fts_hits(conn, "vvbmarker") == [m3_si]
    finally:
        conn.close()


def test_non_body_column_update_does_not_touch_fts_and_body_update_does(temp_db):
    a = add_activity(title="act", description="qwvmarker desc", tags=DEFAULT_TAGS, check_in=False)
    activity_id = a["activity_id"]

    conn = get_connection()
    try:
        si_id = conn.execute(
            "SELECT id FROM search_index WHERE source_type = 'activity' AND source_id = ?", (activity_id,)
        ).fetchone()["id"]
        conn.execute("UPDATE activities SET status = 'in_progress' WHERE id = ?", (activity_id,))
        conn.commit()
        assert _fts_hits(conn, "qwvmarker") == [si_id]

        conn.execute("UPDATE activities SET description = ? WHERE id = ?", ("pjkmarker desc", activity_id))
        conn.commit()
        assert _fts_hits(conn, "qwvmarker") == []
        assert _fts_hits(conn, "pjkmarker") == [si_id]
        assert _orphan_fts_rowids(conn) == []
    finally:
        conn.close()


def test_retract_titled_decision_removes_body_terms_from_fts(temp_db):
    topic = add_topic(title="t", description="d", tags=DEFAULT_TAGS)
    created = add_decisions([{
        "topic_id": topic["topic_id"],
        "title": "ttlmarker title",
        "decision": "bdymarker decision body",
        "reason": "rsnmarker reason",
    }])
    decision_id = created["created"][0]["decision_id"]

    retract("decision", [decision_id])

    conn = get_connection()
    try:
        # 削除の値が挿入時と食い違うと、本文の語がその rowid に残る
        assert _fts_hits(conn, "bdymarker") == []
        assert _fts_hits(conn, "rsnmarker") == []
        assert _fts_hits(conn, "ttlmarker") == []
    finally:
        conn.close()
