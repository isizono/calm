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
    assert "error" not in goal_service.judge_goal(goal_id, "failed", note="やめた")

    result = wb.resolve_condition(conditions[0]["id"], "satisfied", "見た")

    assert result["error"]["code"] == "CONFLICT"
    assert ask_service.get_asks(status=None)["asks"] == []


def test_a_wait_the_person_marks_done_on_the_board_counts_as_answered(db):
    aid = _act("見てもらう", status="in_progress")
    condition_id = _single_condition(aid, "board-answer", {"statement": "色を決める", "actor": "human"})

    result = wb.resolve_condition(condition_id, "satisfied", "青で")

    assert "unconfirmed_conditions" not in result
    assert result["goal"]["label"] == "judge_ready"
    [ask] = ask_service.get_asks(status=None)["asks"]
    assert (ask["question"], ask["answer_body"], ask["status"], ask["decided_by"]) == (
        "色を決める", "青で", "dismissed", "human",
    )
    assert "error" not in goal_service.judge_goal(_goal_id(aid), "achieved")


def test_a_wait_closed_with_only_a_note_is_claudes_to_bind(db):
    aid = _act("見てもらう", status="in_progress")
    condition_id = _single_condition(aid, "note-only", {"statement": "色を決める", "actor": "human"})
    goal_service.update_goal(_goal_id(aid), changes=[
        {"op": "set", "id": condition_id, "state": "satisfied", "note": "青でと言われた"}
    ])

    stop = _board()[aid]["stop"]

    assert (stop["kind"], stop["holder"]) == ("judge", "claude")
    assert "未確認" in stop["reason"]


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
    since = first["stop"].pop("since")
    assert first["stop"] == {
        "kind": "ask", "label": "人の回答待ち", "holder": "human", "reason": "どちらの案にする？",
        "reason_source": "derived", "can_claude_act": None,
    }
    assert since is not None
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
    # 親の無い未着手は、やるか・いつやるかを人が決めるので人の番に並ぶ
    assert ids == [asked, idle, stalled]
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


def _ago(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


def _bind(parent: int, child: int, handle: str, *, hours_ago: float) -> str:
    """parentのgoalにchildを結び、その条件をhours_ago前に結んだことにする。結んだ時刻を返す。"""
    _goal(parent, handle, [{"statement": "子が済む", "actor": "claude", "bound": {"type": "activity", "id": child}}])
    when = _ago(hours_ago)
    _sql(
        "UPDATE goal_conditions SET created_at = ?, updated_at = ? WHERE bound_type = 'activity' AND bound_id = ?",
        (when, when, child),
    )
    return when


def test_since_follows_the_kind(db):
    asked = _act("人に聞いている", status="in_progress")
    old_q = ask_service.add_ask("先の問い", blocks=[asked], tags=["domain:test"])["id"]
    new_q = ask_service.add_ask("後の問い", blocks=[asked], tags=["domain:test"])["id"]
    _sql("UPDATE asks SET first_seen_at = ? WHERE id = ?", ("2026-01-01 09:00:00", old_q))
    _sql("UPDATE asks SET first_seen_at = ? WHERE id = ?", ("2026-01-02 09:00:00", new_q))
    human = _act("見てもらう", status="in_progress")
    _goal(human, "since-h", [{"statement": "依頼者に見てもらう", "actor": "human"}])
    external = _act("返事待ち", status="in_progress")
    _goal(external, "since-e", [{"statement": "ベンダーの回答", "actor": "external"}])
    _sql("UPDATE goal_conditions SET updated_at = ? WHERE statement = ?", ("2026-02-01 10:00:00", "依頼者に見てもらう"))
    _sql("UPDATE goal_conditions SET updated_at = ? WHERE statement = ?", ("2026-02-02 10:00:00", "ベンダーの回答"))
    stalled = _act("止まっている", status="in_progress")
    _stale(stalled, wb.STALLED_AFTER_HOURS + 3)
    idle = _act("手付かず")
    _sql("UPDATE activities SET updated_at = ? WHERE id = ?", ("2026-03-01 08:00:00", idle))
    working = _act("動いている", status="in_progress")
    snoozed = _act("寝かせた", status="snoozed")

    board = _board(include_resting=True)

    assert board[asked]["stop"]["since"] == "2026-01-01 09:00:00"
    assert board[human]["stop"]["since"] == "2026-02-01 10:00:00"
    assert board[external]["stop"]["since"] == "2026-02-02 10:00:00"
    assert board[stalled]["stop"]["since"] == board[stalled]["last_touch_at"]
    assert board[idle]["stop"]["since"] == "2026-03-01 08:00:00"
    assert board[snoozed]["stop"]["since"] == board[snoozed]["last_touch_at"]
    assert board[working]["stop"]["since"] is None
    for item in board.values():
        assert item["stop"]["reason_source"] == "derived"
        assert item["stop"]["can_claude_act"] is None


def test_since_of_chained_waits_is_the_latest_link_to_an_open_blocker(db):
    waiting = _act("待つ側")
    first = _act("先の依存先", status="in_progress")
    second = _act("後の依存先", status="in_progress")
    done = _act("済んだ依存先", status="completed")
    relation_service.add_relation(
        "activity", waiting, [{"type": "activity", "ids": [first, second, done]}], relation_type="depends_on",
    )
    _sql("UPDATE activity_dependencies SET created_at = ? WHERE dependency_id = ?", ("2026-04-01 00:00:00", first))
    _sql("UPDATE activity_dependencies SET created_at = ? WHERE dependency_id = ?", ("2026-04-03 00:00:00", second))
    # 済んだ依存先はもう止めていないので数えない
    _sql("UPDATE activity_dependencies SET created_at = ? WHERE dependency_id = ?", ("2026-04-09 00:00:00", done))
    parent = _act("[orch] 親", status="in_progress")
    kid_a = _act("子A", status="in_progress")
    kid_b = _act("子B", status="in_progress")
    _goal(parent, "since-c", [
        {"statement": "子A", "actor": "claude", "bound": {"type": "activity", "id": kid_a}},
        {"statement": "子B", "actor": "claude", "bound": {"type": "activity", "id": kid_b}},
    ])
    _sql("UPDATE goal_conditions SET updated_at = ? WHERE statement = ?", ("2026-05-01 00:00:00", "子A"))
    _sql("UPDATE goal_conditions SET updated_at = ? WHERE statement = ?", ("2026-05-02 00:00:00", "子B"))

    board = _board()

    assert board[waiting]["stop"]["kind"] == "dep"
    assert board[waiting]["stop"]["since"] == "2026-04-03 00:00:00"
    assert board[parent]["stop"]["kind"] == "children"
    assert board[parent]["stop"]["since"] == "2026-05-02 00:00:00"


def test_idle_holder_is_claude_under_an_orch_and_human_otherwise(db):
    tagged_orch = add_activity(
        title="まとめ役", description="背景", tags=["domain:test", "orch"], check_in=False,
    )["activity_id"]
    update_activity(tagged_orch, status="in_progress")
    titled_orch = _act("[統合] まとめ", status="in_progress")
    plain_parent = _act("ふつうの親", status="in_progress")
    under_tagged = _act("タグのorchの子")
    under_titled = _act("[統合]の子")
    under_plain = _act("ふつうの親の子")
    lone = _act("親の無い作業")
    _goal(tagged_orch, "idle-o1", [{"statement": "子", "actor": "claude", "bound": {"type": "activity", "id": under_tagged}}])
    _goal(titled_orch, "idle-o2", [{"statement": "子", "actor": "claude", "bound": {"type": "activity", "id": under_titled}}])
    _goal(plain_parent, "idle-p", [{"statement": "子", "actor": "claude", "bound": {"type": "activity", "id": under_plain}}])

    board = _board()

    assert {i: board[i]["stop"]["kind"] for i in (under_tagged, under_titled, under_plain, lone)} == dict.fromkeys(
        (under_tagged, under_titled, under_plain, lone), "idle",
    )
    assert board[under_tagged]["stop"]["holder"] == "claude"
    assert board[under_titled]["stop"]["holder"] == "claude"
    assert board[under_plain]["stop"]["holder"] == "human"
    assert board[lone]["stop"]["holder"] == "human"
    # 親の担い手は根っこ（未着手の子）の担い手から決まる
    assert board[tagged_orch]["stop"]["holder"] == "claude"
    assert board[plain_parent]["stop"]["holder"] == "human"


def test_idle_child_of_a_closed_orch_goes_back_to_the_human(db):
    orch = _act("[統合] 済んだまとめ", status="in_progress")
    child = _act("残った子")
    _goal(orch, "idle-closed", [{"statement": "子", "actor": "claude", "bound": {"type": "activity", "id": child}}])
    update_activity(orch, status="shelved")

    item = _board()[child]

    assert (item["stop"]["kind"], item["stop"]["holder"]) == ("idle", "human")


def test_child_dispatched_long_ago_but_never_started_is_unstarted(db):
    orch = _act("[統合] まとめ", status="in_progress")
    child = _act("振られた子")
    bound = _bind(orch, child, "unstarted", hours_ago=wb.UNSTARTED_AFTER_HOURS + 1)

    board = _board()
    summary = wb.get_work_board_summary()

    item = board[child]
    assert item["stop"]["kind"] == "unstarted"
    assert item["stop"]["label"] == "振ったが未着手"
    assert item["stop"]["holder"] == "claude"
    assert item["stuck"] is True
    assert item["stop"]["since"] == bound
    assert board[orch]["stop"]["kind"] == "children"
    assert board[orch]["stop"]["root_causes"] == [child]
    assert board[orch]["stop"]["holder"] == "claude"
    assert summary["stuck_by_holder"] == {"claude": 2}
    assert child in [a["id"] for a in summary["activities"]]


@pytest.mark.parametrize(
    "touch",
    [
        "recent_binding", "log_after", "heartbeat_after", "in_progress", "condition_done", "goal_closed",
        "parent_snoozed", "human_condition",
    ],
)
def test_unstarted_needs_an_old_open_binding_with_nothing_since(db, touch):
    orch = _act("[統合] まとめ", status="in_progress")
    other = _act("別の子", status="in_progress")
    child = _act("振られた子")
    hours = 1 if touch == "recent_binding" else wb.UNSTARTED_AFTER_HOURS + 2
    _goal(orch, "unstarted-no", [
        {"statement": "子が済む", "actor": "claude", "bound": {"type": "activity", "id": child}},
        {"statement": "別の子が済む", "actor": "claude", "bound": {"type": "activity", "id": other}},
    ])
    _sql(
        "UPDATE goal_conditions SET created_at = ?, updated_at = ? WHERE bound_id = ?",
        (_ago(hours), _ago(hours), child),
    )
    if touch == "log_after":
        _log(child, "読んだ", "調べ始めた", ago="-2 hours")
    elif touch == "heartbeat_after":
        _sql("UPDATE activities SET last_heartbeat_at = ? WHERE id = ?", (_ago(2), child))
    elif touch == "in_progress":
        update_activity(child, status="in_progress")
    elif touch == "condition_done":
        _sql("UPDATE goal_conditions SET state = 'waived', note = '要らない' WHERE bound_id = ?", (child,))
    elif touch == "parent_snoozed":
        update_activity(orch, status="snoozed")
    elif touch == "human_condition":
        _sql("UPDATE goal_conditions SET actor = 'human' WHERE bound_id = ?", (child,))
    elif touch == "goal_closed":
        _sql(
            "UPDATE goals SET closed = 1, verdict = 'achieved', judged_at = CURRENT_TIMESTAMP, judged_by = 'human' "
            "WHERE id = (SELECT goal_id FROM goal_conditions WHERE bound_id = ?)",
            (child,),
        )

    assert _board()[child]["stop"]["kind"] != "unstarted"


def test_old_log_before_the_binding_does_not_count_as_a_start(db):
    orch = _act("[統合] まとめ", status="in_progress")
    child = _act("振られた子")
    _log(child, "昔の記録", "振られる前", ago=f"-{wb.UNSTARTED_AFTER_HOURS + 5} hours")
    _bind(orch, child, "unstarted-old", hours_ago=wb.UNSTARTED_AFTER_HOURS + 1)

    assert _board()[child]["stop"]["kind"] == "unstarted"


def test_idle_child_whose_condition_the_orch_dropped_goes_back_to_the_human(db):
    orch = _act("[統合] まとめ", status="in_progress")
    dropped = _act("要らなくなった子")
    kept = _act("まだ要る子")
    _goal(orch, "idle-dropped", [
        {"statement": "要らなくなった子", "actor": "claude", "bound": {"type": "activity", "id": dropped}},
        {"statement": "まだ要る子", "actor": "claude", "bound": {"type": "activity", "id": kept}},
    ])
    _sql("UPDATE goal_conditions SET state = 'waived', note = '要らない' WHERE bound_id = ?", (dropped,))

    board = _board()

    assert (board[dropped]["stop"]["kind"], board[dropped]["stop"]["holder"]) == ("idle", "human")
    assert (board[kept]["stop"]["kind"], board[kept]["stop"]["holder"]) == ("idle", "claude")


def _write_stop(aid: int, reason: str, holder: str, source: str = "worker", at: str = "-1 hours") -> None:
    _sql(
        "UPDATE activities SET stop_reason = ?, stop_holder = ?, stop_reason_source = ?, "
        "stop_reason_at = datetime('now', ?) WHERE id = ?",
        (reason, holder, source, at, aid),
    )


def test_written_reason_replaces_a_stalled_works_reason_and_holder(db):
    stalled = _act("止まった作業", status="in_progress")
    _sql("UPDATE activities SET updated_at = datetime('now', '-2 days'), last_heartbeat_at = NULL WHERE id = ?", (stalled,))
    _write_stop(stalled, "社内の承認待ちで手が出せない", "human", source="patrol")

    stop = _board()[stalled]["stop"]

    assert stop["kind"] == "stalled"
    assert stop["reason"] == "社内の承認待ちで手が出せない"
    assert stop["holder"] == "human"
    assert stop["reason_source"] == "patrol"
    assert stop["can_claude_act"] is False


def test_written_reason_with_claude_as_holder_says_claude_can_act(db):
    idle = _act("手を付けていない作業")
    _sql("UPDATE activities SET updated_at = datetime('now', '-2 days') WHERE id = ?", (idle,))
    _write_stop(idle, "手順は分かっている。順番が来ていないだけ", "claude")

    stop = _board()[idle]["stop"]

    assert (stop["kind"], stop["holder"], stop["reason_source"], stop["can_claude_act"]) == (
        "idle", "claude", "worker", True,
    )


def test_written_reason_is_ignored_when_the_kind_is_specific(db):
    aid = _act("人に聞いている作業", status="in_progress")
    ask_service.add_ask("どっちの色にする？", blocks=[aid], tags=["domain:test"])
    _write_stop(aid, "外部の返事待ち", "external", at="+0 seconds")

    stop = _board()[aid]["stop"]

    assert (stop["kind"], stop["holder"], stop["reason"]) == ("ask", "human", "どっちの色にする？")
    assert stop["reason_source"] == "derived"
    assert stop["can_claude_act"] is None


def test_written_reason_goes_stale_once_the_work_is_touched_after_it(db):
    aid = _act("再開した作業", status="in_progress")
    _write_stop(aid, "ベンダーの返事待ち", "external", at="-3 days")
    # 書いてから1日後に触られ、その後また止まった
    _sql(
        "UPDATE activities SET updated_at = datetime('now', '-2 days'), last_heartbeat_at = NULL WHERE id = ?",
        (aid,),
    )

    stop = _board()[aid]["stop"]

    assert stop["kind"] == "stalled"
    assert (stop["holder"], stop["reason_source"], stop["can_claude_act"]) == ("claude", "derived", None)
    assert stop["reason"] == "in_progressのまま触られていない"


def test_heartbeat_at_the_end_of_the_writing_turn_does_not_make_the_reason_stale(db):
    aid = _act("ターンの終わりに止まった作業", status="in_progress")
    _write_stop(aid, "人のレビュー待ち", "human", at="-2 days")
    # 書いた直後にStop hookがheartbeatを打った
    _sql(
        "UPDATE activities SET updated_at = datetime('now', '-3 days'), "
        "last_heartbeat_at = datetime('now', '-2 days', '+5 minutes') WHERE id = ?",
        (aid,),
    )

    stop = _board()[aid]["stop"]

    assert (stop["kind"], stop["holder"], stop["reason"]) == ("stalled", "human", "人のレビュー待ち")


def test_a_patrol_reason_goes_stale_on_any_touch_after_it(db):
    aid = _act("見回りが理由を書いた後に触られた作業", status="in_progress")
    _write_stop(aid, "人のレビュー待ち", "human", source="patrol", at="-2 days")
    # 作業者の理由なら数えない、書いた5分後の触り
    _sql(
        "UPDATE activities SET updated_at = datetime('now', '-3 days'), "
        "last_heartbeat_at = datetime('now', '-2 days', '+5 minutes') WHERE id = ?",
        (aid,),
    )

    stop = _board()[aid]["stop"]

    assert (stop["kind"], stop["reason_source"], stop["holder"]) == ("stalled", "derived", "claude")


def test_a_patrol_reason_written_for_an_idle_child_is_not_used_once_it_is_unstarted(db):
    orch = _act("[統合] まとめ", status="in_progress")
    child = _act("振られた子")
    _bind(orch, child, "patrol-onset", hours_ago=wb.UNSTARTED_AFTER_HOURS + 2)
    _sql("UPDATE activities SET updated_at = datetime('now', '-3 days') WHERE id = ?", (child,))
    # 結ばれて1時間後（まだ未着手だったころ）に見回りが書いた
    _write_stop(child, "やるか人が決める番", "human", source="patrol", at=f"-{wb.UNSTARTED_AFTER_HOURS + 1} hours")

    stop = _board()[child]["stop"]

    assert (stop["kind"], stop["holder"], stop["reason_source"]) == ("unstarted", "claude", "derived")


def test_written_holder_moves_the_work_between_holders_in_the_summary(db):
    parent = _act("[統合] まとめ役", status="in_progress")
    child = _act("止まった子", status="in_progress")
    _goal(parent, "orch", [{"statement": "子", "actor": "claude", "bound": {"type": "activity", "id": child}}])
    _sql("UPDATE activities SET updated_at = datetime('now', '-2 days'), last_heartbeat_at = NULL WHERE id = ?", (child,))
    _sql("UPDATE activities SET last_heartbeat_at = NULL WHERE id = ?", (parent,))

    before = wb.get_work_board_summary()
    assert before["stuck_by_holder"] == {"claude": 2}

    _write_stop(child, "鍵の発行を人に頼んでいる", "human")
    after = wb.get_work_board_summary()

    assert after["stuck_by_holder"] == {"human": 2}
    by_id = {a["id"]: a for a in after["activities"]}
    assert by_id[child]["stop"]["holder"] == "human"
    # 子を根っこに持つ親の担い手も人になる
    assert by_id[parent]["stop"]["kind"] == "children"
    assert by_id[parent]["stop"]["holder"] == "human"
    assert by_id[parent]["stop"]["reason_source"] == "derived"
