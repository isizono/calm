"""add_decisionsが、書いた決定が答えになっていそうな回答待ちのaskを添えるかのテスト。

別のセッションで答えが出たaskが開いたまま残らないよう、書いた側に気づかせる。
"""
import pytest

from src.services import ask_service as ak
from src.services.activity_service import add_activity
from src.services.decision_service import add_decisions
from src.services.topic_service import add_topic


@pytest.fixture(autouse=True)
def _no_embedding(disable_embedding):
    """照合は語で行い、埋め込みを使わない。"""


def _setup() -> tuple[int, int]:
    activity_id = add_activity(
        title="[作業] 請求書の送付", description="d", tags=["domain:test"], check_in=False
    )["activity_id"]
    topic_id = add_topic(title="請求書", description="d", tags=["domain:test"])["topic_id"]
    return activity_id, topic_id


def _ask(activity_id: int, question: str) -> int:
    return ak.add_ask(question, blocks=[activity_id], tags=["domain:test"], notify=False)["id"]


def _decide(topic_id: int, decision: str, **extra) -> dict:
    return add_decisions([{
        "topic_id": topic_id, "title": decision[:20], "decision": decision, "reason": "r", "tags": ["domain:test"], **extra,
    }])


def test_lists_an_open_ask_that_the_decision_answers(temp_db):
    activity_id, topic_id = _setup()
    ask_id = _ask(activity_id, "## 概要\n- 決めてほしいこと：12月分の請求書をGmailで先方へ送ってよいか")

    result = _decide(topic_id, "12月分の請求書は今月Gmailで先方へ送る")

    found = result["open_asks_this_may_answer"]
    assert found[0]["decision_id"] == result["created"][0]["decision_id"]
    assert found[0]["asks"][0]["id_raw"] == ask_id
    assert found[0]["asks"][0]["question"] == "12月分の請求書をGmailで先方へ送ってよいか"
    assert "resolve_ask" in result["open_asks_this_may_answer_hint"]


def test_no_hint_when_nothing_matches(temp_db):
    activity_id, topic_id = _setup()
    _ask(activity_id, "決めてほしいこと：12月分の請求書をGmailで先方へ送ってよいか")

    result = _decide(topic_id, "ローカルLLMはLinux機のGPUで動かす")

    assert "open_asks_this_may_answer" not in result
    assert "open_asks_this_may_answer_hint" not in result


def test_closed_asks_are_not_listed(temp_db):
    activity_id, topic_id = _setup()
    ask_id = _ask(activity_id, "決めてほしいこと：12月分の請求書をGmailで先方へ送ってよいか")
    ak.withdraw_ask(ask_id, reason="もう要らない")

    result = _decide(topic_id, "12月分の請求書は今月Gmailで先方へ送る")

    assert "open_asks_this_may_answer" not in result
