"""workflow_audit_service の単体テスト。

6つの検出器の境界、読み取り専用の保証、前回比の基準の引き方、record=Trueの書き込みを検証する。
時刻は実時計からの相対で組み立てる（境界は1時間以上離して取る）。
"""
import json
from datetime import UTC, datetime, timedelta

import pytest

from hooks import preblock_hook
from src.db import get_connection
from src.services import workflow_audit_service as wa
from src.services.activity_service import add_activity, update_activity
from src.services.ask_service import add_ask, answer_ask, withdraw_ask
from src.services.goal_service import judge_goal, set_goal, update_goal
from src.services.material_service import add_material, get_material
from src.services.retract_service import retract
from src.services.signal_service import record_signal, update_signal
from src.services.topic_service import add_topic

# autouseのfixtureが差し替える前の、サービス側の定義。
_DEFINED_LOG_PATH = wa.PREBLOCK_LOG_PATH


@pytest.fixture(autouse=True)
def _disable_embedding(disable_embedding):
    """埋め込みサーバー停止時の経路に固定する（conftestの共通fixture）。"""


@pytest.fixture(autouse=True)
def preblock_log(tmp_path, monkeypatch):
    """実際のホームにある発火ログを読ませない。既定では空のログがある状態にする。"""
    path = tmp_path / "preblock_hook.jsonl"
    path.write_text("", encoding="utf-8")
    monkeypatch.setattr(wa, "PREBLOCK_LOG_PATH", path)
    return path


def _ago(**kwargs) -> str:
    return (datetime.now(UTC) - timedelta(**kwargs)).strftime("%Y-%m-%d %H:%M:%S")


def _execute(sql: str, params: tuple = ()) -> None:
    conn = get_connection()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _rows(sql: str, params: tuple = ()) -> list:
    conn = get_connection()
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _activity(title: str = "作業", status: str = "in_progress") -> int:
    activity_id = add_activity(title=title, description="d", tags=["domain:test"], check_in=False)["activity_id"]
    if status != "pending":
        update_activity(activity_id, status=status)
    return activity_id


def _touch(activity_id: int, updated_at: str, heartbeat: str | None = None) -> None:
    _execute(
        "UPDATE activities SET updated_at = ?, last_heartbeat_at = ? WHERE id = ?",
        (updated_at, heartbeat, activity_id),
    )


def _ask(question: str, activity_id: int, tags: list[str] | None = None, created: str | None = None) -> int:
    ask_id = add_ask(question=question, blocks=[activity_id], tags=tags or ["domain:test"])["id"]
    if created is not None:
        _execute("UPDATE asks SET first_seen_at = ? WHERE id = ?", (created, ask_id))
    return ask_id


def _goal(activity_id: int, handle: str, *conditions: tuple[str, str]) -> tuple[int, list[int]]:
    set_goal(activity_id, {"new": {
        "handle": handle, "statement": "終わり",
        "conditions": [{"statement": s, "actor": a} for s, a in conditions],
    }})
    goal_id = _rows("SELECT id FROM goals WHERE handle = ?", (handle,))[0]["id"]
    ids = [r["id"] for r in _rows("SELECT id FROM goal_conditions WHERE goal_id = ? ORDER BY id", (goal_id,))]
    return goal_id, ids


def _arg_error(tool: str, arg: str, value: str = "1", times: int = 1) -> int:
    """実際にFastMCPの引数検証が残すものと同じ形のsignalを積む。"""
    for _ in range(times):
        result = record_signal(
            "machine_error",
            f"ValidationError: 1 validation error for call[{tool}]\n{arg}\n"
            f"  Unexpected keyword argument [type=unexpected_keyword_argument, "
            f"input_value='{value}', input_type=str]\n    For further information visit https://e",
            source=f"tool:{tool}",
            detail="traceback",
        )
    return result["id"]


def _age_signal(signal_id: int, when: str) -> None:
    _execute("UPDATE signal_events SET first_seen_at = ?, last_seen_at = ? WHERE id = ?", (when, when, signal_id))


def _block(path, tool: str = "SubagentHandback", decision: str = "block", cwd: str = "/x", **ago) -> None:
    at = datetime.now(UTC).replace(microsecond=0) - timedelta(**(ago or {"hours": 1}))
    line = {
        "timestamp": at.isoformat(), "tool_name": tool, "decision": decision,
        "matches": ["M#123"], "tool_input_field": ["message"], "cwd": cwd, "session_id": "s",
    }
    with path.open("a", encoding="utf-8") as fp:
        fp.write(json.dumps(line) + "\n")


def _audit(*detectors: str, **kwargs) -> dict:
    return wa.audit_workflow(detectors=list(detectors) or None, **kwargs)


def _only(result: dict) -> dict:
    assert len(result["findings"]) == 1, result
    return result["findings"][0]


class TestResponseShape:
    def test_empty_db_reports_nothing_and_skips_unused_auto_ask(self, temp_db):
        result = wa.audit_workflow()

        assert result["findings"] == []
        assert [s["detector"] for s in result["skipped"]] == ["auto_ask_noise"]
        assert set(result) == {"generated_at", "window", "findings", "skipped"}
        assert result["window"]["days"] == 7
        assert result["window"]["until"] == result["generated_at"]
        span = datetime.fromisoformat(result["window"]["until"]) - datetime.fromisoformat(result["window"]["since"])
        assert span == timedelta(days=7)

    def test_finding_has_exactly_the_documented_keys(self, temp_db):
        _touch(_activity("古い作業"), _ago(days=10))

        finding = _only(_audit("stale_in_progress"))

        assert set(finding) == {
            "detector", "severity", "count", "delta_vs_last", "examples", "why", "fix_hint",
        }
        assert set(finding["examples"][0]) == {"type", "id_raw", "title", "age_days"}

    @pytest.mark.parametrize("days", [0, -1, wa.MAX_DAYS + 1])
    def test_rejects_days_out_of_range(self, temp_db, days):
        assert wa.audit_workflow(days=days)["error"]["code"] == "INVALID_PARAMETER"

    def test_rejects_unknown_and_empty_detectors(self, temp_db):
        assert _audit("no_such_detector")["error"]["code"] == "INVALID_PARAMETER"
        assert wa.audit_workflow(detectors=[])["error"]["code"] == "INVALID_PARAMETER"

    def test_examples_are_capped_at_five_while_count_is_not(self, temp_db):
        for i in range(7):
            _touch(_activity(f"a{i}"), _ago(days=20 - i))

        finding = _only(_audit("stale_in_progress"))

        assert finding["count"] == 7
        assert [e["title"] for e in finding["examples"]] == ["a0", "a1", "a2", "a3", "a4"]

    def test_failing_detector_is_reported_as_skipped_without_losing_others(self, temp_db):
        _touch(_activity("古い作業"), _ago(days=10))
        _execute("ALTER TABLE goal_conditions RENAME TO goal_conditions_gone")

        result = _audit("stale_in_progress", "closed_goal_leftover")

        assert [f["detector"] for f in result["findings"]] == ["stale_in_progress"]
        assert result["skipped"][0]["detector"] == "closed_goal_leftover"
        assert "OperationalError" in result["skipped"][0]["reason"]


class TestReadOnly:
    def test_default_run_changes_nothing(self, temp_db, preblock_log):
        stale = _activity("古い作業")
        _touch(stale, _ago(days=10))
        _ask("決めて", stale, created=_ago(days=8))
        _arg_error("search", "topic_id")
        _block(preblock_log)
        tables = ["activities", "asks", "signal_events", "materials", "tags", "goals", "goal_conditions"]
        before = {t: [tuple(r) for r in _rows(f"SELECT * FROM {t} ORDER BY id")] for t in tables}

        result = wa.audit_workflow()

        assert len(result["findings"]) == 4
        assert {t: [tuple(r) for r in _rows(f"SELECT * FROM {t} ORDER BY id")] for t in tables} == before

    def test_detection_connection_rejects_writes(self, temp_db, monkeypatch):
        """検出器が誤って書き込みを始めたら、DBには残らずskippedに現れる。"""
        def writing_detector(conn, window, baseline):
            conn.execute("DELETE FROM activities")
            return wa._Detection()

        activity_id = _activity("残る作業")
        monkeypatch.setitem(wa._DETECTORS, "stale_in_progress", writing_detector)

        result = _audit("stale_in_progress")

        assert "readonly" in result["skipped"][0]["reason"]
        assert _rows("SELECT id FROM activities")[0]["id"] == activity_id


class TestStaleInProgress:
    def test_uses_newer_of_updated_at_and_heartbeat(self, temp_db):
        _touch(_activity("更新もheartbeatも古い"), _ago(days=9), _ago(days=8))
        _touch(_activity("heartbeatだけ新しい"), _ago(days=9), _ago(hours=1))
        _touch(_activity("更新だけ新しい"), _ago(hours=1), _ago(days=9))

        finding = _only(_audit("stale_in_progress"))

        assert [e["title"] for e in finding["examples"]] == ["更新もheartbeatも古い"]
        assert finding["examples"][0]["age_days"] == 8

    def test_activity_that_never_sent_a_heartbeat_is_not_missed(self, temp_db):
        activity_id = _activity("打刻なし")
        _touch(activity_id, _ago(days=8), None)

        finding = _only(_audit("stale_in_progress"))

        assert finding["count"] == 1
        assert finding["fix_hint"] == {"tool": "check_in", "args": {"activity_id": activity_id}}

    def test_only_in_progress_counts_and_days_moves_the_boundary(self, temp_db):
        _touch(_activity("pending", status="pending"), _ago(days=30))
        _touch(_activity("shelved", status="shelved"), _ago(days=30))
        _touch(_activity("5日前"), _ago(days=5))

        assert _audit("stale_in_progress")["findings"] == []
        assert _only(_audit("stale_in_progress", days=4))["count"] == 1


class TestClosedGoalLeftover:
    def test_counts_open_conditions_of_a_judged_goal_only(self, temp_db):
        judged, conds = _goal(_activity("判定済み"), "judged-goal", ("残った条件", "claude"), ("人の条件", "human"))
        _goal(_activity("未判定"), "live-goal", ("生きている条件", "claude"))
        _execute("UPDATE goals SET closed = 1, verdict = 'failed', judged_by = 'session', "
                 "judged_at = ?, judge_note = 'n' WHERE id = ?", (_ago(days=3), judged))
        _execute("UPDATE goal_conditions SET state = 'waived', note = 'n' WHERE id = ?", (conds[1],))

        finding = _only(_audit("closed_goal_leftover"))

        assert finding["count"] == 1
        assert finding["examples"] == [
            {"type": "goal_condition", "id_raw": conds[0], "title": "残った条件", "age_days": 3}
        ]
        assert finding["fix_hint"] == {"tool": "get_goal", "args": {"goal_id": judged}}

    def test_reopened_goal_is_not_judged_even_though_verdict_remains(self, temp_db):
        """差し戻したgoalはverdictを残したままclosed=0に戻る。"""
        goal_id, _ = _goal(_activity("差し戻す"), "reopened-goal", ("条件", "claude"))
        judge_goal(goal_id, "failed", note="一度やめた")
        update_goal(goal_id, reopen_reason="続ける")
        _execute("UPDATE goal_conditions SET state = 'open', note = NULL WHERE goal_id = ?", (goal_id,))
        assert _rows("SELECT verdict FROM goals WHERE id = ?", (goal_id,))[0]["verdict"] == "failed"

        assert _audit("closed_goal_leftover")["findings"] == []


class TestHumanWaitAge:
    def test_merges_asks_and_human_conditions_oldest_first(self, temp_db):
        activity = _activity()
        ask_old = _ask("## 概要\n- 古い質問", activity, created=_ago(days=9))
        ask_new = _ask("新しい質問", activity, created=_ago(days=2))
        _, (cond,) = _goal(_activity("g"), "wait-goal", ("人が確かめる", "human"))
        _execute("UPDATE goal_conditions SET created_at = ?, updated_at = ? WHERE id = ?", (_ago(days=5), _ago(days=5), cond))

        finding = _only(_audit("human_wait_age"))

        assert finding["count"] == 3
        assert [(e["type"], e["id_raw"], e["title"], e["age_days"]) for e in finding["examples"]] == [
            ("ask", ask_old, "古い質問", 9),
            ("goal_condition", cond, "人が確かめる", 5),
            ("ask", ask_new, "新しい質問", 2),
        ]
        assert finding["severity"] == "low"
        assert finding["fix_hint"] == {"tool": "get_asks", "args": {"ids": [ask_old], "status": None}}

    def test_ignores_answered_asks_non_human_and_judged_goal_conditions(self, temp_db):
        activity = _activity()
        withdraw_ask(_ask("取り下げた", activity), "不要")
        _goal(_activity("c"), "claude-goal", ("Claudeの条件", "claude"))
        judged, _ = _goal(_activity("h"), "human-judged", ("人の条件", "human"))
        _execute("UPDATE goals SET closed = 1, verdict = 'failed', judged_by = 'session', "
                 "judged_at = ?, judge_note = 'n' WHERE id = ?", (_ago(days=1), judged))

        assert _audit("human_wait_age")["findings"] == []

    def test_counts_condition_of_goal_without_activities(self, temp_db):
        """activityの削除でgoal_activitiesが空になっても待ちは消えない（get_overviewと同じ集合）。"""
        act = _activity("消える作業")
        _, (cond,) = _goal(act, "orphan-goal", ("人の条件", "human"))
        _execute("DELETE FROM activities WHERE id = ?", (act,))

        finding = _only(_audit("human_wait_age"))

        assert [e["id_raw"] for e in finding["examples"]] == [cond]

    def test_fix_hint_points_to_goal_when_the_oldest_is_a_condition(self, temp_db):
        goal_id, (cond,) = _goal(_activity("g"), "old-goal", ("人の条件", "human"))
        _execute("UPDATE goal_conditions SET created_at = ?, updated_at = ? WHERE id = ?", (_ago(days=20), _ago(days=20), cond))

        finding = _only(_audit("human_wait_age"))

        assert finding["severity"] == "medium"
        assert finding["fix_hint"] == {"tool": "get_goal", "args": {"goal_id": goal_id}}

    def test_binding_an_ask_does_not_reset_the_wait_age(self, temp_db):
        """待ちが続いたまま条件にaskを結んでも（updated_atは動く）、待ち日数は待ち始めから数える。"""
        activity = _activity()
        _, (cond,) = _goal(activity, "bound-goal", ("人が確かめる", "human"))
        _execute("UPDATE goal_conditions SET created_at = ?, updated_at = ? WHERE id = ?",
                 (_ago(days=40), _ago(days=40), cond))

        add_ask(question="確かめてもらえましたか", blocks=[activity], tags=["domain:test"], condition_ids=[cond])

        finding = _only(_audit("human_wait_age"))
        assert [(e["id_raw"], e["age_days"]) for e in finding["examples"]] == [(cond, 40)]

    def test_reopened_condition_counts_from_when_it_was_last_satisfied(self, temp_db):
        """満たしてから開き直した条件は、作った時刻ではなく最後に満たした時刻から数える。"""
        _, (cond,) = _goal(_activity("g"), "reopened-goal", ("人の条件", "human"))
        _execute("UPDATE goal_conditions SET created_at = ?, last_satisfied_at = ?, updated_at = ? WHERE id = ?",
                 (_ago(days=40), _ago(days=3), _ago(days=1), cond))

        finding = _only(_audit("human_wait_age"))
        assert [(e["id_raw"], e["age_days"]) for e in finding["examples"]] == [(cond, 3)]


class TestAutoAskNoise:
    def test_reports_share_and_withdrawal_rate_within_window(self, temp_db):
        activity = _activity()
        auto = [_ask(f"自動{i}", activity, tags=["domain:test", "stop-escalation"]) for i in range(5)]
        for i in range(5):
            _ask(f"手動{i}", activity)
        old_auto = _ask("期間外の自動", activity, tags=["domain:test", "stop-escalation"], created=_ago(days=8))
        for ask_id in [*auto[:3], old_auto]:
            withdraw_ask(ask_id, "重複")

        finding = _only(_audit("auto_ask_noise"))

        assert finding["count"] == 5
        assert finding["why"] == "期間内のask 10件のうち5件（50%）が自動askで、そのうち3件（60%）が取り下げられた"
        assert finding["severity"] == "high"
        assert {e["id_raw"] for e in finding["examples"][:3]} == set(auto[:3])

    def test_expected_withdrawals_are_not_counted(self, temp_db):
        """人が戻った・新しい依頼で置き換えた取り下げは設計どおりなので雑音に数えない。"""
        from hooks import absent_ask_hook
        activity = _activity()
        auto = [_ask(f"自動{i}", activity, tags=["domain:test", "stop-escalation"]) for i in range(3)]
        withdraw_ask(auto[0], absent_ask_hook.USER_RETURNED_REASON)
        withdraw_ask(auto[1], absent_ask_hook.SUPERSEDED_REASON)

        finding = _only(_audit("auto_ask_noise"))

        assert finding["count"] == 1
        assert finding["severity"] != "high"

    def test_inline_judgment_is_counted_in_neither_share_nor_total(self, temp_db):
        """その場で決めた判断（origin=inline）は決定のタグを写すので、自動askのタグが付いても数えない。"""
        from src.services import decision_service
        activity = _activity()
        _ask("自動", activity, tags=["domain:test", "stop-escalation"])
        _ask("手動", activity)
        topic = add_topic(title="t", description="d", tags=["domain:test", "stop-escalation"])["topic_id"]
        created = decision_service.add_decisions([{
            "topic_id": topic, "decision": "Aにする", "reason": "r", "title": "Aにする",
            "ask": {"decided_by": "human", "question": "その場の問い"},
        }])
        assert created["errors"] == []

        finding = _only(_audit("auto_ask_noise"))

        assert finding["count"] == 1
        assert finding["why"].startswith("期間内のask 2件のうち1件（50%）")

    def test_no_auto_ask_in_window_yields_no_finding(self, temp_db):
        _ask("期間外", _activity(), tags=["domain:test", "stop-escalation"], created=_ago(days=8))

        result = _audit("auto_ask_noise")

        assert result["findings"] == []
        assert result["skipped"] == []


class TestToolMisuse:
    def test_groups_by_tool_and_excludes_dismissed(self, temp_db):
        kept = _arg_error("search", "topic_id", times=3)
        dismissed = _arg_error("get_map", "depth", times=50)
        update_signal(dismissed, "dismissed")
        triaged = _arg_error("add_logs", "topic", times=2)
        update_signal(triaged, "triaged")

        result = _audit("tool_misuse")

        assert [(f["why"].split(" ")[0], f["count"]) for f in result["findings"]] == [("add_logs", 2), ("search", 3)]
        assert result["findings"][1]["fix_hint"] == {
            "tool": "get_signals", "args": {"ids": [kept], "status": None},
        }

    def test_counts_both_error_shapes_but_not_other_machine_errors(self, temp_db):
        record_signal("machine_error", 'ToolError: add_material: 必須引数 tags, source がありません。正しい呼び方: x',
                      source="tool:add_material")
        record_signal("machine_error", "ToolError: search: query と keyword は同じ引数 keyword の別名で、"
                      "値が食い違っています。keyword だけを指定してください", source="tool:search")
        record_signal("machine_error", "OperationalError: no such module: vec0", source="tool:search")
        record_signal("machine_error", "ValidationError: 1 validation error for SomeModel\nx\n  bad",
                      source="tool:get_topics")
        record_signal("machine_error", "ValidationError: 1 validation error for call[get_map]\nx\n  bad",
                      source="hook:preblock")
        record_signal("friction", "ValidationError: 1 validation error for call[get_goal]\nx\n  bad",
                      source="tool:get_goal")

        tools = {f["why"].split(" ")[0]: f["count"] for f in _audit("tool_misuse")["findings"]}

        assert tools == {"add_material": 1, "search": 1}

    def test_old_errors_stay_out_of_findings(self, temp_db):
        _age_signal(_arg_error("search", "topic_id"), _ago(days=8))

        assert _audit("tool_misuse")["findings"] == []

    def test_unknown_argument_becomes_an_alias_candidate(self, temp_db):
        signal_id = _arg_error("get_topics", "topic_names")

        finding = _only(_audit("tool_misuse"))

        assert finding["examples"][0] == {
            "type": "arg_alias_candidate", "id_raw": signal_id, "title": "get_topics(topic_names=…)", "age_days": 0,
        }
        assert "別名の候補: topic_names" in finding["why"]

    def test_all_unexpected_args_of_one_error_are_collected_from_detail(self, temp_db):
        """summaryは200字で切れるため、2つ目以降の引数名はdetailにしか残らない。"""
        record_signal(
            "machine_error",
            "ValidationError: 2 validation errors for call[get_timeline]\norder_by\n"
            "  Unexpected keyword argument [type=unexpected_keyword_argument, input_value='t'",
            source="tool:get_timeline",
            detail="...\nentity_id\n  Unexpected keyword argument [type=unexpected_keyword_argument, input_value='6'",
        )

        assert "別名の候補: entity_id, order_by" in _only(_audit("tool_misuse"))["why"]

    @pytest.mark.parametrize(("tool", "arg"), [("search", "query"), ("get_logs", "topic_id")])
    def test_already_aliased_names_are_not_candidates(self, temp_db, tool, arg):
        _arg_error(tool, arg)

        assert "別名の候補" not in _only(_audit("tool_misuse"))["why"]

    def test_unparsed_input_marker_is_not_a_candidate(self, temp_db):
        _arg_error("get_activities", "__unparsedToolInput")

        assert "別名の候補" not in _only(_audit("tool_misuse"))["why"]

    def test_type_errors_count_but_are_not_alias_candidates(self, temp_db):
        record_signal("machine_error", "ValidationError: 1 validation error for call[search]\ntags\n"
                      "  Input should be a valid list [type=list_type, input_value='x', input_type=str]",
                      source="tool:search")

        finding = _only(_audit("tool_misuse"))

        assert finding["count"] == 1
        assert [e["title"] for e in finding["examples"]] == ["tags: list_type"]

    def test_args_meant_for_another_tool_are_counted_apart_from_unknown_args(self, temp_db):
        """引数を受けない・idの種別が分からないと案内したエラーも取り違えとして数え、ただの未知の引数とは分けて見せる。"""
        record_signal(
            "machine_error",
            "ToolError: get_topics: 引数 topic_ids は受けません。get_topics は一覧用で、id を指定して取れません。",
            source="tool:get_topics",
        )
        record_signal(
            "machine_error",
            "ToolError: get_by_ids: 引数 items の 12 は種別が分かりません。正しい呼び方: x",
            source="tool:get_by_ids",
        )
        for tool in ("get_topics", "get_by_ids"):
            _arg_error(tool, "topic_names")

        findings = _audit("tool_misuse")["findings"]

        assert [f["count"] for f in findings] == [2, 2]
        for finding in findings:
            titles = [e["title"] for e in finding["examples"]]
            assert len(set(titles)) == len(titles)

    def test_argument_values_never_leak_into_the_result(self, temp_db):
        """input_valueには呼び出しの実値が入る。引数名以外を出力に載せない。"""
        _arg_error("search", "topic_id", value="SECRET-VALUE")
        record_signal("machine_error", "ToolError: x: 必須引数 SECRET-VALUE がありません。", source="tool:add_material")

        assert "SECRET-VALUE" not in json.dumps(_audit("tool_misuse"), ensure_ascii=False)


class TestTitles:
    @pytest.mark.parametrize(("text", "title"), [
        ("#798の方針をユーザーが決める", "#798の方針をユーザーが決める"),
        ("## 概要\n- #798を見る", "#798を見る"),
        ("## 概要\n\n本文", "本文"),
        ("#\n##\n本文", "本文"),
        ("#tag 付きの文", "#tag 付きの文"),
        ("## 見出しだけ", "見出しだけ"),
        ("", ""),
    ])
    def test_only_markdown_headings_are_skipped(self, temp_db, text, title):
        goal_id, (cond,) = _goal(_activity("g"), "title-goal", ("仮", "human"))
        _execute("UPDATE goal_conditions SET statement = ? WHERE id = ?", (text or " x ", cond))

        example = _only(_audit("human_wait_age"))["examples"][0]

        assert example["title"] == (title or "x")

    def test_long_title_is_cut_for_both_body_and_heading(self, temp_db):
        _ask("あ" * 100, _activity())
        _ask("# " + "い" * 100, _activity())

        titles = {e["title"] for e in _only(_audit("human_wait_age"))["examples"]}

        assert titles == {"あ" * 59 + "…", "い" * 59 + "…"}


class TestSeverity:
    """severityが件数・日数に応じて分かれ、古い残りの累積だけでhighに張り付かないこと。"""

    def _stale(self, *days: int) -> None:
        for i, d in enumerate(days):
            _touch(_activity(f"a{i}-{d}"), _ago(days=d))

    def _waits(self, *days: int) -> None:
        activity = _activity("待つ", status="pending")
        for i, d in enumerate(days):
            _ask(f"質問{i}", activity, created=_ago(days=d))

    def _leftovers(self, n: int) -> None:
        goal_id, _ = _goal(_activity("判定済み", status="pending"), "left", *[(f"条件{i}", "claude") for i in range(n)])
        _execute("UPDATE goals SET closed = 1, verdict = 'failed', judged_by = 'session', "
                 "judged_at = ?, judge_note = 'n' WHERE id = ?", (_ago(days=40), goal_id))

    def test_the_four_detectors_split_on_data_shaped_like_the_real_one(self, temp_db):
        """2026-12-02の実データの形。すべてhighになっていた。"""
        self._stale(*[40] * 7, *[65] * 5)
        self._leftovers(44)
        self._waits(65, 62, 46, 46, 46, 6, 6, 6, 5, 0, 0)
        signal_id = _arg_error("add_material", "topic", times=16)
        _execute("UPDATE signal_events SET first_seen_at = ? WHERE id = ?", (_ago(days=54), signal_id))

        result = _audit("stale_in_progress", "closed_goal_leftover", "human_wait_age", "tool_misuse")

        assert {f["detector"]: f["severity"] for f in result["findings"]} == {
            "stale_in_progress": "medium", "closed_goal_leftover": "medium",
            "human_wait_age": "high", "tool_misuse": "low",
        }

    @pytest.mark.parametrize(("days", "severity"), [
        ([8] * 12, "low"),
        ([8] * 20, "medium"),
        ([40] * 4, "low"),
        ([40] * 5, "medium"),
        ([40] * 20, "high"),
    ])
    def test_stale_in_progress(self, temp_db, days, severity):
        self._stale(*days)

        assert _only(_audit("stale_in_progress"))["severity"] == severity

    def test_shorter_window_adds_count_but_does_not_raise_severity(self, temp_db):
        self._stale(*[40] * 6, *[2] * 10)

        week, day = _only(_audit("stale_in_progress")), _only(_audit("stale_in_progress", days=1))

        assert (week["count"], day["count"]) == (6, 16)
        assert week["severity"] == day["severity"] == "medium"

    def test_clearing_old_items_lowers_severity(self, temp_db):
        ids = [_activity(f"a{i}") for i in range(6)]
        for activity_id in ids:
            _touch(activity_id, _ago(days=40))
        assert _only(_audit("stale_in_progress"))["severity"] == "medium"
        for activity_id in ids[:2]:
            update_activity(activity_id, status="completed")

        assert _only(_audit("stale_in_progress"))["severity"] == "low"

    @pytest.mark.parametrize(("count", "severity"), [(1, "low"), (19, "low"), (20, "medium"), (100, "high")])
    def test_closed_goal_leftover(self, temp_db, count, severity):
        self._leftovers(count)

        assert _only(_audit("closed_goal_leftover"))["severity"] == severity

    @pytest.mark.parametrize(("days", "severity"), [
        ([13] * 30, "low"),
        ([14], "medium"),
        ([90, 90, 90, 90], "medium"),
        ([30] * 5, "high"),
    ])
    def test_human_wait_age(self, temp_db, days, severity):
        self._waits(*days)

        assert _only(_audit("human_wait_age"))["severity"] == severity

    def test_ask_and_its_goal_condition_count_as_one_wait_on_the_condition(self, temp_db):
        activity = _activity("待つ", status="pending")
        _goal(activity, "one-wait", ("作業を終える", "claude"))
        _ask("AとBどっち", activity)
        (cond_id,) = [r["id"] for r in _rows("SELECT id FROM goal_conditions WHERE bound_type = 'ask'")]

        finding = _only(_audit("human_wait_age"))

        assert finding["count"] == 1
        assert [(e["type"], e["id_raw"]) for e in finding["examples"]] == [("goal_condition", cond_id)]

    def test_condition_bound_to_an_answered_ask_is_not_counted(self, temp_db):
        activity = _activity("待つ", status="pending")
        _goal(activity, "answered-wait", ("作業を終える", "claude"))
        answer_ask(_ask("AとBどっち", activity), "A")

        assert _audit("human_wait_age")["findings"] == []

    @pytest.mark.parametrize(("times", "severity"), [(2, "low"), (3, "medium"), (10, "high")])
    def test_tool_misuse_by_increase_since_the_record(self, temp_db, times, severity):
        _arg_error("search", "topic_id", times=50)
        _audit("tool_misuse", record=True)
        _arg_error("search", "topic_id", times=times)

        assert _only(_audit("tool_misuse"))["severity"] == severity

    def test_first_run_does_not_treat_the_accumulated_total_as_an_increase(self, temp_db):
        signal_id = _arg_error("search", "topic_id", times=16)
        _execute("UPDATE signal_events SET first_seen_at = ? WHERE id = ?", (_ago(days=54), signal_id))

        finding = _only(_audit("tool_misuse"))

        assert finding["delta_vs_last"] is None
        assert finding["severity"] == "low"
        assert finding["count"] == 16
        assert "少なくとも1回ある（該当行の累計16回）" in finding["why"]

    @pytest.mark.parametrize(("times", "severity"), [(2, "low"), (3, "medium"), (10, "high")])
    def test_first_run_still_rates_errors_that_began_inside_the_window(self, temp_db, times, severity):
        _arg_error("search", "topic_id", times=times)

        assert _only(_audit("tool_misuse"))["severity"] == severity


class TestHandbackFriction:
    def test_counts_only_blocks_of_handback_within_window(self, temp_db, preblock_log):
        _block(preblock_log, hours=1)
        _block(preblock_log, days=6)
        _block(preblock_log, days=8)
        _block(preblock_log, tool="Bash", cwd="/work/SubagentHandback")
        _block(preblock_log, decision="allow")
        with preblock_log.open("a", encoding="utf-8") as fp:
            fp.write('SubagentHandback だが壊れた行\n{"tool_name": "SubagentHandback"}\n')

        finding = _only(_audit("handback_friction"))

        assert finding["count"] == 2
        assert [e["age_days"] for e in finding["examples"]] == [0, 6]
        assert finding["examples"][0] == {"type": "guard_block", "id_raw": None, "title": "止めた欄: message", "age_days": 0}

    def test_blocked_literals_are_not_echoed(self, temp_db, preblock_log):
        _block(preblock_log)

        assert "M#123" not in json.dumps(_audit("handback_friction"), ensure_ascii=False)

    def test_missing_log_is_skipped_rather_than_counted_as_zero(self, temp_db, preblock_log):
        preblock_log.unlink()

        result = _audit("handback_friction")

        assert result["findings"] == []
        assert result["skipped"][0]["detector"] == "handback_friction"

    def test_reads_the_file_the_hook_writes(self):
        """発火ログの場所の真実源はhook側。サービスがずれると件数が黙って0になる。"""
        assert _DEFINED_LOG_PATH == preblock_hook.LOG_PATH


class TestRecord:
    def test_saves_one_tagged_material_without_copying_record_bodies(self, temp_db):
        activity = _activity()
        _ask("個人的な質問の本文", activity, created=_ago(days=8))

        recorded = _audit("human_wait_age", record=True)["recorded"]

        assert recorded["signals"] == []
        material = get_material(recorded["material_id"])
        assert material["tags"] == ["workflow-audit"]
        assert "個人的な質問の本文" not in material["content"]
        assert "人の回答・行動を待っているものが1件" in material["content"]
        assert len(_rows("SELECT id FROM materials")) == 1

    def test_first_record_sets_the_baseline_without_signals(self, temp_db):
        _touch(_activity("古い作業"), _ago(days=10))

        result = _audit("stale_in_progress", record=True)

        assert _only(result)["delta_vs_last"] is None
        assert result["recorded"]["signals"] == []
        assert _rows("SELECT id FROM signal_events") == []

    def test_worsened_finding_becomes_a_signal_and_unchanged_one_does_not(self, temp_db):
        _touch(_activity("a"), _ago(days=10))
        _ask("待ち", _activity("b"), created=_ago(days=3))
        _audit("stale_in_progress", "human_wait_age", record=True)
        _touch(_activity("c"), _ago(days=9))

        result = _audit("stale_in_progress", "human_wait_age", record=True)

        assert {f["detector"]: f["delta_vs_last"] for f in result["findings"]} == {
            "stale_in_progress": 1, "human_wait_age": 0,
        }
        (signal,) = _rows("SELECT * FROM signal_events")
        assert signal["kind"] == "custom:workflow_smell"
        assert signal["summary"] == "audit_workflow: stale_in_progress が新規または悪化"
        assert json.loads(signal["context"])["delta_vs_last"] == 1
        assert json.loads(signal["refs"]) == [
            {"type": "material", "id": result["recorded"]["material_id"]}
        ]

    def test_finding_that_appears_after_a_clean_record_is_new(self, temp_db):
        _audit("stale_in_progress", record=True)
        _touch(_activity("後から停滞"), _ago(days=10))

        result = _audit("stale_in_progress", record=True)

        assert _only(result)["delta_vs_last"] == 1
        assert len(result["recorded"]["signals"]) == 1

    def test_decrease_is_negative_and_not_signalled(self, temp_db):
        ids = [_activity(f"a{i}") for i in range(3)]
        for activity_id in ids:
            _touch(activity_id, _ago(days=10))
        _audit("stale_in_progress", record=True)
        update_activity(ids[0], status="completed")

        result = _audit("stale_in_progress", record=True)

        assert _only(result)["delta_vs_last"] == -1
        assert result["recorded"]["signals"] == []

    def test_repeated_worsening_is_folded_into_one_signal_row(self, temp_db):
        _audit("stale_in_progress", record=True)
        for i in range(2):
            _touch(_activity(f"a{i}"), _ago(days=10))
            _audit("stale_in_progress", record=True)

        (signal,) = _rows("SELECT occurrence_count FROM signal_events")
        assert signal["occurrence_count"] == 2

    def test_latest_record_is_the_baseline(self, temp_db):
        _audit("stale_in_progress", record=True)
        _touch(_activity("a"), _ago(days=10))
        _audit("stale_in_progress", record=True)

        assert _only(_audit("stale_in_progress"))["delta_vs_last"] == 0

    def test_dry_run_compares_with_the_record_but_does_not_move_it(self, temp_db):
        _audit("stale_in_progress", record=True)
        _touch(_activity("a"), _ago(days=10))

        assert _only(_audit("stale_in_progress"))["delta_vs_last"] == 1
        assert _only(_audit("stale_in_progress"))["delta_vs_last"] == 1
        assert len(_rows("SELECT id FROM materials")) == 1

    def test_tool_misuse_delta_is_the_increase_since_the_record(self, temp_db):
        _arg_error("search", "topic_id", times=10)
        _audit("tool_misuse", record=True)
        _arg_error("search", "topic_id", times=3)

        finding = _only(_audit("tool_misuse"))

        assert finding["delta_vs_last"] == 3
        assert finding["severity"] == "medium"

    def test_tool_reappearing_after_a_quiet_window_counts_only_the_increase(self, temp_db):
        """期間外でfindingに出なかったツールも測定値は残す。残さないと累計が丸ごと増分になる。"""
        signal_id = _arg_error("search", "topic_id", times=10)
        _age_signal(signal_id, _ago(days=8))
        assert _audit("tool_misuse", record=True)["findings"] == []
        _arg_error("search", "topic_id")

        assert _only(_audit("tool_misuse"))["delta_vs_last"] == 1

    def test_alias_candidates_already_recorded_are_not_repeated(self, temp_db):
        _arg_error("search", "subject_id")
        _audit("tool_misuse", record=True)
        _arg_error("search", "subject_id", value="2")
        _arg_error("search", "goal_id")

        assert _only(_audit("tool_misuse"))["why"].endswith("別名の候補: goal_id")

    def test_partial_record_does_not_break_the_baseline_of_other_detectors(self, temp_db):
        _touch(_activity("a"), _ago(days=10))
        _audit("stale_in_progress", record=True)
        _audit("human_wait_age", record=True)

        assert _only(_audit("stale_in_progress"))["delta_vs_last"] == 0

    def test_skipped_detector_leaves_the_previous_baseline_in_place(self, temp_db, preblock_log):
        _block(preblock_log)
        _audit("handback_friction", record=True)
        kept = preblock_log.read_text(encoding="utf-8")
        preblock_log.unlink()
        _audit("handback_friction", record=True)
        preblock_log.write_text(kept, encoding="utf-8")

        assert _only(_audit("handback_friction"))["delta_vs_last"] == 0

    def test_windowed_detector_is_not_compared_across_different_days(self, temp_db):
        _touch(_activity("a"), _ago(days=10))
        _audit("stale_in_progress", days=7, record=True)

        assert _only(_audit("stale_in_progress", days=5))["delta_vs_last"] is None
        assert _only(_audit("stale_in_progress", days=7))["delta_vs_last"] == 0

    @pytest.mark.parametrize("broken", [
        "手で書き換えられた本文",
        "```json\n{壊れたJSON\n```",
        '```json\n{"schema": 99, "days": 7, "detectors": ["stale_in_progress"], "values": {}, "misuse_args": []}\n```',
        '```json\n{"schema": 1, "days": 7, "detectors": ["stale_in_progress"], "values": {"stale_in_progress": "x"}, '
        '"misuse_args": []}\n```',
    ])
    def test_unreadable_record_is_passed_over_for_the_one_before(self, temp_db, broken):
        _touch(_activity("a"), _ago(days=10))
        _audit("stale_in_progress", record=True)
        add_material(title="編集された点検", content=broken, tags=["workflow-audit"], source="s")

        assert _only(_audit("stale_in_progress"))["delta_vs_last"] == 0

    def test_retracted_record_is_not_a_baseline(self, temp_db):
        _touch(_activity("a"), _ago(days=10))
        recorded = _audit("stale_in_progress", record=True)["recorded"]
        retract("material", [recorded["material_id"]])

        assert _only(_audit("stale_in_progress"))["delta_vs_last"] is None

    def test_snapshot_survives_storage_for_every_detector(self, temp_db, preblock_log):
        """資材の保存時に本文の一部が変換されても、次回の基準として読み戻せること。"""
        activity = _activity("a")
        _touch(activity, _ago(days=10))
        _ask("自動", activity, tags=["domain:test", "stop-escalation"])
        goal_id, _ = _goal(_activity("g"), "left-goal", ("残り", "claude"))
        _execute("UPDATE goals SET closed = 1, verdict = 'failed', judged_by = 'session', "
                 "judged_at = ?, judge_note = 'n' WHERE id = ?", (_ago(days=1), goal_id))
        for tool in ("add_material", "get_activities", "get_topics", "add_decisions", "add_logs"):
            _arg_error(tool, "wrong_arg")
        _block(preblock_log)
        assert wa.audit_workflow(record=True)["skipped"] == []

        result = wa.audit_workflow()

        assert {f["detector"] for f in result["findings"]} == set(wa._DETECTORS)
        assert {f["delta_vs_last"] for f in result["findings"]} == {0}
