"""作業を開いた窓に、溜まった片付けを1件だけ渡すことのテスト。道具の呼び出しで見る。"""
import asyncio
import contextlib

import pytest
from fastmcp import Client

from src import config
from src.db import get_connection
from src.infra import session_identity
from src.main import mcp
from src.services import ask_service, checkin_notices_service, goal_service
from src.services.activity_service import add_activity, update_activity
from src.services.pin_service import add_pin
from src.services.relation_service import add_relation
from src.services.topic_service import add_topic
from tests.aging import age_work
from tests.helpers import add_decision

HEADING = "# 溜まった片付けを1件"
TAGS = ["domain:chat", "intent:fix"]


@pytest.fixture(autouse=True)
def _db(temp_db, disable_embedding, monkeypatch):
    monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)
    monkeypatch.setattr(config, "STALE_AUTOCLOSE_DAYS", 30)
    monkeypatch.setattr(config, "PROJECT_STALE_DAYS", 60)
    checkin_notices_service._shown_callers.clear()
    _window(monkeypatch, "w0")


def _window(monkeypatch, bridge: str, mode: str = "interactive") -> None:
    """新しい窓に切り替える（片付けは窓ごとに最初のcheck_inにだけ添う）。"""
    headers = {session_identity.BRIDGE_SESSION_HEADER: bridge}
    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers", lambda **_: headers)
    _run(
        "INSERT OR REPLACE INTO sessions (session_id, id_kind, harness, cli_session_id, mode, last_tool_call_at) "
        "VALUES (?, 'bridge', 'claude_code', ?, ?, CURRENT_TIMESTAMP)", bridge, f"cli-{bridge}", mode,
    )


def _run(sql: str, *params) -> None:
    with contextlib.closing(get_connection()) as conn:
        conn.execute(sql, params)
        conn.commit()


def _rows(sql: str, *params) -> list[tuple]:
    with contextlib.closing(get_connection()) as conn:
        return [tuple(r) for r in conn.execute(sql, params)]


def _call(tool: str, **arguments) -> dict:
    async def run():
        async with Client(mcp) as client:
            return (await client.call_tool(tool, arguments, raise_on_error=False)).structured_content

    return asyncio.run(run())


def _ago(days: int) -> str:
    return _rows("SELECT datetime('now', ?)", f"-{days} days")[0][0]


def _work(title: str, days: int = 0, tags=TAGS) -> int:
    activity_id = add_activity(title, "d", tags, check_in=False)["activity_id"]
    if days:
        _age(activity_id, days)
    return activity_id


def _age(activity_id: int, days: int) -> None:
    at = _ago(days)
    with contextlib.closing(get_connection()) as conn:
        age_work(conn, activity_id, at)
        conn.commit()


def _goal(activity_id: int, *conditions: tuple[str, str]) -> int:
    goal = goal_service.set_goal(activity_id, {"new": {"handle": f"g{activity_id}", "statement": "棚が立つ", "conditions": [
        {"statement": f"{actor}の{i}", "actor": actor} for i, (actor, _) in enumerate(conditions)
    ]}})
    assert "error" not in goal, goal
    goal_id = goal["goal_id_raw"]
    for (cid,), (_, state) in zip(_rows("SELECT id FROM goal_conditions WHERE goal_id = ? ORDER BY id", goal_id), conditions, strict=True):
        if state != "open":
            result = goal_service.update_goal(goal_id, [{"op": "set", "id": cid, "state": state, "note": "見た"}])
            assert "error" not in result, result
    _run("UPDATE goal_conditions SET updated_at = ? WHERE goal_id = ?", _ago(100), goal_id)
    return goal_id


def _ask(activity_id: int, days: int, question="色はどれ", **kwargs) -> int:
    ask_id = ask_service.add_ask(question, [activity_id], ["domain:chat"], notify=False, **kwargs)["id"]
    _run("UPDATE asks SET last_seen_at = ?, first_seen_at = ? WHERE id = ?", _ago(days), _ago(days), ask_id)
    return ask_id


def _open(activity_id: int | None = None) -> str:
    """作業を開き、片付けの節だけを返す。"""
    if activity_id is None:
        activity_id = _work("今の作業")
    result = _call("check_in", activity_id=activity_id)
    assert "error" not in result, result
    notices = result.get("env", {}).get("notices", "")
    return notices[notices.index(HEADING):].split("\n\n")[0] if HEADING in notices else ""


def _handouts() -> list[tuple]:
    return _rows("SELECT kind, target_id, outcome FROM tidy_handouts ORDER BY id")


def test_nothing_piled_up_adds_nothing():
    assert _open() == ""


def test_a_goal_waiting_only_for_judgement_is_handed_over_and_counted_when_judged():
    work = _work("棚を組む")
    goal_id = _goal(work, ("claude", "satisfied"))
    _age(work, 8)

    text = _open()
    assert f'judge_goal({goal_id}, "achieved")' in text and "棚を組む" in text
    assert _handouts() == [("judge", goal_id, None)]

    assert "error" not in _call("judge_goal", goal_id=goal_id, verdict="achieved")
    assert _handouts() == [("judge", goal_id, "done")]
    assert _rows("SELECT done_session_id FROM tidy_handouts") == [("w0",)]
    entry = _call("get_mechanism_status", name="tidy")["mechanisms"][0]
    assert (entry["delivered"]["total"], entry["used"]["total"], entry["outcomes"]) == (1, 1, {"done": 1})
    assert entry["last_tidied_at"] is not None


@pytest.mark.parametrize(("conditions", "days"), [
    ([("claude", "satisfied")], 6),
    ([("claude", "satisfied"), ("claude", "open")], 8),
    ([("claude", "satisfied"), ("external", "open")], 8),
])
def test_goals_that_are_moving_or_wait_on_others_are_left(conditions, days):
    work = _work("棚を組む")
    _goal(work, *conditions)
    _age(work, days)
    assert _open() == ""


def test_the_goal_of_the_work_being_opened_is_not_handed_over():
    work = _work("棚を組む")
    _goal(work, ("claude", "satisfied"))
    _age(work, 8)
    assert _open(work) == ""


def test_only_a_human_check_left():
    work = _work("棚を組む")
    goal_id = _goal(work, ("claude", "satisfied"), ("human", "open"))
    _age(work, 8)
    text = _open()
    assert "人の確認だけを残して8日" in text and "humanの1" in text and "claudeの0" not in text
    assert _handouts() == [("confirm", goal_id, None)]


def test_an_important_old_question_is_asked_once_more_and_the_rest_are_dropped(monkeypatch):
    ask = _ask(_work("壁を塗る"), 31, ask_type="taste", risks=[])
    text = _open()
    assert "大事な問いなので人にこの1件だけ「まだ要る・済んだ・やめる」で聞く" in text
    assert "error" not in _call("resolve_ask", ask_id=ask, action="withdraw", obsolete=True, reason="済んだ")
    assert _handouts() == [("ask", ask, "done")]

    _ask(_work("床を塗る"), 40, question="名前はどれ", ask_type="naming", risks=[])
    _window(monkeypatch, "w1")
    text = _open()
    assert "人に聞き直さず" in text and "まだ要る" not in text


def test_a_risky_question_is_important_whatever_its_type():
    _ask(_work("壁を塗る"), 31, ask_type="naming", risks=["cost"])
    assert "大事な問い" in _open()


def test_a_question_still_needed_rests_for_a_month(monkeypatch):
    work = _work("壁を塗る")
    ask = _ask(work, 31, ask_type="taste", risks=[])
    assert _open()
    assert "error" not in _call("update_activity", activity_id=work, stop_reason="色を待つ", stop_holder="human")
    assert _handouts() == [("ask", ask, "kept")]
    for days, handed in ((29, False), (31, True)):
        _run("UPDATE tidy_handouts SET shown_at = ?", _ago(days))
        _window(monkeypatch, f"w{days}")
        assert bool(_open()) is handed


@pytest.mark.parametrize("days", [29, 31])
def test_the_recheck_days(days, monkeypatch):
    _ask(_work("壁を塗る"), days, ask_type="taste", risks=[])
    assert bool(_open()) is (days == 31)
    monkeypatch.setattr(config, "WAIT_RECHECK_DAYS", 0)
    _run("DELETE FROM tidy_handouts")
    _window(monkeypatch, "w1")
    assert _open() == ""


def test_work_in_a_kept_domain_is_never_told_to_be_shelved(monkeypatch):
    monkeypatch.setattr(config, "AUTOCLOSE_KEEP_DOMAINS", frozenset({"calm"}))
    _ask(_work("壁を塗る", tags=["domain:calm", "intent:fix"]), 31, ask_type="naming", risks=[])
    text = _open()
    assert "閉じない領域なので棚上げにせず" in text and 'status="shelved"' not in text


def test_the_orchestrator_setting_keeps_windows_from_asking(monkeypatch):
    monkeypatch.setattr(config, "ASK_RECEIVER", "orchestrator")
    _ask(_work("壁を塗る"), 31, ask_type="taste", risks=[])
    assert "自分では聞かず" in _open()


def test_waiting_on_a_person_without_a_question():
    work = _work("鍵を返す")
    assert "error" not in update_activity(work, stop_reason="本人が返しに行く", stop_holder="human")
    _age(work, 31)
    _run("UPDATE activities SET stop_reason_at = ? WHERE id = ?", _ago(31), work)
    assert "本人が返しに行く" in _open()
    assert "error" not in _call("update_activity", activity_id=work, stop_reason="")
    assert _handouts() == [("stop", work, "done")]


def test_stalled_work_that_cannot_close_itself_is_a_candidate(monkeypatch):
    monkeypatch.setattr(config, "AUTOCLOSE_KEEP_DOMAINS", frozenset({"calm"}))
    _work("残す作業", 90, tags=["domain:calm", "intent:fix"])
    touched = _work("説明だけ直した作業", 90)
    _run("UPDATE activities SET updated_at = datetime('now', '-1 day') WHERE id = ?", touched)
    text = _open()
    assert "90日仕事が進んでいない（題や説明は最近直されている" in text and "残す作業" not in text
    assert _handouts() == [("close", touched, None)]
    assert _call("get_mechanism_status", name="auto-close")["mechanisms"][0]["kept_domains_stalled"] == {"calm": 1}
    assert "error" not in _call("update_activity", activity_id=touched, status="shelved", stop_reason="春", stop_holder="claude")
    assert _handouts() == [("close", touched, "shelved")]


def test_a_pinned_stalled_work_is_left():
    work = _work("大事な作業", 90)
    assert "error" not in add_pin("activity", _work("ほかの作業"), "activity", work)
    assert _open() == ""


def _decisions() -> tuple[int, int]:
    topic = add_topic(title="話題", description="d", tags=["domain:chat"])["topic_id"]
    return tuple(add_decision(topic_id=topic, decision=f"棚は{c}にする", reason="r")["decision_id"] for c in "赤青")


def test_two_decisions_left_in_conflict():
    old, new = _decisions()
    result = add_relation("decision", new, [{"type": "decision", "ids": [old]}], relation_type="destabilizes")
    assert "error" not in result, result
    _run("UPDATE decision_supersedes SET created_at = ?", _ago(8))
    text = _open()
    assert f"resolve_destabilization({new}, {old}" in text and "棚は赤にする" in text and "棚は青にする" in text
    assert "error" not in _call(
        "resolve_destabilization", source_decision_id=new, target_decision_id=old, resolution="reaffirmed", note="両立"
    )
    assert _handouts() == [("conflict", new, "done")]


def test_a_conflict_reply_left_unsettled():
    decision, _ = _decisions()
    work = _work("棚を青く塗る")
    _run(
        "INSERT INTO warnings (decision_id, role, activity_id, verdict, reason, replied_at) "
        "VALUES (?, 'partner', ?, 'conflict', '青で進めている', ?)", decision, work, _ago(8),
    )
    text = _open()
    assert "青で進めている" in text and f"check_in({work})" in text
    assert "error" not in _call("update_activity", activity_id=work, status="shelved")
    assert _handouts()[0][2] == "shelved"


def test_kinds_take_turns_and_the_longest_waits_come_first(monkeypatch):
    newer, older = _work("新しい方"), _work("古い方")
    goals = {name: _goal(work, ("claude", "satisfied")) for name, work in (("new", newer), ("old", older))}
    _age(newer, 8)
    _age(older, 20)
    ask = _ask(_work("壁を塗る"), 31, ask_type="taste", risks=[])
    for i in range(1, 5):
        _open()
        _window(monkeypatch, f"w{i}")
    assert [h[:2] for h in _handouts()] == [("judge", goals["old"]), ("ask", ask), ("judge", goals["new"])]


def test_an_untouched_one_comes_back_after_a_week_then_once_a_month(monkeypatch):
    work = _work("棚を組む")
    _goal(work, ("claude", "satisfied"))
    _age(work, 100)
    tries = []
    for i, days in enumerate((6, 8, 8, 8, 31)):
        _open()
        tries.append(len(_handouts()))
        _run("UPDATE tidy_handouts SET shown_at = datetime('now', ?)", f"-{days} days")
        _window(monkeypatch, f"w{i + 1}")
    _open()
    tries.append(len(_handouts()))
    assert tries == [1, 1, 2, 3, 3, 4]
    assert _handouts()[0][2] == "unhandled"


def test_one_window_gets_one_item():
    for name in ("棚", "机"):
        work = _work(name)
        _goal(work, ("claude", "satisfied"))
        _age(work, 8)
    assert _open()
    assert _open() == ""


def test_connections_without_an_id_get_one_an_hour(monkeypatch):
    for name in ("棚", "机"):
        work = _work(name)
        _goal(work, ("claude", "satisfied"))
        _age(work, 8)
    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers", lambda **_: {"mcp-session-id": "c"})
    assert _open()
    assert _open() == ""
    _run("UPDATE tidy_handouts SET shown_at = datetime('now', '-61 minutes')")
    assert _open()


def test_windows_with_a_set_job_and_the_switch(monkeypatch):
    work = _work("棚を組む")
    _goal(work, ("claude", "satisfied"))
    _age(work, 8)
    _window(monkeypatch, "auto", mode="headless")
    assert _open() == ""
    _window(monkeypatch, "w1")
    monkeypatch.setattr(config, "TIDY", False)
    assert _open() == ""
    assert _handouts() == []


def test_the_longest_text_of_every_kind_fits_the_budget(monkeypatch):
    """切り詰めで道具の書き方が消えないよう、どの種類も長い中身で予算に収まる。"""
    monkeypatch.setattr(config, "AUTOCLOSE_KEEP_DOMAINS", frozenset({"calm"}))
    long = "長" * 34
    ids = [_work(f"{long}{i}") for i in range(4)]
    goal_id = _goal(ids[0], ("claude", "satisfied"), *[("human", "open")] * 5)
    for other in ids[1:]:
        assert "error" not in goal_service.set_goal(other, {"goal_id": goal_id})
    _run("UPDATE goals SET statement = ?", "棚" * 300)
    _run("UPDATE goal_conditions SET statement = ?", "条" * 300)
    for i in ids:
        _age(i, 10)
    kept = _work(long, tags=["domain:calm", "intent:fix"])
    _ask(kept, 40, question="問" * 400)
    _run("INSERT INTO ask_blocks (ask_id, activity_id) SELECT id, ? FROM asks", _work(f"{long}9"))
    old, new = _decisions()
    add_relation("decision", new, [{"type": "decision", "ids": [old]}], relation_type="destabilizes")
    _run("UPDATE decision_supersedes SET created_at = ?", _ago(8))
    _run("UPDATE decisions SET decision = ?", "決" * 400)
    stop = _work(f"{long}8")
    _run("UPDATE activities SET stop_reason = ?, stop_holder = 'human', stop_reason_at = ? WHERE id = ?", "待" * 400, _ago(40), stop)
    _run(
        "INSERT INTO warnings (decision_id, role, activity_id, verdict, reason, replied_at) "
        "VALUES (?, 'partner', ?, 'conflict', ?, ?)", new, stop, "違" * 400, _ago(8),
    )
    stalled = _work(f"{long}7", 90)
    _run("UPDATE activities SET updated_at = datetime('now', '-1 day') WHERE id = ?", stalled)
    for i in range(1, 8):
        text = _open()
        assert len(text) <= config.INJECTION_BUDGET_TIDY_CHARS and "省略" not in text, text
        _window(monkeypatch, f"w{i}")
    assert {h[0] for h in _handouts()} == {"ask", "confirm", "conflict", "unsettled", "stop", "close"}


def test_many_reopened_auto_closes_ask_for_upkeep():
    work = _work("棚を組む")
    for i in range(20):
        _run("INSERT INTO auto_closes (activity_id, kind, status, reopened_at) VALUES (?, 'stale', 'shelved', ?)",
             work, _ago(1) if i < 5 else None)
    status = _call("get_mechanism_status", name="auto-close")
    assert status["upkeep"] == []
    assert status["mechanisms"][0]["reopened"] == {"recent": 5, "total": 5, "closed_total": 20}
    _run("UPDATE auto_closes SET reopened_at = CURRENT_TIMESTAMP WHERE id <= 6")
    assert "20件のうち6件" in _call("get_mechanism_status", name="auto-close")["upkeep"][0]["what"]
