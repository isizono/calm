"""作業ボードのサービス（止まり方の判定・根っこ・どこまでやったか・条件の解決）のテスト。"""
from datetime import UTC, datetime, timedelta

import pytest

from src.db import get_connection
from src.services import ask_service, goal_service, relation_service
from src.services import work_board_service as wb
from src.services.activity_service import add_activity, update_activity


@pytest.fixture
def db(temp_db):
    return temp_db


def _act(title: str, status: str | None = None, description: str = "背景") -> int:
    aid = add_activity(title=title, description=description, tags=["domain:test"], check_in=False)["activity_id"]
    if status:
        update_activity(aid, status=status)
    return aid


def _goal(aid: int, handle: str, conditions: list[dict]) -> None:
    result = goal_service.set_goal(aid, {"new": {"handle": handle, "statement": "終わる", "conditions": conditions}})
    assert "error" not in result, result


def _sql(sql: str, params: tuple = ()) -> None:
    conn = get_connection()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _log(aid: int, title: str, content: str, ago: str = "-1 hours") -> None:
    conn = get_connection()
    try:
        cur = conn.execute(
            "INSERT INTO discussion_logs (title, content, created_at) VALUES (?, ?, datetime('now', ?))",
            (title, content, ago),
        )
        conn.execute(
            "INSERT INTO relations (source_type, source_id, target_type, target_id, relation_type) "
            "VALUES ('activity', ?, 'log', ?, 'related')",
            (aid, cur.lastrowid),
        )
        conn.commit()
    finally:
        conn.close()


def _board(**kwargs) -> dict[int, dict]:
    return {a["id"]: a for a in wb.get_work_board(**kwargs)["activities"]}


def test_open_ask_puts_the_activity_in_human_hands(db):
    aid = _act("TUIを書く", status="in_progress")
    ask_service.add_ask("配色は暗い背景前提でいい？", blocks=[aid], tags=["domain:test"])

    item = _board()[aid]

    assert item["stop"]["kind"] == "ask"
    assert item["stop"]["holder"] == "human"
    assert item["stop"]["reason"] == "配色は暗い背景前提でいい？"
    assert item["stuck"] is True
    assert [a["question"] for a in item["asks"]] == ["配色は暗い背景前提でいい？"]


def test_human_and_external_conditions_name_who_holds_the_work(db):
    human = _act("見てもらう", status="in_progress")
    _goal(human, "review", [{"statement": "依頼者に見てもらう", "actor": "human"}])
    external = _act("返事待ち", status="in_progress")
    _goal(external, "vendor", [{"statement": "ベンダーの回答", "actor": "external"}])

    board = _board()

    assert (board[human]["stop"]["kind"], board[human]["stop"]["holder"]) == ("human", "human")
    assert board[human]["stop"]["reason"] == "依頼者に見てもらう"
    assert (board[external]["stop"]["kind"], board[external]["stop"]["holder"]) == ("external", "external")


def test_dependency_chain_points_to_the_root_and_takes_its_holder(db):
    root = _act("根っこ", status="in_progress")
    ask_service.add_ask("どっちにする？", blocks=[root], tags=["domain:test"])
    middle = _act("真ん中")
    leaf = _act("末端")
    relation_service.add_relation("activity", middle, [{"type": "activity", "ids": [root]}], relation_type="depends_on")
    relation_service.add_relation("activity", leaf, [{"type": "activity", "ids": [middle]}], relation_type="depends_on")

    board = _board()

    assert board[leaf]["stop"]["kind"] == "dep"
    assert board[leaf]["stop"]["root_causes"] == [root]
    assert board[leaf]["stop"]["holder"] == "human"
    assert board[leaf]["stop"]["reason"] == f"#{root} 根っこ（人の回答待ち）"
    assert board[root]["blocks"] == [middle]
    assert board[leaf]["depends_on"] == [middle]


def test_children_wait_summarises_the_children_and_skips_done_ones(db):
    parent = _act("[orch] 親", status="in_progress")
    done = _act("済んだ子", status="completed")
    stalled = _act("止まった子", status="in_progress")
    _goal(
        parent,
        "orch",
        [
            {"statement": "済んだ子", "actor": "claude", "bound": {"type": "activity", "id": done}},
            {"statement": "止まった子", "actor": "claude", "bound": {"type": "activity", "id": stalled}},
        ],
    )
    _sql("UPDATE activities SET updated_at = datetime('now', '-2 days'), last_heartbeat_at = NULL WHERE id = ?", (stalled,))

    board = _board()

    parent_item = board[parent]
    assert parent_item["stop"]["kind"] == "children"
    assert parent_item["stop"]["root_causes"] == [stalled]
    assert parent_item["stop"]["holder"] == "claude"
    assert parent_item["children"] == [done, stalled]
    assert parent_item["children_summary"] == {"total": 2, "open": 1, "by_kind": {"done": 1, "stalled": 1}}
    assert board[done]["stop"]["kind"] == "done"
    assert board[stalled]["parents"] == [parent]
    # 完了は数に入れない
    assert "done" not in wb.get_work_board()["counts"]


def test_closed_child_with_open_condition_is_left_for_judging(db):
    parent = _act("[orch] 親", status="in_progress")
    child = _act("閉じた子", status="completed")
    _goal(parent, "orch2", [{"statement": "子", "actor": "claude", "bound": {"type": "activity", "id": child}}])

    item = _board()[parent]

    assert item["stop"]["kind"] == "judge"
    assert item["stop"]["reason"] == "子『閉じた子』は閉じたが、条件の判定がまだ"


def test_cycle_reports_no_root_instead_of_looping(db):
    a = _act("A")
    b = _act("B")
    _sql("INSERT INTO activity_dependencies (dependent_id, dependency_id) VALUES (?, ?), (?, ?)", (a, b, b, a))

    board = _board()

    assert board[a]["stop"]["kind"] == "dep"
    assert board[a]["stop"]["root_causes"] == []
    assert board[a]["stop"]["reason"] == "依存か親子が輪になっていて根っこが無い"


def test_working_stalled_live_and_idle_follow_the_last_touch(db):
    working = _act("動いている", status="in_progress")
    stalled = _act("止まっている", status="in_progress")
    live = _act("いま触っている", status="in_progress")
    idle = _act("未着手")
    now = datetime.now(UTC)
    _sql("UPDATE activities SET updated_at = ?, last_heartbeat_at = NULL WHERE id = ?",
         ((now - timedelta(hours=wb.STALLED_AFTER_HOURS + 1)).strftime("%Y-%m-%d %H:%M:%S"), stalled))
    _sql("UPDATE activities SET last_heartbeat_at = ? WHERE id = ?", (now.strftime("%Y-%m-%d %H:%M:%S"), live))

    board = _board()

    assert board[working]["stop"]["kind"] == "working"
    assert board[stalled]["stop"]["kind"] == "stalled"
    assert board[stalled]["hours_since_touch"] == wb.STALLED_AFTER_HOURS + 1
    assert board[live]["stop"]["kind"] == "live"
    assert board[idle]["stop"]["kind"] == "idle"
    assert board[idle]["stuck"] is False


def test_resting_activities_are_shown_only_when_asked(db):
    snoozed = _act("寝かせた", status="snoozed")

    assert snoozed not in _board()
    assert _board(include_resting=True)[snoozed]["stop"]["kind"] == "resting"


def test_last_log_and_daily_counts_come_from_related_logs(db):
    aid = _act("記録のある作業", status="in_progress")
    _log(aid, "古いログ", "x", "-3 days")
    _log(aid, "新しいログ", "y", "-1 hours")
    _log(aid, "同じ日のログ", "z", "-2 hours")

    item = _board()[aid]

    assert item["last_log"]["title"] == "新しいログ"
    assert len(item["log_days"]) == 14
    assert sum(item["log_days"]) == 3
    assert item["log_days"][-4] == 1  # 3日前


def test_progress_lists_logs_newest_first_and_finds_pr_and_branch(db):
    aid = _act("PRのある作業", status="in_progress", description="`feature/work-board` で進める")
    _log(aid, "描いた", "PRは https://github.com/isizono/calm/pull/12 にした", "-1 hours")
    _log(aid, "直した", "git checkout -b fix/narrow-layout。docs/spec/test-convention.md を読んだ", "-10 minutes")
    _sql("INSERT INTO sessions (session_id, id_kind, host, cwd, last_checkin_activity_id, last_checkin_at) "
         "VALUES ('s1', 'bridge', 'mini', '/repo/.trees/work-board', ?, datetime('now'))", (aid,))

    progress = wb.get_activity_progress(aid)

    assert [log["title"] for log in progress["logs"]] == ["直した", "描いた"]
    assert progress["log_count"] == 2
    assert progress["prs"] == [{"url": "https://github.com/isizono/calm/pull/12", "owner": "isizono", "repo": "calm", "number": 12}]
    assert progress["branches"] == ["feature/work-board", "fix/narrow-layout"]
    assert progress["sessions"][0]["cwd"] == "/repo/.trees/work-board"
    assert progress["sessions"][0]["ended"] is False


def test_progress_of_missing_activity_is_not_found(db):
    assert wb.get_activity_progress(999999)["error"]["code"] == "NOT_FOUND"


def test_resolve_condition_satisfies_a_human_wait_with_a_note(db):
    aid = _act("見てもらう", status="in_progress")
    _goal(aid, "review2", [{"statement": "依頼者に見てもらう", "actor": "human"}])
    condition_id = _board()[aid]["goal"]["conditions"][0]["id"]

    result = wb.resolve_condition(condition_id, "satisfied", "  ミーティングで見せた ")

    assert "error" not in result, result
    condition = _board()[aid]["goal"]["conditions"][0]
    assert (condition["state"], condition["note"]) == ("satisfied", "ミーティングで見せた")
    assert _board()[aid]["stop"]["kind"] == "judge"


@pytest.mark.parametrize(
    ("state", "note", "code"),
    [("done", "x", "VALIDATION_ERROR"), ("waived", "  ", "VALIDATION_ERROR"), ("waived", "x", "NOT_FOUND")],
)
def test_resolve_condition_rejects_bad_input(db, state, note, code):
    assert wb.resolve_condition(999999, state, note)["error"]["code"] == code


def _goal_id(aid: int) -> int:
    return _board()[aid]["goal"]["goal_id"]


def test_activities_sharing_a_goal_each_get_its_conditions_and_children(db):
    first = _act("前半", status="in_progress")
    _goal(first, "shared", [{"statement": "依頼者に見てもらう", "actor": "human"}])
    second = _act("後半", status="in_progress")
    assert "error" not in goal_service.set_goal(second, {"goal_id": _goal_id(first)})

    board = _board()

    for aid in (first, second):
        assert (board[aid]["stop"]["kind"], board[aid]["stop"]["holder"]) == ("human", "human")
        assert [c["statement"] for c in board[aid]["goal"]["conditions"]] == ["依頼者に見てもらう"]


def test_a_child_bound_by_two_conditions_is_counted_once(db):
    parent = _act("[orch] 親", status="in_progress")
    child = _act("子", status="in_progress")
    _goal(parent, "twice", [
        {"statement": "子その1", "actor": "claude", "bound": {"type": "activity", "id": child}},
        {"statement": "子その2", "actor": "claude", "bound": {"type": "activity", "id": child}},
    ])

    assert _board()[parent]["children"] == [child]


def test_reopened_goal_is_not_reported_as_left_open_after_judging(db):
    aid = _act("やり直す", status="in_progress")
    _goal(aid, "redo", [{"statement": "テストが通る", "actor": "claude"}])
    goal_id = _goal_id(aid)
    condition_id = _board()[aid]["goal"]["conditions"][0]["id"]
    goal_service.update_goal(goal_id, changes=[{"op": "set", "id": condition_id, "state": "satisfied", "note": "通った"}])
    assert "error" not in goal_service.judge_goal(goal_id, "achieved", note="済んだ")
    assert "error" not in goal_service.update_goal(goal_id, reopen_reason="落ちるテストが見つかった")
    update_activity(aid, status="in_progress")

    item = _board()[aid]

    assert item["stop"]["kind"] != "close"
    assert item["goal"]["closed"] is False


def test_human_condition_bound_to_a_record_is_claudes_to_mark(db):
    aid = _act("決めてもらう", status="in_progress")
    decision = _act("決定の代わりのactivity")  # 記録の実在は問わない（束縛の型だけで判定する）
    _goal(aid, "rec", [{"statement": "方針が決まる", "actor": "human", "bound": {"type": "activity", "id": decision}}])
    _sql("UPDATE goal_conditions SET bound_type = 'decision', bound_id = 1 WHERE statement = '方針が決まる'")

    item = _board()[aid]

    assert (item["stop"]["kind"], item["stop"]["holder"]) == ("judge", "claude")


def _single_condition(aid: int, handle: str, condition: dict) -> int:
    _goal(aid, handle, [condition])
    return _board()[aid]["goal"]["conditions"][0]["id"]


def test_resolve_condition_refuses_conditions_people_should_not_decide(db):
    claude = _single_condition(_act("a", status="in_progress"), "c1", {"statement": "実装", "actor": "claude"})
    child = _act("子", status="in_progress")
    bound = _single_condition(
        _act("b", status="in_progress"), "c2", {"statement": "子", "actor": "human", "bound": {"type": "activity", "id": child}}
    )
    ask_id = ask_service.add_ask("どっち？", blocks=[_act("聞いている")], tags=["domain:test"])["id"]
    asked = _single_condition(
        _act("c", status="in_progress"), "c3", {"statement": "答え", "actor": "human", "bound": {"type": "ask", "id": ask_id}}
    )

    for condition_id in (claude, bound, asked):
        assert wb.resolve_condition(condition_id, "waived", "要らない")["error"]["code"] == "CONFLICT"


def test_resolve_condition_refuses_a_closed_goal_instead_of_reporting_success(db):
    aid = _act("閉じた", status="in_progress")
    _goal(aid, "closed1", [{"statement": "見る", "actor": "human"}, {"statement": "作る", "actor": "claude"}])
    conditions = _board()[aid]["goal"]["conditions"]
    goal_id = _goal_id(aid)
    goal_service.update_goal(goal_id, changes=[
        {"op": "set", "id": c["id"], "state": "satisfied", "note": "済んだ"} for c in conditions
    ])
    assert "error" not in goal_service.judge_goal(goal_id, "achieved", note="もう十分")

    result = wb.resolve_condition(conditions[0]["id"], "satisfied", "見た")

    assert result["error"]["code"] == "CONFLICT"


def test_resting_relatives_are_not_counted_when_resting_is_hidden(db):
    parent = _act("[orch] 親", status="in_progress")
    child = _act("寝かせた子", status="in_progress")
    _goal(parent, "rest", [{"statement": "子", "actor": "claude", "bound": {"type": "activity", "id": child}}])
    update_activity(child, status="snoozed")

    board = wb.get_work_board()

    assert "resting" not in board["counts"]


def _stale(aid: int, hours: int) -> None:
    then = (datetime.now(UTC) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    _sql("UPDATE activities SET updated_at = ?, last_heartbeat_at = NULL WHERE id = ?", (then, aid))


def test_summary_lists_only_stuck_work_with_human_waits_first(db):
    stalled = _act("止まったClaudeの作業", status="in_progress")
    _stale(stalled, wb.STALLED_AFTER_HOURS + 5)
    asked = _act("人に聞いている作業", status="in_progress")
    ask_service.add_ask("どちらの案にする？", blocks=[asked], tags=["domain:test"])
    vendor = _act("ベンダー待ち", status="in_progress")
    _goal(vendor, "vendor2", [{"statement": "見積もりの返事", "actor": "external"}])
    _act("手付かず")
    _act("動いている", status="in_progress")

    summary = wb.get_work_board_summary()

    assert [a["id"] for a in summary["activities"]] == [asked, vendor, stalled]
    assert summary["total_count"] == 3
    first = summary["activities"][0]
    assert first["stop"] == {"kind": "ask", "label": "人の回答待ち", "holder": "human", "reason": "どちらの案にする？"}
    assert [a["question"] for a in first["asks"]] == ["どちらの案にする？"]
    # LLMに渡す形には本文・タグ・ログの棒などは載せない
    assert "description" not in first and "tags" not in first and "log_days" not in first
    assert "parents" not in first and "children_summary" not in first
    assert summary["activities"][2]["hours_since_touch"] == wb.STALLED_AFTER_HOURS + 5
    assert summary["stuck_by_holder"] == {"human": 1, "external": 1, "claude": 1}
    assert summary["counts"] == {"ask": 1, "external": 1, "stalled": 1, "idle": 1, "working": 1}


def test_summary_keeps_root_causes_parents_and_children_of_chained_waits(db):
    parent = _act("[orch] 親", status="in_progress")
    child = _act("子", status="in_progress")
    _goal(parent, "orch3", [{"statement": "子", "actor": "claude", "bound": {"type": "activity", "id": child}}])
    ask_service.add_ask("子の進め方は？", blocks=[child], tags=["domain:test"])

    items = {a["id"]: a for a in wb.get_work_board_summary()["activities"]}

    assert items[parent]["stop"]["kind"] == "children"
    assert items[parent]["stop"]["holder"] == "human"
    assert items[parent]["stop"]["root_causes"] == [child]
    assert "root_cause_count" not in items[parent]["stop"]
    assert items[parent]["children_summary"] == {"total": 1, "open": 1, "by_kind": {"ask": 1}}
    assert items[child]["parents"] == [parent]


def test_summary_filters_by_holder_and_can_include_work_that_is_not_stuck(db):
    asked = _act("人に聞いている", status="in_progress")
    ask_service.add_ask("どうする？", blocks=[asked], tags=["domain:test"])
    stalled = _act("止まっている", status="in_progress")
    _stale(stalled, wb.STALLED_AFTER_HOURS + 1)
    idle = _act("手付かず")
    done = _act("済んだ", status="completed")
    snoozed = _act("寝かせた", status="snoozed")

    human_only = wb.get_work_board_summary(holder="human")
    claude_all = wb.get_work_board_summary(holder="claude", include_all=True)
    everything = wb.get_work_board_summary(include_all=True)

    assert [a["id"] for a in human_only["activities"]] == [asked]
    # 担い手で絞っても、件数の欄は全体のまま
    assert human_only["stuck_by_holder"] == {"human": 1, "claude": 1}
    assert [a["id"] for a in claude_all["activities"]] == [stalled]
    ids = [a["id"] for a in everything["activities"]]
    assert ids == [asked, stalled, idle]
    assert done not in ids and snoozed not in ids


def test_summary_caps_the_list_but_reports_the_full_count(db):
    for i in range(3):
        aid = _act(f"止まった{i}", status="in_progress")
        _stale(aid, wb.STALLED_AFTER_HOURS + 1 + i)

    summary = wb.get_work_board_summary(limit=2)

    assert summary["total_count"] == 3
    assert [a["title"] for a in summary["activities"]] == ["止まった2", "止まった1"]


def test_summary_gives_the_total_when_root_causes_are_cut(db):
    roots = []
    for i in range(6):
        root = _act(f"根っこ{i}", status="in_progress")
        ask_service.add_ask(f"根っこ{i}はどうする？", blocks=[root], tags=["domain:test"])
        roots.append(root)
    waiting = _act("全部を待つ")
    relation_service.add_relation("activity", waiting, [{"type": "activity", "ids": roots}], relation_type="depends_on")

    stop = {a["id"]: a for a in wb.get_work_board_summary()["activities"]}[waiting]["stop"]

    assert stop["kind"] == "dep"
    assert len(stop["root_causes"]) == 5
    assert set(stop["root_causes"]) <= set(roots)
    assert stop["root_cause_count"] == 6


def test_summary_limit_above_the_maximum_is_held_to_the_maximum(db):
    for i in range(wb.SUMMARY_LIMIT_MAX + 1):
        _act(f"未着手{i}")

    summary = wb.get_work_board_summary(include_all=True, limit=wb.SUMMARY_LIMIT_MAX + 50)

    assert summary["total_count"] == wb.SUMMARY_LIMIT_MAX + 1
    assert len(summary["activities"]) == wb.SUMMARY_LIMIT_MAX


@pytest.mark.parametrize(
    "kwargs",
    [{"holder": "none"}, {"holder": "人"}, {"limit": 0}, {"limit": True}],
)
def test_summary_rejects_bad_arguments(db, kwargs):
    assert wb.get_work_board_summary(**kwargs)["error"]["code"] == "VALIDATION_ERROR"
