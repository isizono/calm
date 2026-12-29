"""掲示板の投稿に付ける問い・返事・閉じた印（add_logs / add_decisions）のテスト。"""
import pytest

from src.db import get_connection
from src.main import check_in
from src.services import board_service
from src.services.activity_service import add_activity
from src.services.checkin_tier_service import collect_and_assemble
from src.services.decision_service import add_decisions
from src.services.discussion_log_service import add_logs, get_logs
from src.services.relation_service import add_relation
from src.services.retract_service import retract
from src.services.topic_service import add_topic


def _topic(*tags: str) -> int:
    result = add_topic("掲示板", "運用は特に無し", ["domain:calm", *tags])
    return result["topic_id"]


def _post(topic_id: int, **extra) -> dict:
    return add_logs([{"topic_id": topic_id, "content": "本文", "title": "[a] 投稿", **extra}])


def _ids(result: dict) -> int:
    assert not result["errors"], result["errors"]
    return result["created"][0]["log_id"]


def _is_open(topic_id: int, log_id: int) -> bool:
    logs = get_logs("topic", topic_id)["logs"]
    return next(log["open"] for log in logs if log["id_raw"] == log_id)


def _question(log_id: int):
    conn = get_connection()
    try:
        return conn.execute(
            f"SELECT q.*, {board_service.OPEN_QUESTION_SQL} AS is_open "
            "FROM board_questions q WHERE q.log_id = ?",
            (log_id,),
        ).fetchone()
    finally:
        conn.close()


@pytest.fixture
def board(temp_db) -> int:
    return _topic("board")


def test_question_is_recorded_with_who_was_called(board):
    log_id = _ids(_post(board, question_to="なし"))

    assert _question(log_id)["asked_to"] == "なし"
    assert _is_open(board, log_id)


def test_question_response_says_who_closes_it_until_when_and_where_human_calls_go(board):
    created = _post(board, question_to="なし")["created"][0]

    receipt = created["question"]
    assert "あなた" in receipt["closer"]
    assert _question(created["log_id"])["reply_by"] in receipt["reply_by"]
    assert "closes_questions" in receipt["next"] and "add_ask" in receipt["next"]
    assert "question" not in _post(board, reply_to=created["log_id"])["created"][0]


def test_question_outside_board_is_rejected_without_writing_the_log(temp_db):
    topic_id = _topic()

    result = _post(topic_id, question_to="なし")

    assert result["created"] == []
    assert "board" in result["errors"][0]["error"]["message"]


def test_plain_post_gets_no_mark(board):
    log_id = _ids(_post(board, notice=True))

    assert _question(log_id) is None


def test_board_post_without_a_kind_is_rejected_with_the_open_questions_to_pick_from(board):
    answered = _ids(_post(board, question_to="b", title="済んだ問い"))
    _ids(_post(board, closes_questions=[answered]))
    question = _ids(_post(board, question_to="b", title="まだ開いている問い"))
    _ids(_post(_topic("board"), question_to="b", title="よその掲示板の問い"))
    before = len(get_logs("topic", board)["logs"])

    result = _post(board, title="返事: 印を付け忘れた")

    message = result["errors"][0]["error"]["message"]
    assert result["created"] == [] and len(get_logs("topic", board)["logs"]) == before
    assert all(key in message for key in ("question_to", "reply_to", "closes_questions", "notice"))
    assert f"{question}「まだ開いている問い」" in message
    assert "済んだ問い" not in message and "よその掲示板の問い" not in message


def test_one_post_without_a_kind_does_not_stop_the_others(board):
    item = {"topic_id": board, "content": "本文", "title": "投稿"}

    result = add_logs([item, {**item, "notice": True}])

    assert len(result["created"]) == 1
    assert [e["index"] for e in result["errors"]] == [0]


def test_post_outside_board_needs_no_kind(temp_db):
    assert _ids(_post(_topic()))


def test_reply_does_not_close_the_question(board):
    question = _ids(_post(board, question_to="b"))

    _ids(_post(board, reply_to=question))

    assert _is_open(board, question)


def test_reply_to_a_plain_post_is_rejected(board):
    plain = _ids(_post(board, notice=True))

    result = _post(board, reply_to=plain)

    assert result["created"] == []
    assert "not a board question" in result["errors"][0]["error"]["message"]


def test_log_closes_the_question_once(board):
    question = _ids(_post(board, question_to="b"))

    closing = _post(board, closes_questions=[question])
    again = _post(board, closes_questions=[question])

    assert closing["created"][0]["closed_questions"] == [question]
    assert not _is_open(board, question)
    assert again["created"] == []
    assert "already closed" in again["errors"][0]["error"]["message"]


def test_decision_closes_the_question(board):
    question = _ids(_post(board, question_to="b"))

    result = add_decisions(
        [{"topic_id": board, "decision": "こうする", "reason": "理由", "closes_questions": [question]}]
    )

    assert not result["errors"], result["errors"]
    assert result["created"][0]["closed_questions"] == [question]
    assert _question(question)["closed_by_type"] == "decision"


def test_retracting_the_closer_reopens_the_question(board):
    question = _ids(_post(board, question_to="b"))
    closer = _ids(_post(board, closes_questions=[question]))

    retract("log", [closer])

    assert _is_open(board, question)
    assert _ids(_post(board, closes_questions=[question]))


@pytest.mark.parametrize(
    "extra",
    [{"question_to": " "}, {"reply_to": "1"}, {"closes_questions": 1}, {"closes_questions": [True]}, {"notice": "知らせ"}],
)
def test_malformed_marks_are_item_errors(board, extra):
    result = _post(board, **extra)

    assert result["created"] == []
    (error,) = result["errors"]
    assert next(iter(extra)) in error["error"]["message"]


def test_retracting_the_closing_decision_reopens_the_question(board):
    question = _ids(_post(board, question_to="b"))
    closed = add_decisions(
        [{"topic_id": board, "decision": "こうする", "reason": "理由", "closes_questions": [question]}]
    )

    retract("decision", [closed["created"][0]["decision_id"]])

    assert _is_open(board, question)


def test_question_can_be_answered_and_closed_from_another_topic(board):
    question = _ids(_post(board, question_to="b"))
    other_board = _topic("board")
    origin = _topic()

    _ids(_post(other_board, reply_to=question))
    _ids(_post(origin, closes_questions=[question]))
    _ids(_post(board, reply_to=question))

    assert not _is_open(board, question)


def test_retracted_question_is_not_open_and_cannot_be_answered(board):
    question = _ids(_post(board, question_to="b"))

    retract("log", [question])

    for extra in ({"reply_to": question}, {"closes_questions": [question]}):
        assert _post(board, **extra)["created"] == []


def test_get_logs_shows_the_marks(board):
    question = _ids(_post(board, question_to="b"))
    reply = _ids(_post(board, reply_to=question))
    plain = _ids(_post(board, notice=True))

    by_id = {item["id_raw"]: item for item in get_logs("topic", board)["logs"]}

    assert (by_id[question]["question_to"], by_id[question]["open"]) == ("b", True)
    assert by_id[reply]["reply_to"] == question
    assert not {"question_to", "open", "reply_to"} & by_id[plain].keys()


def test_reply_outside_board_is_rejected(board):
    question = _ids(_post(board, question_to="b"))

    result = _post(_topic(), reply_to=question)

    assert result["created"] == []
    assert "board" in result["errors"][0]["error"]["message"]


def test_one_bad_id_leaves_the_question_open_and_writes_nothing(board):
    question = _ids(_post(board, question_to="b"))
    plain = _ids(_post(board, notice=True))

    result = add_logs([
        {"topic_id": board, "content": "閉じる", "closes_questions": [question, plain]},
        {"topic_id": board, "content": "別の投稿", "notice": True},
    ])
    decision = add_decisions(
        [{"topic_id": board, "decision": "d", "reason": "r", "closes_questions": [plain]}]
    )

    assert [e["index"] for e in result["errors"]] == [0]
    assert len(result["created"]) == 1
    assert decision["created"] == []
    assert _is_open(board, question)


def test_question_remembers_the_asking_session_and_its_activity(board):
    conn = get_connection()
    try:
        activity_id = conn.execute(
            "INSERT INTO activities (title, description, status) VALUES ('作業', '', 'in_progress')"
        ).lastrowid
        conn.execute(
            "INSERT INTO sessions (session_id, id_kind, last_checkin_activity_id) VALUES ('s1', 'bridge', ?)", (activity_id,)
        )
        conn.commit()
    finally:
        conn.close()

    question = _ids(add_logs(
        [{"topic_id": board, "content": "問い", "question_to": "なし"}], caller_session_id="s1"
    ))

    row = _question(question)
    assert (row["session_id"], row["activity_id"]) == ("s1", activity_id)


def _activity(*topic_ids: int) -> int:
    activity_id = add_activity("作業", "説明", ["domain:calm", "intent:discuss"], check_in=False)[
        "activity_id"
    ]
    for topic_id in topic_ids:
        add_relation("activity", activity_id, [{"type": "topic", "ids": [topic_id]}])
    return activity_id


def _session(session_id: str, activity_id: int | None) -> str:
    """activity_idの作業にcheck_in中のセッションを台帳に置く。"""
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO sessions (session_id, id_kind, last_checkin_activity_id) VALUES (?, 'bridge', ?)",
            (session_id, activity_id),
        )
        conn.commit()
    finally:
        conn.close()
    return session_id


def _ask(topic_id: int, session_id: str) -> int:
    return _ids(add_logs(
        [{"topic_id": topic_id, "content": "本文", "title": "[a] 投稿", "question_to": "b"}],
        caller_session_id=session_id,
    ))


def _checkin_questions(activity_id: int, session_id: str | None = None) -> dict | None:
    result = collect_and_assemble(activity_id, session_id=session_id)
    assert "error" not in result, result
    return result["control"].get("board_questions")


def test_checkin_shows_questions_on_a_board_next_to_the_topic(board):
    origin = _topic()
    add_relation("topic", origin, [{"type": "topic", "ids": [board]}])
    question = _ids(_post(board, question_to="なし"))

    block = _checkin_questions(_activity(origin))

    assert block["items"] == [{"title": "[a] 投稿", "id_raw": question}]
    assert block["guide"]


def test_checkin_leaves_out_unrelated_boards_and_closed_questions(board):
    closed = _ids(_post(board, question_to="なし"))
    _ids(_post(board, closes_questions=[closed]))
    linked = _activity(board)
    other_board = _topic("board")
    _ids(_post(other_board, question_to="なし"))

    assert _checkin_questions(linked) is None


def test_checkin_counts_the_questions_it_does_not_name(board):
    ids = [_ids(_post(board, question_to="なし")) for _ in range(5)]

    block = _checkin_questions(_activity(board))

    assert [item["id_raw"] for item in block["items"]] == ids[:1:-1]
    assert block["more"] == 2


def test_checkin_marks_own_questions_and_whether_they_got_a_reply(board):
    activity_id = _activity(board)
    mine = _ask(board, _session("s1", activity_id))
    other = _ids(_post(board, question_to="c"))

    before = _checkin_questions(activity_id)
    assert before["items"][0] == {"title": "[a] 投稿", "mine": True, "replied": False, "id_raw": mine}

    _ids(_post(board, reply_to=mine))

    after = _checkin_questions(activity_id)
    assert after["items"][0]["replied"] is True
    assert after["items"][1] == {"title": "[a] 投稿", "id_raw": other}
    # 返事の付いた自分の問いがあると、他の問いへの案内に閉じ方の案内が足される
    assert len(after["guide"]) > len(before["guide"])


def test_checkin_guides_own_questions_only_after_a_reply(board):
    activity_id = _activity(board)
    mine = _ask(board, _session("s1", activity_id))

    assert "guide" not in _checkin_questions(activity_id)

    _ids(_post(board, reply_to=mine))

    assert _checkin_questions(activity_id)["guide"]


def test_checkin_treats_the_asking_session_as_own(board):
    question = _ask(board, _session("s1", None))
    activity_id = _activity(board)

    assert _checkin_questions(activity_id, session_id="s1")["items"][0]["mine"] is True
    assert "mine" not in _checkin_questions(activity_id)["items"][0]
    assert _checkin_questions(activity_id)["items"][0]["id_raw"] == question


def test_checkin_shows_the_activitys_own_question_on_an_unlinked_board(board):
    activity_id = _activity()
    question = _ask(board, _session("s1", activity_id))

    assert [item["id_raw"] for item in _checkin_questions(activity_id)["items"]] == [question]


def test_checkin_keeps_one_slot_for_a_question_from_others(board):
    activity_id = _activity(board)
    session_id = _session("s1", activity_id)
    other = _ids(_post(board, question_to="c"))
    mine = [_ask(board, session_id) for _ in range(3)]

    block = _checkin_questions(activity_id)

    assert [item["id_raw"] for item in block["items"]] == [mine[2], mine[1], other]
    assert block["more"] == 1
    assert block["guide"]


def test_checkin_fills_every_slot_with_own_questions_when_there_are_no_others(board):
    activity_id = _activity(board)
    session_id = _session("s1", activity_id)
    mine = [_ask(board, session_id) for _ in range(4)]

    block = _checkin_questions(activity_id)

    assert [item["id_raw"] for item in block["items"]] == mine[:0:-1]
    assert block["more"] == 1


def test_checkin_tool_expands_citations_in_question_titles(board):
    origin = add_decisions([{"topic_id": board, "decision": "前提", "reason": "理由"}])
    decision_id = origin["created"][0]["decision_id"]
    _ids(add_logs([
        {"topic_id": board, "content": f"D#{decision_id} は今も有効？", "question_to": "なし"}
    ]))

    result = check_in(_activity(board), flavor="internal")

    title = result["control"]["board_questions"]["items"][0]["title"]
    assert "{{cite" not in title
