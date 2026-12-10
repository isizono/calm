"""check_inのcontrol.new_logs（子を持つアクティビティに前回のcheck_in以降に届いたログ）のテスト。"""
import pytest

import src.services.checkin_tier_service as checkin_tier_service
from src.db import get_connection
from src.services import goal_service as gs
from src.services.activity_service import add_activity
from src.services.checkin_tier_service import NEW_LOGS_MAX, collect_and_assemble
from src.services.relation_service import add_relation
from src.services.retract_service import retract
from src.services.topic_service import add_topic
from tests.helpers import add_log

DEFAULT_TAGS = ["domain:test"]


def _activity(title: str) -> int:
    return add_activity(title=title, description="背景", tags=DEFAULT_TAGS, check_in=False)["activity_id"]


@pytest.fixture
def parent(temp_db):
    """子を1本結んだまとめ役と、そのtopic。"""
    parent_id = _activity("[統合] まとめ役")
    child_id = _activity("子の作業")
    topic_id = add_topic(title="まとめ役の経緯", description="d", tags=DEFAULT_TAGS)["topic_id"]
    add_relation("activity", parent_id, [{"type": "topic", "ids": [topic_id]}])
    result = gs.set_goal(
        parent_id,
        {"new": {"handle": "orch", "statement": "子が終わる", "conditions": [
            {"statement": "子", "actor": "claude", "bound": {"type": "activity", "id": child_id}},
        ]}},
    )
    assert "error" not in result, result
    return {"id": parent_id, "topic": topic_id}


def _last_read(activity_id: int):
    conn = get_connection()
    try:
        return conn.execute("SELECT last_read_log_id FROM activities WHERE id = ?", (activity_id,)).fetchone()[0]
    finally:
        conn.close()


def _log(topic_id: int, title: str) -> int:
    return add_log(topic_id, title=title, content=f"{title}の本文")["log_id"]


def test_first_check_in_only_starts_counting_from_the_latest_log(parent):
    old = _log(parent["topic"], "前からあった報告")

    result = collect_and_assemble(parent["id"])

    assert "new_logs" not in result["control"]
    assert _last_read(parent["id"]) == old


def test_first_check_in_starts_from_the_latest_log_anywhere(parent):
    elsewhere = add_topic(title="別の話", description="d", tags=DEFAULT_TAGS)["topic_id"]
    other = _log(elsewhere, "よそのログ")

    collect_and_assemble(parent["id"])

    assert _last_read(parent["id"]) == other


def test_old_logs_of_a_topic_linked_later_are_not_new(parent):
    old_topic = add_topic(title="前からある話", description="d", tags=DEFAULT_TAGS)["topic_id"]
    _log(old_topic, "前からあったログ")
    collect_and_assemble(parent["id"])
    add_relation("activity", parent["id"], [{"type": "topic", "ids": [old_topic]}])
    fresh = _log(old_topic, "関連づけた後の報告")

    result = collect_and_assemble(parent["id"])

    assert [i["id_raw"] for i in result["control"]["new_logs"]["items"]] == [fresh]


def test_activities_sharing_one_goal_are_not_each_others_children(temp_db):
    a = _activity("相乗りA")
    b = _activity("相乗りB")
    topic_id = add_topic(title="共有の経緯", description="d", tags=DEFAULT_TAGS)["topic_id"]
    add_relation("activity", a, [{"type": "topic", "ids": [topic_id]}])
    goal = gs.set_goal(a, {"new": {"handle": "shared", "statement": "二人で終える", "conditions": [
        {"statement": "Bをやる", "actor": "claude", "bound": {"type": "activity", "id": b}},
    ]}})
    assert "error" not in goal, goal
    conn = get_connection()
    try:
        goal_id = conn.execute("SELECT goal_id FROM goal_activities WHERE activity_id = ?", (a,)).fetchone()[0]
    finally:
        conn.close()
    assert "error" not in gs.set_goal(b, {"goal_id": goal_id})

    collect_and_assemble(a)

    assert _last_read(a) is None


def test_first_check_in_with_no_logs_starts_from_zero(parent):
    collect_and_assemble(parent["id"])
    first = _log(parent["topic"], "最初の報告")

    result = collect_and_assemble(parent["id"])

    assert [i["id_raw"] for i in result["control"]["new_logs"]["items"]] == [first]


def test_logs_written_since_the_last_check_in_are_shown_once(parent):
    collect_and_assemble(parent["id"])
    a = _log(parent["topic"], "子Aの報告: PR出した")
    b = _log(parent["topic"], "子Bの報告: CI待ち")

    result = collect_and_assemble(parent["id"])

    items = result["control"]["new_logs"]["items"]
    assert [(i["id_raw"], i["title"]) for i in items] == [(b, "子Bの報告: CI待ち"), (a, "子Aの報告: PR出した")]
    assert all(i["created_at"] for i in items)
    assert "more" not in result["control"]["new_logs"]
    assert _last_read(parent["id"]) == b

    again = collect_and_assemble(parent["id"])

    assert "new_logs" not in again["control"]


def test_retracted_logs_are_not_shown(parent):
    collect_and_assemble(parent["id"])
    kept = _log(parent["topic"], "残る報告")
    dropped = _log(parent["topic"], "取り消した報告")
    assert "error" not in retract("log", [dropped])

    result = collect_and_assemble(parent["id"])

    assert [i["id_raw"] for i in result["control"]["new_logs"]["items"]] == [kept]


def test_many_logs_are_capped_with_the_rest_counted(parent):
    collect_and_assemble(parent["id"])
    ids = [_log(parent["topic"], f"報告{n}") for n in range(NEW_LOGS_MAX + 3)]

    result = collect_and_assemble(parent["id"])

    block = result["control"]["new_logs"]
    assert [i["id_raw"] for i in block["items"]] == list(reversed(ids))[:NEW_LOGS_MAX]
    assert block["more"] == 3
    assert block["next"] == {
        "tool": "get_by_ids",
        "args": {"items": [{"type": "log", "id": i} for i in list(reversed(ids))[NEW_LOGS_MAX:]]},
    }
    assert _last_read(parent["id"]) == ids[-1]


def test_logs_of_unrelated_topics_are_not_shown(parent):
    collect_and_assemble(parent["id"])
    other = add_topic(title="別の話", description="d", tags=DEFAULT_TAGS)["topic_id"]
    _log(other, "関係ないログ")

    result = collect_and_assemble(parent["id"])

    assert "new_logs" not in result["control"]


def test_activity_without_children_keeps_no_read_position(temp_db):
    aid = _activity("ふつうの作業")
    topic_id = add_topic(title="経緯", description="d", tags=DEFAULT_TAGS)["topic_id"]
    add_relation("activity", aid, [{"type": "topic", "ids": [topic_id]}])
    _log(topic_id, "ログ")

    result = collect_and_assemble(aid)

    assert "new_logs" not in result["control"]
    assert _last_read(aid) is None


def test_read_position_stays_when_the_response_fails(parent, monkeypatch):
    collect_and_assemble(parent["id"])
    _log(parent["topic"], "失敗したcheck_inで出しかけた報告")
    before = _last_read(parent["id"])

    def broken(result):
        raise RuntimeError("最終化に失敗")

    failed = collect_and_assemble(parent["id"], finalize=broken)

    assert failed["error"]["code"] == "DATABASE_ERROR"
    assert _last_read(parent["id"]) == before


def test_read_position_stays_when_the_budget_cut_the_section(parent):
    collect_and_assemble(parent["id"])
    log_id = _log(parent["topic"], "予算で削られた報告")
    before = _last_read(parent["id"])

    def drop_new_logs(result):
        result["control"].pop("new_logs", None)
        return result

    collect_and_assemble(parent["id"], finalize=drop_new_logs)
    assert _last_read(parent["id"]) == before

    shown = collect_and_assemble(parent["id"])
    assert [i["id_raw"] for i in shown["control"]["new_logs"]["items"]] == [log_id]


def test_read_position_never_moves_backwards(parent):
    collect_and_assemble(parent["id"])
    log_id = _log(parent["topic"], "報告")
    conn = get_connection()
    try:
        checkin_tier_service._advance_last_read_log(conn, parent["id"], log_id + 100)
        checkin_tier_service._advance_last_read_log(conn, parent["id"], log_id)
    finally:
        conn.close()

    assert _last_read(parent["id"]) == log_id + 100


def test_activity_whose_goal_is_judged_no_longer_counts_as_a_parent(parent):
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE goals SET closed = 1, verdict = 'achieved', judged_at = CURRENT_TIMESTAMP, judged_by = 'session' "
            "WHERE id = (SELECT goal_id FROM goal_activities WHERE activity_id = ?)",
            (parent["id"],),
        )
        conn.commit()
    finally:
        conn.close()

    collect_and_assemble(parent["id"])

    assert _last_read(parent["id"]) is None
