"""人に聞く前に、同じ語の問いに過去に出た判断（past_judgments）を引けるかのテスト。

find_answersとadd_askの応答に、答えの出たaskの選ばれた答え・誰が選んだか・推奨が覆されたかが
付くことを検証する。照合は語で行い、埋め込みは使わない。
"""
import pytest

from src.db import get_connection
from src.services import ask_service as ak
from src.services import decision_service as ds
from src.services import wait_evidence_service as we
from src.services.activity_service import add_activity
from src.services.topic_service import add_topic

QUESTION = "ローカルLLMはLinux機のGPUで動かすか、Mac miniで動かすか"


@pytest.fixture(autouse=True)
def _no_embedding(disable_embedding):
    """照合は語で行い、埋め込みを使わない。"""


def _activity() -> int:
    return add_activity(title="[作業] 推論環境", description="d", tags=["domain:test"], check_in=False)["activity_id"]


def _ask(question: str = QUESTION, **kw) -> int:
    return ak.add_ask(question, blocks=[_activity()], tags=["domain:test"], notify=False, **kw)["id"]


def _answered(question: str = QUESTION, answer: str = "Linux機", decided_by: str = "human", **kw) -> int:
    ask_id = _ask(question, **kw)
    assert "error" not in ak.answer_ask(ask_id, answer, decided_by=decided_by)
    return ask_id


def _find(question: str = QUESTION) -> dict:
    conn = get_connection()
    try:
        return we.find_answers(conn, question)
    finally:
        conn.close()


def test_answered_ask_with_judgment_is_listed(temp_db):
    ask_id = _answered(choices=["Linux機", "Mac mini"], recommended="Mac mini")

    result = _find("ローカルLLMをLinux機のGPUで動かす？")

    [entry] = result["past_judgments"]
    assert entry["id_raw"] == ask_id
    assert entry["answer"] == "Linux機"
    assert entry["decided_by"] == "human"
    assert entry["recommended"] == "Mac mini"
    assert entry["overrode_recommendation"] is True
    assert entry["origin"] == "inbox"
    assert set(entry["matched"]) >= {"LLM", "Linux", "GPU"}
    assert result["past_judgments_summary"] == {
        "count": 1,
        "decided_by": {"human": 1, "claude": 0, "unknown": 0},
        "with_recommendation": 1,
        "overrode_recommendation": 1,
    }
    assert result["past_judgments_hint"]


def test_inline_judgment_recorded_with_a_decision_is_listed(temp_db):
    topic_id = add_topic(title="推論環境", description="d", tags=["domain:test"])["topic_id"]
    created = ds.add_decisions([{
        "topic_id": topic_id, "title": "Linux機で動かす", "decision": "Linux機で動かす", "reason": "VRAM",
        "ask": {"question": QUESTION, "decided_by": "claude", "choices": ["Linux機", "Mac mini"],
                "recommended": "Linux機", "chosen": "Linux機"},
    }])["created"][0]

    [entry] = _find()["past_judgments"]

    assert entry["id_raw"] == created["judged_asks"][0]["ask_id"]
    assert entry["decided_by"] == "claude"
    assert entry["overrode_recommendation"] is False
    assert entry["origin"] == "inline"
    assert entry["decision_id_raw"] == created["decision_id"]


def test_free_text_answer_without_judgment_counts_as_unknown(temp_db):
    ask_id = _ask()
    conn = get_connection()
    try:
        ak.answer_ask_with_conn(conn, ask_id, "とりあえずLinux機で", decided_by=None)
        conn.commit()
    finally:
        conn.close()

    result = _find()

    [entry] = result["past_judgments"]
    assert (entry["answer"], entry["decided_by"], entry["overrode_recommendation"]) == ("とりあえずLinux機で", None, None)
    assert result["past_judgments_summary"]["decided_by"] == {"human": 0, "claude": 0, "unknown": 1}
    assert result["past_judgments_summary"]["with_recommendation"] == 0


def test_open_dismissed_and_withdrawn_asks_are_not_judgments(temp_db):
    _ask(QUESTION + "（未回答）")
    dismissed = _answered()
    assert "error" not in ak.triage_ask(dismissed, "dismiss", dismiss_reason="試しに積んだだけ")
    withdrawn = _ask(QUESTION + "（再）")
    conn = get_connection()
    try:
        ak.withdraw_ask_with_conn(conn, withdrawn, "不要になった")
        conn.commit()
    finally:
        conn.close()

    assert "past_judgments" not in _find()


def test_unrelated_question_gets_nothing(temp_db):
    _answered()

    result = _find("12月分の請求書をGmailで先方へ送ってよいか")

    assert "past_judgments" not in result
    assert "past_judgments_summary" not in result
    assert "past_judgments_hint" not in result


def test_one_shared_word_is_not_enough_for_a_longer_question(temp_db):
    _answered()

    assert "past_judgments" not in _find("GPUの請求書をGmailで先方へ送る")


def test_one_usable_word_question_matches_on_that_word(temp_db):
    _answered()

    assert _find("GPU")["past_judgments"]


def test_work_head_of_an_automatic_ask_is_ignored(temp_db):
    _answered("（推論環境｜Linux機のGPU）決めてほしいこと：ベンチマークの対象モデルを決める")

    assert "past_judgments" not in _find("Linux機のGPUで動くもの")
    assert _find("ベンチマークの対象モデル")["past_judgments"]


def test_at_most_three_are_listed_but_all_are_counted(temp_db):
    ids = [_answered(decided_by="claude" if i % 2 else "human") for i in range(5)]

    result = _find()

    assert len(result["past_judgments"]) == 3
    assert result["past_judgments"][0]["id_raw"] == ids[-1]
    assert result["past_judgments_summary"]["count"] == 5
    assert result["past_judgments_summary"]["decided_by"] == {"human": 3, "claude": 2, "unknown": 0}


def test_add_ask_response_carries_past_judgments_but_not_itself(temp_db):
    past = _answered(choices=["Linux機", "Mac mini"], recommended="Linux機")

    result = ak.add_ask(QUESTION, blocks=[_activity()], tags=["domain:test"], notify=False)

    assert [e["id_raw"] for e in result["past_judgments"]] == [past]
    assert result["past_judgments_summary"]["count"] == 1
    assert result["past_judgments_hint"]


def test_past_judgments_alone(temp_db):
    _answered()
    conn = get_connection()
    try:
        assert we.past_judgments(conn, QUESTION)["past_judgments_summary"]["count"] == 1
        assert we.past_judgments(conn, "請求書の送付") == {}
    finally:
        conn.close()
