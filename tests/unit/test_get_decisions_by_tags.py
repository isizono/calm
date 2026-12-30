"""get_decisions の tags: topicをまたいで、タグを持つdecisionを漏れなく引く。"""
import pytest

from src.db import get_connection
from src.services.activity_service import add_activity
from src.services.decision_service import get_decisions
from src.services.retract_service import retract
from src.services.topic_service import add_topic
from tests.helpers import add_decision, assert_no_write_errors


def _decide(text: str, topic_id: int, tags: list[str] | None = None) -> int:
    result = add_decision(decision=text, reason="理由", topic_id=topic_id, tags=tags)
    assert_no_write_errors(result)
    return result["decision_id"]


def _texts(result: dict) -> list[str]:
    assert "error" not in result, result
    return [d["decision"] for d in result["decisions"]]


@pytest.fixture
def topics(temp_db):
    """billingのtopicとwebのtopic。webの1件はdecision自身にbillingが付く。"""
    billing = add_topic(title="請求", description="d", tags=["domain:billing"])["topic_id"]
    web = add_topic(title="画面", description="d", tags=["domain:web"])["topic_id"]
    _decide("税込で出す", billing)
    _decide("青にする", web)
    _decide("請求の画面は表にする", web, ["domain:billing", "ui"])
    _decide("締めは月末", billing, ["closing"])
    return {"billing": billing, "web": web}


def test_tag_matches_direct_and_topic_inherited_across_topics(topics):
    result = get_decisions(tags=["domain:billing"])
    assert _texts(result) == ["税込で出す", "請求の画面は表にする", "締めは月末"]
    assert result["total_count"] == 3
    assert result["truncated"] is False


def test_multiple_tags_are_and_over_direct_and_inherited(topics):
    assert _texts(get_decisions(tags=["domain:web", "domain:billing"])) == ["請求の画面は表にする"]
    assert _texts(get_decisions(tags=["domain:billing", "closing"])) == ["締めは月末"]


def test_tags_narrow_within_an_entity(topics):
    result = get_decisions("topic", topics["web"], tags=["domain:billing"])
    assert _texts(result) == ["請求の画面は表にする"]
    assert result["total_count"] == 1


@pytest.mark.parametrize(
    ("target", "total", "step"),
    [(None, 8, 1), ("topic", 6, 1), ("activity", 6, -1)],
    ids=["all_topics", "in_topic", "in_activity"],
)
def test_pages_cover_every_match_with_a_steady_total(topics, target, total, step):
    """start_idで最後までめくると、重なりも抜けもなく、総件数はどのページでも同じ。activityだけは新しい順"""
    for i in range(5):
        _decide(f"追加{i}", topics["web"], ["domain:billing"])
        _decide(f"無関係{i}", topics["web"])
    activity = add_activity(
        title="[作業] 画面", description="d", tags=["domain:web", "intent:discuss"],
        related=[{"type": "topic", "ids": [topics["web"]]}],
    )
    ids = {None: {}, "topic": {"entity_id": topics["web"]}, "activity": {"entity_id": activity["activity_id"]}}
    kwargs = {"entity_type": target, **ids[target]} if target else {}
    seen, start_id = [], None
    while True:
        page = get_decisions(tags=["domain:billing"], start_id=start_id, limit=3, **kwargs)
        assert page["total_count"] == total
        seen += [d["id_raw"] for d in page["decisions"]]
        if not page["truncated"]:
            break
        start_id = seen[-1] + step
    assert seen == sorted(set(seen), reverse=step < 0)
    assert len(seen) == total


def test_retracted_is_excluded_unless_requested(topics):
    assert_no_write_errors(retract("decision", [_decide("取り消す決定", topics["billing"])]))
    assert get_decisions(tags=["domain:billing"])["total_count"] == 3
    assert get_decisions(tags=["domain:billing"], include_retracted=True)["total_count"] == 4
    first_page = get_decisions(tags=["domain:billing"], include_retracted=True, limit=3)
    assert first_page["truncated"] is True
    assert get_decisions(tags=["domain:billing"], limit=3)["truncated"] is False


def test_alias_resolves_to_the_canonical_tag(topics):
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO tags (namespace, name, canonical_id) "
            "SELECT 'domain', 'invoice', id FROM tags WHERE namespace = 'domain' AND name = 'billing'"
        )
        conn.commit()
    finally:
        conn.close()
    assert get_decisions(tags=["domain:invoice"])["total_count"] == 3
    assert get_decisions(tags=["domain:invoice", "domain:billing"])["total_count"] == 3


def test_unknown_tag_matches_nothing(topics):
    result = get_decisions(tags=["domain:billing", "そんなタグは無い"])
    assert result == {"decisions": [], "total_count": 0, "truncated": False}


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({}, "VALIDATION_ERROR"),
        ({"entity_type": "topic"}, "VALIDATION_ERROR"),
        ({"entity_id": 1}, "VALIDATION_ERROR"),
        ({"entity_id": 1, "tags": ["ui"]}, "VALIDATION_ERROR"),
        ({"tags": []}, "TAGS_REQUIRED"),
    ],
    ids=["none", "type_only", "id_only", "id_and_tags", "empty_tags"],
)
def test_incomplete_target_is_an_error(topics, kwargs, code):
    assert get_decisions(**kwargs)["error"]["code"] == code
