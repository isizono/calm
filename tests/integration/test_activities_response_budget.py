"""get_activitiesへの全体予算適用の統合テスト。

check_inのtests/integration/test_checkin_response_budget.pyと同じ構造
（src.mainのツール関数を実DB経由で呼び、truncatedの有無・中身を検証する）。
"""
from src.config import ACTIVITIES_BUDGET_CHARS
from src.main import get_activities as tool_get_activities
from src.services.activity_service import ACTIVITY_DESC_MAX_LEN, add_activity
from src.services.response_budget import measure_chars
from src.services.tag_service import update_tag

DEFAULT_TAGS = ["domain:test"]


def _make_pending_activities(n: int, desc_len: int = ACTIVITY_DESC_MAX_LEN) -> None:
    for i in range(n):
        add_activity(
            title=f"Activity {i}",
            description="d" * desc_len,
            tags=DEFAULT_TAGS,
            check_in=False,
        )


class TestActivitiesBudget:
    def test_large_result_gets_truncated(self, temp_db):
        """応答全体がACTIVITIES_BUDGET_CHARSを超えるとactivitiesが後方から切られ、
        truncated（budget/before/after/cuts）が付く。total_countは母集団件数のまま。"""
        _make_pending_activities(60)

        result = tool_get_activities(status="pending", limit=60)

        assert "error" not in result
        assert "truncated" in result
        assert result["truncated"]["budget"] == ACTIVITIES_BUDGET_CHARS
        assert result["truncated"]["before"] > ACTIVITIES_BUDGET_CHARS
        assert result["truncated"]["after"] <= ACTIVITIES_BUDGET_CHARS
        assert result["truncated"]["over_budget"] is False

        cuts = result["truncated"]["cuts"]
        cut = next(c for c in cuts if c["section"] == "activities")
        assert cut["cut"] > 0
        assert cut["kept"] == len(result["activities"])
        assert cut["kept"] + cut["cut"] == 60
        assert len(cut["next"]) == 1
        assert cut["next"][0]["hint"]
        assert result["total_count"] == 60

    def test_cut_stops_at_the_budget_without_a_hard_max_pass(self, temp_db):
        """予算内に切った後、truncatedキー自体の字数でハード上限超えと判定されて
        さらに削られることがない。残したactivitiesに1件足すと予算を超える所まで残し、
        cutsにhard_maxは付かない。"""
        _make_pending_activities(60)

        result = tool_get_activities(status="pending", limit=60)

        cut = next(c for c in result["truncated"]["cuts"] if c["section"] == "activities")
        assert "hard_max" not in cut
        assert "hard_max" not in result["truncated"]
        kept = len(result["activities"])
        assert kept == cut["kept"]
        one_more = {
            "activities": result["activities"] + [self._uncut_item(kept)],
            "total_count": result["total_count"],
        }
        assert measure_chars(one_more) > ACTIVITIES_BUDGET_CHARS

    def _uncut_item(self, index: int) -> dict:
        """予算を当てる前のget_activitiesの並びで、index番目の要素を返す。"""
        from src.services import activity_service

        raw = activity_service.get_activities(None, "pending", 60, None, None)
        return raw["activities"][index]

    def test_small_result_not_truncated(self, temp_db):
        """予算未満なら従来どおりtruncatedキーは付かず、全件そのまま返る。"""
        _make_pending_activities(2)

        result = tool_get_activities(status="pending", limit=5)

        assert "error" not in result
        assert "truncated" not in result
        assert len(result["activities"]) == 2
        assert result["total_count"] == 2

    def test_archived_tags_excludes_tags_cut_from_activities(self, temp_db):
        """トリムで応答から消えたアクティビティだけが持つタグは、archived_tagsに
        残らない（応答に残っているactivitiesのタグだけを集約する）。"""
        add_activity(
            title="cut target",
            description="d",
            tags=["domain:cut-only"],
            check_in=False,
        )
        update_tag("domain:cut-only", archived=True, archived_reason="退役済み")
        _make_pending_activities(60)

        result = tool_get_activities(status="pending", limit=61)

        assert "truncated" in result
        assert "cut target" not in [a["title"] for a in result["activities"]]
        archived_tag_names = {entry["tag"] for entry in result["archived_tags"]}
        assert "domain:cut-only" not in archived_tag_names
