"""add_askツールが、積む前に宛先と読める形を確かめること（src/services/ask_shape.py）を検証する。"""
import json

import pytest

import src.main as main_module
import src.services.ask_service as ak
from hooks import ask_notify_section
from src.ask_board.render import summarize
from src.db import get_connection
from src.services import ask_shape
from src.services.activity_service import add_activity
from src.services.ask_constants import AUTO_ASK_TAG, strip_auto_head
from src.services.decision_service import add_decisions
from src.services.goal_service import set_goal
from src.services.topic_service import add_topic

TAGS = ["domain:test"]
DECIDE = "検索結果を新しい順に並べる変更をマージしてよいか"
GOOD = {
    "question": "古い記録が上に出て見つけにくいので、並べ方を直した。テストは通っている。",
    "decide": DECIDE,
    "choices": ["マージする", "見送る"],
    "effects": ["明日から新しい順に出る", "今の並びのまま残る"],
    "recommended": "マージする",
    "reason": "戻すのも簡単だから",
    "ask_type": "merge",
    "to": "human",
}


@pytest.fixture(autouse=True)
def _db(temp_db):
    yield


def _activity(title="[作業] 検索の並び順") -> int:
    return add_activity(title, "desc", tags=["domain:test", "intent:investigate"], check_in=False)["activity_id"]


def _ask(act=None, **over):
    return main_module.add_ask(tags=TAGS, blocks=[act or _activity()], **{**GOOD, **over})


def _row(ask_id):
    conn = get_connection()
    try:
        return dict(conn.execute("SELECT * FROM asks WHERE id = ?", (ask_id,)).fetchone())
    finally:
        conn.close()


def _count():
    conn = get_connection()
    try:
        return conn.execute("SELECT COUNT(*) FROM asks").fetchone()[0]
    finally:
        conn.close()


def _message(result):
    return result["error"]["message"]


# --- 宛先 ---


def test_question_for_claude_is_refused_with_how_to_use_the_board():
    message = _message(_ask(to="claude"))
    assert "掲示板" in message and "question_to" in message
    assert "掲示板" in _message(main_module.add_ask("m?", tags=TAGS, kind="meta", to="claude"))
    assert _count() == 0


@pytest.mark.parametrize("to", [None, "", "Claude", "someone"])
def test_missing_or_unknown_addressee_is_refused(to):
    assert "to:" in _message(_ask(to=to))


# --- 欠け ---


def test_all_gaps_come_back_in_one_refusal_and_nothing_is_written():
    message = _message(main_module.add_ask("", tags=TAGS, blocks=[_activity()], ask_type="merge"))
    for field in ("to:", "decide:", "question:", "choices:", "recommended:", "reason:"):
        assert f"- {field}" in message
    assert _count() == 0


@pytest.mark.parametrize(
    ("over", "field"),
    [
        ({"effects": None}, "effects:"),
        ({"effects": ["片方だけ"]}, "effects:"),
        ({"effects": ["書いた", " "]}, "effects:"),
        ({"effects": ["あ" * 81, "短い"]}, "effects:"),
        ({"choices": ["する"], "effects": ["進む"], "recommended": "する"}, "choices:"),
        ({"recommended": None}, "recommended:"),
        ({"reason": "  "}, "reason:"),
        ({"decide": "あ" * 101}, "decide:"),
    ],
)
def test_each_gap_is_named(over, field):
    message = _message(_ask(**over))
    assert message.count("\n- ") == 1 and f"- {field}" in message


def test_question_only_the_person_can_answer_needs_no_choices():
    result = _ask(ask_type="outside", choices=None, effects=None, recommended=None, reason=None,
                  decide="引っ越しの立ち会いに行ける日はいつか")
    assert "error" not in result
    assert "選択肢" not in _row(result["id"])["question"]


def test_four_choices_are_accepted_and_five_are_not():
    four = ["赤案", "青案", "緑案", "白案"]
    result = _ask(choices=four, effects=["派手"] * 4, recommended="青案")
    assert json.loads(_row(result["id"])["choices"]) == four
    assert "error" in _ask(choices=[*four, "黒案"], effects=["派手"] * 5, recommended="青案", same_as=0)


# --- 番号と呼び名 ---


@pytest.mark.parametrize(
    "decide",
    ["PR #1090をマージしてよいか", "このPRをマージしてよいか", "#12と#13をマージしてよいか", "どちらにしますか？"],
)
def test_decision_that_is_only_a_number_or_a_pointer_is_refused(decide):
    assert "何の話か分からない" in _message(_ask(decide=decide))


@pytest.mark.parametrize(
    "text",
    ["決定4938を直してよいか確かめたい", "ask 644の続き", "D#12の扱い", "資材1209を消す件", "cmsg_01S4aUjG4fcの返事", "#1090の続き"],
)
def test_internal_numbers_are_refused(text):
    assert "番号" in _message(_ask(question=text))


@pytest.mark.parametrize(
    "text",
    [
        "PR #1090 で並び順を直した。",
        "ログ100行のうち決定30件を確かめた。",
        "https://example.com/issues/12#34 に絵がある。",
        "市役所の窓口に行く。子どもの分も要る。",
        "torch と background の設定を変えた。",
    ],
)
def test_ordinary_numbers_and_words_pass(text):
    assert "error" not in _ask(question=text)


@pytest.mark.parametrize("word", ["担い手", "相談役", "orch", "bg"])
def test_insider_words_come_back_with_a_rewording(word):
    message = _message(_ask(effects=[f"{word}が進める", "今のまま"]))
    assert f"effectsの「{word}」" in message and "Claude」のように言い換える" in message


# --- 見た目 ---


def test_look_and_feel_needs_a_link_to_a_picture():
    look = {"ask_type": "taste", "decide": "一覧の行の色は青と緑のどちらがよいか", "choices": ["青 #336699", "緑"]}
    look |= {"recommended": "緑", "effects": ["落ち着く", "目立つ"]}
    assert "リンク" in _message(_ask(**look))
    assert "error" not in _ask(**look, question="一覧の色を選ぶ。見本: https://example.com/a.png")
    assert "error" not in _ask(**look, context="見本は docs/list.png", same_as=0)


# --- 問いの文 ---


def test_first_two_lines_are_the_work_and_the_decision():
    result = _ask()
    question = _row(result["id"])["question"]
    assert question.splitlines()[:2] == ["作業：「[作業] 検索の並び順」", f"決めてほしいこと：{DECIDE}"]
    assert "- マージする — 明日から新しい順に出る" in question
    assert "おすすめ：マージする（理由：戻すのも簡単だから）" in question


def test_work_line_stays_one_line_for_long_titles_and_several_works():
    # 字数の決まりができる前の長い題の作業も、問いに結べる
    shape = ask_shape.Shape(DECIDE, "事情", None, None, None, None)
    first, second = shape.compose(["[作業] " + "長" * 60, "[作業] 別の窓"]).splitlines()[:2]
    assert first.startswith("作業：「[作業] 長") and first.endswith("…」ほか1件") and len(first) < 60
    assert second == f"決めてほしいこと：{DECIDE}"


def test_lists_show_the_decision_not_the_work_line():
    question = _row(_ask()["id"])["question"]
    assert summarize(question) == DECIDE
    assert ask_notify_section._question_head(strip_auto_head(question)) == DECIDE


def test_same_question_is_found_when_only_the_decision_is_written():
    ask_id = _ask()["id"]
    topic = add_topic(title="t", description="d", tags=TAGS)["topic_id"]
    item = {"topic_id": topic, "decision": "決めた", "reason": "r", "title": "決めた",
            "ask": {"decided_by": "human", "question": DECIDE, "chosen": "マージする"}}
    assert f"answers_asks=[{ask_id}]" in json.dumps(add_decisions([item]), ensure_ascii=False)
    ak.answer_ask(ask_id, "マージする", session_id="dashboard", decided_by="human")
    found = main_module.find_answers(DECIDE)["past_judgments"]
    assert [(p["id_raw"], p["same_question"]) for p in found] == [(ask_id, True)]


# --- 自動で積む問い ---


def test_automatic_ask_is_not_checked():
    result = ak.add_ask("（作業｜場所）ask 12 どうする？", [_activity()], [*TAGS, AUTO_ASK_TAG])
    assert _row(result["id"])["question"] == "（作業｜場所）ask 12 どうする？"


def test_question_about_how_to_ask_is_filed_as_written():
    result = main_module.add_ask("ask 12 の型は自分で決めてよいか", tags=TAGS, kind="meta")
    assert _row(result["id"])["question"] == "ask 12 の型は自分で決めてよいか"


# --- 近い開いた問い ---

REWORDED = {
    "decide": "検索結果を新しい順に並べる変更は、マージしてよいか",
    "question": "並び順の変更を取り込みたい。",
    "choices": ["取り込む", "来週まで待つ"],
    "effects": ["すぐ新しい順になる", "来週もう一度見る"],
    "recommended": "来週まで待つ",
}


def test_near_open_question_asks_back_instead_of_writing():
    first = _ask()["id"]
    result = _ask(**REWORDED)
    assert result["error"]["near_open_asks"] == [
        {"id_raw": first, "question": DECIDE, "work": "[作業] 検索の並び順"}
    ]
    assert "id" not in result and _count() == 1


def test_different_question_goes_in_with_zero():
    first = _ask()["id"]
    second = _ask(**REWORDED, same_as=0)
    assert second["id"] != first and second["deduped"] is False


def test_merging_replaces_the_wording_choices_and_recommendation():
    first_act, second_act = _activity(), _activity("[作業] 別の窓")
    set_goal(first_act, {"new": {"handle": "g", "statement": "s", "conditions": [
        {"statement": "c", "actor": "claude"}]}})
    first = _ask(first_act)
    merged = _ask(second_act, **REWORDED, same_as=first["id"])
    assert merged["id"] == first["id"] and merged["deduped"] is True
    row = _row(first["id"])
    assert json.loads(row["choices"]) == REWORDED["choices"]
    assert row["recommended"] == "来週まで待つ" and "マージする" not in row["question"]
    conn = get_connection()
    try:
        blocks = {r[0] for r in conn.execute("SELECT activity_id FROM ask_blocks WHERE ask_id = ?", (first["id"],))}
        waits = [r[0] for r in conn.execute(
            "SELECT statement FROM goal_conditions WHERE bound_type = 'ask' AND bound_id = ?", (first["id"],))]
    finally:
        conn.close()
    assert blocks == {first_act, second_act}
    assert waits == [row["question"]]


def test_exactly_the_same_question_merges_without_asking_back():
    first = _ask()["id"]
    again = _ask(choices=["入れる", "入れない"], recommended="入れる")
    assert again["id"] == first and again["occurrence_count"] == 2
    assert _row(first)["recommended"] == "入れる"


def test_merging_into_an_automatic_ask_makes_it_a_handmade_one():
    auto = ak.add_ask("検索結果を新しい順に並べる変更をマージしてよいですか？", [_activity()], [*TAGS, AUTO_ASK_TAG])["id"]
    assert _ask(same_as=auto)["id"] == auto
    tags = ak.get_asks(ids=[auto])["asks"][0]["tags"]
    assert AUTO_ASK_TAG not in tags and "domain:test" in tags


def test_merge_target_must_be_an_open_question():
    first = _ask()["id"]
    ak.answer_ask(first, "マージする", session_id="dashboard", decided_by="human")
    assert "answered" in _message(_ask(same_as=first))
    assert "error" in _ask(same_as=99999)


def test_questions_about_different_numbers_are_not_near():
    _ask(decide="PR 12（検索結果の並び順の変更）をマージしてよいか")
    assert "error" not in _ask(decide="PR 13（検索結果の並び順の変更）をマージしてよいか", question="別の変更")


def test_near_by_meaning_when_words_do_not_overlap(monkeypatch):
    first = _ask()["id"]
    vector = [1.0] + [0.0] * 383
    monkeypatch.setattr(ak, "encode_document", lambda _text: vector)
    conn = get_connection()
    try:
        ak.insert_ask_embedding_with_conn(conn, first, vector)
        conn.commit()
    finally:
        conn.close()
    other = {"decide": "一覧の先頭に最近のものを出すようにするか", "question": "上に古いものが来る。"}
    assert _ask(**other)["error"]["near_open_asks"][0]["id_raw"] == first
    monkeypatch.setattr(ak, "encode_document", lambda _text: [0.0, 1.0] + [0.0] * 382)
    assert "error" not in _ask(**other)


def test_failure_while_looking_for_near_questions_still_files_the_ask(monkeypatch):
    def broken(*_args):
        raise RuntimeError("x")

    monkeypatch.setattr(ask_shape, "find_near_open_asks", broken)
    assert "id" in _ask()
