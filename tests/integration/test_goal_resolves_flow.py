"""人待ちのgoal条件を、答えを書いた記録で閉じて判定まで進める流れの結合テスト。

MCPツール（src.main）経由で、ask束縛の人待ち条件 → add_logsのresolvesで閉じる
（askも回答済みになる）→ get_goalで束縛先が済と読める → judge_goalで達成、までを通す。
人待ち条件を根拠なしでupdate_goalからsatisfiedにする書き込みが拒まれることも確かめる。
"""
from src.db import get_connection
from src.main import add_logs, get_goal, judge_goal, set_goal, update_goal
from src.services import ask_service
from src.services.activity_service import add_activity
from src.services.decision_service import add_decisions
from src.services.topic_service import add_topic


def _setup(handle: str):
    act = add_activity(title="待ちのある作業", description="d", tags=["domain:test"], check_in=False)["activity_id"]
    ask_id = ask_service.add_ask("AとBどっち?", tags=["domain:test"], blocks=[act], notify=False)["id"]
    set_goal(
        act,
        {"new": {"handle": handle, "statement": "方針が決まる", "conditions": [
            {"statement": "いしぞのがAかBを決める", "actor": "human", "bound": {"type": "ask", "id": ask_id}},
            {"statement": "決まった方で実装する", "actor": "claude", "state": "satisfied", "note": "済"},
        ]}},
    )
    goal = get_goal(handle=handle)
    cond_id = goal["conditions"][0]["id_raw"]
    topic_id = add_topic(title=f"t-{handle}", description="d", tags=["domain:test"])["topic_id"]
    return goal["goal_id_raw"], cond_id, ask_id, topic_id


def test_log_resolves_human_wait_then_goal_can_be_judged(temp_db):
    goal_id, cond_id, ask_id, topic_id = _setup("flow-log")

    result = add_logs([{"topic_id": topic_id, "content": "Aで行くと回答があった", "resolves": [cond_id]}])
    created = result["created"][0]
    assert created["resolved_conditions"] == [{"id_raw": cond_id, "goal_handle": "flow-log"}]

    goal = get_goal(goal_id=goal_id)
    cond = goal["conditions"][0]
    assert cond["state"] == "satisfied"
    assert cond["bound"]["type"] == "log"
    assert cond["bound"]["state"] == "done"
    assert cond["checked_by"] == "claude"
    assert goal["label"] == "judge_ready"
    conn = get_connection()
    try:
        status = conn.execute("SELECT status FROM asks WHERE id = ?", (ask_id,)).fetchone()["status"]
    finally:
        conn.close()
    # 答えはログにあるので、askは振り分け待ちに残らない
    assert status == "dismissed"

    judged = judge_goal(goal_id, "achieved")
    assert judged["verdict"] == "achieved"


def test_decision_resolves_and_update_goal_rule(temp_db):
    goal_id, cond_id, _, topic_id = _setup("flow-decision")

    # ask束縛を外した人待ち条件は、束縛もnoteも無いままsatisfiedにできない
    update_goal(goal_id, changes=[{"op": "edit", "id": cond_id, "bound": None}])
    rejected = update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "state": "satisfied"}])
    assert rejected["error"]["code"] == "VALIDATION_ERROR"

    checked = update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "checked": True, "checked_by": "human"}])
    assert "error" not in checked
    assert get_goal(goal_id=goal_id)["conditions"][0]["checked_by"] == "human"

    result = add_decisions([{"topic_id": topic_id, "decision": "Aで行く", "reason": "回答", "resolves": [cond_id]}])
    assert result["errors"] == []
    cond = get_goal(goal_id=goal_id)["conditions"][0]
    assert cond["bound"]["type"] == "decision"
    assert cond["state"] == "satisfied"
