"""decision_service.add_decisions の受け付けの検査（未決の印）と置き換えの印（supersedes）のテスト。"""

import pytest

from src.db import get_connection
from src.services.decision_service import add_decisions
from src.services.supersede_service import get_superseded_by_batch
from src.services.topic_service import add_topic

DEFAULT_TAGS = ["domain:test"]


@pytest.fixture
def topic_id(temp_db):
    return add_topic(title="テスト", description="d", tags=DEFAULT_TAGS)["topic_id"]


def _decision_count() -> int:
    conn = get_connection()
    try:
        return conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
    finally:
        conn.close()


class TestOpenQuestionRejected:
    """「[議論中]」で始まる題・本文の decision は作られず、他の item は作られる。"""

    @pytest.mark.parametrize(
        "item_extra",
        [
            {"decision": "[議論中] キャッシュの持ち方は？"},
            {"decision": "キャッシュの持ち方", "title": "[議論中] キャッシュ方針"},
            {"decision": " \u3000[議論中] 頭に空白のある論点"},
        ],
        ids=["body", "title", "leading_space"],
    )
    def test_open_question_item_is_item_error_and_not_created(self, topic_id, item_extra):
        before = _decision_count()
        result = add_decisions(
            [
                {"topic_id": topic_id, "reason": "r", "tags": DEFAULT_TAGS, **item_extra},
                {"topic_id": topic_id, "decision": "LRUで持つ", "reason": "r", "tags": DEFAULT_TAGS},
            ]
        )

        assert [e["index"] for e in result["errors"]] == [0]
        assert result["errors"][0]["error"]["code"] == "ITEM_ERROR"
        assert len(result["created"]) == 1
        assert _decision_count() == before + 1

    def test_prefix_inside_body_is_accepted(self, topic_id):
        """印が文頭に無い（本文の途中で旧運用に触れる）decision は通常どおり作られる。"""
        result = add_decisions(
            [{"topic_id": topic_id, "decision": "旧運用の[議論中]は使わない", "reason": "r", "tags": DEFAULT_TAGS}]
        )

        assert result["errors"] == []
        assert len(result["created"]) == 1


def _superseded_by(decision_id: int) -> int | None:
    conn = get_connection()
    try:
        return get_superseded_by_batch(conn, [decision_id])[decision_id]
    finally:
        conn.close()


class TestSupersedesField:
    """items[].supersedes は作成と同じ書き込みの中で置き換えの印を張る。"""

    def test_supersedes_marks_old_decision_replaced(self, topic_id):
        old = add_decisions(
            [{"topic_id": topic_id, "decision": "FIFOで持つ", "reason": "r", "tags": DEFAULT_TAGS}]
        )["created"][0]["decision_id"]

        result = add_decisions(
            [
                {
                    "topic_id": topic_id,
                    "decision": "LRUで持つ",
                    "reason": "r",
                    "tags": DEFAULT_TAGS,
                    "supersedes": [old, old],
                }
            ]
        )

        assert result["errors"] == []
        created = result["created"][0]
        assert created["supersedes"] == [old]
        assert _superseded_by(old) == created["decision_id"]

    def test_missing_target_rolls_back_the_item(self, topic_id):
        old = add_decisions(
            [{"topic_id": topic_id, "decision": "FIFOで持つ", "reason": "r", "tags": DEFAULT_TAGS}]
        )["created"][0]["decision_id"]
        before = _decision_count()

        result = add_decisions(
            [
                {
                    "topic_id": topic_id,
                    "decision": "LRUで持つ",
                    "reason": "r",
                    "tags": DEFAULT_TAGS,
                    "supersedes": [old, 999999],
                }
            ]
        )

        assert result["created"] == []
        assert result["errors"][0]["error"]["code"] == "ITEM_ERROR"
        assert _decision_count() == before
        assert _superseded_by(old) is None

    @pytest.mark.parametrize("value", [3, ["3"], [True]], ids=["not-list", "str", "bool"])
    def test_malformed_supersedes_is_item_error(self, topic_id, value):
        result = add_decisions(
            [{"topic_id": topic_id, "decision": "LRUで持つ", "reason": "r", "tags": DEFAULT_TAGS, "supersedes": value}]
        )

        assert result["created"] == []
        assert result["errors"][0]["error"]["code"] == "ITEM_ERROR"
