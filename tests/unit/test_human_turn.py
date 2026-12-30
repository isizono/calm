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
)
from src.services import work_board_service as wb
from src.services.activity_service import add_activity, update_activity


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
    _ask("何日ぶん残す？", aid, risks=["cost"])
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
    ask_id = _ask("AとBどっち？", aid, ask_type="taste")["id"]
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
    _ask("止めてよい？", waiting, risks=["irreversible"])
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


# ---- 人の手が要るものが人の番から落ちないこと ----


def _quiet() -> None:
    _sql("UPDATE activities SET last_heartbeat_at = NULL")


def _item(aid: int) -> dict:
    return next(a for a in wb.get_work_board()["activities"] if a["id"] == aid)


def _human_ids() -> list[int]:
    return [a["id"] for a in wb.get_work_board_summary(holder="human")["activities"]]


@pytest.mark.parametrize("other", ["untouched", "external", "human"])
def test_question_comes_back_to_the_human_when_claude_can_only_wait(other):
    """Claudeの条件が残っていても、待つ相手がClaudeの動かせない作業だけなら、人の問いを埋もれさせない。"""
    aid, child = _act("切り替え"), _act("待つ相手", status="pending" if other == "untouched" else "in_progress")
    _goal(aid, ("相手が済む", "claude", child))
    if other != "untouched":
        _goal(child, ("返事が来る", other))
    _ask("切り替えてよい？", aid)
    _quiet()

    item = _item(aid)

    assert (item["stop"]["kind"], item["stop"]["holder"], item["stop"]["reason"]) == ("ask", "human", "切り替えてよい？")
    assert "human_waits" not in item["stop"]
    assert aid in _human_ids()


def test_question_comes_back_through_a_chain_of_waiting_works():
    top, middle, last = _act("上"), _act("中"), _act("下", status="pending")
    _goal(top, ("中が済む", "claude", middle))
    _goal(middle, ("下が済む", "claude", last))
    _ask("上の問い", top)
    _ask("中の問い", middle)
    _quiet()

    assert [_stop(i)["kind"] for i in (top, middle)] == ["ask", "ask"]
    # 下が動けば、どちらもClaudeの番（人の待ちは添える）
    update_activity(last, status="in_progress")
    _quiet()
    assert [_stop(i)["holder"] for i in (top, middle)] == ["claude", "claude"]
    assert _stop(top)["human_waits"]["first"] == "上の問い"


def test_external_wait_does_not_hide_the_question_nor_claude_work():
    aid = _act("申し込み")
    _goal(aid, ("書類が揃う", "claude"), ("先方の返事が来る", "external"))
    _ask("どの案で出す？", aid)
    _quiet()
    assert (_stop(aid)["kind"], _stop(aid)["holder"]) == ("working", "claude")

    _sql("UPDATE goal_conditions SET state = 'satisfied', last_satisfied_at = CURRENT_TIMESTAMP WHERE actor = 'claude'")
    assert (_stop(aid)["kind"], _stop(aid)["holder"]) == ("ask", "human")


def test_child_the_human_does_is_the_humans_turn_and_counted():
    parent, by_hand, plain = _act("[統合] 親"), _act("配線する", status="pending"), _act("後でやる", status="pending")
    _goal(parent, ("配線が済む", "human", by_hand))
    _quiet()

    child = _item(by_hand)
    assert (child["stop"]["kind"], child["stop"]["holder"], child["stop"]["reason"]) == ("idle", "human", "人がやる作業")
    assert child["stuck"] is True and by_hand in _human_ids()
    assert human_queue_total() == 1
    # 着手していないだけの作業は人の番にしない
    assert (_stop(plain)["holder"], _item(plain)["stuck"]) == ("none", False)

    # 子に問いがあれば問いの側で1件。Claudeが着手したら人の作業ではない
    ask_id = _ask("どの口につなぐ？", by_hand)["id"]
    assert human_queue_total() == 1
    ask_service.withdraw_ask(ask_id, "済んだ", session_id="s")
    update_activity(by_hand, status="in_progress")
    assert human_queue_total() == 0


def test_human_reason_on_untouched_work_stays_in_the_default_list():
    aid = _act("機械を開ける", status="pending")
    _sql(
        "UPDATE activities SET stop_reason = '電源を入れてもらう', stop_holder = 'human', stop_reason_source = 'worker', "
        "stop_reason_at = datetime('now') WHERE id = ?",
        (aid,),
    )
    _quiet()

    assert _item(aid)["stuck"] is True
    assert _human_ids() == [aid]
    assert wb.get_work_board_summary()["stuck_by_holder"] == {"human": 1}


def test_halted_window_keeps_that_the_reason_was_a_human_turn():
    aid = _act("移す")
    _stopped_window(aid, ended_reason="ttl")
    _sql("UPDATE activities SET stop_holder = 'human', stop_reason = '許可を待つ' WHERE id = ?", (aid,))

    stop = _stop(aid)

    assert (stop["kind"], stop["holder"], stop["stale_reason"]) == ("halted", "external", "許可を待つ")
    assert stop["reason"].startswith("止まる前は人の番: 許可を待つ")


def test_halted_window_does_not_hide_an_open_question():
    aid = _act("移す")
    _goal(aid, ("移る", "claude"))
    _ask("古い方を消してよい？", aid, risks=["irreversible"])
    _stopped_window(aid, ended_reason="ttl")

    stop = _stop(aid)

    assert (stop["kind"], stop["holder"], stop["reason"]) == ("ask", "human", "古い方を消してよい？")
    assert "stale_reason" not in stop


def test_reason_with_a_check_is_not_dropped_when_the_window_dies():
    aid = _act("移す")
    _stopped_window(aid, ended_reason="ttl")
    _sql("UPDATE activities SET stop_check_target = 'pr:1', stop_check_done = 'merged' WHERE id = ?", (aid,))

    assert (_stop(aid)["kind"], _stop(aid)["reason"]) == ("stalled", "返事を待つ")


def test_human_condition_left_after_its_question_was_closed_is_counted():
    aid = _act("見てもらう")
    _goal(aid, ("動く", "claude"))
    _sql("UPDATE goal_conditions SET state = 'satisfied', last_satisfied_at = CURRENT_TIMESTAMP")
    ask_id = _ask("見た？", aid)["id"]  # 人の条件が足され、この問いに結ばれる
    assert human_queue_total() == 1
    _sql(
        "UPDATE asks SET status = 'dismissed', triage = 'dismiss', answer_body = '見た', answered_at = CURRENT_TIMESTAMP, "
        "triaged_at = CURRENT_TIMESTAMP WHERE id = ?",
        (ask_id,),
    )
    _quiet()

    assert _stop(aid)["holder"] == "human"
    assert human_queue_total() == 1


# ---- 期限 ----


def test_due_date_is_checked_and_a_repost_moves_it():
    aid = _act("作業")
    for bad in ("12/31", "2026-02-30", "20261231", 20261231, ""):
        result = ask_service.add_ask("問い", [aid], ["domain:test"], due_on=bad)
        assert result["error"]["code"] == "VALIDATION_ERROR", bad
    assert _sql("SELECT COUNT(*) FROM asks")[0][0] == 0

    first = _ask("どっち？", aid, due_on="2027-01-10", risks=["cost"])["id"]
    assert _ask("どっち？", aid)["id"] == first
    assert _sql("SELECT due_on FROM asks")[0][0] == "2027-01-10"
    _ask("どっち？", aid, due_on="2027-02-01")
    row = _sql("SELECT due_on, risks FROM asks")[0]
    assert tuple(row) == ("2027-02-01", '["cost"]')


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
        "undo": _ask("戻せない", works["undo"], risks=["irreversible"])["id"],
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
    _ask("聞く", asked, risks=["cost"])  # 条件に結ばれても1件
    _goal(by_hand, ("機械につなぐ", "human"))
    _goal(both, ("見てもらう", "human"))
    _ask("二つめ", both)
    _goal(closed, ("残った", "human"))
    update_activity(closed, status="shelved")

    want = {"total": 4, "asks": 2, "conditions": 2}

    assert wb.get_work_board()["human_waiting"] == want
    assert wb.get_work_board_summary()["human_waiting"] == want
    assert get_asks_tool()["human_waiting"] == want
    assert overview_service.get_overview()["awaiting_human"]["human_waiting"] == want
    assert "human_waiting" not in get_asks_tool(status=None)


def test_recent_stays_the_default_order_outside_open_questions():
    aid = _act("作業")
    first = _ask("先", aid, risks=["irreversible"])["id"]
    second = _ask("後", aid)["id"]

    assert [a["id_raw"] for a in get_asks_tool(status=None)["asks"]] == [second, first]
    assert [a["id_raw"] for a in get_asks_tool()["asks"]] == [first, second]
    page = get_asks_tool(limit=1, offset=1)
    assert ([a["id_raw"] for a in page["asks"]], page["total_count"]) == ([second], 2)


# ---- 作業ボードの人の番と、askの一覧の並びが揃うこと ----


def _human_reason(aid: int, reason: str, days: int) -> None:
    at = f"-{days} days"
    _sql(
        "UPDATE activities SET updated_at = datetime('now', ?), last_heartbeat_at = NULL, stop_reason = ?, "
        "stop_holder = 'human', stop_reason_source = 'worker', stop_reason_at = datetime('now', ?) WHERE id = ?",
        (at, reason, at, aid),
    )


def _board_order(*aids: int) -> list[int]:
    """人の番の並びから、指定の作業だけを抜き出す。"""
    return [i for i in _human_ids() if i in aids]


def test_question_blocking_two_works_weighs_the_same_on_the_board_as_in_the_list():
    older, first, second = _act("前から聞いている"), _act("片方"), _act("もう片方")
    old = _ask("古い問い", older)["id"]
    shared = _ask("2つに効く問い", first, second)["id"]
    _wait_since(old, 9)

    listed = get_asks_tool()["asks"]

    assert [a["id_raw"] for a in listed] == [shared, old]
    assert _human_ids() == [first, second, older]
    assert _stop(first)["order_reason"] == _stop(second)["order_reason"] == listed[0]["order_reason"] == "2件を止めている"


def test_board_leads_with_the_question_that_decides_the_rank():
    both, other = _act("問いが2つ"), _act("もう片方")
    alone = _ask("古い問い", both)["id"]
    _ask("2つに効く問い", both, other)
    _wait_since(alone, 9)

    item = _item(both)

    assert (item["stop"]["rank"], item["stop"]["reason"]) == (1, "2つに効く問い")
    assert [a["question"] for a in item["asks"]] == ["2つに効く問い", "古い問い"]


def test_equally_heavy_questions_keep_the_list_order_on_the_board():
    works = [_act(f"作業{n}") for n in range(3)]
    asks = {_ask(f"問い{n}", aid)["id"]: aid for n, aid in enumerate(works)}

    assert _human_ids() == [asks[a["id_raw"]] for a in get_asks_tool()["asks"]]


def test_asked_work_comes_before_work_that_only_has_a_reason_or_a_condition():
    noted, by_hand, asked = _act("急がない"), _act("見てもらう"), _act("聞いた")
    _goal(by_hand, ("見る", "human"))
    _sql("UPDATE goal_conditions SET created_at = datetime('now', '-20 days')")
    _ask("どっち？", asked)
    _quiet()
    _human_reason(noted, "急がない。話が出たら再開", 30)

    assert _human_ids() == [asked, noted, by_hand]


def test_work_holding_up_others_still_comes_before_a_question_that_holds_up_one():
    noted, waiting, asked = _act("機械を開ける"), _act("待つ作業"), _act("聞いた")
    relation_service.add_relation(
        "activity", waiting, [{"type": "activity", "ids": [noted]}], relation_type="depends_on",
    )
    _ask("どっち？", asked)
    _human_reason(noted, "電源を入れてもらう", 1)

    assert _board_order(noted, asked) == [noted, asked]


def test_an_old_condition_beside_a_new_question_does_not_lift_the_work_over_older_questions():
    mixed, older = _act("条件と問い"), _act("前から聞いている")
    _goal(mixed, ("見てもらう", "human"))
    _sql("UPDATE goal_conditions SET created_at = datetime('now', '-30 days')")
    _ask("新しい問い", mixed)
    _wait_since(_ask("古い問い", older)["id"], 5)
    _quiet()

    assert _board_order(mixed, older) == [older, mixed]


def test_work_sharing_a_goal_with_the_asked_one_counts_as_asked():
    asked, partner, noted = _act("聞いた"), _act("goalを分け合う"), _act("急がない")
    _goal(asked, ("動く", "claude"))
    _sql("UPDATE goal_conditions SET state = 'satisfied', last_satisfied_at = CURRENT_TIMESTAMP")
    _sql("INSERT INTO goal_activities (goal_id, activity_id) SELECT goal_id, ? FROM goal_activities", (partner,))
    _ask("どっち？", asked)
    _quiet()
    _human_reason(noted, "急がない", 30)

    assert _human_ids() == [asked, partner, noted]
