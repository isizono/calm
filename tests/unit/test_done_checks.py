"""待ちの「済んだと分かる確かめ方」のテスト。書かせる・閉じる・見せる・決定の反映。"""
import asyncio
from unittest.mock import MagicMock

import pytest
from fastmcp.tools import ToolResult

import src.middleware.done_check_middleware as done_check_middleware
from src.db import get_connection
from src.middleware.done_check_middleware import NOTICE_KEY, DoneCheckMiddleware
from src.services import (
    activity_service,
    ask_service,
    done_check_service,
    goal_service,
    work_board_service,
)
from src.services.activity_service import add_activity, update_activity
from src.services.check_target import names_mark, parse_check, visible_from_outside
from src.services.decision_service import add_decisions
from src.services.discussion_log_service import add_logs
from src.services.topic_service import add_topic
from src.services.wait_evidence_service import later_records_for_conditions
from src.work_board.patrol import pick_targets

PULL = "https://github.com/acme/widget/pull/41"
CHECK = {"target": PULL, "done": "merged になっている"}


@pytest.fixture(autouse=True)
def _db(temp_db, disable_embedding, monkeypatch):
    import src.config as config

    monkeypatch.setattr(config, "DB_PATH", None)
    return temp_db


def _activity(title: str = "作業") -> int:
    return add_activity(title=title, description="d", tags=["domain:test"], check_in=False)["activity_id"]


def _topic() -> int:
    return add_topic(title="話題", description="d", tags=["domain:test"])["topic_id"]


def _goal(*conditions: dict, activity_id: int | None = None) -> tuple[int, list[int]]:
    result = goal_service.set_goal(
        activity_id or _activity(),
        {"new": {"handle": "g", "statement": "終わり", "conditions": list(conditions)}},
    )
    goal_id = result["goal"]["goal_id_raw"]
    return goal_id, [c["id_raw"] for c in goal_service.get_goal(goal_id=goal_id)["conditions"]]


def _human(statement: str = "PRをマージしてもらう", **extra) -> dict:
    return {"statement": statement, "actor": "human", **extra}


def _condition(goal_id: int, index: int = 0) -> dict:
    return goal_service.get_goal(goal_id=goal_id)["conditions"][index]


def _set(goal_id: int, condition_id: int, **change) -> dict:
    return goal_service.update_goal(goal_id, changes=[{"op": "set", "id": condition_id, **change}])


def _age_waits(days: int = 3) -> None:
    """待ち始めを過去にずらす（後の記録は待ち始めの6時間後から数える）。"""
    conn = get_connection()
    for table, column in (("goal_conditions", "updated_at"), ("activities", "stop_reason_at")):
        conn.execute(f"UPDATE {table} SET {column} = datetime({column}, ?)", (f"-{days} days",))
    conn.commit()
    conn.close()


def _call(tool: str, args: dict, structured: dict | None = None) -> str | None:
    """middlewareを通した応答の先頭に置かれた文。"""
    message = MagicMock(arguments=args)
    message.name = tool
    result = ToolResult(structured_content=structured if structured is not None else {"ok": 1})

    async def call_next(_context):
        return result

    out = asyncio.run(DoneCheckMiddleware().on_call_tool(MagicMock(message=message), call_next))
    text = out.structured_content.get(NOTICE_KEY)
    if text is not None:
        assert next(iter(out.structured_content)) == NOTICE_KEY
        assert out.content[0].text == text
    return text


class TestForm:
    @pytest.mark.parametrize("bad", ["x", {}, {"target": "a"}, {"target": " ", "done": "b"}, {**CHECK, "x": 1}])
    def test_malformed_check_is_rejected(self, bad):
        with pytest.raises(ValueError):
            parse_check(bad)
        result = goal_service.set_goal(
            _activity(), {"new": {"handle": "g", "statement": "s", "conditions": [_human(check=bad)]}}
        )
        assert result["error"]["code"] == "VALIDATION_ERROR"

    @pytest.mark.parametrize(("target", "visible"), [
        (PULL, True),
        ("本番の画面 https://example.com/status を開く", True),
        ("~/.config/app.toml", False),
        ("http://localhost:3000/", False),
        ("http://192.168.0.6/admin", False),
        ("http://mini.local/x", False),
    ])
    def test_visible_from_outside(self, target, visible):
        assert visible_from_outside(target) is visible

    def test_number_is_not_matched_inside_a_longer_number(self):
        assert names_mark("#41 を見た", "#41")
        assert not names_mark("#412 を見た", "#41")


class TestAsksForACheck:
    @pytest.mark.parametrize("actor", ["human", "external"])
    def test_new_wait_without_check_is_asked_for_one(self, actor):
        result = goal_service.set_goal(
            _activity(),
            {"new": {"handle": "g", "statement": "s", "conditions": [
                {"statement": "待つ", "actor": actor}, {"statement": "やる", "actor": "claude"},
            ]}},
        )
        assert [c["statement"] for c in result["check_request"]["conditions"]] == ["待つ"]

    def test_wait_with_check_or_bound_to_an_ask_is_not_asked(self):
        activity_id = _activity()
        ask_id = ask_service.add_ask("色は？", [activity_id], ["domain:test"])["id"]
        result = goal_service.set_goal(
            activity_id,
            {"new": {"handle": "g", "statement": "s", "conditions": [
                _human(check=CHECK), _human("色", bound={"type": "ask", "id": ask_id}),
            ]}},
        )
        assert "check_request" not in result

    def test_update_goal_asks_only_for_waits_this_call_opened(self):
        goal_id, [first] = _goal(_human("前からの待ち"))
        added = goal_service.update_goal(goal_id, changes=[{"op": "add", **_human("足した待ち")}])
        assert [c["statement"] for c in added["check_request"]["conditions"]] == ["足した待ち"]
        assert "check_request" not in _set(goal_id, first, checked=True)

    def test_handing_a_condition_to_a_human_asks_too(self):
        goal_id, [cond] = _goal({"statement": "再起動", "actor": "claude"})
        result = goal_service.update_goal(goal_id, changes=[{"op": "edit", "id": cond, "actor": "human"}])
        assert result["check_request"]["conditions"][0]["id_raw"] == cond


class TestClosing:
    def test_someones_word_is_not_enough(self):
        goal_id, [cond] = _goal(_human(check=CHECK))
        result = _set(goal_id, cond, state="satisfied", note="本人がやったと言った")
        assert result["error"]["code"] == "VALIDATION_ERROR"
        assert _condition(goal_id)["state"] == "open"

    def test_what_was_seen_closes_the_wait_without_a_human_answer(self):
        goal_id, [cond] = _goal(_human(check=CHECK, note="背景"))
        result = _set(goal_id, cond, state="satisfied", seen="merged と出ている")
        assert "unconfirmed_conditions" not in result
        closed = _condition(goal_id)
        assert closed["check"]["seen"] == "merged と出ている"
        assert closed["note"] == "背景"
        assert goal_service.judge_goal(goal_id, "achieved")["goal"]["label"] == "closed"

    def test_still_waiting_keeps_what_was_seen_and_when(self):
        goal_id, [cond] = _goal(_human(check=CHECK))
        assert _set(goal_id, cond, checked=True)["error"]["code"] == "VALIDATION_ERROR"
        _set(goal_id, cond, checked=True, seen="open のまま")
        waiting = _condition(goal_id)
        assert (waiting["state"], waiting["check"]["seen"]) == ("open", "open のまま")
        assert waiting["checked_at"] is not None

    def test_seen_without_a_check_is_refused_but_both_fit_in_one_call(self):
        goal_id, [cond] = _goal(_human(f"{PULL} をマージ"))
        assert _set(goal_id, cond, state="satisfied", seen="merged")["error"]["code"] == "VALIDATION_ERROR"
        result = goal_service.update_goal(goal_id, changes=[
            {"op": "edit", "id": cond, "check": CHECK},
            {"op": "set", "id": cond, "state": "satisfied", "seen": "merged"},
        ])
        assert "error" not in result and "unconfirmed_conditions" not in result

    def test_pressing_done_on_the_board_leaves_it_to_be_checked(self):
        goal_id, [cond] = _goal(_human(check=CHECK))
        assert "error" not in work_board_service.resolve_condition(cond, "satisfied", "やった")
        assert "unconfirmed" in _condition(goal_id)["flags"]
        error = goal_service.judge_goal(goal_id, "achieved")["error"]
        assert error["code"] == "GOAL_HUMAN_ANSWER_UNCONFIRMED"
        assert error["unconfirmed_conditions"][0]["check"] == CHECK

        _set(goal_id, cond, state="satisfied", seen="merged")
        assert "unconfirmed" not in _condition(goal_id)["flags"]

    def test_looking_after_a_claim_may_say_who_looked(self):
        goal_id, [cond] = _goal(_human(check=CHECK))
        work_board_service.resolve_condition(cond, "satisfied", "やった")
        assert "error" not in _set(goal_id, cond, state="satisfied", seen="merged", checked_by="claude")
        assert "unconfirmed" not in _condition(goal_id)["flags"]

    def test_overdue_external_wait_tells_to_look_at_the_target(self):
        goal_id, _ = _goal(
            {"statement": "審査", "actor": "external", "check": CHECK},
            {"statement": "出す", "actor": "claude", "state": "satisfied"},
        )
        _age_waits(30)
        step = goal_service.get_goal(goal_id=goal_id)["next"]
        assert step["rule"] == 13 and PULL in step["what"] and "seen" in step["what"]

    def test_not_done_after_all_goes_back_to_open(self):
        goal_id, [cond] = _goal(_human(check=CHECK))
        work_board_service.resolve_condition(cond, "satisfied", "やった")
        _set(goal_id, cond, state="open", seen="まだ open")
        assert _condition(goal_id)["state"] == "open"

    def test_a_recorded_answer_does_not_confirm_it(self):
        goal_id, [cond] = _goal(_human(check=CHECK))
        result = add_decisions([
            {"topic_id": _topic(), "decision": "マージした", "reason": "本人", "resolves": [cond]}
        ])
        resolved = result["created"][0]["resolved_conditions"][0]
        assert resolved["check"] == CHECK and resolved["check_hint"]
        assert "unconfirmed" in _condition(goal_id)["flags"]

    def test_an_external_wait_with_a_check_follows_the_same_rule(self):
        goal_id, [cond] = _goal({"statement": "審査", "actor": "external", "check": CHECK})
        _set(goal_id, cond, state="satisfied", note="済んだらしい", checked_by="human")
        assert "unconfirmed" in _condition(goal_id)["flags"]

    def test_seen_from_before_a_reopening_does_not_count(self):
        goal_id, [cond] = _goal(_human(check=CHECK))
        _set(goal_id, cond, state="satisfied", seen="merged")
        _set(goal_id, cond, state="open", note="差し戻し")
        _set(goal_id, cond, state="satisfied", note="またやった", checked_by="human")
        assert "unconfirmed" in _condition(goal_id)["flags"]


class TestStopReason:
    def test_asks_for_a_check_when_someone_else_holds_it(self):
        activity_id = _activity()
        for holder, asked in (("human", True), ("external", True), ("claude", False)):
            result = update_activity(activity_id, stop_reason=f"{holder}待ち", stop_holder=holder)
            assert ("check_request" in result) is asked
        result = update_activity(activity_id, stop_reason="審査待ち", stop_holder="external", stop_check=CHECK)
        assert result["stop_reason"]["check"] == CHECK
        assert "check_request" not in result

    def test_cannot_be_cleared_or_replaced_without_looking(self):
        activity_id = _activity()
        update_activity(activity_id, stop_reason="審査待ち", stop_holder="external", stop_check=CHECK)
        assert update_activity(activity_id, stop_reason="")["error"]["code"] == "VALIDATION_ERROR"
        assert update_activity(activity_id, stop_reason="別", stop_holder="claude")["error"]["code"] == "VALIDATION_ERROR"
        assert update_activity(activity_id, status="in_progress", stop_reason="")["error"]["code"] == "VALIDATION_ERROR"
        still = update_activity(activity_id, stop_check={"seen": "まだ open"})["stop_reason"]
        assert still["check"]["seen"] == "まだ open" and still["check"]["checked_at"]
        assert update_activity(activity_id, stop_reason="", stop_check={"seen": "merged"})["stop_reason"] is None

    def test_check_goes_with_the_reason_it_belongs_to(self):
        activity_id = _activity()
        assert update_activity(activity_id, stop_check=CHECK)["error"]["code"] == "VALIDATION_ERROR"
        assert update_activity(activity_id, stop_check={"seen": "x"})["error"]["code"] == "VALIDATION_ERROR"
        update_activity(activity_id, stop_reason="審査待ち", stop_holder="external", stop_check=CHECK)
        assert "check" in update_activity(activity_id, stop_reason="審査待ち", stop_holder="external")["stop_reason"]
        replaced = update_activity(
            activity_id, status="in_progress", stop_reason="返事待ち", stop_holder="human", stop_check={"seen": "merged"}
        )
        assert "check" not in replaced["stop_reason"] and "check_request" in replaced

    def test_patrol_does_not_overwrite_a_reason_with_a_check(self):
        activity_id = _activity()
        update_activity(activity_id, stop_reason="審査待ち", stop_holder="external", stop_check=CHECK)
        conn = get_connection()
        conn.execute("UPDATE activities SET stop_reason_at = datetime('now', '-9 days')")
        conn.commit()
        conn.close()
        result = activity_service.set_stop_reason(activity_id, "", source="patrol")
        assert result["error"]["code"] == "CONFLICT"

    def test_patrol_does_not_keep_picking_up_work_whose_reason_it_may_not_write(self):
        # 理由を書いた後に作業を開いても、確かめ方のある理由はボードに残る。残らないと見回りが毎回拾って断られる
        activity_id = _activity()
        update_activity(activity_id, status="in_progress")
        update_activity(activity_id, stop_reason="審査待ち", stop_holder="external", stop_check=CHECK)
        conn = get_connection()
        conn.execute(
            "UPDATE activities SET stop_reason_at = datetime('now', '-9 days'), "
            "updated_at = datetime('now', '-5 days'), last_heartbeat_at = NULL"
        )
        conn.commit()
        conn.close()
        board = work_board_service.get_work_board()
        assert pick_targets(board) == ([], 0)
        [stop] = [a["stop"] for a in board["activities"] if a["id"] == activity_id]
        assert (stop["reason"], stop["holder"]) == ("審査待ち", "external")


class TestShownFirst:
    def test_check_in_shows_target_last_look_and_later_records(self):
        activity_id = _activity()
        goal_id, [cond] = _goal(_human(check=CHECK), activity_id=activity_id)
        _set(goal_id, cond, checked=True, seen="open のまま")
        _age_waits()
        topic_id = _topic()
        add_logs([
            {"topic_id": topic_id, "title": "別件", "content": "widget の #412 を直した"},
            {"topic_id": topic_id, "title": "取り込み", "content": f"{PULL} を取り込んだ"},
        ])
        text = _call("check_in", {"activity_id": activity_id})
        assert PULL in text and "merged になっている" in text
        assert "open のまま" in text
        assert "取り込み" in text and "別件" not in text
        assert f'"id": {cond}' in text

    def test_old_wait_with_a_pull_request_in_its_text(self):
        activity_id = _activity()
        _goal(_human(f"{PULL} を見てもらう"), _human("色を決める"), activity_id=activity_id)
        text = _call("check_in", {"activity_id": activity_id})
        assert "確かめ方の無い古い待ち" in text and PULL in text and "取り下げ" in text
        assert "色を決める" not in text

    def test_stop_reason_and_ask_are_covered(self):
        activity_id = _activity()
        update_activity(activity_id, stop_reason=f"{PULL} の審査待ち", stop_holder="external")
        ask_service.add_ask("https://github.com/acme/widget/pull/7 を入れる？", [activity_id], ["domain:test"])
        text = _call("check_in", {"activity_id": activity_id})
        assert "stop_check" in text and 'resolve_ask(ask_id=1, action="withdraw"' in text

    def test_question_tied_to_a_wait_that_is_already_done_can_be_withdrawn_too(self):
        activity_id = _activity()
        ask_id = ask_service.add_ask(f"{PULL} をマージして", [activity_id], ["domain:test"])["id"]
        goal_id, [cond] = _goal(_human(check=CHECK, bound={"type": "ask", "id": ask_id}), activity_id=activity_id)
        assert f"resolve_ask(ask_id={ask_id}," in _call("check_in", {"activity_id": activity_id})
        _set(goal_id, cond, state="satisfied", seen="merged")
        assert "error" not in ask_service.withdraw_ask(ask_id, "merged を見た", obsolete=True)
        assert goal_service.judge_goal(goal_id, "achieved")["goal"]["label"] == "closed"

    def test_long_target_is_shown_whole(self):
        activity_id = _activity()
        target = "https://example.com/" + "a" * 270
        _goal(_human(check={"target": target, "done": "OK"}), activity_id=activity_id)
        assert target in _call("check_in", {"activity_id": activity_id})

    def test_claimed_wait_is_shown_until_someone_looks(self):
        activity_id = _activity()
        goal_id, [cond] = _goal(_human(check=CHECK), activity_id=activity_id)
        work_board_service.resolve_condition(cond, "satisfied", "やった")
        assert "未確認" in _call("check_in", {"activity_id": activity_id})
        _set(goal_id, cond, state="satisfied", seen="merged")
        assert _call("check_in", {"activity_id": activity_id}) is None

    def test_nothing_is_added_without_a_checkable_wait_or_on_error(self):
        activity_id = _activity()
        _goal(_human("色を決める"), activity_id=activity_id)
        assert _call("check_in", {"activity_id": activity_id}) is None
        assert _call("check_in", {"activity_id": activity_id}, {"error": {}}) is None
        assert _call("get_goal", {"activity_id": activity_id}) is None

    def test_before_asking_only_waits_on_the_same_subject(self):
        _goal(
            _human("サスペンド復帰を実機で試す", check={"target": "journalctlのサスペンド記録", "done": "復帰の行がある"}),
            _human(check=CHECK),
        )
        text = _call("find_answers", {"question": "サスペンド復帰の確認は済みましたか？"})
        assert "サスペンド" in text and PULL not in text
        assert PULL in _call("find_answers", {"question": "#41 はマージしましたか？"})
        assert _call("find_answers", {"question": "昼食は何がいい？"}) is None

    def test_adding_an_ask_shows_waits_of_the_blocked_work_but_not_itself(self):
        activity_id = _activity()
        _goal(_human("実機で試す", check={"target": "~/log.txt", "done": "OK の行"}), activity_id=activity_id)
        question = f"{PULL} を入れていい？"
        result = ask_service.add_ask(question, [activity_id], ["domain:test"])
        text = _call("add_ask", {"question": question, "blocks": [activity_id]}, result)
        assert "~/log.txt" in text and PULL not in text
        assert f"resolve_ask(ask_id={result['id']}," in text

    def test_window_without_local_access_is_told_what_it_cannot_check(self, monkeypatch):
        activity_id = _activity()
        _goal(_human("a", check={"target": "~/log.txt", "done": "OK"}), _human("b", check=CHECK), activity_id=activity_id)
        assert "この窓では確かめられない" not in _call("check_in", {"activity_id": activity_id})
        monkeypatch.setattr(done_check_middleware, "is_unidentified_http_caller", lambda: True)
        assert _call("check_in", {"activity_id": activity_id}).count("この窓では確かめられない") == 1

    def test_failure_does_not_break_the_response(self, monkeypatch):
        monkeypatch.setattr(done_check_service, "waits_of_activity", MagicMock(side_effect=RuntimeError))
        assert _call("check_in", {"activity_id": 1}) is None


class TestLaterRecords:
    def test_check_narrows_to_records_that_name_the_target(self):
        activity_id = _activity("ウィジェット公開")
        statement = "ウィジェットのリリースノート公開"
        goal_id, [plain, checked] = _goal(
            _human(statement), _human(statement, check={"target": "https://example.com/notes", "done": "載っている"}),
            activity_id=activity_id,
        )
        _age_waits()
        topic_id = _topic()
        add_logs([
            {"topic_id": topic_id, "title": "ウィジェットのリリースノート", "content": "リリースノートを公開した"},
            {"topic_id": topic_id, "title": "告知", "content": "https://example.com/notes に載せた"},
        ])
        found = later_records_for_conditions(get_connection(), [plain, checked])
        assert "ウィジェットのリリースノート" in [r["title"] for r in found[plain]]
        assert [r["title"] for r in found[checked]] == ["告知"]

    def test_plain_words_target_needs_the_words_of_the_target(self):
        _goal_id, [cond] = _goal(_human("実機で試す", check={"target": "journalctlのサスペンド記録", "done": "復帰"}))
        _age_waits()
        topic_id = _topic()
        add_logs([
            {"topic_id": topic_id, "title": "一語だけ", "content": "サスペンドの話"},
            {"topic_id": topic_id, "title": "両方", "content": "journalctl でサスペンドからの復帰を見た"},
        ])
        assert [r["title"] for r in later_records_for_conditions(get_connection(), [cond])[cond]] == ["両方"]

    def test_adding_a_check_does_not_move_the_start_of_the_wait(self):
        goal_id, [cond] = _goal(_human())
        _age_waits()
        before = _condition(goal_id)["updated_at"]
        goal_service.update_goal(goal_id, changes=[{"op": "edit", "id": cond, "check": CHECK}])
        assert _condition(goal_id)["updated_at"] == before


class TestReflect:
    REFLECT = {"target": "crontab -l", "done": "見回りの行が無い"}

    def _decide(self, session_id: str | None = None, **extra) -> dict:
        return add_decisions(
            [{"topic_id": _topic(), "title": "見回りをやめる", "decision": "定期の見回りを廃止する", "reason": "r", **extra}],
            caller_session_id=session_id,
        )

    def test_adds_one_wait_to_the_goal_and_closes_only_by_looking(self):
        activity_id = _activity()
        goal_id, _ = _goal({"statement": "x", "actor": "claude", "state": "satisfied"}, activity_id=activity_id)
        result = self._decide(reflect={**self.REFLECT, "activity_id": activity_id})
        assert "reflect_request" not in result
        wait = result["created"][0]["reflect_wait"]
        assert wait["added"] is True
        added = _condition(goal_id, 1)
        assert (added["actor"], added["check"]) == ("claude", self.REFLECT)
        assert goal_service.judge_goal(goal_id, "achieved")["error"]["code"] == "GOAL_NOT_READY"
        assert "error" in _set(goal_id, added["id_raw"], state="satisfied", note="外したはず")
        assert "error" not in _set(goal_id, added["id_raw"], state="satisfied", seen="行が無い")
        assert "crontab -l" not in (_call("check_in", {"activity_id": activity_id}) or "")

    def test_uses_the_work_the_window_has_open(self):
        activity_id = _activity()
        goal_id, _ = _goal({"statement": "x", "actor": "claude"}, activity_id=activity_id)
        conn = get_connection()
        conn.execute(
            "INSERT INTO sessions (session_id, id_kind, last_checkin_activity_id) VALUES ('s1', 'bridge', ?)",
            (activity_id,),
        )
        conn.commit()
        conn.close()
        assert self._decide("s1", reflect=self.REFLECT)["created"][0]["reflect_wait"]["added"] is True
        assert "crontab -l" in _call("check_in", {"activity_id": activity_id})

    def test_without_a_goal_the_decision_stays_and_the_call_is_shown(self):
        activity_id = _activity()
        wait = self._decide(reflect={**self.REFLECT, "activity_id": activity_id})["created"][0]["reflect_wait"]
        assert wait["added"] is False and f"set_goal(activity_id={activity_id}" in wait["next"]

    def test_unknown_work_or_malformed_reflect_rejects_the_item(self):
        for reflect in ({**self.REFLECT, "activity_id": 999}, {"target": "x"}, {**self.REFLECT, "activity_id": "1"}):
            result = self._decide(reflect=reflect)
            assert result["errors"] and not result["created"]

    def test_mechanism_decision_without_reflect_is_asked_for_one(self):
        result = self._decide()
        assert str(result["created"][0]["decision_id"]) in result["reflect_request"]

    def test_request_for_many_decisions_stays_short(self):
        decisions = [(i, "見回りをやめる", "定期の見回りを廃止する") for i in range(1, 11)]
        text = done_check_service.reflect_request(decisions)
        assert text.count('"op": "add"') == 3 and "ほか7件" in text

    @pytest.mark.parametrize(("text", "hit"), [
        ("hookを外す", True),
        ("起動スクリプトを新しい版に差し替える", True),
        ("通知の文面を青にする", False),
        ("夜更かしをやめる", False),
        ("通知は残す。夜更かしをやめる", False),
    ])
    def test_touches_mechanism(self, text, hit):
        assert done_check_service.touches_mechanism(None, text) is hit
