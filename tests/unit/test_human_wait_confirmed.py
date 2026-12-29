"""人の待ちは、人の答えに結んだ時だけ済みと数えるかのテスト。"""
import pytest

from src.db import get_connection
from src.services import ask_service, goal_service
from src.services.activity_service import add_activity, update_activity
from src.services.checkin_tier_service import collect_and_assemble
from src.services.decision_service import add_decisions
from src.services.discussion_log_service import add_logs
from src.services.material_service import add_material
from src.services.retract_service import retract
from src.services.topic_service import add_topic

NOTE_ONLY = {"op": "set", "state": "satisfied", "note": "口頭で聞いた"}


@pytest.fixture(autouse=True)
def _db(temp_db, disable_embedding):
    return temp_db


def _activity() -> int:
    return add_activity(title="作業", description="d", tags=["domain:test"], check_in=False)["activity_id"]


def _topic() -> int:
    return add_topic(title="話題", description="d", tags=["domain:test"])["topic_id"]


def _goal(*conditions: dict, activity_id: int | None = None) -> tuple[int, list[int]]:
    goal = goal_service.set_goal(
        activity_id or _activity(),
        {"new": {"handle": "g", "statement": "終わり", "conditions": list(conditions)}},
    )["goal"]
    goal_id = goal["goal_id_raw"]
    return goal_id, [c["id_raw"] for c in goal_service.get_goal(goal_id=goal_id)["conditions"]]


def _human(statement: str = "色を決める", **extra) -> dict:
    return {"statement": statement, "actor": "human", **extra}


def _decision(**extra) -> int:
    result = add_decisions([{"topic_id": _topic(), "decision": "青にする", "reason": "合意", **extra}])
    assert result["errors"] == []
    return result["created"][0]["decision_id"]


def _condition(goal_id: int, index: int = 0) -> dict:
    return goal_service.get_goal(goal_id=goal_id)["conditions"][index]


def _satisfy_with_note(goal_id: int, condition_id: int) -> dict:
    return goal_service.update_goal(goal_id, changes=[{**NOTE_ONLY, "id": condition_id}])


class TestUnconfirmed:
    def test_note_only_is_kept_as_unconfirmed_and_blocks_achieved(self):
        goal_id, [cond] = _goal(_human())

        result = _satisfy_with_note(goal_id, cond)

        assert result["unconfirmed_conditions"] == [{"id_raw": cond, "statement": "色を決める"}]
        assert "聞き直さない" in result["unconfirmed_hint"]
        block = result["goal"]
        assert (block["label"], block["progress"]) == ("active", "0/1")
        assert block["remaining"][0]["flags"] == ["unconfirmed"]
        assert (block["next"]["rule"], block["next"]["actor"]) == (16, "claude")
        error = goal_service.judge_goal(goal_id, "achieved")["error"]
        assert error["code"] == "GOAL_HUMAN_ANSWER_UNCONFIRMED"
        assert [c["id_raw"] for c in error["unconfirmed_conditions"]] == [cond]
        assert "error" not in goal_service.judge_goal(goal_id, "failed", note="やめた")

    def test_hint_is_given_only_for_newly_unconfirmed(self):
        goal_id, [first, _second] = _goal(_human(), _human("形を決める"))
        _satisfy_with_note(goal_id, first)
        result = goal_service.update_goal(goal_id, statement="別の終わり")
        assert "unconfirmed_conditions" not in result

    def test_records_and_answered_asks_confirm(self):
        activity_id = _activity()
        topic_id = _topic()
        ask_id = ask_service.add_ask("色は？", blocks=[activity_id], tags=["domain:test"])["id"]
        ask_service.answer_ask(ask_id, "青")
        log_id = add_logs([{"topic_id": topic_id, "title": "t", "content": "青"}])["created"][0]["log_id"]
        material_id = add_material(title="m", content="青", source="実機", tags=["domain:test"], related=[
            {"type": "topic", "ids": [topic_id]}])["material_id"]
        bounds = [("decision", _decision()), ("log", log_id), ("material", material_id), ("ask", ask_id)]
        goal_id, ids = _goal(*[_human(f"待ち{i}") for i in range(len(bounds))])

        result = goal_service.update_goal(goal_id, changes=[
            change
            for cond, (type_, bound_id) in zip(ids, bounds, strict=True)
            for change in ({"op": "edit", "id": cond, "bound": {"type": type_, "id": bound_id}},
                           {"op": "set", "id": cond, "state": "satisfied"})
        ])

        assert result["goal"]["label"] == "judge_ready"
        assert "error" not in goal_service.judge_goal(goal_id, "achieved")

    @pytest.mark.parametrize("bound_to", ["activity", "open_ask", "withdrawn_ask"])
    def test_bindings_without_an_answer_stay_unconfirmed(self, bound_to):
        child = _activity()
        if bound_to == "activity":
            bound = {"type": "activity", "id": child}
            update_activity(child, status="completed")
        else:
            bound = {"type": "ask", "id": ask_service.add_ask("色は？", blocks=[child], tags=["domain:test"])["id"]}
        goal_id, [cond] = _goal(_human(bound=bound))
        _satisfy_with_note(goal_id, cond)
        if bound_to == "withdrawn_ask":
            ask_service.withdraw_ask(bound["id"], "やめた")
        assert _condition(goal_id)["flags"] == ["unconfirmed"]

    @pytest.mark.parametrize("actor", ["claude", "external"])
    def test_other_actors_are_not_affected(self, actor):
        goal_id, [cond] = _goal({"statement": "済ませる", "actor": actor})
        assert _satisfy_with_note(goal_id, cond)["goal"]["label"] == "judge_ready"

    @pytest.mark.parametrize("with_child", [False, True])
    def test_resolves_binds_an_unconfirmed_wait(self, with_child):
        bound = {"bound": {"type": "activity", "id": _activity()}} if with_child else {}
        goal_id, [cond] = _goal(_human(**bound))
        _satisfy_with_note(goal_id, cond)

        decision_id = _decision(resolves=[cond])

        assert _condition(goal_id)["bound"]["id_raw"] == decision_id
        assert goal_service.get_goal(goal_id=goal_id)["label"] == "judge_ready"

    def test_answer_left_in_the_note_can_be_logged_without_asking_again(self):
        goal_id, [cond] = _goal(_human())
        assert "note" in _satisfy_with_note(goal_id, cond)["unconfirmed_hint"]

        result = add_logs([{"topic_id": _topic(), "title": "色の答え", "content": "口頭で聞いた", "resolves": [cond]}])

        assert result["errors"] == []
        assert goal_service.get_goal(goal_id=goal_id)["label"] == "judge_ready"

    def test_idle_work_is_not_autoclosed_as_done(self):
        from src.services.oneoff_autoclose_service import decide_outcome_with_conn

        activity_id = _activity()
        goal_id, [cond] = _goal(_human(), activity_id=activity_id)
        _satisfy_with_note(goal_id, cond)
        conn = get_connection()
        try:
            assert decide_outcome_with_conn(conn, activity_id)[0] == "shelved"
        finally:
            conn.close()


class TestRetractReopens:
    def test_reopened_wait_is_told_at_check_in_until_bound_again(self):
        activity_id = _activity()
        goal_id, [cond] = _goal(_human(), activity_id=activity_id)
        decision_id = _decision(resolves=[cond])

        result = retract("decision", [decision_id])

        assert [c["condition_id_raw"] for c in result["reopened_conditions"]] == [cond]
        assert result["reopened_hint"]
        condition = _condition(goal_id)
        assert (condition["state"], condition["bound"]) == ("open", None)
        told = collect_and_assemble(activity_id)["control"]["reopened_waits"]
        assert told["items"][0]["condition_id_raw"] == cond
        assert "青にする" in told["items"][0]["reason"]

        _decision(resolves=[cond])
        assert "reopened_waits" not in collect_and_assemble(activity_id)["control"]

    def test_undo_restores_the_wait_and_its_note(self):
        goal_id, [cond] = _goal(_human(note="元のメモ"))
        decision_id = _decision(resolves=[cond])
        before = _condition(goal_id)
        retract("decision", [decision_id])

        result = retract("decision", [decision_id], undo=True)

        assert [c["condition_id_raw"] for c in result["restored_conditions"]] == [cond]
        after = _condition(goal_id)
        assert [after[k] for k in ("state", "note", "bound")] == [before[k] for k in ("state", "note", "bound")]

    def test_undo_leaves_a_wait_bound_to_another_answer(self):
        goal_id, [cond] = _goal(_human())
        first = _decision(resolves=[cond])
        retract("decision", [first])
        second = _decision(resolves=[cond])

        assert "restored_conditions" not in retract("decision", [first], undo=True)
        assert _condition(goal_id)["bound"]["id_raw"] == second

    def test_judged_goals_and_claude_conditions_are_left_alone(self):
        decision_id = _decision()
        bound = {"bound": {"type": "decision", "id": decision_id}, "state": "satisfied"}
        goal_id, _ids = _goal({"statement": "書く", "actor": "claude", **bound})
        assert "reopened_conditions" not in retract("decision", [decision_id])
        assert _condition(goal_id)["flags"] == ["broken"]

        retract("decision", [decision_id], undo=True)
        goal_service.update_goal(goal_id, changes=[{"op": "add", **_human(), **bound}])
        assert "error" not in goal_service.judge_goal(goal_id, "achieved")
        assert "reopened_conditions" not in retract("decision", [decision_id])
