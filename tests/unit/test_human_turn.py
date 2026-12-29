"""本人が答える番の絞り込み・並べ方・数え方（盤・askの一覧・全体の一覧で同じになること）のテスト。"""
from datetime import UTC, datetime, timedelta

import pytest

from src.db import get_connection
from src.main import get_asks as get_asks_tool
from src.services import (
    ask_service,
    goal_service,
    human_queue,
    overview_service,
    relation_service,
    workflow_audit_service,
)
from src.services import work_board_service as wb
from src.services.activity_service import add_activity, update_activity
from src.services.decision_service import add_decisions
from src.services.topic_service import add_topic


@pytest.fixture(autouse=True)
def _db(temp_db):
    return temp_db


def _act(title: str, status: str = "in_progress") -> int:
    aid = add_activity(title=title, description="背景", tags=["domain:test"], check_in=False)["activity_id"]
    if status != "pending":
        update_activity(aid, status=status)
    return aid


def _goal(aid: int, *conditions: tuple) -> None:
    items = [
        {"statement": text, "actor": actor, **({"bound": {"type": "activity", "id": bound}} if bound else {})}
        for text, actor, bound in ((*c, None)[:3] for c in conditions)
    ]
    result = goal_service.set_goal(aid, {"new": {"handle": f"g-{aid}", "statement": "終わる", "conditions": items}})
    assert "error" not in result, result


def _ask(question: str, *blocks: int, **kwargs) -> dict:
    result = ask_service.add_ask(question, list(blocks), ["domain:test"], **kwargs)
    assert "error" not in result, result
    return result


def _sql(sql: str, params: tuple = ()) -> list:
    conn = get_connection()
    try:
        rows = conn.execute(sql, params).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def _wait_since(ask_id: int, days: int) -> None:
    _sql("UPDATE asks SET first_seen_at = datetime('now', ?) WHERE id = ?", (f"-{days} days", ask_id))


def _stop(aid: int) -> dict:
    return next(a for a in wb.get_work_board()["activities"] if a["id"] == aid)["stop"]


def _day(offset: int) -> str:
    return (datetime.now().date() + timedelta(days=offset)).isoformat()


# ---- 誰の番か ----


def test_claude_keeps_the_turn_while_its_own_condition_is_open():
    aid = _act("ログを分ける")
    _goal(aid, ("日ごとに分かれる", "claude"))
    _ask("何日ぶん残す？", aid, stakes=["cost"])
    _sql("UPDATE activities SET last_heartbeat_at = NULL")

    item = next(a for a in wb.get_work_board()["activities"] if a["id"] == aid)

    assert (item["stop"]["kind"], item["stop"]["holder"]) == ("working", "claude")
    assert item["stop"]["human_waits"] == {"count": 1, "first": "何日ぶん残す？"}
    assert item["stop"]["reason"] == "Claudeの残り: 日ごとに分かれる"
    assert item["stuck"] is True

    condition = next(c for c in item["goal"]["conditions"] if c["actor"] == "claude")
    _sql("UPDATE goal_conditions SET state = 'satisfied', last_satisfied_at = CURRENT_TIMESTAMP WHERE id = ?", (condition["id"],))
    assert (_stop(aid)["kind"], _stop(aid)["holder"]) == ("ask", "human")


def test_claude_condition_bound_to_the_same_question_is_not_work_left():
    aid = _act("配色を決める")
    _goal(aid, ("配色が決まる", "claude"))
    ask_id = _ask("AとBどっち？", aid, stakes=["taste"])["id"]
    _sql("UPDATE goal_conditions SET bound_type = 'ask', bound_id = ? WHERE actor = 'claude'", (ask_id,))

    assert _stop(aid)["holder"] == "human"


def test_writing_a_human_reason_still_hands_a_stalled_work_to_the_human():
    aid = _act("切り替え")
    _goal(aid, ("切り替わる", "claude"), ("許可が出る", "human"))
    _sql(
        "UPDATE activities SET updated_at = datetime('now', '-2 days'), last_heartbeat_at = NULL, stop_reason = '許可が先', "
        "stop_holder = 'human', stop_reason_source = 'worker', stop_reason_at = datetime('now', '-2 days') WHERE id = ?",
        (aid,),
    )

    assert (_stop(aid)["holder"], _stop(aid)["reason"]) == ("human", "許可が先")


def test_parent_stays_with_claude_when_only_one_child_waits_for_the_human():
    parent, waiting, moving = _act("[統合] 親"), _act("待つ子"), _act("進む子")
    _goal(parent, ("待つ子が済む", "claude", waiting), ("進む子が済む", "claude", moving))
    _ask("止めてよい？", waiting, stakes=["irreversible"])
    _sql("UPDATE activities SET last_heartbeat_at = NULL")

    stop = _stop(parent)

    assert (stop["kind"], stop["holder"]) == ("children", "claude")
    assert stop["root_holders"] == {"claude": 1, "human": 1}
    assert stop["root_causes"] == [moving, waiting]

    update_activity(moving, status="completed")
    _sql("UPDATE goal_conditions SET state = 'satisfied', last_satisfied_at = CURRENT_TIMESTAMP WHERE bound_id = ?", (moving,))
    assert _stop(parent)["holder"] == "human"


# ---- 窓が止まった ----


def _stopped_window(aid: int, *, ended_reason: str | None, beat: str = "-20 hours") -> None:
    _sql(
        "UPDATE activities SET updated_at = datetime('now', '-1 days'), last_heartbeat_at = NULL, stop_reason = '返事を待つ', "
        "stop_holder = 'claude', stop_reason_source = 'worker', stop_reason_at = datetime('now', '-1 days') WHERE id = ?",
        (aid,),
    )
    ended = None if ended_reason is None else datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    _sql(
        "INSERT INTO sessions (session_id, id_kind, last_checkin_activity_id, last_heartbeat_at, ended_at, ended_reason) "
        "VALUES (?, 'bridge', ?, datetime('now', ?), ?, ?)",
        (f"w{aid}{ended_reason}{beat}", aid, beat, ended, ended_reason),
    )


@pytest.mark.parametrize("ended_reason", ["ttl", "stale_on_startup", None])
def test_window_lost_after_writing_the_reason_is_halted(ended_reason):
    aid = _act("移す")
    _stopped_window(aid, ended_reason=ended_reason)

    stop = _stop(aid)

    assert (stop["kind"], stop["holder"], stop["label"]) == ("halted", "external", "窓が止まった")
    assert stop["stale_reason"] == "返事を待つ"
    assert stop["can_claude_act"] is None


@pytest.mark.parametrize("case", ["closed", "superseded", "beat_before_reason", "another_window_alive"])
def test_reason_is_kept_when_the_window_did_not_die_after_it(case):
    aid = _act("移す")
    if case in ("closed", "superseded"):
        _stopped_window(aid, ended_reason={"closed": "unregister"}.get(case, case))
    elif case == "beat_before_reason":
        _stopped_window(aid, ended_reason="ttl", beat="-30 hours")
    else:
        _stopped_window(aid, ended_reason="ttl")
        _sql(
            "INSERT INTO sessions (session_id, id_kind, last_checkin_activity_id, last_heartbeat_at) "
            "VALUES ('alive', 'bridge', ?, datetime('now'))",
            (aid,),
        )

    assert (_stop(aid)["kind"], _stop(aid)["reason"]) == ("stalled", "返事を待つ")


# ---- 人に聞くほどではない問い ----


def test_minor_question_is_settled_by_claude_and_never_reaches_the_human():
    aid = _act("掃除を足す")
    _goal(aid, ("掃除が動く", "claude"))
    result = _ask("名前の頭は？", aid, stakes=[], recommended="tmp-")
    _sql("UPDATE activities SET last_heartbeat_at = NULL")

    assert result["needs_human"] is False
    assert f"answers_asks=[{result['id']}]" in result["next_step"]
    assert result["goal_conditions"] == []
    assert _sql("SELECT notify_wanted FROM asks")[0][0] == 0
    stop = _stop(aid)
    assert (stop["kind"], stop["holder"], stop["reason"]) == ("settle", "claude", "名前の頭は？（おすすめ: tmp-）")
    assert get_asks_tool()["asks"] == []
    assert get_asks_tool()["human_waiting"] == {"total": 0, "asks": 0, "conditions": 0, "settle_by_claude": 1}
    assert [a["id_raw"] for a in get_asks_tool(blocking_activity_id=aid)["asks"]] == [result["id"]]
    assert overview_service.get_overview()["awaiting_human"]["items"] == []

    topic = add_topic("t", "d", ["domain:test"])["topic_id"]
    created = add_decisions([{
        "topic_id": topic, "decision": "頭はtmp-にする", "reason": "ほかと揃う",
        "answers_asks": [result["id"]], "ask": {"decided_by": "claude"},
    }])
    assert not created.get("errors"), created
    row = _sql("SELECT status, decided_by FROM asks")[0]
    assert (row["status"], row["decided_by"]) == ("promoted", "claude")


def test_minor_question_needs_a_recommendation_and_valid_values():
    aid = _act("作業")
    for kwargs in (
        {"stakes": []}, {"stakes": ["big"]}, {"stakes": "cost"}, {"due_on": "12/31"}, {"due_on": "2026-02-30"},
        {"stakes": [], "recommended": "x", "kind": "meta"},
    ):
        result = ask_service.add_ask("問い", [aid], ["domain:test"], **kwargs)
        assert result["error"]["code"] == "VALIDATION_ERROR", kwargs
    assert _sql("SELECT COUNT(*) FROM asks")[0][0] == 0


def test_an_open_question_can_be_reclassified_both_ways():
    aid = _act("作業")
    _goal(aid, ("動く", "claude"))
    first = _ask("どっち？", aid, choices=["A", "B"])
    assert "stakes_hint" in first
    assert human_queue_total() == 1

    # 積み直した側の選択肢に無い推奨は使わない
    bad = ask_service.add_ask("どっち？", [aid], ["domain:test"], stakes=[], recommended="C")
    assert bad["error"]["code"] == "VALIDATION_ERROR"

    minor = _ask("どっち？", aid, stakes=[], recommended="A")
    assert (minor["id"], minor["needs_human"]) == (first["id"], False)
    assert _sql("SELECT actor FROM goal_conditions WHERE bound_type = 'ask'")[0][0] == "claude"
    assert human_queue_total() == 0
    # 分類を渡さない積み直しでは変わらない
    assert _ask("どっち？", aid)["needs_human"] is False

    back = _ask("どっち？", aid, stakes=["design"], due_on="2027-01-10")
    assert "needs_human" not in back and "stakes_hint" not in back
    assert _sql("SELECT actor FROM goal_conditions WHERE bound_type = 'ask'")[0][0] == "human"
    row = _sql("SELECT notify_wanted, due_on, recommended FROM asks")[0]
    assert tuple(row) == (1, "2027-01-10", "A")
    assert human_queue_total() == 1


def human_queue_total() -> int:
    conn = get_connection()
    try:
        return human_queue.human_waiting(conn)["total"]
    finally:
        conn.close()


# ---- 並べ方と件数 ----


def test_order_is_deadline_then_blocked_work_then_irreversible_then_waiting_days():
    works = {k: _act(k) for k in ("due", "wide", "undo", "far", "old", "new")}
    leaf, plan = _act("待つ作業"), _act("[統合] 計画")
    relation_service.add_relation(
        "activity", leaf, [{"type": "activity", "ids": [works["wide"]]}], relation_type="depends_on",
    )
    _goal(plan, ("待つ作業が済む", "claude", leaf))
    asks = {
        "new": _ask("新しい", works["new"])["id"],
        "old": _ask("古い", works["old"])["id"],
        "far": _ask("期限が先", works["far"], due_on=_day(30))["id"],
        "undo": _ask("戻せない", works["undo"], stakes=["irreversible"])["id"],
        "wide": _ask("広く止める", works["wide"])["id"],
        "due": _ask("期限が近い", works["due"], due_on=_day(1))["id"],
    }
    _wait_since(asks["old"], 5)
    expected = ["due", "wide", "undo", "far", "old", "new"]

    listed = get_asks_tool()["asks"]
    assert [a["id_raw"] for a in listed] == [asks[k] for k in expected]
    due = datetime.fromisoformat(_day(1))
    assert [a.get("order_reason") for a in listed] == [
        f"期限{due.month}/{due.day}", "3件を止めている", "取り消せない", None, None, None,
    ]

    summary = wb.get_work_board_summary(holder="human")
    own = [a for a in summary["activities"] if a["stop"]["kind"] == "ask"]
    assert [a["id"] for a in own] == [works[k] for k in expected]
    # 根っこを待つだけの作業は、人が直接手を打てる作業の後
    assert [a["id"] for a in summary["activities"][len(own):]] == [leaf, plan]
    assert [a["stop"].get("order_reason") for a in own][:3] == [a["order_reason"] for a in listed[:3]]


def test_overdue_question_says_so_and_resting_work_is_not_counted_as_blocked():
    resting = _act("寝かせた", status="snoozed")
    moving = _act("動く")
    late = _ask("過ぎた", moving, due_on=_day(-2))["id"]
    _ask("寝かせた方", resting)

    first, second = get_asks_tool()["asks"]

    assert first["id_raw"] == late and first["order_reason"].endswith("を過ぎた")
    assert "order_reason" not in second


def test_the_same_count_comes_from_board_asks_and_overview():
    asked, by_hand, both, closed = _act("聞いた"), _act("人の作業"), _act("両方"), _act("閉じた")
    _goal(asked, ("動く", "claude"))
    _ask("聞く", asked, stakes=["cost"])  # 条件に結ばれても1件
    _goal(by_hand, ("機械につなぐ", "human"))
    _goal(both, ("見てもらう", "human"))
    _ask("二つめ", both)
    _ask("小さい", asked, stakes=[], recommended="x")
    _goal(closed, ("残った", "human"))
    update_activity(closed, status="shelved")

    want = {"total": 4, "asks": 2, "conditions": 2, "settle_by_claude": 1}

    assert wb.get_work_board()["human_waiting"] == want
    assert wb.get_work_board_summary()["human_waiting"] == want
    assert get_asks_tool()["human_waiting"] == want
    assert overview_service.get_overview()["awaiting_human"]["human_waiting"] == want
    assert "human_waiting" not in get_asks_tool(status=None)


def test_recent_stays_the_default_order_outside_open_questions():
    aid = _act("作業")
    first = _ask("先", aid, stakes=["irreversible"])["id"]
    second = _ask("後", aid)["id"]

    assert [a["id_raw"] for a in get_asks_tool(status=None)["asks"]] == [second, first]
    assert [a["id_raw"] for a in get_asks_tool()["asks"]] == [first, second]
    page = get_asks_tool(limit=1, offset=1)
    assert ([a["id_raw"] for a in page["asks"]], page["total_count"]) == ([second], 2)


def test_audit_does_not_age_questions_claude_settles():
    aid = _act("作業")
    _ask("小さい", aid, stakes=[], recommended="x")
    conn = get_connection()
    try:
        window = workflow_audit_service._Window(now=datetime.now(UTC), days=30)
        detection = workflow_audit_service._detect_human_wait_age(conn, window, None)
    finally:
        conn.close()
    assert detection.values == {"human_wait_age": 0}
