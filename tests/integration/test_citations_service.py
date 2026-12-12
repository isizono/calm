"""citations_service / citation_renderer の統合テスト

write hook (add_*/update_*) と read tool (get_*) を通した実 DB シナリオ。
"""
import pytest

from src.db import get_connection
from src.services.activity_service import add_activity, update_activity
from src.services.decision_service import add_decisions
from src.services.discussion_log_service import add_logs
from src.services.material_service import add_material, update_material
from src.services.retract_service import retract
from src.services.topic_service import add_topic

DEFAULT_TAGS = ["domain:test"]



@pytest.fixture
def topic_id(temp_db):
    return add_topic(
        title="Topic", description="desc", tags=DEFAULT_TAGS,
    )["topic_id"]


@pytest.fixture
def activity_id(temp_db):
    return add_activity(
        title="Test Activity", description="for tests", tags=DEFAULT_TAGS,
        check_in=False,
    )["activity_id"]


def _citations_rows(owner_type: str, owner_id: int) -> list:
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT target_type, target_id, occurrence FROM citations "
            "WHERE owner_type = ? AND owner_id = ? ORDER BY occurrence",
            (owner_type, owner_id),
        ).fetchall()
        return [tuple(r) for r in rows]
    finally:
        conn.close()


class TestAddMaterialCitations:
    def test_add_material_inserts_citation_rows(self, temp_db, activity_id):
        # target material を1個先に作る
        target = add_material(
            title="target", content="body", tags=DEFAULT_TAGS, source="t",
            related=[{"type": "activity", "ids": [activity_id]}],
        )
        target_id = target["material_id"]
        # 本文に cite を含む material を作る
        m = add_material(
            title="owner", content=f"see {{{{cite:M#{target_id}}}}} please",
            tags=DEFAULT_TAGS, source="t",
            related=[{"type": "activity", "ids": [activity_id]}],
        )
        owner_id = m["material_id"]
        assert _citations_rows("material", owner_id) == [("material", target_id, 1)]

    def test_no_cite_no_rows(self, temp_db, activity_id):
        m = add_material(
            title="t", content="no cite here", tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )
        assert _citations_rows("material", m["material_id"]) == []


class TestUpdateMaterialCitations:
    def test_update_material_replaces_citations(self, temp_db, activity_id):
        t1 = add_material(
            title="t1", content="b", tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        t2 = add_material(
            title="t2", content="b", tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        owner = add_material(
            title="owner", content=f"cite {{{{cite:M#{t1}}}}}",
            tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        assert _citations_rows("material", owner) == [("material", t1, 1)]
        # 本文書き換えで t2 を参照に変更
        update_material(owner, content=f"now {{{{cite:M#{t2}}}}}")
        assert _citations_rows("material", owner) == [("material", t2, 1)]

    def test_update_material_title_only_replays(self, temp_db, activity_id):
        t1 = add_material(
            title="t1", content="b", tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        owner = add_material(
            title="owner", content=f"cite {{{{cite:M#{t1}}}}}",
            tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        before = _citations_rows("material", owner)
        update_material(owner, title="new title")
        after = _citations_rows("material", owner)
        # 本文無変更でも再投入が走り、参照リストは同等
        assert before == after


class TestUpdateActivityCitations:
    def test_update_activity_replaces_citations(self, temp_db, activity_id):
        t1 = add_material(
            title="t1", content="b", tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        update_activity(
            activity_id, description=f"now refer {{{{cite:M#{t1}}}}}",
        )
        assert _citations_rows("activity", activity_id) == [("material", t1, 1)]


class TestAddDecisionsCitations:
    def test_decision_cite_inserted(self, temp_db, topic_id, activity_id):
        t = add_material(
            title="t", content="b", tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        res = add_decisions([{
            "topic_id": topic_id,
            "decision": f"adopt {{{{cite:M#{t}}}}}",
            "reason": "based on findings",
        }])
        decision_id = res["created"][0]["decision_id"]
        assert _citations_rows("decision", decision_id) == [("material", t, 1)]


class TestAddLogsCitations:
    def test_log_cite_inserted(self, temp_db, topic_id, activity_id):
        t = add_material(
            title="t", content="b", tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        res = add_logs([{
            "topic_id": topic_id,
            "title": "L",
            "content": f"discussion of {{{{cite:M#{t}}}}}",
        }])
        log_id = res["created"][0]["log_id"]
        assert _citations_rows("log", log_id) == [("material", t, 1)]


class TestAddTopicCitations:
    def test_topic_cite_inserted(self, temp_db, activity_id):
        t = add_material(
            title="t", content="b", tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        new_topic = add_topic(
            title=f"refer {{{{cite:M#{t}}}}}",
            description="topic desc",
            tags=DEFAULT_TAGS,
        )
        topic_id = new_topic["topic_id"]
        assert _citations_rows("topic", topic_id) == [("material", t, 1)]


class TestOwnerCascade:
    def test_owner_delete_cascades_citations(self, temp_db, activity_id):
        t = add_material(
            title="t", content="b", tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        owner = add_material(
            title="owner", content=f"see {{{{cite:M#{t}}}}}",
            tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        assert _citations_rows("material", owner) == [("material", t, 1)]
        # owner を物理削除 → trigger でカスケード削除
        conn = get_connection()
        with conn:
            conn.execute("DELETE FROM materials WHERE id = ?", (owner,))
        conn.close()
        assert _citations_rows("material", owner) == []


class TestTargetRetractStaysButRendersDangling:
    def test_target_retract_leaves_citations_row(self, temp_db, topic_id, activity_id):
        # decision を作って citation の target にする
        target_dec = add_decisions([{
            "topic_id": topic_id,
            "decision": "to be retracted",
            "reason": "x",
            "title": "target dec",
        }])["created"][0]["decision_id"]
        owner = add_material(
            title="owner",
            content=f"adopt {{{{cite:D#{target_dec}}}}}",
            tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        # target を retract
        retract("decision", [target_dec])
        # citations 行は残る
        assert _citations_rows("material", owner) == [("decision", target_dec, 1)]
        # renderer で [retracted] 表示
        from src.services.citation_renderer import expand
        conn = get_connection()
        try:
            out = expand(f"see {{{{cite:D#{target_dec}}}}}", "internal", conn)
            assert f"[retracted D#{target_dec}]" in out
        finally:
            conn.close()


class TestGetMaterialFlavor:
    def test_get_material_internal_default(self, temp_db, activity_id):
        from src.main import get_material as tool_get_material
        t = add_material(
            title="t", content="b", tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        owner = add_material(
            title="o", content=f"see {{{{cite:M#{t}}}}}",
            tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        out = tool_get_material(owner)
        assert "(M#" + str(t) + ")" in out["content"]
        assert "citations_in" in out
        assert "citations_out" in out
        assert out["citations_out"] == [{"type": "material", "id": t, "title": "t"}]

    def test_get_material_raw(self, temp_db, activity_id):
        from src.main import get_material as tool_get_material
        t = add_material(
            title="t", content="b", tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        owner = add_material(
            title="o", content=f"see {{{{cite:M#{t}}}}}",
            tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        out = tool_get_material(owner, flavor="raw")
        # raw は無加工
        assert f"{{{{cite:M#{t}}}}}" in out["content"]

    def test_get_material_readable(self, temp_db, activity_id):
        from src.main import get_material as tool_get_material
        t = add_material(
            title="t", content="b", tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        owner = add_material(
            title="o", content=f"see {{{{cite:M#{t}}}}}",
            tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        out = tool_get_material(owner, flavor="readable")
        assert "(M#" + str(t) + ")" not in out["content"]
        assert " t" in out["content"]  # title だけ展開


class TestCitationsInOut:
    def test_distinct_dedupes_multiple_occurrences(self, temp_db, activity_id):
        t = add_material(
            title="t", content="b", tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        owner = add_material(
            title="o",
            content=f"first {{{{cite:M#{t}}}}} second {{{{cite:M#{t}}}}}",
            tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        from src.services.citations_service import _get_in_out_with_conn
        conn = get_connection()
        try:
            io = _get_in_out_with_conn(conn, "material", owner)
        finally:
            conn.close()
        # owner 側 citations_out は DISTINCT で 1 件
        assert io["out"] == [{"type": "material", "id": t, "title": "t"}]

    def test_deleted_target_meta(self, temp_db, activity_id):
        owner = add_material(
            title="o", content="see {{cite:M#9999}}",
            tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        from src.services.citations_service import _get_in_out_with_conn
        conn = get_connection()
        try:
            io = _get_in_out_with_conn(conn, "material", owner)
        finally:
            conn.close()
        assert io["out"] == [
            {"type": "material", "id": 9999, "title": None, "deleted": True}
        ]


class TestReadableTitlesDoNotLeakTemplates:
    """題の代わりや切り詰めた説明が、citation テンプレの途中で切れたり、引かれた側の
    テンプレをそのまま運んだりして、readable に内部ID・テンプレの断片を出さないこと"""

    _LEAK = ("{{", "}}", "cite:", "M#", "D#")

    def _assert_no_leak(self, text: str) -> None:
        assert not [s for s in self._LEAK if s in text], text

    def _material(self, activity_id: int, title: str = "資材X") -> int:
        return add_material(
            title=title, content="body", tags=DEFAULT_TAGS, source="x",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]

    def test_untitled_decision_display_title_not_cut_inside_template(
        self, temp_db, topic_id, activity_id
    ):
        """題の無いdecisionの表示題（本文の先頭50字）がテンプレの途中で切れない"""
        from src.main import get_decisions as tool_get_decisions

        m = self._material(activity_id)
        add_decisions([{
            "topic_id": topic_id, "decision": "x" * 44 + f" M#{m} を参照して決めた", "reason": "r",
        }])
        out = tool_get_decisions("topic", topic_id, flavor="readable")
        title = out["decisions"][0]["title"]
        self._assert_no_leak(title)
        assert title == "x" * 44 + " "

    def test_topic_description_not_cut_inside_template(self, temp_db, activity_id):
        """get_topicsの説明の切り詰めがテンプレの途中で切れない"""
        from src.main import get_topics as tool_get_topics

        m = self._material(activity_id)
        add_topic(title="長い説明", description="y" * 194 + f" M#{m} を見る", tags=DEFAULT_TAGS)
        out = tool_get_topics(flavor="readable")
        topic = [t for t in out["topics"] if t["title"] == "長い説明"][0]
        self._assert_no_leak(topic["description"])
        assert topic["description"].startswith("y" * 194 + " ")
        assert topic["description_truncated"] is True

    def test_citation_to_untitled_decision_renders_nested_title(
        self, temp_db, topic_id, activity_id
    ):
        """題の無いdecisionを引くと、その本文中の引用も題に展開して表示する"""
        from src.main import get_decisions as tool_get_decisions

        m = self._material(activity_id, title="設計書")
        inner = add_decisions([{"topic_id": topic_id, "decision": f"M#{m} に従う", "reason": "r"}])[
            "created"
        ][0]["decision_id"]
        add_decisions([{"topic_id": topic_id, "decision": "outer", "reason": f"D#{inner} を前提にした"}])
        out = tool_get_decisions("topic", topic_id, flavor="readable")
        outer = [d for d in out["decisions"] if d["decision"] == "outer"][0]
        assert outer["reason"] == "設計書 に従う を前提にした"

        internal = tool_get_decisions("topic", topic_id, flavor="internal")
        outer_internal = [d for d in internal["decisions"] if d["decision"] == "outer"][0]
        assert outer_internal["reason"] == f"設計書 に従う (D#{inner}) を前提にした"

    def test_untitled_log_auto_title_is_converted(self, temp_db, topic_id):
        """logの題を省いたときの自動の題も、本文と同じく生IDを引用に変換する"""
        from src.main import get_logs as tool_get_logs

        d = add_decisions([{"topic_id": topic_id, "decision": "基準の決定", "reason": "r", "title": "基準"}])[
            "created"
        ][0]["decision_id"]
        add_logs([{"topic_id": topic_id, "content": f"D#{d} の検討メモ\n本文"}])
        out = tool_get_logs("topic", topic_id, flavor="readable")
        assert out["logs"][0]["title"] == "基準 の検討メモ"

    def test_citation_to_auto_titled_log_expands_template_in_title(self, temp_db, topic_id):
        """自動の題に引用を持つlogを引くと、題の中の引用も引かれた側の題に置き換えて表示する"""
        from src.main import get_decisions as tool_get_decisions

        d = add_decisions([{"topic_id": topic_id, "decision": "基準の決定", "reason": "r", "title": "基準"}])[
            "created"
        ][0]["decision_id"]
        log_id = add_logs([{"topic_id": topic_id, "content": f"D#{d} の検討メモ\n本文"}])["created"][0]["log_id"]
        add_decisions([{"topic_id": topic_id, "decision": "outer", "reason": f"L#{log_id} を見た"}])

        readable = tool_get_decisions("topic", topic_id, flavor="readable")
        outer = [x for x in readable["decisions"] if x["decision"] == "outer"][0]
        assert outer["reason"] == "基準 の検討メモ を見た"

        internal = tool_get_decisions("topic", topic_id, flavor="internal")
        outer_internal = [x for x in internal["decisions"] if x["decision"] == "outer"][0]
        assert outer_internal["reason"] == f"基準 の検討メモ (L#{log_id}) を見た"

    def test_search_result_title_with_template_is_expanded(self, temp_db, topic_id):
        """searchの結果の題に引用があれば、snippetと同じくflavorで展開する"""
        from src.main import search as tool_search

        d = add_decisions([{"topic_id": topic_id, "decision": "基準の決定", "reason": "r", "title": "基準"}])[
            "created"
        ][0]["decision_id"]
        add_logs([{"topic_id": topic_id, "content": f"D#{d} の検討メモ\n本文"}])

        readable = tool_search("検討メモ", entity_type="log", flavor="readable")
        assert [r["title"] for r in readable["results"]] == ["基準 の検討メモ"]
        raw = tool_search("検討メモ", entity_type="log", flavor="raw")
        assert [r["title"] for r in raw["results"]] == [f"{{{{cite:D#{d}}}}} の検討メモ"]
