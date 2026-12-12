"""askの外で決まったことを決定に記録したとき、答えを待っていたaskも閉じることの単体テスト。

add_decisions の item の answers_asks（同じ書き込みでaskを決定に振り分ける）と、記録した後に
閉じる resolve_ask(action="answer", decision_id=...)（ask_service.settle_with_decision）を検証する。
"""
import src.main as main_module
from src.db import get_connection
from src.services import ask_service as ak
from src.services import decision_service as ds
from src.services import goal_service as gs
from src.services.activity_service import add_activity
from src.services.topic_service import add_topic


def _activity() -> int:
    return add_activity(title="a", description="d", tags=["domain:test"], check_in=False)["activity_id"]


def _topic() -> int:
    return add_topic(title="t", description="d", tags=["domain:test"])["topic_id"]


def _row(ask_id: int) -> dict:
    conn = get_connection()
    try:
        return dict(conn.execute("SELECT * FROM asks WHERE id = ?", (ask_id,)).fetchone())
    finally:
        conn.close()


def _decision_count() -> int:
    conn = get_connection()
    try:
        return conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
    finally:
        conn.close()


def _decide(topic_id: int, **extra) -> dict:
    item = {"topic_id": topic_id, "decision": "締め切りは金曜", "reason": "会議で決まった",
            "title": "締め切りは金曜", **extra}
    return ds.add_decisions([item])


def _ask_on_goal(question: str) -> tuple[int, int]:
    act = _activity()
    gs.set_goal(act, {"new": {"handle": f"g{act}", "statement": "s",
                              "conditions": [{"statement": "c", "actor": "claude"}]}})
    ask_id = ak.add_ask(question, tags=["domain:test"], blocks=[act], notify=False)["id"]
    conn = get_connection()
    try:
        cond_id = conn.execute(
            "SELECT id FROM goal_conditions WHERE bound_type = 'ask' AND bound_id = ?", (ask_id,)
        ).fetchone()["id"]
    finally:
        conn.close()
    return ask_id, cond_id


def _condition(cond_id: int) -> dict:
    conn = get_connection()
    try:
        return dict(conn.execute(
            "SELECT state, bound_type, bound_id FROM goal_conditions WHERE id = ?", (cond_id,)
        ).fetchone())
    finally:
        conn.close()


class TestAnswersAsksOnAddDecisions:
    def test_open_ask_without_goal_is_promoted_to_the_decision(self, temp_db):
        ask_id = ak.add_ask("締め切りはいつ？", tags=["domain:test"], blocks=[_activity()], notify=False)["id"]
        result = _decide(_topic(), answers_asks=[ask_id], ask={"decided_by": "human"})
        created = result["created"][0]
        assert created["answered_asks"] == [ask_id]
        row = _row(ask_id)
        assert (row["status"], row["triage"], row["promoted_decision_id"]) == (
            "promoted", "promote", created["decision_id"]
        )
        assert row["decided_by"] == "human"
        assert "締め切りは金曜" in row["answer_body"]

    def test_condition_bound_to_the_ask_is_closed_and_rebound(self, temp_db):
        ask_id, cond_id = _ask_on_goal("締め切りはいつ？")
        created = _decide(_topic(), answers_asks=[ask_id])["created"][0]
        assert _condition(cond_id) == {
            "state": "satisfied", "bound_type": "decision", "bound_id": created["decision_id"]
        }

    def test_answered_ask_awaiting_triage_is_promoted(self, temp_db):
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_activity()], notify=False)["id"]
        ak.answer_ask(ask_id, "金曜で")
        created = _decide(_topic(), answers_asks=[ask_id])["created"][0]
        row = _row(ask_id)
        assert (row["status"], row["promoted_decision_id"], row["answer_body"]) == (
            "promoted", created["decision_id"], "金曜で"
        )

    def test_closed_ask_rejects_the_item_without_creating_the_decision(self, temp_db):
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_activity()], notify=False)["id"]
        ak.withdraw_ask(ask_id, "誤って積んだ")
        before = _decision_count()
        result = _decide(_topic(), answers_asks=[ask_id])
        assert result["created"] == []
        assert result["errors"][0]["error"]["code"] == "ITEM_ERROR"
        assert "withdrawn" in result["errors"][0]["error"]["message"]
        assert _decision_count() == before

    def test_meta_ask_is_rejected(self, temp_db):
        ask_id = ak.add_ask("q", tags=["domain:test", "meta-ask"], blocks=None, kind="meta")["id"]
        result = _decide(_topic(), answers_asks=[ask_id])
        assert result["errors"][0]["error"]["code"] == "ITEM_ERROR"
        assert "meta ask" in result["errors"][0]["error"]["message"]
        assert _row(ask_id)["status"] == "open"

    def test_unknown_ask_is_rejected(self, temp_db):
        error = _decide(_topic(), answers_asks=[99999])["errors"][0]["error"]
        assert (error["code"], "not found" in error["message"]) == ("ITEM_ERROR", True)

    def test_non_integer_ids_are_rejected(self, temp_db):
        error = _decide(_topic(), answers_asks=["1"])["errors"][0]["error"]
        assert (error["code"], "list of ask ids" in error["message"]) == ("ITEM_ERROR", True)

    def test_same_ask_in_resolves_and_answers_asks_is_settled_once(self, temp_db):
        ask_id, cond_id = _ask_on_goal("締め切りはいつ？")
        result = _decide(_topic(), resolves=[cond_id], answers_asks=[ask_id])
        created = result["created"][0]
        assert result["errors"] == []
        assert created["answered_asks"] == [ask_id]
        row = _row(ask_id)
        assert (row["status"], row["promoted_decision_id"]) == ("promoted", created["decision_id"])

    def test_same_ask_in_two_items_stays_with_the_first_decision(self, temp_db):
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_activity()], notify=False)["id"]
        topic_id = _topic()
        result = ds.add_decisions([
            {"topic_id": topic_id, "decision": "一つ目", "reason": "r", "answers_asks": [ask_id]},
            {"topic_id": topic_id, "decision": "二つ目", "reason": "r", "answers_asks": [ask_id]},
        ])
        assert result["errors"] == []
        first, second = result["created"]
        assert first["answered_asks"] == [ask_id]
        assert "answered_asks" not in second
        assert _row(ask_id)["promoted_decision_id"] == first["decision_id"]

    def test_choice_not_in_the_ask_rejects_the_item(self, temp_db):
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_activity()], choices=["金曜", "月曜"], notify=False)["id"]
        result = _decide(_topic(), answers_asks=[ask_id], ask={"decided_by": "human", "chosen": "火曜"})
        assert result["created"] == []
        assert result["errors"][0]["error"]["code"] == "ITEM_ERROR"
        assert _row(ask_id)["status"] == "open"

    def test_chosen_is_recorded_on_the_ask(self, temp_db):
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_activity()], choices=["金曜", "月曜"], notify=False)["id"]
        _decide(_topic(), answers_asks=[ask_id], ask={"decided_by": "human", "chosen": "金曜"})
        row = _row(ask_id)
        assert (row["decided_by"], row["chosen"]) == ("human", "金曜")


class TestSettleWithRecordedDecision:
    def test_open_ask_is_promoted_to_existing_decision_without_new_decision(self, temp_db):
        decision_id = _decide(_topic())["created"][0]["decision_id"]
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_activity()], notify=False)["id"]
        before = _decision_count()
        result = ak.settle_with_decision(ask_id, decision_id, decided_by="human")
        assert result == {"id": ask_id, "status": "promoted", "promoted_decision_id": decision_id, "answered": True}
        row = _row(ask_id)
        assert (row["status"], row["promoted_decision_id"], row["decided_by"]) == ("promoted", decision_id, "human")
        assert _decision_count() == before

    def test_answer_body_is_used_when_given(self, temp_db):
        decision_id = _decide(_topic())["created"][0]["decision_id"]
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_activity()], notify=False)["id"]
        ak.settle_with_decision(ask_id, decision_id, answer_body="金曜に決まった")
        assert _row(ask_id)["answer_body"] == "金曜に決まった"

    def test_answered_ask_keeps_answer_and_records_who_decided(self, temp_db):
        decision_id = _decide(_topic())["created"][0]["decision_id"]
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_activity()], notify=False)["id"]
        ak.answer_ask(ask_id, "金曜で")
        result = ak.settle_with_decision(ask_id, decision_id, decided_by="human")
        assert result["answered"] is False
        row = _row(ask_id)
        assert (row["status"], row["answer_body"], row["decided_by"]) == ("promoted", "金曜で", "human")

    def test_bound_condition_is_closed(self, temp_db):
        decision_id = _decide(_topic())["created"][0]["decision_id"]
        ask_id, cond_id = _ask_on_goal("q")
        ak.settle_with_decision(ask_id, decision_id)
        assert _condition(cond_id) == {"state": "satisfied", "bound_type": "decision", "bound_id": decision_id}

    def test_missing_decision_is_rejected(self, temp_db):
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_activity()], notify=False)["id"]
        error = ak.settle_with_decision(ask_id, 99999)["error"]
        assert (error["code"], "not found" in error["message"]) == ("VALIDATION_ERROR", True)
        assert _row(ask_id)["status"] == "open"

    def test_retracted_decision_is_rejected(self, temp_db):
        decision_id = _decide(_topic())["created"][0]["decision_id"]
        conn = get_connection()
        try:
            conn.execute("UPDATE decisions SET retracted_at = CURRENT_TIMESTAMP WHERE id = ?", (decision_id,))
            conn.commit()
        finally:
            conn.close()
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_activity()], notify=False)["id"]
        assert ak.settle_with_decision(ask_id, decision_id)["error"]["code"] == "VALIDATION_ERROR"
        assert _row(ask_id)["status"] == "open"

    def test_already_closed_ask_is_rejected(self, temp_db):
        decision_id = _decide(_topic())["created"][0]["decision_id"]
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_activity()], notify=False)["id"]
        ak.settle_with_decision(ask_id, decision_id)
        again = ak.settle_with_decision(ask_id, decision_id)
        assert again["error"]["code"] == "VALIDATION_ERROR"
        assert "promoted" in again["error"]["message"]

    def test_triage_by_another_session_meanwhile_is_not_overwritten(self, temp_db, monkeypatch):
        """状態を確かめてから書くまでの間に別セッションが振り分けても、その振り分けを
        上書きしたり、この決定に振り分けたと偽って返したりしない。

        確かめた直後に別の接続からdismissを走らせ（別セッションの書き込み）、0.5秒だけ待つ。
        読みから書きまでを直列化していれば、別セッションの書き込みはこちらのcommitまで待たされる。
        """
        import threading

        decision_id = _decide(_topic())["created"][0]["decision_id"]
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_activity()], notify=False)["id"]
        ak.answer_ask(ask_id, "金曜で")
        other: dict = {}
        real_check = ak.check_settleable_by_decision_with_conn

        def check_then_other_session_triages(conn, aid, *args, **kwargs):
            ok = real_check(conn, aid, *args, **kwargs)
            t = threading.Thread(
                target=lambda: other.update(ak.triage_ask(aid, "dismiss", dismiss_reason="別セッションで見送り"))
            )
            t.start()
            t.join(timeout=0.5)
            other["thread"] = t
            return ok

        monkeypatch.setattr(ak, "check_settleable_by_decision_with_conn", check_then_other_session_triages)
        result = ak.settle_with_decision(ask_id, decision_id, decided_by="human")
        other["thread"].join(timeout=10)

        row = _row(ask_id)
        if "error" in result:
            assert row["status"] == "dismissed"
        else:
            # こちらが振り分けたと返すなら、そのとおりに残り、別セッションの振り分けは拒まれている
            assert (row["status"], row["promoted_decision_id"]) == ("promoted", decision_id)
            assert other["error"]["code"] == "VALIDATION_ERROR"


class TestResolveAskToolWiring:
    def test_decision_id_goes_to_settle_with_decision(self, temp_db):
        decision_id = _decide(_topic())["created"][0]["decision_id"]
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_activity()], notify=False)["id"]
        result = main_module.resolve_ask(ask_id, "answer", decision_id=decision_id, decided_by="human")
        assert result["status"] == "promoted"
        assert _row(ask_id)["decided_by"] == "human"

    def test_decided_by_without_decision_id_is_rejected(self, temp_db):
        ask_id = ak.add_ask("q", tags=["domain:test"], blocks=[_activity()], notify=False)["id"]
        result = main_module.resolve_ask(ask_id, "answer", answer_body="a", decided_by="human")
        assert result["error"]["code"] == "VALIDATION_ERROR"
        assert _row(ask_id)["status"] == "open"
