"""oneoff_autoclose_service（一回きりの相談・調査の自動クローズ）の単体テスト。

基準時刻を固定し、判定は「閉じてよい1件」から条件を1つだけ崩して対象外になることを、
閉じ方は書かれた列の値を検証する。行は書き込み経路（add_activity等）で作り、
記録や関連の追加でupdated_atが動くため、最後に時刻だけを古くする。
"""
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

import src.services.embedding_service as emb
from src.db import get_connection
from src.services import ask_service, goal_service
from src.services import oneoff_autoclose_service as svc
from src.services.activity_service import add_activity, update_activity
from src.services.checkin_tier_service import collect_and_assemble as check_in
from src.services.material_service import add_material
from src.services.relation_service import add_relation
from src.services.retract_service import retract
from src.services.topic_service import add_topic
from tests.aging import age_work
from tests.helpers import add_decision, add_log

NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
DAYS = 14
TAGS = ["domain:chat", "intent:discuss"]


@pytest.fixture(autouse=True)
def disable_embedding(monkeypatch):
    monkeypatch.setattr(emb, "_server_initialized", False)
    monkeypatch.setattr(emb, "_backfill_done", True)
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: False)


@pytest.fixture
def conn(temp_db):
    connection = get_connection()
    yield connection
    connection.close()


def _ago(**delta) -> str:
    return (NOW - timedelta(**delta)).strftime("%Y-%m-%d %H:%M:%S")


def _activity(title="観葉植物の相談", tags=None, status="in_progress") -> int:
    activity_id = add_activity(title, "d", tags or TAGS, check_in=False)["activity_id"]
    if status != "pending":
        assert "error" not in update_activity(activity_id, status=status)
    return activity_id


def _age(activity_id: int, updated=None, heartbeat=None, created=None) -> None:
    c = get_connection()
    try:
        at = updated or _ago(days=DAYS)
        c.execute(
            "UPDATE activities SET last_heartbeat_at = ?, created_at = ? WHERE id = ?",
            (heartbeat, created or _ago(days=60), activity_id),
        )
        age_work(c, activity_id, max(at, heartbeat or ""), touched=at)
        c.commit()
    finally:
        c.close()


def _candidates(conn, days=DAYS) -> list[dict]:
    return svc.find_stale_oneoffs_with_conn(conn, NOW, days)


def _candidate_ids(conn) -> list[int]:
    return [c["id"] for c in _candidates(conn)]


def _close(conn, days=DAYS) -> list[dict]:
    return svc.close_stale_oneoffs_with_conn(conn, NOW, days)


def _row(activity_id: int) -> dict:
    c = get_connection()
    try:
        return dict(c.execute("SELECT * FROM activities WHERE id = ?", (activity_id,)).fetchone())
    finally:
        c.close()


def _goal(activity_id: int, states=("open",), handle="g", bound=None) -> int:
    conditions = []
    for i, _ in enumerate(states):
        condition = {"statement": f"条件{i}", "actor": "claude"}
        if bound is not None:
            condition["bound"] = {"type": "activity", "id": bound}
        conditions.append(condition)
    result = goal_service.set_goal(
        activity_id,
        {"new": {"handle": handle, "statement": "終わりの一文", "conditions": conditions}},
    )
    assert "error" not in result, result
    goal_id = result["goal_id_raw"]
    c = get_connection()
    try:
        ids = [
            r["id"]
            for r in c.execute(
                "SELECT id FROM goal_conditions WHERE goal_id = ? ORDER BY id", (goal_id,)
            )
        ]
    finally:
        c.close()
    changes = [
        {"op": "set", "id": cid, "state": state, "note": "n"}
        for cid, state in zip(ids, states, strict=True)
        if state != "open"
    ]
    if changes:
        assert "error" not in goal_service.update_goal(goal_id, changes)
    return goal_id


def _relate(source: int, target: int, relation_type="related") -> None:
    result = add_relation(
        "activity", source, [{"type": "activity", "ids": [target]}], relation_type=relation_type
    )
    assert result == {"added": 1}


def _ask(activity_id: int) -> int:
    return ask_service.add_ask("問い", [activity_id], ["domain:chat"], notify=False)["id"]


def _log_for(activity_id: int) -> None:
    topic_id = add_topic(title="話題", description="d", tags=["domain:chat"])["topic_id"]
    result = add_log(topic_id=topic_id, title="経緯", content="c")
    _link_record(activity_id, "log", result["log_id"])


def _link_record(activity_id: int, record_type: str, record_id: int) -> None:
    result = add_relation("activity", activity_id, [{"type": record_type, "ids": [record_id]}])
    assert result == {"added": 1}


# --- 判定 -----------------------------------------------------------------


def test_oneoff_idle_for_14_days_is_selected(conn):
    activity_id = _activity()
    _age(activity_id)

    assert _candidates(conn) == [
        {
            "id": activity_id,
            "title": "観葉植物の相談",
            "status": "shelved",
            "evidence": "成果の記録なし",
            "idle_days": 14,
            "kind": "oneoff",
        }
    ]


@pytest.mark.parametrize(
    ("updated", "heartbeat", "selected"),
    [
        ({"days": 14}, None, True),
        ({"days": 14, "seconds": -1}, None, False),
        ({"days": 13}, None, False),
        # 時刻が違っても同じ日付なら、日付だけの比較では見分けられない
        ({"days": 14, "hours": -11}, None, False),
        ({"days": 40}, {"days": 13}, False),
        ({"days": 40}, {"days": 14}, True),
        ({"days": 13}, {"days": 40}, False),
    ],
)
def test_idle_days_use_the_newer_of_updated_at_and_heartbeat(conn, updated, heartbeat, selected):
    activity_id = _activity()
    _age(activity_id, _ago(**updated), _ago(**heartbeat) if heartbeat else None)

    assert _candidate_ids(conn) == ([activity_id] if selected else [])


@pytest.mark.parametrize("status", ["pending", "snoozed", "shelved", "completed"])
def test_only_in_progress_is_selected(conn, status):
    activity_id = _activity(status=status)
    _age(activity_id)

    assert _candidate_ids(conn) == []


@pytest.mark.parametrize(
    ("tags", "selected"),
    [
        (["domain:chat", "intent:investigate"], True),
        (["domain:chat", "intent:research"], True),
        (["domain:chat", "intent:相談"], True),
        (["domain:chat", "intent:discuss", "intent:investigate"], True),
        (["domain:chat"], False),
        (["domain:chat", "intent:review"], False),
        (["domain:chat", "intent:discuss", "intent:review"], False),
        (["intent:discuss"], False),
        (["domain:chat", "intent:discuss", "orch"], False),
        (["domain:chat", "intent:discuss", "orchestration"], True),
    ],
)
def test_tags_decide_whether_it_is_a_oneoff(conn, tags, selected):
    activity_id = _activity()
    # domainを「プロジェクトでない」と量れる状態にしておく（intent付きの行が無いdomainは、
    # それだけで対象外になり、intentの条件が効いているかを見分けられない）
    _activity(title="済んだ相談", status="completed")
    update_activity(activity_id, tags=tags)
    _age(activity_id)

    assert _candidate_ids(conn) == ([activity_id] if selected else [])


@pytest.mark.parametrize(
    ("builders", "talkers", "selected"), [(1, 2, False), (1, 3, True), (3, 8, False), (3, 9, True)]
)
def test_domain_is_a_project_when_build_share_reaches_a_quarter(conn, builders, talkers, selected):
    """判定対象の1件も分母に入る。builders/(builders+talkers+1)が0.25以上なら対象外。"""
    target = _activity()
    for i in range(builders):
        _activity(title=f"作る{i}", tags=["domain:chat", "intent:design"], status="pending")
    for i in range(talkers):
        _activity(title=f"話す{i}", tags=TAGS, status="completed")
    # intentの無い行は分母に入れない
    for i in range(20):
        _activity(title=f"無印{i}", tags=["domain:chat"], status="pending")
    _age(target)

    assert _candidate_ids(conn) == ([target] if selected else [])


@pytest.mark.parametrize("intent", ["implement", "design", "fix", "refactor"])
def test_each_build_intent_marks_the_domain_as_a_project(conn, intent):
    target = _activity()
    other = _activity(title="作る", tags=["domain:chat", "intent:discuss"], status="completed")
    update_activity(other, tags=["domain:chat", "intent:discuss", f"intent:{intent}"])
    _age(target)

    assert _candidate_ids(conn) == []


@pytest.mark.parametrize("intent", ["review", "chore"])
def test_other_intents_do_not_mark_the_domain_as_a_project(conn, intent):
    target = _activity()
    _activity(title="他", tags=["domain:chat", f"intent:{intent}"], status="completed")
    _age(target)

    assert _candidate_ids(conn) == [target]


def test_one_project_domain_among_several_blocks(conn):
    target = _activity(tags=["domain:chat", "domain:app", "intent:discuss"])
    _activity(title="作る", tags=["domain:app", "intent:design"], status="completed")
    _age(target)

    assert _candidate_ids(conn) == []


@pytest.mark.parametrize(
    ("title", "selected"),
    [("[統合] 相談のまとめ", False), ("相談を[統合]する", True), ("[未完] 相談の残り", True)],
)
def test_title_prefix(conn, title, selected):
    activity_id = _activity(title=title)
    _age(activity_id)

    assert _candidate_ids(conn) == ([activity_id] if selected else [])


@pytest.mark.parametrize("closed", [False, True])
def test_activity_bound_to_an_open_goal_is_kept(conn, closed):
    target = _activity()
    parent = _activity(title="親", tags=["domain:other", "intent:discuss"], status="pending")
    goal_id = _goal(parent, bound=target)
    if closed:
        assert "error" not in goal_service.judge_goal(goal_id, "failed", "打ち切り")
    _age(target)

    assert _candidate_ids(conn) == ([target] if closed else [])


@pytest.mark.parametrize(
    ("sibling_status", "selected"),
    [("pending", False), ("in_progress", False), ("shelved", False), ("completed", True)],
)
def test_unfinished_sibling_on_the_same_goal_is_kept(conn, sibling_status, selected):
    target = _activity()
    sibling = _activity(title="兄弟", status="pending")
    goal_id = _goal(target)
    assert "error" not in goal_service.set_goal(sibling, {"goal_id": goal_id})
    update_activity(sibling, status=sibling_status)
    _age(target)

    assert _candidate_ids(conn) == ([target] if selected else [])


@pytest.mark.parametrize("target_is_dependent", [True, False])
@pytest.mark.parametrize(
    ("other_status", "selected"), [("pending", False), ("shelved", False), ("completed", True)]
)
def test_dependency_on_an_unfinished_activity_is_kept(
    conn, target_is_dependent, other_status, selected
):
    target = _activity()
    other = _activity(title="依存", status="pending")
    pair = (target, other) if target_is_dependent else (other, target)
    _relate(*pair, relation_type="depends_on")
    update_activity(other, status=other_status)
    _age(target)

    assert _candidate_ids(conn) == ([target] if selected else [])


@pytest.mark.parametrize("target_first", [True, False])
@pytest.mark.parametrize(
    ("other_status", "other_created", "selected"),
    [
        ("pending", {"days": 59}, False),
        ("in_progress", {"days": 59}, False),
        ("pending", {"days": 61}, True),
        ("completed", {"days": 59}, True),
        ("shelved", {"days": 59}, True),
        ("snoozed", {"days": 59}, True),
    ],
)
def test_related_followup_still_moving_is_kept(
    conn, target_first, other_status, other_created, selected
):
    ids = [_activity(), _activity(title="もう1件")]
    target, other = ids if target_first else ids[::-1]
    _relate(target, other)
    update_activity(other, status=other_status)
    _age(target, created=_ago(days=60))
    _age(other, updated=_ago(days=1), created=_ago(**other_created))

    assert _candidate_ids(conn) == ([target] if selected else [])


@pytest.mark.parametrize(
    ("state", "selected"),
    [("open", False), ("answered", False), ("dismissed", True), ("withdrawn", True)],
)
def test_unsettled_ask_is_kept(conn, state, selected):
    target = _activity()
    ask_id = _ask(target)
    if state in ("answered", "dismissed"):
        assert "error" not in ask_service.answer_ask(ask_id, "答え")
    if state == "dismissed":
        assert "error" not in ask_service.triage_ask(ask_id, "dismiss", dismiss_reason="済み")
    if state == "withdrawn":
        assert "error" not in ask_service.withdraw_ask(ask_id, "不要")
    _age(target)

    assert _candidate_ids(conn) == ([target] if selected else [])


def test_selection_writes_nothing(conn):
    target = _activity()
    _age(target)
    before = _row(target)

    assert _candidate_ids(conn) == [target]
    assert conn.in_transaction is False
    assert _row(target) == before


# --- 閉じ方 ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "goal_states", "verdict", "with_log", "status", "evidence"),
    [
        ("相談", None, None, False, "shelved", "途中: 成果の記録なし"),
        ("相談", None, None, True, "completed", "済み: 成果の記録あり"),
        ("[未完] 相談", None, None, True, "shelved", "途中: 題が[未完]"),
        ("[未完] 相談", ("satisfied",), None, True, "shelved", "途中: 題が[未完]"),
        ("相談", ("satisfied", "waived"), None, False, "completed", "済み: goalの条件が終端"),
        ("相談", ("satisfied", "open"), None, True, "shelved", "途中: goalの条件が残っている"),
        ("相談", ("waived",), None, True, "shelved", "途中: goalに充足した条件が無い"),
        ("相談", ("open",), "failed", False, "completed", "済み: goalが判定済み"),
        ("相談", ("satisfied",), "achieved", False, "completed", "済み: goalが判定済み"),
    ],
)
def test_outcome_and_written_columns(
    conn, title, goal_states, verdict, with_log, status, evidence
):
    target = _activity(title=title)
    goal_id = _goal(target, goal_states) if goal_states else None
    if verdict:
        assert "error" not in goal_service.judge_goal(goal_id, verdict, "判定の理由")
        # 判定済みのものを読むために開いたまま止まった状態
        check_in(target)
    if with_log:
        _log_for(target)
    _age(target, updated=_ago(days=20))
    goal_before = _goal_rows(goal_id)

    closed = _close(conn)

    assert [(c["id"], c["status"]) for c in closed] == [(target, status)]
    row = _row(target)
    assert {k: row[k] for k in ("status", "closed_by", "closed_at", "closed_reason", "updated_at")} == {
        "status": status,
        "closed_by": "auto",
        "closed_at": _ago(),
        "closed_reason": f"一回きりの相談・調査で、20日動きが無かったため自動で閉じた（{evidence}）",
        "updated_at": _ago(),
    }
    assert _goal_rows(goal_id) == goal_before
    assert _close(conn) == []


def _goal_rows(goal_id) -> list:
    c = get_connection()
    try:
        rows = c.execute("SELECT * FROM goals WHERE id IS ?", (goal_id,)).fetchall()
        rows += c.execute(
            "SELECT * FROM goal_conditions WHERE goal_id IS ? ORDER BY id", (goal_id,)
        ).fetchall()
        return [tuple(r) for r in rows]
    finally:
        c.close()


_RECORD_TABLES = {"decision": "decisions", "material": "materials", "log": "discussion_logs"}


def _linked_record(activity_id: int, record_type: str, created: str | None = None) -> int:
    """記録を作ってactivityに結ぶ。createdを渡すと記録の作成時刻をその値にする。"""
    topic_id = add_topic(title="話題", description="d", tags=["domain:chat"])["topic_id"]
    if record_type == "decision":
        record_id = add_decision(topic_id=topic_id, decision="決定", reason="理由")["decision_id"]
    elif record_type == "material":
        record_id = add_material("資材", "c", ["domain:chat"], "テスト")["material_id"]
    else:
        record_id = add_log(topic_id=topic_id, title="経緯", content="c")["log_id"]
    _link_record(activity_id, record_type, record_id)
    if created is not None:
        c = get_connection()
        try:
            c.execute(
                f"UPDATE {_RECORD_TABLES[record_type]} SET created_at = ? WHERE id = ?",
                (created, record_id),
            )
            c.commit()
        finally:
            c.close()
    return record_id


@pytest.mark.parametrize("record_type", list(_RECORD_TABLES))
@pytest.mark.parametrize(
    ("created", "status"),
    [
        ({"days": 59}, "completed"),
        # activityの作成と同時刻の記録は数え、1秒でも前なら数えない
        ({"days": 60}, "completed"),
        ({"days": 60, "seconds": 1}, "shelved"),
        ({"days": 90}, "shelved"),
    ],
)
def test_only_records_made_since_the_activity_count_as_evidence(conn, record_type, created, status):
    target = _activity()
    _linked_record(target, record_type, _ago(**created))
    _age(target, created=_ago(days=60))

    assert [c["status"] for c in _candidates(conn)] == [status]


@pytest.mark.parametrize("record_type", list(_RECORD_TABLES))
def test_retracted_record_is_not_evidence(conn, record_type):
    target = _activity()
    record_id = _linked_record(target, record_type)
    assert retract(record_type, [record_id])["success"] == [record_id]
    _age(target)

    assert [c["status"] for c in _candidates(conn)] == ["shelved"]


@pytest.mark.parametrize("record_type", list(_RECORD_TABLES))
def test_one_valid_record_among_invalid_ones_is_enough(conn, record_type):
    target = _activity()
    retract("log", [_linked_record(target, "log")])
    _linked_record(target, "decision", _ago(days=90))
    _linked_record(target, record_type, _ago(days=20))
    _age(target)

    assert [c["status"] for c in _candidates(conn)] == ["completed"]


def test_record_linked_to_another_activity_is_not_evidence(conn):
    target, other = _activity(), _activity(title="もう1件", status="completed")
    for record_type in _RECORD_TABLES:
        _linked_record(other, record_type)
    _age(target)

    assert [c["status"] for c in _candidates(conn)] == ["shelved"]


@pytest.mark.parametrize("record_type", list(_RECORD_TABLES))
def test_topic_sharing_its_number_with_a_record_is_not_evidence(conn, record_type):
    target, other = _activity(), _activity(title="もう1件", status="completed")
    topic_id = add_topic(title="話題", description="d", tags=["domain:chat"])["topic_id"]
    _link_record(target, "topic", topic_id)
    while _linked_record(other, record_type) < topic_id:
        pass
    assert conn.execute(
        f"SELECT COUNT(*) FROM {_RECORD_TABLES[record_type]} WHERE id = ?", (topic_id,)
    ).fetchone()[0] == 1
    _age(target)

    assert [c["status"] for c in _candidates(conn)] == ["shelved"]


@pytest.mark.parametrize(("with_log", "status"), [(True, "completed"), (False, "shelved")])
def test_goal_not_needed_falls_back_to_records(conn, with_log, status):
    target = _activity()
    assert "error" not in goal_service.set_goal(target, {"waiver": "一回きりの相談"})
    if with_log:
        _log_for(target)
    _age(target)

    assert [c["status"] for c in _candidates(conn)] == [status]


def test_judging_the_goal_after_auto_shelve_completes_it(conn):
    target = _activity()
    goal_id = _goal(target)
    _age(target)
    assert [c["status"] for c in _close(conn)] == ["shelved"]

    assert "error" not in goal_service.judge_goal(goal_id, "failed", "続きをやらない")

    row = _row(target)
    assert (row["status"], row["closed_by"], row["closed_reason"]) == (
        "completed",
        "goal_judge",
        "続きをやらない",
    )


def test_update_activity_rejects_auto_as_closed_by(conn):
    target = _activity()

    result = update_activity(target, status="completed", closed_by="auto")

    assert result["error"]["code"] == "VALIDATION_ERROR"
    assert (_row(target)["status"], _row(target)["closed_by"]) == ("in_progress", None)


@pytest.mark.parametrize("with_log", [True, False])
def test_check_in_reopens_and_the_reopened_one_is_not_closed_again(conn, with_log):
    target = _activity()
    if with_log:
        _log_for(target)
    _age(target)
    assert len(_close(conn)) == 1

    assert "error" not in check_in(target)

    assert _row(target)["status"] == "in_progress"
    assert _close(conn) == []


# --- 競合・無効化・失敗 ---------------------------------------------------


@pytest.mark.parametrize("touch", ["updated_at", "last_heartbeat_at"])
def test_row_touched_after_selection_is_not_closed(conn, touch):
    touched, idle = _activity(), _activity(title="もう1件")
    _age(touched)
    _age(idle)
    candidates = _candidates(conn)
    conn.execute(f"UPDATE activities SET {touch} = ? WHERE id = ?", (_ago(days=1), touched))
    conn.commit()

    closed = svc.close_candidates_with_conn(conn, candidates, NOW, DAYS)

    assert [c["id"] for c in closed] == [idle]
    assert (_row(touched)["status"], _row(touched)["closed_by"]) == ("in_progress", None)


def test_row_whose_status_changed_after_selection_is_not_closed(conn):
    target = _activity()
    _age(target)
    candidates = _candidates(conn)
    conn.execute("UPDATE activities SET status = 'snoozed' WHERE id = ?", (target,))
    conn.commit()

    assert svc.close_candidates_with_conn(conn, candidates, NOW, DAYS) == []
    assert (_row(target)["status"], _row(target)["closed_by"]) == ("snoozed", None)


@pytest.mark.parametrize("days", [0, -1])
def test_zero_or_negative_days_disables(conn, days):
    target = _activity()
    _age(target)

    assert _close(conn, days) == []
    assert _row(target)["status"] == "in_progress"


def _signals() -> list[tuple]:
    c = get_connection()
    try:
        return [
            (r["kind"], r["source"], r["occurrence_count"])
            for r in c.execute("SELECT * FROM signal_events ORDER BY id")
        ]
    finally:
        c.close()


def test_one_failure_does_not_stop_the_others_and_is_signaled(conn):
    first, broken, last = (_activity(title=f"相談{i}") for i in range(3))
    for activity_id in (first, broken, last):
        _age(activity_id)
    conn.execute(
        f"CREATE TRIGGER fail_one BEFORE UPDATE ON activities WHEN OLD.id = {broken} "
        "BEGIN SELECT RAISE(ABORT, 'broken'); END"
    )
    conn.commit()

    assert [c["id"] for c in _close(conn)] == [first, last]

    assert [_row(i)["status"] for i in (first, broken, last)] == ["shelved", "in_progress", "shelved"]
    assert _signals() == [("machine_error", "hook:oneoff_autoclose", 1)]


def test_locked_database_gives_up_without_raising(conn):
    for i in range(2):
        _age(_activity(title=f"相談{i}"))
    candidates = _candidates(conn)
    conn.execute("PRAGMA busy_timeout = 0")
    blocker = sqlite3.connect(conn.execute("PRAGMA database_list").fetchone()["file"])
    blocker.execute("BEGIN IMMEDIATE")
    try:
        assert svc.close_candidates_with_conn(conn, candidates, NOW, DAYS) == []
    finally:
        blocker.rollback()
        blocker.close()
    assert conn.in_transaction is False
    assert [c["id"] for c in _close(conn)] == [c["id"] for c in candidates]


# --- 仕事の進みで測る・閉じた後の戻し ------------------------------------------------


def test_rewriting_the_row_does_not_rewind_the_clock_but_delays_the_close(conn):
    """説明の書き直しでは日数は戻らない。直して7日は閉じず、過ぎれば元の進みからの日数で閉じる。"""
    target = _activity()
    _age(target, updated=_ago(days=40))
    for touched, found in ((6, []), (7, [40])):
        conn.execute("UPDATE activities SET updated_at = ? WHERE id = ?", (_ago(days=touched), target))
        conn.commit()
        assert [c["idle_days"] for c in _candidates(conn)] == found


def test_work_open_before_the_change_keeps_the_days_since_its_last_touch(conn):
    """測り方が変わる前に行を触って延びていた作業は、変わった直後には閉じず、前と同じ日に閉じる。"""
    target = _activity()
    _age(target, updated=_ago(days=40))
    for floor, found in ((DAYS - 1, []), (DAYS, [target])):
        conn.execute("UPDATE activities SET updated_at = ?, idle_floor_at = ? WHERE id = ?", (*[_ago(days=floor)] * 2, target))
        conn.commit()
        assert _candidate_ids(conn) == found


@pytest.mark.parametrize(("source", "days", "closes"), [("worker", DAYS - 1, False), ("worker", DAYS, True), ("patrol", 1, True)])
def test_a_reason_the_worker_wrote_keeps_the_work_open(conn, source, days, closes):
    """「まだ要る」と止まっているわけを書いた作業は、閾値の日数は閉じない。見回りの書いたわけでは延びない。"""
    target = _activity()
    _age(target, updated=_ago(days=40))
    conn.execute(
        "UPDATE activities SET stop_reason = '春を待つ', stop_holder = 'human', stop_reason_source = ?, stop_reason_at = ? WHERE id = ?",
        (source, _ago(days=days), target),
    )
    conn.commit()
    assert bool(_candidate_ids(conn)) is closes


def test_a_record_written_for_the_work_is_progress(conn):
    target = _activity()
    _log_for(target)
    _age(target)
    assert _candidate_ids(conn) == [target]
    conn.execute("UPDATE discussion_logs SET created_at = ?", (_ago(days=DAYS - 1),))
    conn.commit()
    assert _candidate_ids(conn) == []


def _auto_closes(conn) -> list[tuple]:
    return [
        tuple(r)
        for r in conn.execute("SELECT activity_id, kind, idle_days, reopened_at IS NOT NULL FROM auto_closes ORDER BY id")
    ]


def test_reopening_an_auto_closed_work_is_recorded(conn):
    target = _activity()
    _age(target)
    svc.close_stale_oneoffs_with_conn(conn, NOW, DAYS)
    assert _auto_closes(conn) == [(target, "oneoff", DAYS, 0)]

    def boom(_response):
        raise RuntimeError("boom")

    assert "error" in check_in(target, finalize=boom)
    assert _auto_closes(conn) == [(target, "oneoff", DAYS, 0)]
    assert _row(target)["resumed_at"] <= _ago(days=DAYS)

    assert "error" not in check_in(target)
    assert _auto_closes(conn) == [(target, "oneoff", DAYS, 1)]
