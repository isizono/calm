"""読み取り系MCPツール（get_topics/get_logs/get_decisions/get_activities/pull_precedents）が
結果のタグから添えるtag_notesの字数の天井の統合テスト。

src.mainのツール関数を実DB経由で呼び、tag_notesがcheck_inと同じ天井に収まること、
配信済みの印に触れないこと、pull_precedentsの実測字数が応答全体と一致することを検証する。
"""
import pytest

from src.config import CHECKIN_TAG_NOTES_CAP_CHARS
from src.main import get_activities as tool_get_activities
from src.main import get_decisions as tool_get_decisions
from src.main import pull_precedents as tool_pull_precedents
from src.services import activity_service
from src.services.decision_service import add_decisions
from src.services.response_budget import measure_chars
from src.services.tag_service import _injected_tags, update_tag
from src.services.topic_service import add_topic


@pytest.fixture(autouse=True)
def _disable_embedding(disable_embedding):
    """埋め込みサーバー停止時の経路に固定する。"""


@pytest.fixture(autouse=True)
def _clear_injected_tags():
    _injected_tags.clear()
    yield
    _injected_tags.clear()


def add_decision(decision: str, reason: str, topic_id: int) -> dict:
    result = add_decisions([{"topic_id": topic_id, "decision": decision, "reason": reason}])
    assert result["errors"] == [], result
    return result["created"][0]


class TestReadPathTagNotesCeiling:
    def _tags(self, n: int) -> list[str]:
        return [f"domain:t{i}" for i in range(n)]

    def _set_notes(self, tags: list[str], size: int) -> None:
        for i, tag in enumerate(tags):
            assert "error" not in update_tag(tag, f"{i}" + "教" * (size - 1))

    def test_get_decisions_folds_tag_notes_to_the_ceiling(self, temp_db):
        """get_decisionsに添えるtag_notesは天井（check_inと同じ6,000字）に収まり、
        畳んだタグは全文の代わりにポインタになる。配信済みの印は付けない。"""
        tags = self._tags(4)
        topic_id = add_topic(title="t", description="d", tags=tags)["topic_id"]
        add_decision(decision="d", reason="r", topic_id=topic_id)
        self._set_notes(tags, 3000)

        result = tool_get_decisions("topic", topic_id)

        notes = result["tag_notes"]
        assert measure_chars(notes) <= CHECKIN_TAG_NOTES_CAP_CHARS
        assert sorted(n["tag"] for n in notes) == sorted(tags)
        full = [n for n in notes if n["notes"].endswith("教")]
        folded = [n for n in notes if not n["notes"].endswith("教")]
        assert len(full) == 1 and len(folded) == 3
        for n in folded:
            assert n["notes"].startswith(f"{n['tag']} のnotesは応答の字数の天井を超えた")
            assert "search_tags(include_notes=True)" in n["notes"]
        assert _injected_tags == {}

    def test_small_notes_are_returned_in_full(self, temp_db):
        """天井に収まるtag_notesは全文のまま返る。"""
        tags = self._tags(2)
        topic_id = add_topic(title="t", description="d", tags=tags)["topic_id"]
        add_decision(decision="d", reason="r", topic_id=topic_id)
        self._set_notes(tags, 100)

        notes = tool_get_decisions("topic", topic_id)["tag_notes"]

        assert sorted(len(n["notes"]) for n in notes) == [100, 100]

    def test_get_activities_tag_notes_stay_within_the_ceiling(self, temp_db):
        """get_activitiesは活動の字数予算を当てた後に足すtag_notesも天井に収める。"""
        tags = self._tags(4)
        activity_service.add_activity(title="a", description="d", tags=tags, check_in=False)
        self._set_notes(tags, 3000)

        result = tool_get_activities(status="pending")

        assert measure_chars(result["tag_notes"]) <= CHECKIN_TAG_NOTES_CAP_CHARS
        assert sorted(n["tag"] for n in result["tag_notes"]) == sorted(tags)

    def test_pull_precedents_measures_the_whole_response(self, temp_db):
        """pull_precedentsのbudget.response_chars.measuredは、tag_notesと
        archived_tagsを足した後の応答全体の字数と一致する。"""
        tags = self._tags(2)
        topic_id = add_topic(title="t", description="d", tags=tags)["topic_id"]
        add_decision(decision="d", reason="r", topic_id=topic_id)
        self._set_notes(tags, 1000)

        result = tool_pull_precedents("文脈", topic_ids=[topic_id])

        assert len(result["tag_notes"]) == 2
        assert result["budget"]["response_chars"]["measured"] == measure_chars(result)
