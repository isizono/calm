"""もう要らないaskを閉じる経路（withdrawのobsolete印・reopen・要否判断の合図）の単体テスト。

- withdraw(obsolete=True) は印と、止めていた作業の控えを残す
- reopen は取り下げたaskをopenに戻し、作業との結びと自動で足した条件を戻す
- 同じ問いが別に開いているとき・取り下げていないaskは戻さない
- get_asks は止めた作業が全部閉じたopen askに obsolete_hint を付け、作業が残るaskには付けない
- update_activity の完了は、止める作業が残らないaskに no_open_work_left と案内を付ける
"""
from src.db import get_connection
from src.services import ask_service as ak
from src.services import goal_service as gs
from src.services.activity_service import add_activity, update_activity


def _activity(title: str = "a") -> int:
    return add_activity(title=title, description="d", tags=["domain:test"], check_in=False)["activity_id"]


def _row(sql: str, params: tuple):
    conn = get_connection()
    try:
        return conn.execute(sql, params).fetchone()
    finally:
        conn.close()


def _blocks(ask_id: int) -> list[int]:
    conn = get_connection()
    try:
        return [
            r["activity_id"]
            for r in conn.execute(
                "SELECT activity_id FROM ask_blocks WHERE ask_id = ? ORDER BY activity_id", (ask_id,)
            ).fetchall()
        ]
    finally:
        conn.close()


def _listed(ask_id: int, status: str = "open") -> dict:
    return next(a for a in ak.get_asks(status=status)["asks"] if a["id_raw"] == ask_id)


class TestObsoleteWithdraw:
    def test_keeps_kind_and_blocks_at_withdraw_time(self, temp_db):
        a1, a2 = _activity("a1"), _activity("a2")
        ask = ak.add_ask("Is X still needed?", tags=["domain:test"], blocks=[a2, a1])

        result = ak.withdraw_ask(ask["id"], "止めていた作業が全部閉じた", obsolete=True)

        assert result["status"] == "withdrawn"
        assert result["withdraw_kind"] == "obsolete"
        row = _row("SELECT withdraw_kind, withdrawn_blocks, withdraw_reason FROM asks WHERE id = ?", (ask["id"],))
        assert row["withdraw_kind"] == "obsolete"
        assert row["withdraw_reason"] == "止めていた作業が全部閉じた"
        assert _listed(ask["id"], "withdrawn")["withdrawn_blocks"] == sorted([a1, a2])
        assert _blocks(ask["id"]) == []

    def test_plain_withdraw_has_no_kind(self, temp_db):
        ask = ak.add_ask("Posted by mistake?", tags=["domain:test"], blocks=[_activity()])

        result = ak.withdraw_ask(ask["id"], "誤って積んだ")

        assert "withdraw_kind" not in result
        row = _row("SELECT withdraw_kind FROM asks WHERE id = ?", (ask["id"],))
        assert row["withdraw_kind"] is None


class TestReopen:
    def test_restores_status_and_blocks(self, temp_db):
        a1 = _activity()
        ask = ak.add_ask("Reopen me?", tags=["domain:test"], blocks=[a1])
        ak.withdraw_ask(ask["id"], "要らないと判断した", obsolete=True)

        result = ak.reopen_ask(ask["id"])

        assert result["status"] == "open"
        assert [b["id_raw"] for b in result["blocks_restored"]] == [a1]
        assert _blocks(ask["id"]) == [a1]
        row = _row(
            "SELECT status, withdrawn_at, withdraw_reason, withdraw_kind, withdrawn_blocks FROM asks WHERE id = ?",
            (ask["id"],),
        )
        assert row["status"] == "open"
        assert (row["withdrawn_at"], row["withdraw_reason"], row["withdraw_kind"], row["withdrawn_blocks"]) == (
            None, None, None, None,
        )

    def test_keeps_a_trace_of_the_undone_withdraw(self, temp_db):
        ask = ak.add_ask("Trace me?", tags=["domain:test"], blocks=[_activity()])
        ak.withdraw_ask(ask["id"], "止めていた作業が全部閉じた", obsolete=True)

        ak.reopen_ask(ask["id"], session_id="sess-r")

        row = _row("SELECT reopened_at, reopened_session_id, reopened_from FROM asks WHERE id = ?", (ask["id"],))
        assert row["reopened_at"] is not None
        assert row["reopened_session_id"] == "sess-r"
        assert row["reopened_from"] == "[obsolete] 止めていた作業が全部閉じた"
        assert _listed(ask["id"])["reopened_from"] == "[obsolete] 止めていた作業が全部閉じた"

    def test_hints_when_no_restored_work_is_open(self, temp_db):
        a1 = _activity()
        ask = ak.add_ask("All done?", tags=["domain:test"], blocks=[a1])
        update_activity(a1, status="completed")
        ak.withdraw_ask(ask["id"], "止めていた作業が全部閉じた", obsolete=True)

        result = ak.reopen_ask(ask["id"])

        assert result["hint"] == ak.REOPEN_NO_OPEN_WORK_HINT

    def test_no_hint_when_open_work_is_restored(self, temp_db):
        ask = ak.add_ask("Still working?", tags=["domain:test"], blocks=[_activity()])
        ak.withdraw_ask(ask["id"], "重複", obsolete=True)
        assert "hint" not in ak.reopen_ask(ask["id"])

    def test_reopens_the_auto_added_goal_condition(self, temp_db):
        a1 = _activity()
        goal_id = gs.set_goal(
            a1, {"new": {"handle": "g-obsolete", "statement": "終わり", "conditions": [{"statement": "作る", "actor": "claude"}]}}
        )["goal_id_raw"]
        ask = ak.add_ask("Which way?", tags=["domain:test"], blocks=[a1])
        cond = _row(
            "SELECT id, state FROM goal_conditions WHERE goal_id = ? AND bound_type = 'ask' AND bound_id = ?",
            (goal_id, ask["id"]),
        )
        assert cond["state"] == "open"
        ak.withdraw_ask(ask["id"], "別の決定で用が済んだ", obsolete=True)
        assert _row("SELECT state FROM goal_conditions WHERE id = ?", (cond["id"],))["state"] == "waived"

        result = ak.reopen_ask(ask["id"])

        assert [c["condition_id_raw"] for c in result["goal_conditions_reopened"]] == [cond["id"]]
        after = _row("SELECT state, bound_type, bound_id FROM goal_conditions WHERE id = ?", (cond["id"],))
        assert (after["state"], after["bound_type"], after["bound_id"]) == ("open", "ask", ask["id"])

    def test_leaves_conditions_of_a_judged_goal(self, temp_db):
        a1 = _activity()
        goal_id = gs.set_goal(
            a1, {"new": {"handle": "g-judged", "statement": "終わり", "conditions": [{"statement": "作る", "actor": "claude"}]}}
        )["goal_id_raw"]
        ask = ak.add_ask("Judged goal?", tags=["domain:test"], blocks=[a1])
        ak.withdraw_ask(ask["id"], "要らないと判断した", obsolete=True)
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE goals SET closed = 1, verdict = 'achieved', judged_at = CURRENT_TIMESTAMP, "
                "judged_by = 'session' WHERE id = ?",
                (goal_id,),
            )
            conn.commit()
        finally:
            conn.close()

        result = ak.reopen_ask(ask["id"])

        assert result["goal_conditions_reopened"] == []

    def test_leaves_existing_conditions_that_were_only_unbound(self, temp_db):
        a1 = _activity()
        goal_id = gs.set_goal(
            a1, {"new": {"handle": "g-bound", "statement": "終わり", "conditions": [{"statement": "決める", "actor": "human"}]}}
        )["goal_id_raw"]
        cond_id = _row("SELECT id FROM goal_conditions WHERE goal_id = ?", (goal_id,))["id"]
        ask = ak.add_ask("Bound by id?", tags=["domain:test"], blocks=[a1], condition_ids=[cond_id])
        ak.withdraw_ask(ask["id"], "要らないと判断した", obsolete=True)

        result = ak.reopen_ask(ask["id"])

        assert result["goal_conditions_reopened"] == []
        cond = _row("SELECT state, bound_type FROM goal_conditions WHERE id = ?", (cond_id,))
        assert (cond["state"], cond["bound_type"]) == ("open", None)

    def test_reopens_an_ask_withdrawn_before_the_blocks_were_kept(self, temp_db):
        ask = ak.add_ask("Old withdraw?", tags=["domain:test"], blocks=[_activity()])
        ak.withdraw_ask(ask["id"], "誤って積んだ")
        conn = get_connection()
        try:
            conn.execute("UPDATE asks SET withdrawn_blocks = NULL WHERE id = ?", (ask["id"],))
            conn.commit()
        finally:
            conn.close()

        result = ak.reopen_ask(ask["id"])

        assert result["status"] == "open"
        assert result["blocks_restored"] == []
        assert result["hint"] == ak.REOPEN_NO_OPEN_WORK_HINT

    def test_skips_a_deleted_activity(self, temp_db):
        a1, a2 = _activity("a1"), _activity("a2")
        ask = ak.add_ask("Skip the gone one?", tags=["domain:test"], blocks=[a1, a2])
        ak.withdraw_ask(ask["id"], "重複", obsolete=True)
        conn = get_connection()
        try:
            conn.execute("UPDATE asks SET withdrawn_blocks = ? WHERE id = ?", (f"[{a1}, 999999]", ask["id"]))
            conn.commit()
        finally:
            conn.close()

        ak.reopen_ask(ask["id"])

        assert _blocks(ask["id"]) == [a1]

    def test_refuses_an_ask_that_is_not_withdrawn(self, temp_db):
        ask = ak.add_ask("Still open?", tags=["domain:test"], blocks=[_activity()])
        result = ak.reopen_ask(ask["id"])
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_refuses_when_the_same_question_is_open_again(self, temp_db):
        a1 = _activity()
        first = ak.add_ask("Same question?", tags=["domain:test"], blocks=[a1])
        ak.withdraw_ask(first["id"], "要らないと判断した", obsolete=True)
        conn = get_connection()
        try:  # 取り下げ直後の再投稿は断られるので、取り下げを過去に寄せる
            conn.execute("UPDATE asks SET withdrawn_at = datetime('now', '-1 hour') WHERE id = ?", (first["id"],))
            conn.commit()
        finally:
            conn.close()
        second = ak.add_ask("Same question?", tags=["domain:test"], blocks=[a1])
        assert second["id"] != first["id"]

        result = ak.reopen_ask(first["id"])

        assert result["error"]["code"] == "VALIDATION_ERROR"
        assert _row("SELECT status FROM asks WHERE id = ?", (first["id"],))["status"] == "withdrawn"


class TestSignals:
    def test_get_asks_hints_when_every_blocked_activity_is_completed(self, temp_db):
        a1, a2 = _activity("a1"), _activity("a2")
        ask = ak.add_ask("Hint me?", tags=["domain:test"], blocks=[a1, a2])

        update_activity(a1, status="completed")
        assert "obsolete_hint" not in _listed(ask["id"])

        update_activity(a2, status="completed")
        assert _listed(ask["id"])["obsolete_hint"] == ak.OBSOLETE_HINT_ALL_BLOCKS_CLOSED

    def test_completion_marks_asks_with_no_open_work_left(self, temp_db):
        a1, a2, a3 = _activity("a1"), _activity("a2"), _activity("a3")
        lonely = ak.add_ask("Only this work?", tags=["domain:test"], blocks=[a1])
        shared = ak.add_ask("Shared with open work?", tags=["domain:test"], blocks=[a1, a2])
        answered = ak.add_ask("Already answered?", tags=["domain:test"], blocks=[a1])
        ak.answer_ask(answered["id"], "はい")
        update_activity(a3, status="completed")

        result = update_activity(a1, status="completed")

        by_id = {p["id_raw"]: p for p in result["pending_asks"]}
        assert by_id[lonely["id"]]["no_open_work_left"] is True
        assert "no_open_work_left" not in by_id[shared["id"]]
        assert "no_open_work_left" not in by_id[answered["id"]]  # 振り分け待ちは取り下げではなく振り分けで閉じる
        assert "obsolete=True" in result["pending_asks_hint"]
