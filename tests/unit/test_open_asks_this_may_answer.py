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
    assert result["open_asks_this_may_answer_hint"]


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


def test_asks_closed_by_answers_asks_in_the_same_write_are_not_listed(temp_db):
    activity_id, topic_id = _setup()
    ask_id = _ask(activity_id, "決めてほしいこと：12月分の請求書をGmailで先方へ送ってよいか")

    result = _decide(topic_id, "12月分の請求書は今月Gmailで先方へ送る", answers_asks=[ask_id])

    assert result["created"][0]["answered_asks"] == [ask_id]
    assert "open_asks_this_may_answer" not in result


def test_one_shared_word_or_the_work_header_is_not_enough(temp_db):
    """語が1つしか重ならない問いや、自動askの頭の作業名だけが重なる問いは出さない。"""
    activity_id, topic_id = _setup()
    _ask(activity_id, "GPUを買うか")
    _ask(activity_id, "（CALMのフック改修｜calm/fix-hooks）PRをマージしてよいか")

    result = _decide(topic_id, "CALMのフックはstderrにログを出す。ローカルLLMはLinux機のGPUで動かす")

    assert "open_asks_this_may_answer" not in result


def test_words_match_regardless_of_case(temp_db):
    activity_id, topic_id = _setup()
    ask_id = _ask(activity_id, "決めてほしいこと: Gmail Invoice を Friday に送るか")

    result = _decide(topic_id, "gmail invoice は friday に送る")

    found = result["open_asks_this_may_answer"][0]["asks"][0]
    assert found["id_raw"] == ask_id
    # 合った語は問いに書かれた表記のまま返す
    assert {"Gmail", "Invoice"} <= set(found["matched"])


def test_asks_closed_by_resolves_in_the_same_call_are_not_listed(temp_db):
    from src.services import goal_service

    activity_id, topic_id = _setup()
    goal_service.set_goal(
        activity_id,
        {"new": {"handle": "invoice-goal", "statement": "請求書を送る", "conditions": [
            {"statement": "送り方を人が決めた", "actor": "claude"},
        ]}},
    )
    added = ak.add_ask(
        "決めてほしいこと：12月分の請求書をGmailで先方へ送ってよいか",
        blocks=[activity_id], tags=["domain:test"], notify=False,
    )
    condition_ids = [c["condition_id_raw"] for c in added.get("goal_conditions", [])]
    assert condition_ids

    result = _decide(topic_id, "12月分の請求書は今月Gmailで先方へ送る", resolves=condition_ids)

    assert not result["errors"]
    assert "open_asks_this_may_answer" not in result


def test_nested_parentheses_in_the_work_header_are_skipped(temp_db):
    """作業名に括弧が入れ子で入っていても、頭書きの語だけでは合わせない。"""
    activity_id, topic_id = _setup()
    _ask(activity_id, "（CALMのフック（hook（Stop））改修｜calm/fix-hooks）PRをマージしてよいか")

    result = _decide(topic_id, "CALMのフックはhookのStopでstderrにログを出す")

    assert "open_asks_this_may_answer" not in result


@pytest.mark.parametrize(
    "line, expected",
    [
        ("（CALMのフック（hook（Stop））改修｜calm/fix-hooks）PRをマージしてよいか", "PRをマージしてよいか"),
        ("（請求書の送付｜calm・main） 送ってよいか", "送ってよいか"),
        ("頭書きの無い問い", "頭書きの無い問い"),
        ("（閉じていない頭書き", "（閉じていない頭書き"),
    ],
)
def test_work_header_is_stripped_up_to_its_matching_bracket(line, expected):
    from src.services.wait_evidence_service import _strip_work_head

    assert _strip_work_head(line) == expected
