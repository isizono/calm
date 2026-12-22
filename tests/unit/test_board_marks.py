"""掲示板の投稿に付ける問い・返事・閉じた印（add_logs / add_decisions）のテスト。"""
import pytest

from src.db import get_connection
from src.services import board_service
from src.services.decision_service import add_decisions
from src.services.discussion_log_service import add_logs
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

    row = _question(log_id)
    assert row["asked_to"] == "なし"
    assert row["is_open"] == 1


def test_question_outside_board_is_rejected_without_writing_the_log(temp_db):
    topic_id = _topic()

    result = _post(topic_id, question_to="なし")

    assert result["created"] == []
    assert "board" in result["errors"][0]["error"]["message"]


def test_plain_post_gets_no_mark(board):
    log_id = _ids(_post(board))

    assert _question(log_id) is None


def test_reply_does_not_close_the_question(board):
    question = _ids(_post(board, question_to="b"))

    _ids(_post(board, reply_to=question))

    assert _question(question)["is_open"] == 1


def test_reply_to_a_plain_post_is_rejected(board):
    plain = _ids(_post(board))

    result = _post(board, reply_to=plain)

    assert result["created"] == []
    assert "not a board question" in result["errors"][0]["error"]["message"]


def test_log_closes_the_question_once(board):
    question = _ids(_post(board, question_to="b"))

    closing = _post(board, closes_questions=[question])
    again = _post(board, closes_questions=[question])

    assert closing["created"][0]["closed_questions"] == [question]
    assert _question(question)["is_open"] == 0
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

    assert _question(question)["is_open"] == 1
    assert _ids(_post(board, closes_questions=[question]))


@pytest.mark.parametrize(
    "extra",
    [{"question_to": " "}, {"reply_to": "1"}, {"closes_questions": 1}, {"closes_questions": [True]}],
)
def test_malformed_marks_are_item_errors(board, extra):
    result = _post(board, **extra)

    assert result["created"] == []
    assert len(result["errors"]) == 1
