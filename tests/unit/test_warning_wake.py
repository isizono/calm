"""止まっている窓を、食い違いの警告で起こすテスト（hooks/ask_waiter_hook.py）

人が別の窓で決めた決定の警告が、待機中の窓を1つだけ・1件につき1回起こすこと、起きた窓に
返事だけを頼むこと、人がいる窓・人の声でない決定・読まれた警告では起こさないこと、待機が
切れた窓には人の次の発話で最初に見せることを、実際の hook の入口を通して見る。
"""
import contextlib
import io
import json
import re
import time
from unittest.mock import patch

import pytest

from hooks import ask_waiter_hook as waiter
from hooks import ask_wake, user_prompt_submit_hook
from hooks.hook_state import HookState
from src.db import get_connection
from src.middleware import warning_middleware
from src.services import session_ledger_service, warning_service
from src.services.activity_service import add_activity, update_activity
from src.services.ask_service import add_ask, answer_ask
from src.services.decision_service import add_decisions
from src.services.goal_service import set_goal
from src.services.topic_service import add_topic


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch, temp_db, disable_embedding):
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("HOOK_STATE_DIR", str(state))
    monkeypatch.setenv("CALM_DB_PATH", temp_db)
    monkeypatch.delenv("CLAUDE_PID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ATTENDED", raising=False)
    monkeypatch.setattr(HookState, "BASE_DIR", state)


def _sql(query: str, *params):
    with contextlib.closing(get_connection()) as conn:
        rows = conn.execute(query, params).fetchall()
        conn.commit()
        return rows


def _window(name: str, activity: int) -> None:
    _sql(
        "INSERT INTO sessions (session_id, id_kind, cli_session_id, last_checkin_activity_id) VALUES (?, 'bridge', ?, ?)",
        f"win-{name}", f"cli-{name}", activity,
    )
    HookState(f"cli-{name}").set_checked_in_activity(activity)


@pytest.fixture
def scene():
    """同じ線の2つの作業。窓Aが決定を書き、窓Bは止まって待っている。"""
    root, a, b = (
        add_activity(t, "d", ["domain:test"], check_in=False)["activity_id"]
        for t in ("統合", "列を足す", "集計を作る")
    )
    set_goal(root, {"new": {"handle": "line-w", "statement": "s", "conditions": [
        {"statement": t, "actor": "claude", "bound": {"type": "activity", "id": i}} for t, i in (("a", a), ("b", b))
    ]}})
    _window("a", a)
    _window("b", b)
    return {"a": a, "b": b, "topic": add_topic(title="t", description="d", tags=["domain:test"])["topic_id"]}


def _decide(scene, text="一覧に列を1つ足す", decided_by="human") -> int:
    result = add_decisions(
        [{"topic_id": scene["topic"], "decision": text, "reason": "r",
          "ask": {"decided_by": decided_by, "question": "どうする？", "chosen": text}}],
        caller_session_id="win-a",
    )
    return result["created"][0]["decision_id"]


def _row(decision_id: int, activity: int):
    return _sql("SELECT * FROM warnings WHERE decision_id = ? AND activity_id = ?", decision_id, activity)[0]


def _wait(cli: str, *effects, loops: int = 8) -> tuple[int, str]:
    """Stop hook の入口から待機を動かす。effects[i] は i 回目の眠りの間に起きること。"""
    clock = [time.time()]
    calls = []

    def _sleep(_s):
        i = len(calls)
        calls.append(_s)
        if i < len(effects) and effects[i]:
            effects[i]()
        clock[0] += 15
        if len(calls) > loops:
            HookState(cli).set_ask_waiter_gen("次のStop")

    err = io.StringIO()
    with patch("sys.stdin", io.StringIO(json.dumps({"session_id": cli, "hook_event_name": "Stop"}))), \
         patch.object(waiter.sys, "stderr", err):
        code = waiter.main(sleep=_sleep, now=lambda: clock[0])
    return code, err.getvalue()


def test_contradicting_decision_wakes_the_stopped_window_once(scene):
    made = []

    code, text = _wait("cli-b", lambda: made.append(_decide(scene)))

    assert code == 2
    row = _row(made[0], scene["b"])
    assert "「一覧に列を1つ足す」" in text
    assert f"reply_warning(warning_id={row['id']}" in text
    # 頼む道具は、読むものと返事だけ（作業を進める・書き換える道具を挙げない）
    assert set(re.findall(r"\b([a-z]+(?:_[a-z]+)+)\(", text)) == {"get_by_ids", "reply_warning"}
    assert row["woken_session_id"] == row["delivered_session_id"] == "win-b"
    # 返さずに終えてまた待っても、同じ警告では起きない
    warning_service.count_unanswered_for_cli("cli-b", scene["b"])
    assert _wait("cli-b") == (0, "")
    context = json.loads(_sql("SELECT context FROM signal_events WHERE kind = 'custom:unanswered_warning'")[0][0])
    assert (context["cause"], context["woken"]) == ("received_no_reply", True)


def test_woken_window_can_reply_and_the_outcome_stays_on_the_row(scene):
    made = []
    _wait("cli-b", lambda: made.append(_decide(scene)))
    row = _row(made[0], scene["b"])
    with contextlib.closing(get_connection()) as conn:
        warning_service.reply(conn, row["id"], "conflict", "列の数を決め打ちしている", "win-b", 0)
        conn.commit()

    row = _row(made[0], scene["b"])
    assert row["woken_at"] and row["replied_at"] and row["missed_at"] is None


def test_a_new_decision_wakes_again(scene):
    _wait("cli-b", lambda: _decide(scene))
    code, text = _wait("cli-b", lambda: _decide(scene, "出力の形式を変える"))
    assert code == 2 and "「出力の形式を変える」" in text


def test_only_the_window_that_stopped_last_wakes(scene):
    _window("b2", scene["b"])
    later = time.time() + 100
    made = []

    def _later_window_waits():
        ask_wake.register_waiter(scene["b"], "cli-b2", "g2", later)
        made.append(_decide(scene))

    assert _wait("cli-b", _later_window_waits, loops=2) == (0, "")
    assert _row(made[0], scene["b"])["woken_at"] is None


def test_decision_not_made_by_a_human_does_not_wake(scene):
    assert _wait("cli-b", lambda: _decide(scene, decided_by="claude")) == (0, "")


def test_window_the_human_just_talked_to_is_left_alone_until_they_are_gone(scene):
    _sql("UPDATE sessions SET last_human_prompt_at = datetime('now', '-60 seconds') WHERE session_id = 'win-b'")

    assert _wait("cli-b", lambda: _decide(scene), loops=5) == (0, "")
    # 人の発話から5分を過ぎれば起きる
    assert _wait("cli-b", loops=30)[0] == 2


def test_window_in_the_middle_of_a_turn_is_not_woken(scene):
    def _human_speaks():
        _decide(scene)
        _sql("UPDATE sessions SET last_human_prompt_at = datetime('now', '+20 seconds') WHERE session_id = 'win-b'")

    # 待機を張った後に人が話しかけた。次の Stop まで待機は残るが、窓は動いている
    assert _wait("cli-b", _human_speaks, loops=60) == (0, "")


def test_warning_already_read_by_a_live_window_does_not_wake(scene):
    _window("b2", scene["b"])

    def _other_reads():
        _decide(scene)
        from fastmcp.tools import ToolResult

        warning_middleware.deliver("win-b2", ToolResult(structured_content={"ok": True}))

    assert _wait("cli-b", _other_reads) == (0, "")


def test_warning_left_by_a_window_that_closed_wakes_the_waiting_one(scene):
    _window("b2", scene["b"])

    def _other_reads_and_closes():
        _decide(scene)
        from fastmcp.tools import ToolResult

        warning_middleware.deliver("win-b2", ToolResult(structured_content={"ok": True}))
        session_ledger_service.mark_ended("win-b2", "unregister")

    assert _wait("cli-b", _other_reads_and_closes)[0] == 2


def test_retracted_decision_and_finished_activity_do_not_wake(scene):
    from src.services.retract_service import retract

    assert _wait("cli-b", lambda: retract("decision", [_decide(scene)])) == (0, "")

    def _decide_then_finish():
        _decide(scene)
        update_activity(scene["b"], status="completed")

    assert _wait("cli-b", _decide_then_finish) == (0, "")


def test_warning_from_before_the_mechanism_does_not_wake(scene):
    did = _decide(scene)
    _sql("UPDATE warnings SET created_at = datetime('now', '-1 hour') WHERE decision_id = ?", did)
    assert _wait("cli-b") == (0, "")


def test_answer_wakes_first_and_the_warning_is_left_for_the_next_call(scene):
    ask_id = add_ask("Aでいい？", blocks=[scene["b"]], tags=["domain:test"])["id"]
    made = []

    def _both():
        made.append(_decide(scene))
        answer_ask(ask_id, "A")

    code, text = _wait("cli-b", _both)

    assert code == 2 and f"#{ask_id}" in text and "reply_warning" not in text
    assert _row(made[0], scene["b"])["delivered_at"] is None


def test_human_stop_order_wakes_the_stopped_window(scene):
    session_ledger_service.record_human_prompt("cli-a", "集計の作業は止めて")

    def _human_stops_it_from_another_window():
        from src.services import stop_notice_service

        update_activity(scene["b"], status="pending")
        assert stop_notice_service.capture("win-a", scene["b"], status="pending", description=None)

    code, text = _wait("cli-b", _human_stops_it_from_another_window)
    assert code == 2 and "「集計の作業は止めて」" in text


def test_failure_to_write_the_mark_is_retried(scene, monkeypatch):
    real, failed = warning_service.take_for_wake, []

    def _flaky(*args):
        if not failed:
            failed.append(1)
            raise RuntimeError("database is locked")
        return real(*args)

    monkeypatch.setattr(warning_service, "take_for_wake", _flaky)
    assert _wait("cli-b", lambda: _decide(scene))[0] == 2
    assert failed


def _speak(cli: str, prompt: str) -> str:
    out = io.StringIO()
    with patch("sys.stdin", io.StringIO(json.dumps({"session_id": cli, "prompt": prompt}))), patch("sys.stdout", out):
        user_prompt_submit_hook.main()
    return json.loads(out.getvalue()).get("hookSpecificOutput", {}).get("additionalContext", "")


def test_next_human_prompt_shows_the_undelivered_warning_first_and_once(scene):
    ask_id = add_ask("Aでいい？", blocks=[scene["b"]], tags=["domain:test"])["id"]
    HookState("cli-b").add_tracked_ask_ids([ask_id])
    answer_ask(ask_id, "A")
    did = _decide(scene)

    relayed = _speak("cli-b", "<task-notification>終わり</task-notification>")
    assert "reply_warning(" not in relayed
    assert _row(did, scene["b"])["delivered_at"] is None

    ask_id2 = add_ask("Bでいい？", blocks=[scene["b"]], tags=["domain:test"])["id"]
    HookState("cli-b").add_tracked_ask_ids([ask_id2])
    answer_ask(ask_id2, "B")
    first = _speak("cli-b", "おはよう。続きをやろう")
    warning_at = first.index(f"reply_warning(warning_id={_row(did, scene['b'])['id']}")
    # 警告は最初の知らせの中にあり、回答の知らせはその後
    assert warning_at < first.index("</system-reminder>") < first.index("Bでいい？")
    assert _row(did, scene["b"])["delivered_session_id"] == "win-b"
    assert "reply_warning(" not in _speak("cli-b", "次は？")
