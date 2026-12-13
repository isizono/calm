"""check_inへの全体予算適用と、それを支える契約(checkin_scope・pinnedへのflavor
適用・add_activity経路の最終化)の統合テスト。

本番DBには一切触れない。「本番DBの複製で43,000字のpinを実測した」検証(仕様の
Verification V2)は、合成データ(このテストで作るpin)で代替する。
"""
import pytest

from src.main import add_activity as tool_add_activity
from src.main import check_in as tool_check_in
from src.main import get_material as tool_get_material
from src.services.activity_service import add_activity
from src.services.checkin_queries import checkin_scope
from src.services.checkin_tier_service import (
    CHECKIN_BUDGET_CHARS,
    TIER_FORM_BUDGET_POLICY,
)
from src.services.material_service import add_material
from src.services.pin_service import add_pin
from src.services.relation_service import add_relation
from src.services.response_budget import measure_chars
from src.services.topic_service import add_topic
from tests.helpers import add_log

DEFAULT_TAGS = ["domain:test"]


@pytest.fixture
def activity_id(temp_db):
    return add_activity(
        title="Budget Test Activity", description="for budget tests",
        tags=DEFAULT_TAGS, check_in=False,
    )["activity_id"]


class TestCheckinScope:
    def test_returns_activity_id_and_topic_ids(self, temp_db):
        topic = add_topic(title="T", description="d", tags=DEFAULT_TAGS)
        tid = topic["topic_id"]
        act = add_activity(
            title="A", description="d", tags=DEFAULT_TAGS,
            related=[{"type": "topic", "ids": [tid]}], check_in=False,
        )
        aid = act["activity_id"]
        result = tool_check_in(aid)
        scope = checkin_scope(result)
        assert scope == (aid, [tid])

    def test_returns_none_for_error_response(self, temp_db):
        assert checkin_scope({"error": {"code": "NOT_FOUND", "message": "x"}}) is None

    def test_returns_none_for_non_dict(self, temp_db):
        assert checkin_scope(None) is None
        assert checkin_scope("not a dict") is None

    def test_falsification_missing_activity_key_returns_none(self, temp_db):
        """activityキー自体が無い応答（形が壊れたケース）ではNoneを返す。"""
        assert checkin_scope({"related_topics": [{"id_raw": 1}]}) is None


class TestPinnedFlavorApplied:
    """旧main.pyの欠落（pinnedにflavor未適用）を埋めたことの回帰テスト。"""

    def test_check_in_expands_citation_in_pinned_material_content(self, temp_db, activity_id):
        target = add_material(
            title="target", content="body", tags=DEFAULT_TAGS, source="t",
            related=[{"type": "activity", "ids": [activity_id]}],
        )
        target_id = target["material_id"]
        owner = add_material(
            title="owner", content=f"see {{{{cite:M#{target_id}}}}} please",
            tags=DEFAULT_TAGS, source="t",
            related=[{"type": "activity", "ids": [activity_id]}],
        )
        owner_id = owner["material_id"]
        add_pin("activity", activity_id, "material", owner_id)

        result = tool_check_in(activity_id)  # flavor既定=internal
        pinned_materials = result["anchor"]["pinned"]["materials"]
        assert len(pinned_materials) == 1
        assert f"(M#{target_id})" in pinned_materials[0]["content"]

    def test_check_in_raw_flavor_leaves_pinned_citation_untouched(self, temp_db, activity_id):
        target = add_material(
            title="target", content="body", tags=DEFAULT_TAGS, source="t",
            related=[{"type": "activity", "ids": [activity_id]}],
        )
        target_id = target["material_id"]
        owner = add_material(
            title="owner", content=f"see {{{{cite:M#{target_id}}}}} please",
            tags=DEFAULT_TAGS, source="t",
            related=[{"type": "activity", "ids": [activity_id]}],
        )
        owner_id = owner["material_id"]
        add_pin("activity", activity_id, "material", owner_id)

        result = tool_check_in(activity_id, flavor="raw")
        pinned_materials = result["anchor"]["pinned"]["materials"]
        assert f"{{{{cite:M#{target_id}}}}}" in pinned_materials[0]["content"]


class TestContextFlavorApplied:
    """flavorがanchor.pinned以外の枠（context.latest_log）にも届くことの回帰テスト。

    _apply_flavor_to_check_in_resultはtier形の全セクションを回るよう書き直した
    ため、pinned以外の枠（context/catalog）で1箇所だけ実地確認する。
    """

    def test_check_in_expands_citation_in_context_latest_log(self, temp_db, activity_id):
        topic = add_topic(title="T", description="d", tags=DEFAULT_TAGS)
        topic_id = topic["topic_id"]
        add_relation("activity", activity_id, [{"type": "topic", "ids": [topic_id]}])
        target = add_material(
            title="target", content="body", tags=DEFAULT_TAGS, source="t",
        )
        target_id = target["material_id"]
        add_log(topic_id, content=f"議事メモ: see {{{{cite:M#{target_id}}}}} for context")

        result = tool_check_in(activity_id)  # flavor既定=internal
        latest_log = result["context"]["latest_log"]
        assert f"(M#{target_id})" in latest_log["content"]


class TestBudgetAppliedToRealCheckIn:
    def test_pin_within_hard_max_is_delivered_whole_outside_budget(self, temp_db, activity_id):
        """pinは全体予算（10,000字）に数えず、実用上限の内側なら全文で出す。"""
        index_content = "idx " * 100  # 400字、インデックス相当の小さいpin
        mid_content = "m" * 15_000
        index_mat = add_material(
            title="index", content=index_content, tags=DEFAULT_TAGS, source="t",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        mid_mat = add_material(
            title="mid", content=mid_content, tags=DEFAULT_TAGS, source="t",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        add_pin("activity", activity_id, "material", index_mat)
        add_pin("activity", activity_id, "material", mid_mat)

        result = tool_check_in(activity_id)

        pinned_materials = {m["id_raw"]: m for m in result["anchor"]["pinned"]["materials"]}
        assert pinned_materials[index_mat]["content"] == index_content
        assert pinned_materials[mid_mat]["content"] == mid_content
        assert "content_truncated" not in pinned_materials[mid_mat]

    def test_large_pin_is_cut_only_down_to_hard_max(self, temp_db, activity_id):
        """43,000字のpinを合成データで再現する（本番DBの複製の代わり）。
        応答全体が実用上限（32,000字）を超えるときだけ、大きいpinの先頭を残して
        切る。小さいpin（インデックス相当）は丸ごと残り、続きへのポインタで元の
        本文を取り直せる。
        """
        index_content = "idx " * 100
        big_content = "x" * 43_000
        index_mat = add_material(
            title="index", content=index_content, tags=DEFAULT_TAGS, source="t",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        big_mat = add_material(
            title="legacy", content=big_content, tags=DEFAULT_TAGS, source="t",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        add_pin("activity", activity_id, "material", index_mat)
        add_pin("activity", activity_id, "material", big_mat)

        result = tool_check_in(activity_id)

        assert "truncated" in result
        pinned_cut = [c for c in result["truncated"]["cuts"] if c["section"] == "anchor.pinned"]
        assert pinned_cut and pinned_cut[0]["hard_max"] is True

        pinned_materials = {m["id_raw"]: m for m in result["anchor"]["pinned"]["materials"]}
        index_item = pinned_materials[index_mat]
        big_item = pinned_materials[big_mat]

        # 小さい方(インデックス相当)は丸ごと残る
        assert index_item["content"] == index_content
        assert "content_truncated" not in index_item

        # 大きい方は先頭を残して切られ、ポインタが付く。旧来の3,000字枠より
        # ずっと多く残る（実用上限に収まる分だけ切る）
        assert big_item.get("content_truncated") is True
        assert big_item["content"] == big_content[: len(big_item["content"])]
        assert 20_000 < len(big_item["content"]) < len(big_content)
        assert big_item["next"] == [{"tool": "get_material", "args": {"material_id": big_mat}}]

        # ポインタを実際に辿ると元の本文（43,000字）が取れる
        refetched = tool_get_material(big_mat)
        assert refetched["content"] == big_content

    def test_falsification_without_second_material_no_truncation_needed(self, temp_db, activity_id):
        """比較対照: pinが無ければtruncatedは付かない（上のテストがpin由来の
        超過を検出していることの裏取り）。"""
        result = tool_check_in(activity_id)
        assert "truncated" not in result

    def test_raw_flavor_still_applies_budget(self, temp_db, activity_id):
        big_content = "x" * 43_000
        big_mat = add_material(
            title="legacy", content=big_content, tags=DEFAULT_TAGS, source="t",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        add_pin("activity", activity_id, "material", big_mat)

        result = tool_check_in(activity_id, flavor="raw")
        assert "truncated" in result
        item = result["anchor"]["pinned"]["materials"][0]
        assert len(item["content"]) < len(big_content)


class TestFlavorAppliedBeforeBudget:
    def test_budget_is_measured_on_flavor_expanded_size(self, temp_db, activity_id):
        """生のままなら予算内だが、citation展開後は予算を超える最新ログを作る。
        flavorを先に当ててから予算を測る順序なら、internalではtruncatedが付き
        before/afterも展開後の字数で数えられる。rawでは付かない。
        （pinは全体予算に数えないので、予算に数える枠のcontext.latest_logで見る）
        """
        title = "long-target-title-for-expansion-xxxxxx"
        target = add_material(
            title=title, content="body", tags=DEFAULT_TAGS, source="t",
            related=[{"type": "activity", "ids": [activity_id]}],
        )["material_id"]
        cite = f"{{{{cite:M#{target}}}}}"
        # 1件あたり生で約12字、展開後は約46字。予算は定数から導出し、
        # 生は予算の約4割・展開後は約1.5倍になる件数にする
        count = CHECKIN_BUDGET_CHARS // 30
        raw_content_len = len(cite) * count
        assert raw_content_len < CHECKIN_BUDGET_CHARS * 0.5
        topic_id = add_topic(title="T", description="d", tags=DEFAULT_TAGS)["topic_id"]
        add_relation("activity", activity_id, [{"type": "topic", "ids": [topic_id]}])
        add_log(topic_id, content=cite * count)

        raw = tool_check_in(activity_id, flavor="raw")
        assert "truncated" not in raw  # 前提: 展開前は予算内

        result = tool_check_in(activity_id)  # flavor既定=internal
        assert "truncated" in result
        t = result["truncated"]
        assert t["budget"] == CHECKIN_BUDGET_CHARS
        # beforeは生の長さではなくflavor展開後の字数で数えられている
        assert t["before"] > raw_content_len
        assert t["before"] >= count * len(title)
        assert t["before"] > t["budget"]
        assert t["after"] <= t["budget"]
        assert t["over_budget"] is False


class TestAddActivityFinalization:
    def test_check_in_result_gets_flavor_and_budget_applied(self, temp_db):
        target = add_material(
            title="target", content="body", tags=DEFAULT_TAGS, source="t",
        )
        target_id = target["material_id"]
        owner = add_material(
            title="owner", content=f"see {{{{cite:M#{target_id}}}}}",
            tags=DEFAULT_TAGS, source="t",
        )
        owner_id = owner["material_id"]

        result = tool_add_activity(
            title="New Activity One", description="d", tags=DEFAULT_TAGS,
            pins=[{"type": "material", "ref": owner_id}],
        )
        check_in_result = result["check_in_result"]
        # 旧実装ではpinnedにflavorが未適用のまま返っていた
        pinned_materials = check_in_result["anchor"]["pinned"]["materials"]
        assert f"(M#{target_id})" in pinned_materials[0]["content"]

    def test_check_in_result_gets_budget_applied_when_pin_is_huge(self, temp_db):
        big_content = "x" * 43_000
        big_mat = add_material(
            title="legacy", content=big_content, tags=DEFAULT_TAGS, source="t",
        )["material_id"]

        result = tool_add_activity(
            title="New Activity Legacy Pin", description="d", tags=DEFAULT_TAGS,
            pins=[{"type": "material", "ref": big_mat}],
        )
        check_in_result = result["check_in_result"]
        assert "truncated" in check_in_result
        item = check_in_result["anchor"]["pinned"]["materials"][0]
        assert len(item["content"]) < len(big_content)

    def test_whole_add_activity_response_stays_within_hard_max(self, temp_db):
        """外側のキー（activity_id等）を含めた応答全体が、宛先候補の分を空けた
        ハード上限に収まる。"""
        mats = [
            add_material(title=f"big{i}", content="x" * 40_000, tags=DEFAULT_TAGS, source="t")["material_id"]
            for i in range(3)
        ]
        result = tool_add_activity(
            title="New Activity Big Pins", description="d", tags=DEFAULT_TAGS,
            pins=[{"type": "material", "ref": m} for m in mats],
        )
        limit = TIER_FORM_BUDGET_POLICY.hard_max_chars - TIER_FORM_BUDGET_POLICY.reserve_chars
        assert "truncated" in result["check_in_result"]
        assert measure_chars(result) <= limit

    def test_falsification_check_in_false_skips_finalization(self, temp_db):
        """check_in=Falseの経路はcheck_in_result自体を持たない
        （finalizeが余計な副作用を持ち込んでいないことの確認）。"""
        result = tool_add_activity(
            title="No Checkin Activity", description="d", tags=DEFAULT_TAGS, check_in=False,
        )
        assert "check_in_result" not in result


class TestFinalizeFailureIsRolledBack:
    """check_inツール・add_activity(check_in=True)の最終化（flavor・全体予算）で例外が
    出たら、statusの遷移を戻してエラーを返す。"""

    def _status(self, activity_id: int) -> str:
        from src.db import get_connection

        conn = get_connection()
        try:
            return conn.execute("SELECT status FROM activities WHERE id = ?", (activity_id,)).fetchone()["status"]
        finally:
            conn.close()

    def _boom(self, monkeypatch):
        import src.main as main_module

        def boom(result, flavor):
            raise RuntimeError("boom")

        monkeypatch.setattr(main_module, "_apply_flavor_to_check_in_result", boom)

    def test_check_in_tool(self, temp_db, activity_id, monkeypatch):
        before = self._status(activity_id)
        assert before != "in_progress"
        self._boom(monkeypatch)

        result = tool_check_in(activity_id)

        assert result["error"]["code"] == "DATABASE_ERROR"
        assert self._status(activity_id) == before

    def test_add_activity_tool(self, temp_db, monkeypatch):
        self._boom(monkeypatch)

        result = tool_add_activity(title="Finalize Fails", description="d", tags=DEFAULT_TAGS)

        assert result["check_in_result"]["error"]["code"] == "DATABASE_ERROR"
        assert self._status(result["activity_id"]) != "in_progress"

    def test_falsification_check_in_tool_succeeds_without_failure(self, temp_db, activity_id):
        result = tool_check_in(activity_id)
        assert "error" not in result
        assert self._status(activity_id) == "in_progress"
