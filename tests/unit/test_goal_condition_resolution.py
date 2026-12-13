"""goal条件（待ち）を、答えになった記録で閉じる経路の単体テスト。

- add_logs / add_decisions の items[].resolves（書いた記録でその場で待ちを閉じ、束縛をその記録に向ける）
- update_goal の set op の checked / checked_by、人待ち条件を根拠なしで satisfied にする拒否
- log/material 束縛の読み出し時の済/崩れ導出、get_goal の checked_at / checked_by
"""
from src.db import get_connection
from src.services import ask_notify
from src.services import ask_service as ak
from src.services import goal_service as gs
from src.services.activity_service import add_activity
from src.services.decision_service import add_decisions
from src.services.discussion_log_service import add_logs
from src.services.topic_service import add_topic

HUMAN = {"statement": "いしぞのが方針を決める", "actor": "human"}


def _activity() -> int:
    return add_activity(title="a", description="d", tags=["domain:test"], check_in=False)["activity_id"]


def _topic() -> int:
    return add_topic(title="t-resolve", description="d", tags=["domain:test"])["topic_id"]


def _goal_with(conditions: list[dict], handle: str = "g-resolve", activity_id: int | None = None):
    act = activity_id or _activity()
    goal_id = gs.set_goal(
        act, {"new": {"handle": handle, "statement": "終わり", "conditions": conditions}}
    )["goal_id_raw"]
    conn = get_connection()
    try:
        ids = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM goal_conditions WHERE goal_id = ? ORDER BY id", (goal_id,)
            ).fetchall()
        ]
    finally:
        conn.close()
    return goal_id, ids


def _cond(cond_id: int):
    conn = get_connection()
    try:
        return conn.execute("SELECT * FROM goal_conditions WHERE id = ?", (cond_id,)).fetchone()
    finally:
        conn.close()


def _count(table: str) -> int:
    conn = get_connection()
    try:
        return conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"]
    finally:
        conn.close()


def _exec(sql: str, params: tuple = ()) -> None:
    conn = get_connection()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _ask(ask_id: int):
    conn = get_connection()
    try:
        return conn.execute("SELECT * FROM asks WHERE id = ?", (ask_id,)).fetchone()
    finally:
        conn.close()


def _log(content: str = "答え", **extra) -> dict:
    return add_logs([{"topic_id": _topic(), "content": content, **extra}])


class TestResolvesOnAddLogs:
    def test_log_resolves_open_condition_and_binds_it(self, temp_db):
        _, (cond_id,) = _goal_with([HUMAN])
        result = _log("答え: Aで行く", resolves=[cond_id])
        assert result["errors"] == []
        created = result["created"][0]
        assert created["resolved_conditions"] == [{"id_raw": cond_id, "goal_handle": "g-resolve"}]
        row = _cond(cond_id)
        assert row["state"] == "satisfied"
        assert (row["bound_type"], row["bound_id"]) == ("log", created["log_id"])
        assert row["last_satisfied_at"] is not None
        assert row["checked_at"] is not None
        assert row["checked_by"] == "claude"

    def test_without_resolves_has_no_key(self, temp_db):
        assert "resolved_conditions" not in _log("ふつうのログ")["created"][0]

    def test_non_open_condition_is_item_error_and_log_not_created(self, temp_db):
        goal_id, (cond_id,) = _goal_with([HUMAN])
        gs.update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "state": "waived", "note": "不要"}])
        topic_id = _topic()
        before = _count("discussion_logs")
        result = add_logs(
            [
                {"topic_id": topic_id, "content": "先のログ"},
                {"topic_id": topic_id, "content": "答え", "resolves": [cond_id]},
            ]
        )
        assert len(result["created"]) == 1
        assert result["errors"][0]["index"] == 1
        assert "not open" in result["errors"][0]["error"]["message"]
        assert _count("discussion_logs") == before + 1
        assert _cond(cond_id)["state"] == "waived"

    def test_unknown_condition_rolls_back_whole_item(self, temp_db):
        _, (cond_id,) = _goal_with([HUMAN])
        result = _log(resolves=[cond_id, 999999])
        assert result["created"] == []
        assert "999999 not found" in result["errors"][0]["error"]["message"]
        row = _cond(cond_id)
        assert row["state"] == "open"
        assert row["bound_type"] is None

    def test_malformed_resolves_is_item_error(self, temp_db):
        result = _log(resolves="12")
        assert result["created"] == []
        assert "resolves must be a list" in result["errors"][0]["error"]["message"]

    def test_condition_bound_to_activity_is_item_error(self, temp_db):
        child = _activity()
        _, (cond_id,) = _goal_with([{**HUMAN, "bound": {"type": "activity", "id": child}}])
        result = _log(resolves=[cond_id])
        assert result["created"] == []
        assert "update_goal" in result["errors"][0]["error"]["message"]
        row = _cond(cond_id)
        assert (row["state"], row["bound_type"], row["bound_id"]) == ("open", "activity", child)

    def test_condition_bound_to_open_ask_answers_and_settles_the_ask(self, temp_db):
        act = _activity()
        ask_id = ak.add_ask("AとBどっち?", tags=["domain:test"], blocks=[act], notify=False)["id"]
        _, (cond_id,) = _goal_with([{**HUMAN, "bound": {"type": "ask", "id": ask_id}}], activity_id=act)
        result = add_logs(
            [{"topic_id": _topic(), "content": "Aで行くと言われた", "resolves": [cond_id]}],
            caller_session_id="sess-resolve",
        )
        assert result["errors"] == []
        log_id = result["created"][0]["log_id"]
        ask = _ask(ask_id)
        # 答えはログにあるので、振り分け待ちに残さず dismissed まで進む
        assert (ask["status"], ask["triage"]) == ("dismissed", "dismiss")
        assert ask["answered_session_id"] == "sess-resolve"
        assert ask["triaged_session_id"] == "sess-resolve"
        # 回答本文は記録の中身で読め、内部番号を書かない
        assert "Aで行くと言われた" in ask["answer_body"]
        assert f"L#{log_id}" not in ask["answer_body"]
        row = _cond(cond_id)
        assert (row["state"], row["bound_type"], row["bound_id"]) == ("satisfied", "log", log_id)

    def test_answered_untriaged_ask_is_settled_by_resolves(self, temp_db):
        act = _activity()
        ask_id = ak.add_ask("AとBどっち?", tags=["domain:test"], blocks=[act], notify=False)["id"]
        ak.answer_ask(ask_id, "Aで")
        _, (cond_id,) = _goal_with([{**HUMAN, "bound": {"type": "ask", "id": ask_id}}], activity_id=act)
        result = _log("Aで行くと言われた", resolves=[cond_id])
        assert result["errors"] == []
        ask = _ask(ask_id)
        assert (ask["status"], ask["triage"]) == ("dismissed", "dismiss")
        # 人が書いた回答本文は上書きしない
        assert ask["answer_body"] == "Aで"


    def test_resolves_notifies_answered_ask_after_commit(self, temp_db, monkeypatch):
        calls: list[tuple[int, str]] = []
        monkeypatch.setattr(ask_notify, "write_notification", lambda ask_id, status: calls.append((ask_id, status)))
        act = _activity()
        ask_id = ak.add_ask("通知を待つ問い", tags=["domain:test"], blocks=[act], notify=True)["id"]
        _, (cond_id,) = _goal_with([{**HUMAN, "bound": {"type": "ask", "id": ask_id}}], activity_id=act)
        result = _log("答えた", resolves=[cond_id])
        assert result["errors"] == []
        assert calls == [(ask_id, "answered")]

    def test_failure_later_in_item_rolls_back_ask_answer_and_skips_notify(self, temp_db, monkeypatch):
        calls: list[tuple[int, str]] = []
        monkeypatch.setattr(ask_notify, "write_notification", lambda ask_id, status: calls.append((ask_id, status)))
        act = _activity()
        ask_id = ak.add_ask("通知を待つ問い", tags=["domain:test"], blocks=[act], notify=True)["id"]
        _, (cond_id,) = _goal_with([{**HUMAN, "bound": {"type": "ask", "id": ask_id}}], activity_id=act)
        # 1件目でaskを回答済みにしたあと、2件目の条件が無くてitemごと巻き戻る
        result = _log("答えた", resolves=[cond_id, 999999])
        assert result["created"] == []
        assert calls == []
        conn = get_connection()
        try:
            status = conn.execute("SELECT status FROM asks WHERE id = ?", (ask_id,)).fetchone()["status"]
        finally:
            conn.close()
        assert status == "open"
        row = _cond(cond_id)
        assert (row["state"], row["bound_type"], row["bound_id"]) == ("open", "ask", ask_id)


class TestResolvesOnAddDecisions:
    def test_decision_resolves_open_conditions(self, temp_db):
        _, (c1, c2) = _goal_with([HUMAN, {"statement": "外部の返事", "actor": "external"}])
        result = add_decisions(
            [{"topic_id": _topic(), "decision": "Aで行く", "reason": "合意", "resolves": [c1, c2, c1]}]
        )
        assert result["errors"] == []
        created = result["created"][0]
        assert [r["id_raw"] for r in created["resolved_conditions"]] == [c1, c2]
        for cid in (c1, c2):
            row = _cond(cid)
            assert row["state"] == "satisfied"
            assert (row["bound_type"], row["bound_id"]) == ("decision", created["decision_id"])

    def test_decision_resolving_ask_condition_promotes_the_ask(self, temp_db):
        act = _activity()
        ask_id = ak.add_ask("AとBどっち?", tags=["domain:test"], blocks=[act], notify=False)["id"]
        _, (cond_id,) = _goal_with([{**HUMAN, "bound": {"type": "ask", "id": ask_id}}], activity_id=act)
        result = add_decisions(
            [{"topic_id": _topic(), "decision": "Aで行く", "reason": "合意", "resolves": [cond_id]}]
        )
        assert result["errors"] == []
        decision_id = result["created"][0]["decision_id"]
        ask = _ask(ask_id)
        # 答えの decision がもうあるので、同じ内容の decision をもう1件作らせない
        assert (ask["status"], ask["triage"], ask["promoted_decision_id"]) == ("promoted", "promote", decision_id)
        assert ak.get_asks(status="answered")["asks"] == []
        # 人やAIがtriageで振り分けたもの（理由なし）と、resolvesで自動で振り分けたものを見分けられる
        assert ask["triage_reason"]
        assert f"D#{decision_id}" not in ask["triage_reason"]

    def test_satisfied_condition_is_item_error_and_decision_not_created(self, temp_db):
        goal_id, (cond_id,) = _goal_with([HUMAN])
        gs.update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "state": "satisfied", "note": "口頭で回答"}])
        before = _count("decisions")
        result = add_decisions(
            [{"topic_id": _topic(), "decision": "Aで行く", "reason": "合意", "resolves": [cond_id]}]
        )
        assert result["created"] == []
        assert "is satisfied, not open" in result["errors"][0]["error"]["message"]
        assert _count("decisions") == before

    def test_condition_of_closed_goal_is_item_error(self, temp_db):
        goal_id, (cond_id,) = _goal_with([HUMAN])
        gs.judge_goal(goal_id, "failed", note="取り下げ")
        result = add_decisions(
            [{"topic_id": _topic(), "decision": "Aで行く", "reason": "合意", "resolves": [cond_id]}]
        )
        assert result["created"] == []
        assert "closed" in result["errors"][0]["error"]["message"]


class TestResolvesRefusesMetaAsk:
    """メタask（一般化ルールの承認依頼）は人のpromote裁定と配置を経て閉じるので、resolvesでは振り分けない。"""

    def _meta_ask_condition(self, answered: bool = False):
        _, (cond_id,) = _goal_with([HUMAN], handle="g-meta")
        ask_id = ak.add_ask(
            "このルールを格上げしてよい?", tags=["domain:test"], blocks=None, kind="meta",
            notify=False, condition_ids=[cond_id],
        )["id"]
        if answered:
            ak.answer_ask(ask_id, "格上げしてよい")
        return ask_id, cond_id

    def test_decision_resolves_on_open_meta_ask_is_item_error(self, temp_db):
        ask_id, cond_id = self._meta_ask_condition()
        before = _count("decisions")
        result = add_decisions(
            [{"topic_id": _topic(), "decision": "格上げする", "reason": "r", "resolves": [cond_id]}]
        )
        assert result["created"] == []
        assert result["errors"][0]["error"]["code"] == "ITEM_ERROR"
        assert "meta ask" in result["errors"][0]["error"]["message"]
        assert _count("decisions") == before
        assert _ask(ask_id)["status"] == "open"
        row = _cond(cond_id)
        assert (row["state"], row["bound_type"], row["bound_id"]) == ("open", "ask", ask_id)

    def test_log_resolves_on_answered_meta_ask_is_item_error(self, temp_db):
        ask_id, cond_id = self._meta_ask_condition(answered=True)
        result = _log("格上げの件を話した", resolves=[cond_id])
        assert result["created"] == []
        assert result["errors"][0]["error"]["code"] == "ITEM_ERROR"
        ask = _ask(ask_id)
        assert (ask["status"], ask["triage"]) == ("answered", None)
        assert _cond(cond_id)["state"] == "open"


class TestHumanSatisfiedRule:
    def test_human_satisfied_without_evidence_rejected(self, temp_db):
        goal_id, (cond_id,) = _goal_with([HUMAN])
        result = gs.update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "state": "satisfied"}])
        assert result["error"]["code"] == "VALIDATION_ERROR"
        assert "note" in result["error"]["message"] and "bound" in result["error"]["message"]
        assert _cond(cond_id)["state"] == "open"

    def test_external_satisfied_with_blank_note_rejected(self, temp_db):
        goal_id, (cond_id,) = _goal_with([{"statement": "先方の返事", "actor": "external"}])
        result = gs.update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "state": "satisfied", "note": "  "}])
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_human_satisfied_with_note_allowed(self, temp_db):
        goal_id, (cond_id,) = _goal_with([HUMAN])
        result = gs.update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "state": "satisfied", "note": "口頭でOK"}])
        assert "error" not in result
        assert _cond(cond_id)["state"] == "satisfied"

    def test_human_satisfied_with_edit_bound_in_same_call_allowed_in_either_order(self, temp_db):
        log_id = _log()["created"][0]["log_id"]
        for handle, order in (("g-set-first", ("set", "edit")), ("g-edit-first", ("edit", "set"))):
            goal_id, (cond_id,) = _goal_with([HUMAN], handle=handle)
            ops = {
                "set": {"op": "set", "id": cond_id, "state": "satisfied"},
                "edit": {"op": "edit", "id": cond_id, "bound": {"type": "log", "id": log_id}},
            }
            result = gs.update_goal(goal_id, changes=[ops[o] for o in order])
            assert "error" not in result, order
            row = _cond(cond_id)
            assert (row["state"], row["bound_type"], row["bound_id"]) == ("satisfied", "log", log_id)

    def test_human_bound_to_activity_without_note_rejected(self, temp_db):
        child = _activity()
        goal_id, (cond_id,) = _goal_with([{**HUMAN, "bound": {"type": "activity", "id": child}}])
        result = gs.update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "state": "satisfied"}])
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_human_bound_to_open_ask_without_note_rejected(self, temp_db):
        act = _activity()
        ask_id = ak.add_ask("未回答の問い", tags=["domain:test"], blocks=[act], notify=False)["id"]
        goal_id, (cond_id,) = _goal_with([{**HUMAN, "bound": {"type": "ask", "id": ask_id}}], activity_id=act)
        result = gs.update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "state": "satisfied"}])
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_human_bound_to_answered_ask_allowed(self, temp_db):
        act = _activity()
        ask_id = ak.add_ask("回答済みの問い", tags=["domain:test"], blocks=[act], notify=False)["id"]
        ak.answer_ask(ask_id, "Aで")
        goal_id, (cond_id,) = _goal_with([{**HUMAN, "bound": {"type": "ask", "id": ask_id}}], activity_id=act)
        result = gs.update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "state": "satisfied"}])
        assert "error" not in result

    def test_claude_satisfied_without_note_allowed(self, temp_db):
        goal_id, (cond_id,) = _goal_with([{"statement": "テストが通る", "actor": "claude"}])
        result = gs.update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "state": "satisfied"}])
        assert "error" not in result

    def test_add_with_satisfied_state_is_not_subject_to_rule(self, temp_db):
        goal_id, _ = _goal_with([HUMAN])
        result = gs.update_goal(
            goal_id, changes=[{"op": "add", "statement": "事後記録", "actor": "human", "state": "satisfied"}]
        )
        assert "error" not in result


class TestChecked:
    def test_checked_only_bumps_checked_at(self, temp_db):
        goal_id, (cond_id,) = _goal_with([HUMAN])
        _exec("UPDATE goal_conditions SET updated_at = datetime('now', '-1 hours') WHERE id = ?", (cond_id,))
        before = _cond(cond_id)
        assert before["checked_at"] is None
        result = gs.update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "checked": True}])
        assert "error" not in result
        after = _cond(cond_id)
        assert after["state"] == "open"
        assert after["checked_at"] is not None
        assert after["checked_by"] == "claude"
        assert after["updated_at"] == before["updated_at"]

    def test_checked_by_human_on_checked(self, temp_db):
        goal_id, (cond_id,) = _goal_with([HUMAN])
        result = gs.update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "checked": True, "checked_by": "human"}])
        assert "error" not in result
        assert _cond(cond_id)["checked_by"] == "human"

    def test_checked_by_human_on_state_change(self, temp_db):
        goal_id, (cond_id,) = _goal_with([HUMAN])
        gs.update_goal(
            goal_id,
            changes=[{"op": "set", "id": cond_id, "state": "satisfied", "note": "本人がOKと言った", "checked_by": "human"}],
        )
        row = _cond(cond_id)
        assert row["checked_by"] == "human"
        assert row["checked_at"] is not None

    def test_state_change_sets_checked_at_by_claude(self, temp_db):
        goal_id, (cond_id,) = _goal_with([HUMAN])
        gs.update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "state": "waived", "note": "不要"}])
        row = _cond(cond_id)
        assert row["checked_at"] is not None
        assert row["checked_by"] == "claude"

    def test_checked_by_invalid_value(self, temp_db):
        goal_id, (cond_id,) = _goal_with([HUMAN])
        result = gs.update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "checked": True, "checked_by": "external"}])
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_checked_by_without_check_or_state_change_rejected(self, temp_db):
        goal_id, (cond_id,) = _goal_with([HUMAN])
        result = gs.update_goal(
            goal_id, changes=[{"op": "set", "id": cond_id, "state": "open", "note": "x", "checked_by": "human"}]
        )
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_checked_with_non_open_state_rejected(self, temp_db):
        goal_id, (cond_id,) = _goal_with([HUMAN])
        result = gs.update_goal(
            goal_id, changes=[{"op": "set", "id": cond_id, "checked": True, "state": "satisfied", "note": "x"}]
        )
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_checked_on_satisfied_condition_rejected(self, temp_db):
        goal_id, (cond_id,) = _goal_with([HUMAN])
        gs.update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "state": "satisfied", "note": "済"}])
        result = gs.update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "checked": True}])
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_checked_clears_recheck_flag(self, temp_db):
        goal_id, (cond_id,) = _goal_with([HUMAN])
        _exec("UPDATE goal_conditions SET updated_at = datetime('now', '-48 hours') WHERE id = ?", (cond_id,))
        flags = {c["id_raw"]: c["flags"] for c in gs.get_goal(goal_id=goal_id)["conditions"]}
        assert "recheck" in flags[cond_id]
        gs.update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "checked": True}])
        flags = {c["id_raw"]: c["flags"] for c in gs.get_goal(goal_id=goal_id)["conditions"]}
        assert "recheck" not in flags[cond_id]


class TestRecordBoundDerivation:
    def test_edit_bound_accepts_log_and_material(self, temp_db):
        goal_id, (c1, c2) = _goal_with([HUMAN, {"statement": "資料がある", "actor": "claude"}])
        log_id = _log()["created"][0]["log_id"]
        _exec("INSERT INTO materials (title, content) VALUES ('m', 'body')")
        conn = get_connection()
        try:
            mat_id = conn.execute("SELECT MAX(id) AS m FROM materials").fetchone()["m"]
        finally:
            conn.close()
        result = gs.update_goal(
            goal_id,
            changes=[
                {"op": "edit", "id": c1, "bound": {"type": "log", "id": log_id}},
                {"op": "edit", "id": c2, "bound": {"type": "material", "id": mat_id}},
            ],
        )
        assert "error" not in result
        conds = {c["id_raw"]: c for c in gs.get_goal(goal_id=goal_id)["conditions"]}
        assert conds[c1]["bound"]["state"] == "done"
        assert "bound_done" in conds[c1]["flags"]
        assert conds[c2]["bound"]["type"] == "material"
        assert conds[c2]["bound"]["state"] == "done"

    def test_edit_bound_to_missing_log_is_not_found(self, temp_db):
        goal_id, (cond_id,) = _goal_with([HUMAN])
        result = gs.update_goal(goal_id, changes=[{"op": "edit", "id": cond_id, "bound": {"type": "log", "id": 999999}}])
        assert result["error"]["code"] == "NOT_FOUND"

    def test_retracted_resolving_log_is_broken_and_blocks_achieved(self, temp_db):
        goal_id, (cond_id,) = _goal_with([HUMAN])
        log_id = _log(resolves=[cond_id])["created"][0]["log_id"]
        _exec("UPDATE discussion_logs SET retracted_at = CURRENT_TIMESTAMP WHERE id = ?", (log_id,))
        cond = gs.get_goal(goal_id=goal_id)["conditions"][0]
        assert cond["state"] == "satisfied"
        assert "broken" in cond["flags"]
        assert cond["bound"]["state"] == "gone"
        result = gs.judge_goal(goal_id, "achieved")
        assert result["error"]["code"] == "GOAL_BINDING_BROKEN"

    def test_resolved_goal_can_be_judged_achieved(self, temp_db):
        goal_id, (cond_id,) = _goal_with([HUMAN])
        _log(resolves=[cond_id])
        result = gs.judge_goal(goal_id, "achieved")
        assert "error" not in result

    def test_get_goal_returns_checked_fields(self, temp_db):
        goal_id, (c1, c2) = _goal_with([HUMAN, {"statement": "テスト", "actor": "claude"}])
        _log(resolves=[c1])
        conds = {c["id_raw"]: c for c in gs.get_goal(goal_id=goal_id)["conditions"]}
        assert conds[c1]["checked_at"] is not None
        assert conds[c1]["checked_by"] == "claude"
        assert conds[c2]["checked_at"] is None
        assert conds[c2]["checked_by"] is None
