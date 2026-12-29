"""作業を閉じるときの、人の答えの欄（human_answer）のテスト。

hookの無い接続でだけ必須になること、答えが次のセッションの検索で引ける所に残ること、
使われ方の数と1度だけの知らせを、実際の道具の呼び出しで見る。
"""
import asyncio
import contextlib
from datetime import datetime, timedelta

import pytest
from fastmcp import Client

from src.db import get_connection
from src.infra import session_identity
from src.main import mcp
from src.services.activity_service import add_activity
from src.services.ask_service import add_ask, withdraw_ask
from src.services.goal_service import set_goal
from src.services.signal_service import record_signal
from src.services.topic_service import add_topic

TAGS = ["domain:test", "intent:discuss"]
CONNECTION = "connection-1"


@pytest.fixture(autouse=True)
def _db(temp_db, disable_embedding):
    pass


def _connect(monkeypatch, headers: dict[str, str]) -> None:
    monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)
    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers", lambda **_: headers)


@pytest.fixture
def hookless(monkeypatch):
    _connect(monkeypatch, {"mcp-session-id": CONNECTION})


@pytest.fixture
def launcher(monkeypatch):
    _connect(monkeypatch, {session_identity.BRIDGE_SESSION_HEADER: "bridge-1"})


def _call(tool: str, **arguments) -> dict:
    async def run():
        async with Client(mcp) as client:
            return (await client.call_tool(tool, arguments, raise_on_error=False)).structured_content

    return asyncio.run(run())


def _activity(title: str = "書き出しを直す", topic: bool = False) -> int:
    related = None
    if topic:
        topic_id = add_topic(title=f"{title}の話題", description="説明", tags=["domain:test"])["topic_id"]
        related = [{"type": "topic", "ids": [topic_id]}]
    return add_activity(title=title, description="元の説明", tags=TAGS, related=related, check_in=False)["activity_id"]


def _one(sql: str, *params):
    with contextlib.closing(get_connection()) as conn:
        return conn.execute(sql, params).fetchone()


def _status(activity_id: int) -> str:
    return _one("SELECT status FROM activities WHERE id = ?", activity_id)[0]


def _close(activity_id: int, **arguments) -> dict:
    return _call("update_activity", activity_id=activity_id, status="completed", **arguments)


def _goal(*activity_ids: int) -> int:
    condition = {"statement": "確かめた", "actor": "claude", "state": "satisfied", "note": "確かめた"}
    first, *rest = activity_ids
    set_goal(first, {"new": {"handle": "goal", "statement": "終わる", "conditions": [condition]}})
    goal_id = _one("SELECT id FROM goals")[0]
    for a in rest:
        set_goal(a, {"goal_id": goal_id})
    return goal_id


# ---- 空なら閉じない ----


@pytest.mark.parametrize("answer", [{}, {"human_answer": ""}, {"human_answer": "  "}])
def test_hookless_close_without_an_answer_is_refused_and_leaves_the_activity_open(hookless, answer):
    activity = _activity()

    result = _close(activity, title="変えた題", **answer)

    assert result["error"]["code"] == "HUMAN_ANSWER_REQUIRED"
    assert "open_questions" not in result["error"]
    assert _status(activity) == "pending"
    assert _one("SELECT title FROM activities WHERE id = ?", activity)[0] == "書き出しを直す"


def test_refusal_returns_open_questions_of_this_session_and_of_the_activity(hookless):
    activity, other = _activity(), _activity("別の作業")
    add_ask("区切り文字は何にしますか", blocks=[other], tags=["domain:test"], session_id=CONNECTION)
    add_ask("改行は何にしますか", tags=["domain:test"], blocks=[activity], session_id="another-session")
    add_ask("関係の無い問い", tags=["domain:test"], blocks=[other], session_id="another-session")
    withdrawn = add_ask("取り下げた問い", blocks=[other], tags=["domain:test"], session_id=CONNECTION)["id"]
    withdraw_ask(withdrawn, "要らなくなった")

    error = _close(activity)["error"]

    assert [q["question"] for q in error["open_questions"]] == ["改行は何にしますか", "区切り文字は何にしますか"]


def test_refusal_counts_the_questions_it_does_not_show(hookless):
    activity, other = _activity(), _activity("別の作業")
    for i in range(7):
        add_ask(f"問い{i}の答えは何ですか", blocks=[other], tags=["domain:test"], session_id=CONNECTION)

    error = _close(activity)["error"]

    assert len(error["open_questions"]) == 5
    assert error["open_questions_more"] == 2


def test_goal_judgement_is_refused_too_and_leaves_the_goal_unjudged(hookless):
    activity = _activity()
    goal = _goal(activity)

    result = _call("judge_goal", goal_id=goal, verdict="achieved")

    assert result["error"]["code"] == "HUMAN_ANSWER_REQUIRED"
    assert _status(activity) == "pending"
    assert _one("SELECT closed, verdict FROM goals WHERE id = ?", goal)[:] == (0, None)


@pytest.mark.parametrize("answer", ["無し", "なし", "無し。", " 無し "])
def test_writing_none_closes_without_saving_anything(hookless, answer):
    activity = _activity(topic=True)

    result = _close(activity, human_answer=answer)

    assert result["status"] == "completed"
    assert "human_answer_saved" not in result
    assert _one("SELECT COUNT(*) FROM decisions")[0] == 0


# ---- 求めない場合 ----


def test_launcher_connection_closes_without_the_answer_and_is_not_counted(launcher):
    by_update, by_goal = _activity("一つ目"), _activity("二つ目")

    closed = _close(by_update)
    judged = _call("judge_goal", goal_id=_goal(by_goal), verdict="achieved")

    assert _status(by_update) == _status(by_goal) == "completed"
    assert "close_answers" not in closed and "close_answers" not in judged
    assert _one("SELECT COUNT(*) FROM close_answers")[0] == 0


def test_launcher_connection_can_still_save_an_answer(launcher):
    result = _close(_activity(topic=True), human_answer="区切り文字はタブ")

    assert result["human_answer_saved"]["type"] == "decision"


@pytest.mark.parametrize("status", ["snoozed", "shelved", "in_progress"])
def test_other_status_changes_do_not_need_the_answer(hookless, status):
    result = _call("update_activity", activity_id=_activity(), status=status)

    assert result["status"] == status


def test_the_answer_is_only_accepted_when_completing(hookless):
    result = _call("update_activity", activity_id=_activity(), status="shelved", human_answer="タブ")

    assert result["error"]["code"] == "VALIDATION_ERROR"


def test_closing_what_is_already_closed_needs_no_answer_and_does_not_drop_one_silently(hookless):
    activity = _activity(topic=True)
    _close(activity, human_answer="無し")

    again = _close(activity)
    with_answer = _close(activity, human_answer="タブ")

    assert "error" not in again
    assert "add_decisions" in with_answer["human_answer_saved"]["error"]
    assert _one("SELECT COUNT(*) FROM close_answers")[0] == 1


# ---- 答えの残し方 ----


def test_answer_is_saved_as_a_human_decision_on_the_topic_and_found_by_search(hookless):
    activity = _activity(topic=True)

    result = _close(activity, human_answer="区切り文字はタブにする")

    decision = result["human_answer_saved"]["id"]
    assert _one("SELECT decided_by, chosen, status FROM asks WHERE promoted_decision_id = ?", decision)[:] == (
        "human", "区切り文字はタブにする", "promoted",
    )
    hits = _call("search", keyword="区切り文字はタブ")["results"]
    assert ("decision", decision) in [(h["type"], h["id_raw"]) for h in hits]
    assert next(h for h in hits if h["id_raw"] == decision)["human_answer"]


def test_answer_without_a_topic_goes_into_the_description_and_is_found_by_search(hookless):
    activity = _activity()

    result = _close(activity, human_answer="区切り文字はタブにする")

    assert result["human_answer_saved"] == {"type": "activity", "id": activity}
    description = _one("SELECT description FROM activities WHERE id = ?", activity)[0]
    assert description.startswith("元の説明\n\n") and "区切り文字はタブにする" in description
    assert _status(activity) == "completed"
    hits = _call("search", keyword="区切り文字はタブ")["results"]
    assert ("activity", activity) in [(h["type"], h["id_raw"]) for h in hits]


def test_a_long_answer_is_kept_whole(hookless):
    answer = "区切り文字はタブにする。" * 60

    result = _close(_activity(topic=True), human_answer=answer)

    decision = result["human_answer_saved"]["id"]
    assert answer in _one("SELECT decision FROM decisions WHERE id = ?", decision)[0]


def test_goal_judgement_saves_one_answer_on_the_activity_that_has_a_topic(hookless):
    without_topic, with_topic = _activity("一つ目"), _activity("二つ目", topic=True)

    result = _call(
        "judge_goal", goal_id=_goal(without_topic, with_topic), verdict="achieved", human_answer="タブでよい"
    )

    assert _status(without_topic) == _status(with_topic) == "completed"
    assert result["human_answer_saved"]["type"] == "decision"
    assert _one("SELECT COUNT(*) FROM decisions")[0] == 1
    assert result["close_answers"]["closes"] == 1


def test_a_failed_save_is_reported_and_the_activity_stays_closed(hookless, monkeypatch):
    from src.services import decision_service

    monkeypatch.setattr(decision_service, "add_decisions", lambda *a, **k: {"created": [], "errors": ["壊れた"]})
    activity = _activity(topic=True)

    result = _close(activity, human_answer="タブ")

    assert _status(activity) == "completed"
    assert "add_decisions" in result["human_answer_saved"]["error"]


# ---- 使われ方の数 ----


def _seed_closes(outcomes: list[str], hours_ago: list[float]) -> None:
    with contextlib.closing(get_connection()) as conn:
        for outcome, hours in zip(outcomes, hours_ago, strict=True):
            conn.execute(
                "INSERT INTO close_answers (outcome, created_at) VALUES (?, datetime('now', ?))",
                (outcome, f"-{hours} hours"),
            )
        conn.commit()


def test_each_close_returns_the_counts(hookless):
    refused_then_closed, left_open = _activity("一つ目"), _activity("二つ目")
    _close(refused_then_closed)
    _close(left_open)
    _close(refused_then_closed, human_answer="無し")

    stats = _close(_activity("三つ目"), human_answer="タブ")["close_answers"]

    assert (stats["closes"], stats["none"], stats["none_share"]) == (2, 1, 0.5)
    assert stats["left_open_after_refusal"] == 1


def test_repeat_questions_are_counted_over_equal_periods_before_and_after(hookless):
    _seed_closes(["none"], [48])
    for summary, hours in [("古すぎる", 200), ("前1", 90), ("前2", 50), ("後", 10), ("遠隔", 10)]:
        context = {"without_launcher": True} if summary == "遠隔" else None
        signal = record_signal("precedent_miss", summary, context=context)["id"]
        with contextlib.closing(get_connection()) as conn:
            conn.execute(
                "UPDATE signal_events SET first_seen_at = datetime('now', ?) WHERE id = ?", (f"-{hours} hours", signal)
            )
            conn.commit()
    record_signal("friction", "別の種類")

    repeats = _close(_activity(), human_answer="無し")["close_answers"]["repeat_questions"]

    assert repeats == {"before": 2, "after": 1, "remote_at_least": {"before": 0, "after": 1}, "days": 2.0}


def test_the_twentieth_close_carries_the_notice_once(hookless):
    _seed_closes(["answered"] * 18, [float(h) for h in range(20, 2, -1)])

    nineteenth = _close(_activity("一つ目"), human_answer="無し")
    twentieth = _close(_activity("二つ目"), human_answer="無し")
    after = _close(_activity("三つ目"), human_answer="無し")

    assert "close_answer_notice" not in nineteenth
    assert next(iter(twentieth)) == "close_answer_notice"
    assert twentieth["close_answers"]["closes"] == 20
    assert twentieth["close_answers"]["rework_reasons"] == []
    assert "close_answer_notice" not in after
    assert "rework_reasons" not in nineteenth["close_answers"]
    assert "rework_reasons" not in after["close_answers"]


@pytest.mark.parametrize(("nones", "reasons"), [(15, []), (16, ["none_share"])])
def test_rework_is_needed_when_none_exceeds_eighty_percent(hookless, nones, reasons):
    # 20件目も「無し」なので、16/20=80%は超えておらず、17/20で超える
    _seed_closes(["none"] * nones + ["answered"] * (19 - nones), [float(h) for h in range(19, 0, -1)])

    stats = _close(_activity(), human_answer="無し")["close_answers"]

    assert stats["rework_reasons"] == reasons


def test_rework_is_needed_when_closing_slowed_down(hookless):
    _seed_closes(["answered"] * 19, [100 + float(h) for h in range(19, 0, -1)])

    stats = _close(_activity(), human_answer="タブ")["close_answers"]

    assert stats["rework_reasons"] == ["slowed"]


@pytest.mark.parametrize(
    ("second_half_minutes", "slowed"),
    [(90, False), (180, False), (181, True)],
    ids=["same-pace", "exactly-double", "just-over-double"],
)
def test_slowdown_compares_the_two_halves_over_the_same_number_of_closes(hookless, second_half_minutes, slowed):
    """前半10件は90分。後半10件がその2倍を超えたときだけ、減ったと見る。"""
    start = datetime(2026, 1, 1)
    first = [start + timedelta(minutes=10 * i) for i in range(10)]
    second_start = first[-1] + timedelta(minutes=10)
    second = [second_start + timedelta(minutes=second_half_minutes * i / 9) for i in range(10)]
    with contextlib.closing(get_connection()) as conn:
        conn.executemany(
            "INSERT INTO close_answers (outcome, created_at) VALUES ('answered', ?)",
            [(t.strftime("%Y-%m-%d %H:%M:%S"),) for t in first + second],
        )
        conn.commit()

    # 比べるのは最初の20件だけなので、21件目を閉じても判定は変わらない
    stats = _close(_activity(), human_answer="無し")["close_answers"]

    assert stats["slowed"] is slowed
