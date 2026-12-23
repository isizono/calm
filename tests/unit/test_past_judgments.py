"""人に聞く前に、同じ語の問いに過去に出た判断（past_judgments）を引けるかのテスト。

find_answersとadd_askの応答に、答えの出たaskの選ばれた答え・誰が選んだか・推奨が覆されたかが
付くことを検証する。照合は語で行い、埋め込みは使わない。
"""
import pytest

from src.db import get_connection
from src.services import ask_service as ak
from src.services import decision_service as ds
from src.services import goal_service as gs
from src.services import retract_service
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
    assert entry["same_question"] is False
    assert result["past_judgments_summary"] == {
        "count": 1,
        "same_question": 0,
        "decided_by": {"human": 1, "claude": 0, "unknown": 0},
        "with_recommendation": 1,
        "overrode_recommendation": 1,
    }
    assert result["past_judgments_hint"]


def _inline(ask: dict, question: str = QUESTION) -> dict:
    topic_id = add_topic(title="推論環境", description="d", tags=["domain:test"])["topic_id"]
    return ds.add_decisions([{
        "topic_id": topic_id, "title": "Linux機で動かす", "decision": "Linux機で動かす", "reason": "VRAM",
        "ask": {"question": question, **ask},
    }])["created"][0]


def test_inline_judgment_recorded_with_a_decision_is_listed(temp_db):
    created = _inline({"decided_by": "claude", "choices": ["Linux機", "Mac mini"],
                       "recommended": "Linux機", "chosen": "Linux機"})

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


def test_same_question_is_flagged_and_listed_first(temp_db):
    other = _answered("ローカルLLMはLinux機のGPUで動かす前提でよいか")
    same = _answered(QUESTION + "  ")
    _ask("ローカルLLMはLinux機のGPUで動かすか（新規）")

    result = _find(QUESTION)

    assert [(e["id_raw"], e["same_question"]) for e in result["past_judgments"]] == [(same, True), (other, False)]
    assert result["past_judgments_summary"]["same_question"] == 1


def test_same_question_is_listed_even_without_usable_words(temp_db):
    ask_id = _answered("それでいい？")

    assert [e["id_raw"] for e in _find("それでいい？")["past_judgments"]] == [ask_id]


def test_free_text_judgment_is_not_compared_with_its_recommendation(temp_db):
    _inline({"decided_by": "claude", "recommended": "Linux機で動かす", "chosen": "Linux機で動かす。"})

    result = _find()

    assert result["past_judgments"][0]["overrode_recommendation"] is None
    assert result["past_judgments_summary"]["with_recommendation"] == 0
    assert result["past_judgments_summary"]["overrode_recommendation"] == 0


def test_ask_whose_decision_was_retracted_is_left_out(temp_db):
    created = _inline({"decided_by": "human"})
    retract_service.retract("decision", [created["decision_id"]])

    assert "past_judgments" not in _find()


def test_ask_closed_by_a_record_has_no_chooser(temp_db):
    act = _activity()

    gs.set_goal(act, {"new": {"handle": f"g{act}", "statement": "s",
                              "conditions": [{"statement": "c", "actor": "claude"}]}})
    ask_id = ak.add_ask(QUESTION, tags=["domain:test"], blocks=[act], notify=False)["id"]
    conn = get_connection()
    try:
        cond_id = conn.execute(
            "SELECT id FROM goal_conditions WHERE bound_type = 'ask' AND bound_id = ?", (ask_id,)
        ).fetchone()["id"]
    finally:
        conn.close()
    topic_id = add_topic(title="推論環境", description="d", tags=["domain:test"])["topic_id"]
    ds.add_decisions([{"topic_id": topic_id, "title": "Linux機で動かす", "decision": "Linux機で動かす",
                       "reason": "VRAM", "resolves": [cond_id]}])

    [entry] = _find()["past_judgments"]

    assert (entry["id_raw"], entry["decided_by"]) == (ask_id, None)


def test_rarer_shared_words_rank_above_newer(temp_db):
    # 「Linux」は多くの記録に出るありふれた語にする
    topic_id = add_topic(title="機械", description="d", tags=["domain:test"])["topic_id"]
    ds.add_decisions([
        {"topic_id": topic_id, "title": f"Linux{i}", "decision": f"Linuxの設定{i}", "reason": "r"}
        for i in range(10)
    ])
    ds.add_decisions([
        {"topic_id": topic_id, "title": f"Linux{i}", "decision": f"Linuxの調整{i}", "reason": "r"}
        for i in range(10, 20)
    ])
    ds.add_decisions([
        {"topic_id": topic_id, "title": f"Linux{i}", "decision": f"Linuxの確認{i}", "reason": "r"}
        for i in range(20, 25)
    ])
    rare = _answered("推論サーバーのVRAM配分をどうするか")
    common = _answered("Linux機の推論サーバーを止めるか")

    result = _find("Linux機の推論サーバーのVRAM配分")

    assert [e["id_raw"] for e in result["past_judgments"]] == [rare, common]


def test_case_variants_count_as_one_word(temp_db):
    ask_id = _answered("GPUを増設するか")

    assert [e["id_raw"] for e in _find("GPU gpu")["past_judgments"]] == [ask_id]


def test_only_the_newest_answered_asks_are_scanned(temp_db, monkeypatch):
    monkeypatch.setattr(we, "_PAST_JUDGMENTS_SCAN_MAX", 2)
    oldest = _answered()
    newer = [_answered("推論サーバーの置き場所" + s) for s in ("A案", "B案")]

    result = _find()

    assert oldest not in [e["id_raw"] for e in result.get("past_judgments", [])]
    assert newer


def test_judgments_come_back_even_when_no_record_matches(temp_db):
    """答えになる記録が1件も無い（find_answersが早く返す）ときも、過去の判断は付く。"""
    ask_id = _answered()

    result = _find()

    assert result["records"] == []
    assert [e["id_raw"] for e in result["past_judgments"]] == [ask_id]


def test_judgment_whose_decision_was_replaced_is_marked_and_listed_last(temp_db):
    old = _inline({"decided_by": "human", "choices": ["Linux機", "Mac mini"], "chosen": "Linux機"})
    topic_id = add_topic(title="推論環境の見直し", description="d", tags=["domain:test"])["topic_id"]
    [new] = ds.add_decisions([{
        "topic_id": topic_id, "title": "Mac miniで動かす", "decision": "Mac miniで動かす", "reason": "常時起動",
        "supersedes": [old["decision_id"]],
    }])["created"]
    live_id = _answered("ローカルLLMのGPUはLinux機のものを使うか", "使う")

    entries = _find()["past_judgments"]

    assert [e["id_raw"] for e in entries] == [live_id, old["judged_asks"][0]["ask_id"]]
    assert "superseded_by" not in entries[0]
    assert entries[1]["superseded_by"] == {"id": new["decision_id"], "title": "Mac miniで動かす"}


def test_question_with_only_two_character_words_finds_the_past_judgment(temp_db):
    ask_id = _answered("課金の上限は毎月でよいか", "毎月でよい")

    entries = _find("上限と課金の扱いは")["past_judgments"]

    assert [e["id_raw"] for e in entries] == [ask_id]

