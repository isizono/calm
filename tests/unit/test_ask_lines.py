"""問いの型ごとの「聞く・聞かない」の線（src/services/ask_lines.py）を検証する。"""
import json

import pytest

import src.main as main_module
import src.services.ask_service as ak
from src.db import get_connection
from src.services import ask_lines
from src.services.activity_service import add_activity
from src.services.decision_service import add_decisions
from src.services.topic_service import add_topic

TAGS = ["domain:test"]
CHOICES = ["する", "しない"]


@pytest.fixture(autouse=True)
def _db(temp_db):
    yield


def _activity(title="[作業] x") -> int:
    return add_activity(title, "desc", tags=["domain:test", "intent:investigate"], check_in=False)["activity_id"]


def _ask(question, ask_type="merge", *, act=None, risks=None, recommended="する", choices=CHOICES, **kw):
    return ak.add_ask(
        question, [act or _activity()], TAGS, ask_type=ask_type, risks=risks,
        recommended=recommended, choices=choices, **kw,
    )


def _row(ask_id):
    conn = get_connection()
    try:
        return dict(conn.execute("SELECT * FROM asks WHERE id = ?", (ask_id,)).fetchone())
    finally:
        conn.close()


def _run(sql, params=()):
    conn = get_connection()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _board(ask_id, answer):
    """受け箱（askボード）で人が答える。"""
    return ak.answer_ask(ask_id, answer, session_id="dashboard", decided_by="human")


def _train(answers, ask_type="merge"):
    ids = []
    for i, answer in enumerate(answers):
        ask_id = _ask(f"{ask_type}の問い{i}と{answer}", ask_type)["id"]
        _board(ask_id, answer)
        # 同じ秒に答えた分の順を、答えた順に固定する
        _run("UPDATE asks SET signal_at = datetime('now', ?) WHERE id = ? AND answer_signal IS NOT NULL",
             (f"-{len(answers) - i} minutes", ask_id))
        ids.append(ask_id)
    return ids


OPENING = ["する", "する", "する", "おすすめで", "任せる"]


def _decide(**item):
    topic = add_topic(title="t", description="d", tags=TAGS)["topic_id"]
    return add_decisions([{"topic_id": topic, "decision": "決めた", "reason": "r", "title": "決めた", **item}])


# --- 型と危なさの指定 ---


def test_tool_refuses_an_ask_without_type_and_lists_the_nine():
    result = main_module.add_ask("q?", tags=TAGS, blocks=[_activity()])
    message = result["error"]["message"]
    assert len(ask_lines.ASK_TYPES) == 9 and all(code in message for code in ask_lines.ASK_TYPES)


def test_unknown_type_and_unknown_risk_are_refused():
    assert "error" in _ask("q", "color")
    assert "error" in _ask("q", risks=["dangerous"])
    assert "error" in _ask("q", risks=[1])


def test_meta_ask_needs_no_type_and_takes_none():
    assert "id" in main_module.add_ask("m?", tags=TAGS, kind="meta")
    assert "error" in main_module.add_ask("m2?", tags=TAGS, kind="meta", ask_type="merge")


def test_automatic_ask_without_type_goes_to_the_inbox_and_is_not_learned():
    result = ak.add_ask("自動で積んだ問い", [_activity()], TAGS, choices=CHOICES, recommended="する")
    assert "ask_line" not in result
    _board(result["id"], "おすすめで")
    row = _row(result["id"])
    assert row["ask_type"] is None and row["answer_signal"] is None


# --- 答え方を残す ---


@pytest.mark.parametrize("answer, signal", [
    ("する", "as_recommended"),
    ("しない", "overrode"),
    ("おすすめで", "entrusted"),
    ("任せる", "entrusted"),
    ("なんでもいいよ", "entrusted"),
    ("おすすめどおりで", "as_recommended"),
    ("聞かなくていい", "needless"),
    ("そんなの聞くことじゃないでしょ", "needless"),
    ("何その質問は", "needless"),
    # 条件の付いた返事・読み取れない返事は数えない
    ("任せるけど、金曜までに", None),
    ("任せられない", None),
    ("任せたくない", None),
    ("何でもいいわけじゃない", None),
    ("おすすめでない方", None),
    ("おすすめでしょうか", None),
    ("聞く前に昼ごはん", None),
    ("勝手にやってほしくない", None),
    ("もう少し考える", None),
])
def test_board_answer_leaves_one_signal(answer, signal):
    ask_id = _ask("この変更をマージする？")["id"]
    _board(ask_id, answer)
    assert _row(ask_id)["answer_signal"] == signal


def test_answer_copied_by_claude_counts_only_after_a_human_is_named():
    ask_id = _ask("マージする？")["id"]
    ak.answer_ask(ask_id, "おすすめで", session_id="s")
    assert _row(ask_id)["answer_signal"] is None
    _decide(answers_asks=[ask_id], ask={"decided_by": "human"})
    assert _row(ask_id)["answer_signal"] == "entrusted"


def test_decision_records_the_signal_from_choice_or_from_human_words():
    chosen, words, claude = (_ask(q)["id"] for q in ("一つ目？", "二つ目？", "三つ目？"))
    _decide(answers_asks=[chosen], ask={"decided_by": "human", "chosen": "しない"})
    _decide(answers_asks=[words], ask={"decided_by": "claude", "chosen": "する", "answer": "任せるよ"})
    _decide(answers_asks=[claude], title="任せる", ask={"decided_by": "claude", "chosen": "する"})
    assert _row(chosen)["answer_signal"] == "overrode"
    assert _row(words)["answer_signal"] == "entrusted" and _row(words)["answer_body"] == "任せるよ"
    assert _row(claude)["answer_signal"] is None


def test_decision_title_is_not_read_as_human_words():
    ask_id = _ask("マージする？")["id"]
    _decide(answers_asks=[ask_id], title="任せる", ask={"decided_by": "human"})
    row = _row(ask_id)
    assert row["answer_body"].startswith(ask_lines.ANSWER_RECORDED_PREFIXES)
    assert row["answer_signal"] is None


def test_resolve_with_an_existing_decision_records_the_signal():
    ask_id = _ask("マージする？")["id"]
    decision = _decide()["created"][0]["decision_id"]
    ak.settle_with_decision(ask_id, decision, answer_body="しない", decided_by="human")
    assert _row(ask_id)["answer_signal"] == "overrode"


def test_free_text_difference_is_not_an_override():
    ask_id = _ask("どう呼ぶ？", "naming", choices=None, recommended="台帳")["id"]
    _board(ask_id, "台帳がいいかな")
    assert _row(ask_id)["answer_signal"] is None


@pytest.mark.parametrize("reason, session, signal", [
    ("本人が先にマージした", "s", "already_done"),
    ("ユーザーがもう済ませていた", "s", "already_done"),
    ("もうやった", "dashboard", "already_done"),
    ("もうやった", "s", None),
    ("本人がマージしたいと言ったので出し直す", "s", None),
    ("前提が変わった", "s", None),
])
def test_withdrawal_counts_only_when_the_human_already_did_it(reason, session, signal):
    ask_id = _ask("マージする？")["id"]
    ak.withdraw_ask(ask_id, reason, session_id=session, obsolete=session == "s")
    assert _row(ask_id)["answer_signal"] == signal
    ak.reopen_ask(ask_id)
    assert _row(ask_id)["answer_signal"] is None


def test_inline_judgment_is_not_counted():
    _decide(ask={"decided_by": "human", "question": "q", "choices": CHOICES, "recommended": "する", "chosen": "する"})
    assert ak.get_asks(status=None, include_stats=True)["stats"]["by_type"] == {}


# --- 線 ---


def test_type_in_the_line_is_settled_with_the_recommendation_without_waiting():
    _train(OPENING)
    act = _activity()
    result = _ask("小さな直しをマージする？", act=act, risks=[])
    assert result["status"] == "answered" and result["answer"] == "する"
    assert result["ask_line"]["ask_human"] is False and "answers_asks" in result["next_step"]
    assert "notify_path" not in result and result["goal_conditions"] == []
    row = _row(result["id"])
    assert (row["decided_by"], row["chosen"], row["settled_by_line"], row["notify_wanted"]) == ("claude", "する", 1, 0)
    # 聞かずに決めた分は、自分で自分の線を伸ばさない
    assert row["answer_signal"] is None
    assert ak.get_asks(blocking_activity_id=act)["asks"] == []
    decided = _decide(answers_asks=[result["id"]])["created"][0]
    assert decided["answered_asks"] and _row(result["id"])["status"] == "promoted"


@pytest.mark.parametrize("answers", [
    OPENING[1:],  # 5件に足りない
    ["する", "する", "する", "する", "任せる"],  # 任せた分が1件
    ["しない", "する", "する", "任せる", "任せる"],  # 直近5件に覆しがある
])
def test_line_stays_closed_until_the_answers_line_up(answers):
    _train(answers)
    result = _ask("マージする？", risks=[])
    assert "status" not in result and result["ask_line"]["ask_human"] is True


def test_old_override_outside_the_last_five_does_not_matter():
    _train(["しない", *OPENING])
    assert _ask("マージする？", risks=[])["status"] == "answered"


def test_line_closes_when_the_newest_answer_is_old():
    _train(OPENING)
    _run("UPDATE asks SET signal_at = datetime('now', '-61 days')")
    assert _ask("マージする？", risks=[])["ask_line"]["ask_human"] is True


@pytest.mark.parametrize("ask_type", ["design_core", "taste", "outside", "fact"])
def test_some_types_are_always_asked(ask_type):
    _train(["任せる"] * 5, ask_type)
    result = _ask("どうする？", ask_type, risks=[])
    assert result["ask_line"]["ask_human"] is True and _row(result["id"])["status"] == "open"
    if ask_type == "fact":
        assert "自分で調べる" in result["ask_line"]["why"]


@pytest.mark.parametrize("kwargs", [
    {"risks": ["irreversible"]}, {"risks": ["external"]}, {"risks": ["cost"]},
    {"risks": None},
    {"risks": [], "recommended": None},
])
def test_each_ask_must_be_safe_even_inside_the_line(kwargs):
    _train(OPENING)
    result = _ask("マージする？", **kwargs)
    assert result["ask_line"]["ask_human"] is True and _row(result["id"])["status"] == "open"


def test_question_already_waiting_for_a_human_is_not_settled():
    first = _ask("前から待っている問い？")
    _train(OPENING)
    again = _ask("前から待っている問い？", risks=[])
    assert again["id"] == first["id"] and again["ask_line"]["ask_human"] is True
    assert _row(first["id"])["status"] == "open"


def test_existing_human_wait_is_not_settled():
    from src.services.goal_service import set_goal

    _train(OPENING)
    act = _activity()
    goal = set_goal(act, {"new": {"handle": "g", "statement": "s", "conditions": [{"statement": "公開してよいか？", "actor": "human"}]}})
    assert "error" not in goal
    result = _ask("公開してよいか？", "proceed", act=act, risks=[])
    assert _row(result["id"])["status"] == "open"
    same_text = _ask("別の作業で同じ文？", act=act, risks=[])
    assert same_text["status"] == "answered"
    act2 = _activity("[作業] y")
    set_goal(act2, {"new": {"handle": "g2", "statement": "s", "conditions": [{"statement": "これをマージする？", "actor": "human"}]}})
    waiting = _ask("これをマージする？", act=act2, risks=[])
    assert waiting["ask_line"]["ask_human"] is True and waiting["goal_conditions"]


def test_same_question_answered_differently_before_goes_to_the_human():
    asked = _ask("毎週の掃除をする？", "cleanup")["id"]
    _board(asked, "しない")
    _train(OPENING, "cleanup")
    assert _ask("毎週の掃除をする？", "cleanup", risks=[])["ask_line"]["ask_human"] is True


# --- 戻し方 ---


def _settled_and_recorded(question="マージする？"):
    ask_id = _ask(question, risks=[])["id"]
    return ask_id, _decide(answers_asks=[ask_id])["created"][0]["decision_id"]


def test_human_correction_puts_the_type_back_to_asking():
    _train(OPENING)
    ask_id, decision = _settled_and_recorded()
    # Claudeが自分で決め直しただけでは戻さない。その先を人が直したときに戻す
    middle = _decide(supersedes=[decision])["created"][0]
    assert "asking_again" not in middle and _row(ask_id)["answer_signal"] is None
    fixed = _decide(supersedes=[middle["decision_id"]],
                    ask={"decided_by": "human", "question": "これでよいか", "chosen": "しない"})["created"][0]
    assert fixed["asking_again"] == ["merge"]
    assert _row(ask_id)["answer_signal"] == "overrode"
    assert _ask("次もマージする？", risks=[])["ask_line"]["ask_human"] is True


def test_correction_before_the_decision_is_written():
    _train(OPENING)
    ask_id = _ask("マージする？", risks=[])["id"]
    created = _decide(answers_asks=[ask_id], ask={"decided_by": "human", "chosen": "しない"})["created"][0]
    assert created["asking_again"] == ["merge"]


def test_settled_ask_must_be_recorded_not_dismissed():
    _train(OPENING)
    ask_id = _ask("マージする？", risks=[])["id"]
    assert "answers_asks" in ak.triage_ask(ask_id, "dismiss", dismiss_reason="x")["error"]["message"]
    assert ak.triage_ask(ask_id, "dismiss", dismiss_reason="x", session_id="dashboard")["status"] == "dismissed"


# --- 見せる ---


def test_telling_the_type_to_ask_again_puts_it_back_to_asking():
    _train(OPENING)
    assert _ask("マージする？", risks=[])["status"] == "answered"
    result = _decide(ask={
        "decided_by": "human", "ask_again": "merge", "question": "マージは次から聞く？",
        "answer": "次からは聞いて",
    })
    created = result["created"][0]
    assert created["asking_again"] == ["merge"]
    row = _row(created["judged_asks"][0]["ask_id"])
    assert row["ask_type"] == "merge" and row["answer_signal"] == "overrode"
    assert _ask("次の直しをマージする？", risks=[])["ask_line"]["ask_human"] is True


def test_ask_again_can_reuse_the_question_of_the_ask_just_settled():
    _train(OPENING)
    assert _ask("マージする？", risks=[])["status"] == "answered"
    result = _decide(ask={"decided_by": "human", "ask_again": "merge", "question": "マージする？"})
    assert result["errors"] == []
    assert _ask("次の直しをマージする？", risks=[])["ask_line"]["ask_human"] is True


@pytest.mark.parametrize("words", ["今回は任せる。次からは聞いて", "任せる、次は聞いて"])
def test_a_reply_asking_to_be_asked_next_time_is_not_entrusting(words):
    assert ask_lines.read_words(words) is None


def test_type_asked_again_reopens_after_five_newer_answers():
    _train(OPENING)
    _decide(ask={"decided_by": "human", "ask_again": "merge", "question": "q"})
    # 「次からは聞いて」より後の答えだけで直近5件が埋まるまで戻らない
    _run("UPDATE asks SET signal_at = datetime('now', '-2 hours') WHERE answer_signal IS NOT NULL "
         "AND answer_signal != 'overrode'")
    _run("UPDATE asks SET signal_at = datetime('now', '-1 hour') WHERE answer_signal = 'overrode'")
    _train(["する", "する", "任せる", "任せる"])
    assert _ask("まだ聞く？", risks=[])["ask_line"]["ask_human"] is True
    last = _ask("五つ目？")["id"]
    _board(last, "任せる")
    assert _ask("もう聞かない？", risks=[])["status"] == "answered"


@pytest.mark.parametrize("ask", [
    {"decided_by": "claude", "ask_again": "merge", "question": "q"},
    {"decided_by": "human", "ask_again": "design_core", "question": "q"},
    {"decided_by": "human", "ask_again": ["merge"], "question": "q"},
    {"decided_by": "human", "ask_again": "merge"},
])
def test_ask_again_refuses_what_it_cannot_record(ask):
    result = _decide(ask=ask)
    assert result["created"] == [] and result["errors"]


def test_ask_again_is_not_taken_on_an_item_that_closes_an_ask():
    ask_id = _ask("マージする？")["id"]
    result = _decide(answers_asks=[ask_id], ask={"decided_by": "human", "ask_again": "merge"})
    assert result["created"] == [] and "ask_again" in result["errors"][0]["error"]["message"]
    assert _row(ask_id)["status"] == "open"


def test_stats_count_signals_by_type():
    _train(OPENING)
    _settled_and_recorded()
    stats = ak.get_asks(status=None, include_stats=True)["stats"]["by_type"]["merge"]
    assert stats["asks"] == 6 and stats["settled_without_asking"] == 1 and stats["ask_human"] is False
    assert stats["signals"] == {
        "entrusted": 2, "as_recommended": 3, "already_done": 0, "needless": 0, "overrode": 0,
    }


def test_get_asks_shows_risks_as_a_list_and_the_settled_mark_only_when_set():
    normal = _ask("一つ目？", risks=["cost"])["id"]
    _train(OPENING)
    settled = _ask("二つ目？", risks=[])["id"]
    asks = {a["id_raw"]: a for a in ak.get_asks(status=None, ids=[normal, settled])["asks"]}
    assert asks[normal]["risks"] == ["cost"] and "settled_by_line" not in asks[normal]
    assert asks[settled]["settled_by_line"] == 1


def test_find_answers_previews_the_line():
    assert main_module.find_answers("マージする？", ask_type="merge")["ask_line"]["ask_human"] is True
    _train(OPENING)
    assert main_module.find_answers("マージする？", ask_type="merge")["ask_line"]["ask_human"] is False
    assert "ask_line" not in main_module.find_answers("マージする？")
    assert "error" in main_module.find_answers("マージする？", ask_type="nope")
    assert json.dumps(ask_lines.RISKS)


# --- 聞くべき問いを取りこぼさない ---


@pytest.mark.parametrize("refusal", ["やめて", "だめ", "Bで", "違うやり方にしたい", "壊れているので、直すまでは入れたくない。先に原因を調べて報告してほしい。急がない"])
def test_free_text_refusal_keeps_the_type_asking(refusal):
    _train(OPENING)
    ask_id = _ask("断る問い？")["id"]
    _board(ask_id, refusal)
    assert _ask("次もマージする？", risks=[])["ask_line"]["ask_human"] is True
    # 見送りで閉じても、断られた返事は残る
    ak.triage_ask(ask_id, "dismiss", dismiss_reason="断られた")
    assert _ask("その次もマージする？", risks=[])["ask_line"]["ask_human"] is True


def test_unread_reply_stops_blocking_once_claude_records_the_choice():
    _train(OPENING)
    ask_id = _ask("読み取れない返事の問い？")["id"]
    _board(ask_id, "いいよ")
    assert _ask("一つ目？", risks=[])["ask_line"]["ask_human"] is True
    _decide(answers_asks=[ask_id], ask={"decided_by": "human", "chosen": "する"})
    assert _row(ask_id)["answer_signal"] == "as_recommended"
    assert _ask("二つ目？", risks=[])["status"] == "answered"


def test_choice_text_is_not_read_as_human_words():
    choices = ["Claudeに任せる", "人がやる"]
    ask_id = _ask("誰がやる？", choices=choices, recommended=choices[0])["id"]
    _board(ask_id, choices[0])
    assert _row(ask_id)["answer_signal"] == "as_recommended"


@pytest.mark.parametrize("words, signal", [
    ("デザイナーに任せる", None), ("田中さんにお任せします", None),
    ("そっちに任せる", "entrusted"), ("Claudeにお任せします", "entrusted"), ("お任せします", "entrusted"),
    ("おまかせで", "entrusted"),
])
def test_leaving_it_to_someone_else_is_not_entrusting(words, signal):
    ask_id = _ask("マージする？")["id"]
    _board(ask_id, words)
    assert _row(ask_id)["answer_signal"] == signal


@pytest.mark.parametrize("words, signal", [
    ("up to you", "entrusted"), ("It's up to you.", "entrusted"), ("your call, thanks!", "entrusted"),
    ("You decide", "entrusted"), ("I’ll leave it to you", "entrusted"), ("either is fine", "entrusted"),
    ("Sure, go with your recommendation", "entrusted"), ("I don't mind either way", "entrusted"),
    ("whatever you think is best", "entrusted"),
    ("as you recommended", "as_recommended"), ("OK, the recommended one", "entrusted"),
    ("no need to ask", "needless"), ("No need to ask me about this, just do it.", "needless"),
    ("you didn't need to ask", "needless"), ("don't ask me about this", "needless"), ("up to you. stop asking", "needless"),
    # 条件・打ち消し・ほかの人・ほかの語が混じる返事は読まない
    ("up to you, but not today", None), ("your call unless it breaks CI", None), ("leave it to Bob", None),
    ("up to you and Bob", None), ("don't ask me yet", None), ("don't ask me", None), ("don't ask", None), ("don't ask Bob", None),
    ("don't go with your recommendation", None), ("not your call", None), ("is it up to you?", None), ("up to you?", None),
    ("you decide what to order, I'll decide the merge", None), ("ok", None), ("just do it", None),
    ("whatever", None),
])
def test_english_reply_is_read_only_when_nothing_else_is_said(words, signal):
    assert ask_lines.read_words(words) == signal


def test_the_recommended_text_echoed_back_is_not_read_as_human_words():
    ask_id = _ask("どうする？", choices=None, recommended="Merge it without asking")["id"]
    _board(ask_id, "Merge it without asking")
    assert _row(ask_id)["answer_signal"] is None


def test_english_entrusting_opens_the_line():
    _train(["する", "する", "する", "up to you", "no need to ask"])
    assert _ask("英語で任せた後の問い？", risks=[])["status"] == "answered"


def test_override_survives_a_wrong_transcription():
    ask_id = _ask("マージする？")["id"]
    _board(ask_id, "しない")
    _decide(answers_asks=[ask_id], ask={"decided_by": "human", "chosen": "する"})
    assert _row(ask_id)["answer_signal"] == "overrode"


def test_correction_linked_afterwards_puts_the_type_back_to_asking():
    from src.services.relation_service import add_relation

    _train(OPENING)
    ask_id, decision = _settled_and_recorded()
    targets = [{"type": "decision", "ids": [decision]}]
    by_claude = _decide()["created"][0]["decision_id"]
    assert add_relation("decision", by_claude, targets, "supersedes")["added"] == 1
    assert _row(ask_id)["answer_signal"] is None
    by_human = _decide(ask={"decided_by": "human", "question": "これでよいか", "chosen": "しない"})["created"][0]["decision_id"]
    assert add_relation("decision", by_human, targets, "supersedes")["added"] == 1
    assert _row(ask_id)["answer_signal"] == "overrode"
    assert _ask("次もマージする？", risks=[])["ask_line"]["ask_human"] is True


def test_settled_ask_linked_to_a_human_decision_is_a_correction():
    _train(OPENING)
    ask_id = _ask("マージする？", risks=[])["id"]
    decision = _decide()["created"][0]["decision_id"]
    assert ak.settle_with_decision(ask_id, decision, decided_by="human")["status"] == "promoted"
    assert _row(ask_id)["answer_signal"] == "overrode"


def test_same_question_refused_then_dismissed_goes_to_the_human():
    asked = _ask("毎週の掃除をする？", "cleanup")["id"]
    _board(asked, "しない")
    ak.triage_ask(asked, "dismiss", dismiss_reason="断られた")
    _train(OPENING, "cleanup")
    assert _ask("毎週の掃除をする？", "cleanup", risks=[])["ask_line"]["ask_human"] is True


def test_same_question_corrected_before_goes_to_the_human_even_after_the_line_reopens():
    _train(OPENING)
    _, decision = _settled_and_recorded("同じ掃除？")
    _decide(supersedes=[decision], ask={"decided_by": "human", "question": "これでよいか", "chosen": "しない"})
    _run("UPDATE asks SET signal_at = datetime('now', '-1 day') WHERE settled_by_line = 1")
    assert _ask("別の問い？", risks=[])["status"] == "answered"
    assert _ask("同じ掃除？", risks=[])["ask_line"]["ask_human"] is True


def test_same_question_entrusted_before_is_settled():
    asked = _ask("毎週の掃除をする？", "cleanup")["id"]
    _board(asked, "任せる")
    _train(OPENING, "cleanup")
    assert _ask("毎週の掃除をする？", "cleanup", risks=[])["status"] == "answered"
