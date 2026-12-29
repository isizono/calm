"""hooks/ask_wake.py / ask_waiter_hook.py / ask_self_action_hook.py の単体テスト。

回答が来たaskで起こす窓を1つに絞る仕組み（この作業で最後にターンを終えた生きた
待機 → 居なければ質問したセッション）を確かめる。DBは実SQLite（temp_db）。
"""
import io
import json
import time
from unittest.mock import patch

import pytest

from hooks import ask_self_action_hook as self_hook
from hooks import ask_waiter_hook as waiter
from hooks import ask_wake
from hooks.hook_state import HookState
from src.db import get_connection
from src.services import (
    ask_handover_service,
    ask_service,
    board_delivery_service,
    session_ledger_service,
    session_registry_service,
)
from src.services.activity_service import add_activity
from src.services.decision_service import add_decisions
from src.services.discussion_log_service import add_logs
from src.services.retract_service import retract
from src.services.topic_service import add_topic

A = "sess-a"
B = "sess-b"


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch, temp_db, disable_embedding):
    monkeypatch.setenv("HOOK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CALM_DB_PATH", temp_db)
    monkeypatch.setenv("CALM_SESSION_REGISTRY_PATH", str(tmp_path / "aliases.json"))
    monkeypatch.delenv("CLAUDE_PID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ATTENDED", raising=False)
    monkeypatch.setattr(waiter, "is_remote_connection", lambda: False)
    original = HookState.BASE_DIR
    HookState.BASE_DIR = tmp_path / "state"
    HookState.BASE_DIR.mkdir(parents=True, exist_ok=True)
    yield
    HookState.BASE_DIR = original


def _activity() -> int:
    return add_activity(title="設定を直す", description="d", tags=["domain:test"], check_in=False)[
        "activity_id"
    ]


def _ask(act: int, *, notify=True) -> int:
    return ask_service.add_ask("Aでいい？", blocks=[act], tags=["domain:test"], notify=notify)["id"]


class TestDecide:
    def test_newest_live_waiter_wins_and_only_once(self):
        ask_wake.register_waiter(1, A, "ga", 100.0)
        ask_wake.register_waiter(1, B, "gb", 120.0)
        assert ask_wake.decide_for_waiter(9, [1], A, "ga", 130.0) == "wait"
        assert ask_wake.decide_for_asker(9, [1], A, 130.0) == "wait"
        assert ask_wake.decide_for_waiter(9, [1], B, "gb", 130.0) == "wake"
        # 引き取られたあとは誰も起きない
        assert ask_wake.decide_for_waiter(9, [1], A, "ga", 130.0) == "skip"
        assert ask_wake.decide_for_asker(9, [1], A, 130.0) == "skip"

    def test_stale_waiter_falls_back_to_next(self):
        ask_wake.register_waiter(1, A, "ga", 100.0)
        ask_wake.register_waiter(1, B, "gb", 140.0)
        ask_wake.beat(1, A, "ga", 150.0, 100.0)
        later = 140.0 + ask_wake.BEAT_STALE_SECONDS + 1
        ask_wake.beat(1, A, "ga", later, 100.0)
        assert ask_wake.decide_for_waiter(9, [1], A, "ga", later) == "wake"

    def test_asker_stops_yielding_after_limit(self):
        ask_wake.register_waiter(1, B, "gb", 100.0)
        assert ask_wake.decide_for_asker(9, [1], A, 110.0, 100.0) == "wait"
        ask_wake.beat(1, B, "gb", 100.0 + ask_wake.YIELD_LIMIT_SECONDS, 100.0)
        # 譲り先はまだ生きているが、引き取らないまま上限を過ぎた
        assert ask_wake.decide_for_asker(9, [1], A, 100.0 + ask_wake.YIELD_LIMIT_SECONDS, 100.0) == "wake"

    def test_asker_wakes_when_nobody_waits(self):
        assert ask_wake.decide_for_asker(9, [1], A, 100.0) == "wake"
        assert ask_wake.decide_for_asker(9, [1], B, 100.0) == "skip"

    def test_unregister_and_new_gen_replace_entry(self):
        ask_wake.register_waiter(1, A, "g1", 100.0)
        ask_wake.register_waiter(1, A, "g2", 150.0)
        assert [e["gen"] for e in ask_wake.live_waiters([1], 150.0)] == ["g2"]
        assert ask_wake.beat(1, A, "g1", 160.0, 100.0) is False
        ask_wake.unregister_waiter(1, A, "g2")
        assert ask_wake.live_waiters([1], 160.0) == []


def _run_waiter(session: str, *, sleep, now) -> tuple[int, str]:
    payload = {"session_id": session, "hook_event_name": "Stop"}
    stderr = io.StringIO()
    with patch.object(waiter.sys, "stdin", io.StringIO(json.dumps(payload))), \
         patch.object(waiter.sys, "stderr", stderr):
        code = waiter.main(sleep=sleep, now=now)
    return code, stderr.getvalue()


def _clock(*effects, start=1000.0, step=15.0):
    clock = [start]
    calls = []

    def _sleep(_s):
        calls.append(_s)
        i = len(calls) - 1
        if i < len(effects) and effects[i] is not None:
            effects[i]()
        clock[0] += step
        if len(calls) > 2000:
            raise RuntimeError("runaway wait")

    return _sleep, (lambda: clock[0])


class TestWaiterHook:
    def test_no_wait_without_check_in(self):
        sleep, now = _clock()
        assert _run_waiter(A, sleep=sleep, now=now) == (0, "")

    def test_no_wait_on_completed_activity(self):
        from src.services.activity_service import update_activity

        act = _activity()
        update_activity(act, status="completed")
        HookState(A).set_checked_in_activity(act)
        sleep, now = _clock()
        assert _run_waiter(A, sleep=sleep, now=now) == (0, "")

    def test_reads_check_in_written_by_parallel_stop_hook(self):
        act = _activity()
        ask_id = _ask(act)
        state = HookState(A)
        sleep, now = _clock(
            lambda: state.set_checked_in_activity(act),  # 同じStopのstop_hookが後から書く
            lambda: ask_service.answer_ask(ask_id, "それで"),
        )
        code, stderr = _run_waiter(A, sleep=sleep, now=now)
        assert code == 2 and f"#{ask_id}" in stderr

    def test_waits_without_ask_and_picks_up_ask_made_later(self):
        act = _activity()
        HookState(A).set_checked_in_activity(act)
        made = {}

        def _make_and_answer():
            made["id"] = _ask(act)
            ask_service.answer_ask(made["id"], "それで")

        sleep, now = _clock(None, _make_and_answer)
        code, stderr = _run_waiter(A, sleep=sleep, now=now)
        assert code == 2 and f"#{made['id']}" in stderr

    def test_silent_ask_never_wakes(self):
        act = _activity()
        ask_id = _ask(act, notify=False)
        HookState(A).set_checked_in_activity(act)
        sleep, now = _clock(
            lambda: ask_service.answer_ask(ask_id, "それで"),
            None,
            None,
            lambda: HookState(A).set_ask_waiter_gen("newer"),
        )
        assert _run_waiter(A, sleep=sleep, now=now) == (0, "")

    def test_wakes_on_answer_and_claims(self):
        act = _activity()
        ask_id = _ask(act)
        HookState(A).set_checked_in_activity(act)
        sleep, now = _clock(None, lambda: ask_service.answer_ask(ask_id, "それで"))
        code, stderr = _run_waiter(A, sleep=sleep, now=now)
        assert code == 2 and f"#{ask_id}" in stderr
        assert ask_id in HookState(A).get_delivered_ask_ids()
        assert ask_wake.is_claimed(ask_id)
        assert ask_wake.live_waiters([act], 10**10) == []

    def test_wakes_even_if_recording_delivery_fails(self, monkeypatch):
        """引き取りの印を取ったあとに知らせ済みの記録が落ちても起きる（印だけ残して
        誰も起きない状態にしない）。"""
        act = _activity()
        ask_id = _ask(act)
        HookState(A).set_checked_in_activity(act)

        def _broken(self, ids):
            raise OSError("disk full")

        monkeypatch.setattr(HookState, "mark_asks_delivered", _broken)
        sleep, now = _clock(None, lambda: ask_service.answer_ask(ask_id, "それで"))
        code, stderr = _run_waiter(A, sleep=sleep, now=now)
        assert code == 2 and f"#{ask_id}" in stderr
        assert "disk full" not in stderr
        assert ask_wake.is_claimed(ask_id)

    def test_wakes_even_if_leaving_the_registry_times_out(self, monkeypatch):
        """起こすと決めたあとに名簿から外すロックが取れなくても起きる。"""
        import filelock

        act = _activity()
        ask_id = _ask(act)
        HookState(A).set_checked_in_activity(act)
        real_lock = ask_wake._registry_lock
        calls = {"n": 0}

        def _lock(activity_id):
            calls["n"] += 1
            if calls["n"] > 1 and getattr(_lock, "fail", False):
                raise filelock.Timeout(str(activity_id))
            return real_lock(activity_id)

        def _answer():
            ask_service.answer_ask(ask_id, "それで")
            _lock.fail = True

        monkeypatch.setattr(ask_wake, "_registry_lock", _lock)
        sleep, now = _clock(None, _answer)
        code, stderr = _run_waiter(A, sleep=sleep, now=now)
        assert code == 2 and f"#{ask_id}" in stderr

    def test_waits_one_poll_before_deciding(self):
        """自分でresolve_askしたなら、その1周の間に印が付いて起きない。"""
        act = _activity()
        ask_id = _ask(act)
        HookState(A).set_checked_in_activity(act)
        sleep, now = _clock(
            lambda: ask_service.answer_ask(ask_id, "それで"),
            lambda: ask_wake.claim(ask_id, A),  # PostToolUseが少し遅れて印を取る
            lambda: HookState(A).set_ask_waiter_gen("newer"),
        )
        assert _run_waiter(A, sleep=sleep, now=now) == (0, "")

    def test_picks_up_answered_ask_nobody_claimed(self):
        act = _activity()
        ask_id = _ask(act)
        ask_wake.pickup_since(0.0)  # この仕組みは前から入っている
        ask_service.answer_ask(ask_id, "それで")  # 質問した窓は閉じていた
        HookState(B).set_checked_in_activity(act)
        sleep, now = _clock()
        code, stderr = _run_waiter(B, sleep=sleep, now=now)
        assert code == 2 and f"#{ask_id}" in stderr

    def test_answers_before_the_mechanism_existed_are_not_picked_up(self):
        import os

        act = _activity()
        ask_id = _ask(act)
        ask_service.answer_ask(ask_id, "それで")
        marker = ask_wake._dir("ask_claims").parent / f"since_{ask_wake._db_key()}"
        marker.touch()
        later = marker.stat().st_mtime + 3600
        os.utime(marker, (later, later))
        HookState(B).set_checked_in_activity(act)
        sleep, now = _clock(None, None, lambda: HookState(B).set_ask_waiter_gen("newer"))
        assert _run_waiter(B, sleep=sleep, now=now) == (0, "")

    def test_already_claimed_answer_does_not_wake(self):
        act = _activity()
        ask_id = _ask(act)
        ask_service.answer_ask(ask_id, "それで")
        ask_wake.claim(ask_id, A)
        HookState(B).set_checked_in_activity(act)
        sleep, now = _clock(None, None, lambda: HookState(B).set_ask_waiter_gen("newer"))
        assert _run_waiter(B, sleep=sleep, now=now) == (0, "")

    def test_older_waiter_yields_to_newer(self):
        act = _activity()
        ask_id = _ask(act)
        HookState(A).set_checked_in_activity(act)
        # 新しい窓Bが後からターンを終えて待っている
        ask_wake.register_waiter(act, B, "gb", 10**9)

        def _answer():
            ask_service.answer_ask(ask_id, "それで")
            ask_wake.beat(act, B, "gb", 10**9, 10**9)

        def _b_wakes():
            assert ask_wake.decide_for_waiter(ask_id, [act], B, "gb", 10**9) == "wake"

        sleep, _ = _clock(_answer, None, _b_wakes, None, lambda: HookState(A).set_ask_waiter_gen("x"))
        code, _ = _run_waiter(A, sleep=sleep, now=lambda: 10**9)
        assert code == 0
        assert ask_id not in HookState(A).get_delivered_ask_ids()

    def test_waiter_removed_by_sweep_rejoins(self):
        ask_wake.register_waiter(1, A, "ga", 100.0)
        # スリープ明けにBが登録し、古いAの行を掃いた
        ask_wake.register_waiter(1, B, "gb", 1000.0)
        assert ask_wake.beat(1, A, "ga", 1001.0, 100.0) is True
        assert {e["session_id"] for e in ask_wake.live_waiters([1], 1001.0)} == {A, B}

    def test_new_stop_ends_previous_wait(self):
        act = _activity()
        _ask(act)
        HookState(A).set_checked_in_activity(act)
        sleep, now = _clock(None, lambda: HookState(A).set_ask_waiter_gen("newer"))
        assert _run_waiter(A, sleep=sleep, now=now) == (0, "")


def _run_self(session: str, ask_id, *, response=None, agent_type=None) -> int:
    payload = {
        "session_id": session,
        "hook_event_name": "PostToolUse",
        "tool_name": "mcp__plugin_calm_calm__resolve_ask",
        "tool_input": {"ask_id": ask_id, "action": "answer", "answer_body": "x"},
        "tool_response": response
        if response is not None
        else [{"type": "text", "text": json.dumps({"id": ask_id, "status": "answered"})}],
    }
    if agent_type:
        payload["agent_type"] = agent_type
    with patch.object(self_hook.sys, "stdin", io.StringIO(json.dumps(payload))):
        return self_hook.main()


class TestSelfAction:
    def test_own_ask_is_delivered_untracked_and_claimed(self):
        act = _activity()
        ask_id = _ask(act)
        HookState(A).add_tracked_ask_ids([ask_id])
        assert _run_self(A, ask_id) == 0
        state = HookState(A)
        assert ask_id in state.get_delivered_ask_ids()
        assert ask_id not in state.get_tracked_ask_ids()
        assert ask_wake.is_claimed(ask_id)

    def test_reopen_clears_marks_left_by_the_withdraw(self):
        act = _activity()
        ask_id = _ask(act)
        HookState(A).add_tracked_ask_ids([ask_id])
        HookState(A).set_checked_in_activity(act)
        ask_service.withdraw_ask(ask_id, "要らないと判断した", obsolete=True)
        _run_self(A, ask_id)  # 取り下げで知らせ済み・引き取りの印が付く
        assert ask_wake.is_claimed(ask_id)

        ask_service.reopen_ask(ask_id)
        payload = {
            "session_id": A,
            "hook_event_name": "PostToolUse",
            "tool_name": "mcp__plugin_calm_calm__resolve_ask",
            "tool_input": {"ask_id": ask_id, "action": "reopen"},
            "tool_response": [{"type": "text", "text": json.dumps({"id": ask_id, "status": "open"})}],
        }
        with patch.object(self_hook.sys, "stdin", io.StringIO(json.dumps(payload))):
            assert self_hook.main() == 0

        state = HookState(A)
        assert not ask_wake.is_claimed(ask_id)
        assert ask_id not in state.get_delivered_ask_ids()
        assert ask_id in state.get_tracked_ask_ids()

    def test_ask_on_my_activity_is_claimed(self):
        act = _activity()
        ask_id = _ask(act)
        HookState(A).set_checked_in_activity(act)
        _run_self(A, ask_id)
        assert ask_wake.is_claimed(ask_id)

    def test_answering_someone_elses_ask_does_not_claim(self):
        ask_id = _ask(_activity())
        HookState(A).set_checked_in_activity(_activity())
        _run_self(A, ask_id)
        assert ask_id in HookState(A).get_delivered_ask_ids()
        assert not ask_wake.is_claimed(ask_id)

    def test_failed_call_changes_nothing(self):
        ask_id = _ask(_activity())
        HookState(A).add_tracked_ask_ids([ask_id])
        _run_self(A, ask_id, response=[{"type": "text", "text": json.dumps({"error": {"code": "X"}})}])
        assert HookState(A).get_tracked_ask_ids() == [ask_id]
        assert not ask_wake.is_claimed(ask_id)

    def test_subagent_call_changes_nothing(self):
        ask_id = _ask(_activity())
        HookState(A).add_tracked_ask_ids([ask_id])
        _run_self(A, ask_id, agent_type="general-purpose")
        assert HookState(A).get_tracked_ask_ids() == [ask_id]
        assert ask_id not in HookState(A).get_delivered_ask_ids()


class TestPromptListClaims:
    def test_answer_shown_in_prompt_list_is_claimed(self, monkeypatch):
        from hooks import ask_notify_section

        monkeypatch.setattr(ask_notify_section, "is_remote_connection", lambda: False)
        act = _activity()
        ask_id = _ask(act)
        HookState(A).add_tracked_ask_ids([ask_id])
        ask_service.answer_ask(ask_id, "それで")
        lines = ask_notify_section.build_ask_notify_lines(A)
        assert any(f"#{ask_id}" in line or str(ask_id) in line for line in lines)
        # 同じ作業の別の窓は、この回答で起きない
        assert ask_wake.is_claimed(ask_id)
        assert ask_wake.decide_for_waiter(ask_id, [act], B, "gb", 0.0) == "skip"


class TestSelfActionByRecords:
    def _run(self, session, tool, tool_input, response):
        payload = {
            "session_id": session,
            "hook_event_name": "PostToolUse",
            "tool_name": f"mcp__plugin_calm_calm__{tool}",
            "tool_input": tool_input,
            "tool_response": [{"type": "text", "text": json.dumps(response)}],
        }
        with patch.object(self_hook.sys, "stdin", io.StringIO(json.dumps(payload))):
            return self_hook.main()

    def _close_with_decision(self, act, ask_id):
        import sqlite3

        from src.db import get_db_path

        # resolvesで閉じたときと同じ形（回答→振り分けを同じ書き込みで）にする
        ask_service.answer_ask(ask_id, "答えは決定「d」に記録した")
        conn = sqlite3.connect(str(get_db_path()))
        try:
            conn.execute(
                "UPDATE asks SET status='promoted', triage='promote',"
                " triaged_at=CURRENT_TIMESTAMP, promoted_decision_id=? WHERE id=?",
                (4242, ask_id),
            )
            conn.commit()
        finally:
            conn.close()

    def test_decision_with_resolves_marks_closed_ask_and_claims(self):
        act = _activity()
        ask_id = _ask(act)
        HookState(A).set_checked_in_activity(act)
        self._close_with_decision(act, ask_id)
        self._run(
            A,
            "add_decisions",
            {"items": [{"decision": "d", "resolves": [1]}]},
            {"created": [{"decision_id": 4242, "resolved_conditions": [{"id_raw": 1}]}], "errors": []},
        )
        assert ask_id in HookState(A).get_delivered_ask_ids()
        assert ask_wake.is_claimed(ask_id)

    def test_decision_with_answers_asks_marks_closed_ask_and_claims(self):
        """add_decisionsのanswers_asksで閉じたaskも、実際の応答の形から引ける。"""
        from src.services import decision_service
        from src.services.topic_service import add_topic

        act = _activity()
        ask_id = _ask(act)
        HookState(A).set_checked_in_activity(act)
        topic_id = add_topic(title="t", description="d", tags=["domain:test"])["topic_id"]
        tool_input = {"items": [{"topic_id": topic_id, "decision": "d", "reason": "r",
                                 "answers_asks": [ask_id]}]}
        response = decision_service.add_decisions(tool_input["items"])
        assert response["created"][0]["answered_asks"] == [ask_id]
        self._run(A, "add_decisions", tool_input, response)
        assert ask_id in HookState(A).get_delivered_ask_ids()
        assert ask_wake.is_claimed(ask_id)

    def test_log_with_resolves_finds_ask_closed_by_the_service(self):
        """add_logsのresolvesで閉じたaskは、サービスが付けた振り分け理由の目印で引ける。"""
        from src.db import get_connection

        act = _activity()
        ask_id = _ask(act)
        HookState(A).set_checked_in_activity(act)
        ask_service.answer_ask(ask_id, "それで")
        with get_connection() as conn:
            ask_service.settle_by_record_with_conn(conn, ask_id, "log", 1, session_id="bridge")
        self._run(
            A,
            "add_logs",
            {"items": [{"title": "t", "content": "c", "resolves": [1]}]},
            {"created": [{"id_raw": 1, "resolved_conditions": [{"id_raw": 1}]}], "errors": []},
        )
        assert ask_id in HookState(A).get_delivered_ask_ids()
        assert ask_wake.is_claimed(ask_id)

    def test_decision_without_resolves_does_nothing(self):
        act = _activity()
        ask_id = _ask(act)
        HookState(A).set_checked_in_activity(act)
        self._close_with_decision(act, ask_id)
        self._run(A, "add_decisions", {"items": [{"decision": "d"}]}, {"created": [{"decision_id": 4242}]})
        assert not ask_wake.is_claimed(ask_id)


# --- 掲示板の投稿で起こす ---


@pytest.fixture
def clis(monkeypatch):
    """bridge id -> CLIの表示情報。台帳と別名の対応表は本物の書き込み関数で作る。"""
    known: dict[str, dict] = {}
    monkeypatch.setattr(session_ledger_service, "resolve_cli_session", known.get)
    monkeypatch.setattr(session_registry_service.session_identity, "resolve_cli_session", known.get)
    monkeypatch.setattr(
        session_registry_service.cli_session,
        "read_cli_session",
        lambda pid: next((c for c in known.values() if c["cli_pid"] == pid), None),
    )
    monkeypatch.setattr(session_registry_service, "is_process_alive", lambda pid: True)
    return known


def _window(clis, session: str, act: int, *, bridge: str | None = None, title="設定を直す") -> str:
    """actにcheck_inした窓を作り、bridge id（MCP側の識別子）を返す。"""
    bridge = bridge or f"bridge-{session}"
    pid = 1000 + len(clis)
    clis[bridge] = {"cli_session_id": session, "cli_pid": pid, "name": f"cli-{pid}", "cwd": "/x"}
    session_ledger_service.register(
        bridge, id_kind="bridge", harness="claude_code", host="h", mode="interactive"
    )
    session_ledger_service.record_checkin(bridge, act)
    session_registry_service.register_checkin(
        bridge_session_id=bridge, activity_id=act, activity_title=title, activity_status="pending"
    )
    HookState(session).set_checked_in_activity(act)
    return bridge


def _board() -> int:
    return add_topic("掲示板", "d", ["domain:test", "board"])["topic_id"]


def _post(topic: int, bridge: str | None, title: str, **marks) -> int:
    result = add_logs(
        [{"topic_id": topic, "content": "本文", "title": title, **marks}], caller_session_id=bridge
    )
    assert not result["errors"], result["errors"]
    return result["created"][0]["log_id"]


def _read_line(post_id: int, title: str) -> str:
    """投稿を読んだときに会話の記録に残る1行。"""
    return json.dumps({"log_id": post_id, "title": title}, ensure_ascii=False) + "\n"


def _pass_deadline(question: int) -> None:
    conn = get_connection()
    conn.execute(
        "UPDATE board_questions SET reply_by = datetime('now', '-1 minutes') WHERE log_id = ?", (question,)
    )
    conn.commit()
    conn.close()


def _take_notice(bridge: str) -> str | None:
    """この窓の次の応答に載る掲示板の知らせ。"""
    conn = get_connection()
    try:
        text = board_delivery_service.take_notice(conn, bridge, None)
        conn.commit()
        return text
    finally:
        conn.close()


def _wait(session: str, *effects, transcript=None) -> tuple[int, str]:
    """待ち始めて、1周ごとにeffectsを起こす。起きなければ新しいStopに置き換わって抜ける。"""
    sleep, now = _clock(*effects, None, None, None, lambda: HookState(session).set_ask_waiter_gen("next"))
    payload = {"session_id": session, "hook_event_name": "Stop", "transcript_path": transcript}
    stderr = io.StringIO()
    with patch.object(waiter.sys, "stdin", io.StringIO(json.dumps(payload))), \
         patch.object(waiter.sys, "stderr", stderr):
        code = waiter.main(sleep=sleep, now=now)
    return code, stderr.getvalue()


TAKEOVER_CASES = pytest.mark.parametrize(
    ("kind", "registry_row"),
    [("reply", True), ("reply", False), ("question", True), ("question", False)],
)


def _takeover_scene(clis, kind: str, registry_row: bool):
    """同じ作業の「前の窓」が出した問い（reply）か宛てられた問い（question）を用意する。
    (作業id, 前の窓のbridge id, 3つ目の窓からの投稿) を返す。"""
    act, topic = _activity(), _board()
    gone = _window(clis, "gone", act, title="前の窓")
    _window(clis, A, act)
    outsider = _window(clis, B, _activity(), title="別の作業")
    alias = "前の窓"
    if not registry_row:
        # 対応表から消えた後は、作業から作られる別名でしか宛先を辿れない
        alias = "設定を直す-9"
        clis.pop(gone)
    if kind == "reply":
        q = _post(topic, gone, "[x] 問い", question_to="なし")
        return act, gone, lambda: _post(topic, outsider, "[b] 返事", reply_to=q)
    return act, gone, lambda: _post(topic, outsider, "[b] 宛てた問い", question_to=alias)


class TestBoardWake:
    def test_reply_to_my_question_wakes_once(self, clis):
        act, topic = _activity(), _board()
        me = _window(clis, A, act)
        other = _window(clis, B, _activity())
        q = _post(topic, me, "[a] どっちにする?", question_to="なし")
        made = {}
        code, stderr = _wait(A, lambda: made.update(r=_post(topic, other, "[b] 右がいい", reply_to=q)))
        assert code == 2
        assert f"log {q}" in stderr and f"log {made['r']}" in stderr and "closes_questions" in stderr
        assert _wait(A) == (0, "")

    def test_question_to_my_alias_wakes(self, clis):
        act, topic = _activity(), _board()
        _window(clis, A, act)
        other = _window(clis, B, _activity(), title="別の作業")
        code, stderr = _wait(A, lambda: _post(topic, other, "[b] これ分かる?", question_to="設定を直す"))
        assert code == 2 and "これ分かる?" in stderr and "reply_to" in stderr

    def test_question_to_a_live_codex_window_does_not_wake_its_workmate(self, clis):
        act, topic = _activity(), _board()
        _window(clis, A, act)
        other = _window(clis, B, _activity(), title="別の作業")
        session_ledger_service.register("codex", id_kind="bridge", harness="codex", host="h", mode="interactive")
        session_ledger_service.record_checkin("codex", act)
        title = get_connection().execute("SELECT title FROM activities WHERE id = ?", (act,)).fetchone()[0]
        alias = f"{session_registry_service.derive_alias(title, act)}@codex"
        ask = lambda: _post(topic, other, "[b] これ分かる?", question_to=alias)  # noqa: E731
        assert _wait(A, ask) == (0, "")
        session_ledger_service.mark_ended("codex", "unregister")
        code, stderr = _wait(A)
        assert code == 2 and "これ分かる?" in stderr

    def test_my_post_unmarked_post_and_others_do_not_wake(self, clis):
        act, topic = _activity(), _board()
        me = _window(clis, A, act)
        other = _window(clis, B, _activity(), title="別の作業")

        def _posts():
            _post(topic, me, "[a] 自分への問い", question_to="設定を直す")
            _post(topic, other, "[b] 周知")
            _post(topic, other, "[b] 誰か分かる?", question_to="なし")
            _post(topic, other, "[b] 他の人へ", question_to="別の作業")
            q = _post(topic, other, "[b] 他人の問い", question_to="なし")
            _post(topic, me, "[c] 他人の問いへの返事", reply_to=q)

        assert _wait(A, _posts) == (0, "")

    @pytest.mark.parametrize("escapes", [0, 1, 2])
    @pytest.mark.parametrize("ensure_ascii", [True, False])
    def test_post_already_in_transcript_does_not_wake(self, clis, tmp_path, escapes, ensure_ascii):
        act, topic = _activity(), _board()
        _window(clis, A, act)
        other = _window(clis, B, _activity(), title="別の作業")
        title = '[b] "これ"分かる?'
        written = title
        for _ in range(escapes):
            written = json.dumps(written, ensure_ascii=ensure_ascii)[1:-1]
        transcript = tmp_path / "t.jsonl"

        def ask():
            post_id = _post(topic, other, title, question_to="設定を直す")
            transcript.write_text(f'{{"id_raw": {post_id}, "title": "{written}"}}\n', encoding="utf-8")

        assert _wait(A, ask, transcript=str(transcript)) == (0, "")
        # 同じ投稿でも、記録に題が無い（読めない）なら起きる
        assert _wait(A, transcript=str(tmp_path / "missing"))[0] == 2

    def test_retracted_and_closed_do_not_wake(self, clis):
        act, topic = _activity(), _board()
        me = _window(clis, A, act)
        other = _window(clis, B, _activity(), title="別の作業")
        q = _post(topic, me, "[a] 問い", question_to="なし")

        def _posts():
            retract("log", [_post(topic, other, "[b] 取り消す返事", reply_to=q)])
            retract("log", [_post(topic, other, "[b] 取り消す問い", question_to="設定を直す")])
            closed = _post(topic, other, "[b] 閉じた問い", question_to="設定を直す")
            result = add_decisions(
                [{"topic_id": topic, "decision": "d", "reason": "r", "closes_questions": [closed]}],
                caller_session_id=other,
            )
            assert not result["errors"], result["errors"]

        assert _wait(A, _posts) == (0, "")

    def test_reply_from_before_the_feature_does_not_wake(self, clis):
        act, topic = _activity(), _board()
        me = _window(clis, A, act)
        q = _post(topic, me, "[a] 問い", question_to="なし")
        old = _post(topic, None, "[b] 昔の返事", reply_to=q)
        conn = get_connection()
        conn.execute("UPDATE discussion_logs SET created_at = datetime('now', '-1 hour') WHERE id = ?", (old,))
        conn.commit()
        conn.close()
        ask_wake.pickup_since(time.time(), kind="board")
        assert _wait(A) == (0, "")
        new = _post(topic, None, "[b] 今の返事", reply_to=q)
        code, stderr = _wait(A)
        assert code == 2 and f"log {new}" in stderr and f"log {old}" not in stderr

    def test_reply_after_reconnect_still_wakes_the_asker(self, clis):
        act, topic = _activity(), _board()
        old = _window(clis, A, act)
        q = _post(topic, old, "[a] 問い", question_to="なし")
        _window(clis, A, act, bridge="bridge-a-again")
        code, _ = _wait(A, lambda: _post(topic, None, "[b] 返事", reply_to=q))
        assert code == 2

    @pytest.mark.parametrize(("kind", "registry_row"), [("reply", True), ("reply", False), ("question", True)])
    def test_post_is_not_taken_over_while_the_other_window_is_alive(self, clis, kind, registry_row):
        _, _, post = _takeover_scene(clis, kind, registry_row)
        assert _wait(A, post) == (0, "")

    @TAKEOVER_CASES
    def test_takeover_yields_to_the_later_waiter(self, clis, kind, registry_row):
        act, gone, post = _takeover_scene(clis, kind, registry_row)
        session_ledger_service.mark_ended(gone, "unregister")
        ask_wake.register_waiter(act, "newer", "g", 10**6)
        assert _wait(A, post) == (0, "")

    @TAKEOVER_CASES
    def test_window_of_another_activity_does_not_take_over(self, clis, kind, registry_row):
        _, gone, post = _takeover_scene(clis, kind, registry_row)
        third = add_activity(title="第三の作業", description="d", tags=["domain:test"], check_in=False)
        _window(clis, "third", third["activity_id"], title="第三の作業")
        session_ledger_service.mark_ended(gone, "unregister")
        assert _wait("third", post) == (0, "")

    @TAKEOVER_CASES
    def test_waiter_in_the_same_activity_takes_over(self, clis, kind, registry_row):
        _, gone, post = _takeover_scene(clis, kind, registry_row)
        session_ledger_service.mark_ended(gone, "unregister")
        code, stderr = _wait(A, post)
        assert code == 2 and "引き取る" in stderr

    @pytest.mark.parametrize("content", [None, "{broken", "[]"])
    def test_unreadable_registry_still_takes_over_derived_alias(self, clis, tmp_path, content):
        act, topic = _activity(), _board()
        _window(clis, A, act)
        other = _window(clis, B, _activity(), title="別の作業")
        registry = tmp_path / "aliases.json"

        def post():
            _post(topic, other, "[b] 宛てた問い", question_to="設定を直す-9")
            if content is None:
                registry.unlink()
            else:
                registry.write_text(content, encoding="utf-8")

        code, stderr = _wait(A, post)
        assert code == 2 and "引き取る" in stderr

    def test_ledger_and_registry_are_not_read_for_unrelated_posts(self, clis, monkeypatch):
        act, topic = _activity(), _board()
        me = _window(clis, A, act)
        other = _window(clis, B, _activity(), title="別の作業")
        calls, sql = [], []
        connect = waiter._connect

        def _traced(path):
            conn = connect(path)
            conn.set_trace_callback(sql.append)
            return conn

        def _spy(module, name):
            real = getattr(module, name)
            monkeypatch.setattr(module, name, lambda *a: calls.append(name) or real(*a))

        def _posts():
            _post(topic, me, "[a] 自分の問い", question_to="別の作業")
            q = _post(topic, other, "[b] 他人の問い", question_to="なし")
            _post(topic, None, "[c] 他人の問いへの返事", reply_to=q)
            claimed = _post(topic, other, "[b] 引き取り済み", question_to="設定を直す")
            ask_wake.claim(claimed, B, "board")
            _spy(session_registry_service, "registry_path")
            _spy(ask_handover_service, "live_session_rows")
            monkeypatch.setattr(waiter, "_connect", _traced)

        assert _wait(A, _posts) == (0, "")
        assert calls == []
        # 台帳の全件読み（WHEREの無いsessionsのSELECT）が無い
        assert sql and not [q for q in sql if "FROM sessions" in q and "WHERE" not in q]

    def test_claimed_post_does_not_wake_another_window(self, clis):
        act, topic = _activity(), _board()
        me = _window(clis, A, act)
        q = _post(topic, me, "[a] 問い", question_to="なし")
        r = _post(topic, None, "[b] 返事", reply_to=q)
        ask_wake.pickup_since(0, kind="board")
        assert ask_wake.claim(r, B, "board")
        assert _wait(A) == (0, "")

    def test_ask_claim_with_the_same_number_does_not_block_the_post(self, clis):
        act, topic = _activity(), _board()
        me = _window(clis, A, act)
        q = _post(topic, me, "[a] 問い", question_to="なし")
        made = {}

        def _reply():
            made["r"] = _post(topic, None, "[b] 返事", reply_to=q)
            ask_wake.claim(made["r"], B)

        code, stderr = _wait(A, _reply)
        assert code == 2 and f"log {made['r']}" in stderr

    def test_board_failure_does_not_stop_ask_waiting(self, clis, monkeypatch):
        act = _activity()
        ask_id = _ask(act)
        _window(clis, A, act)

        def _broken(*args):
            raise RuntimeError("boom")

        monkeypatch.setattr(waiter, "_board_posts", _broken)
        code, stderr = _wait(A, lambda: ask_service.answer_ask(ask_id, "それで"))
        assert code == 2 and f"#{ask_id}" in stderr

    def test_old_board_claims_are_cleaned(self):
        assert ask_wake.claim(5, A, "board")
        ask_wake.cleanup_claims(10**12)
        assert not ask_wake.is_claimed(5, "board")

    def test_reply_to_my_closed_question_does_not_wake(self, clis):
        act, topic = _activity(), _board()
        me = _window(clis, A, act)
        q = _post(topic, me, "[a] 問い", question_to="なし")

        def _posts():
            _post(topic, me, "[a] 解決した", closes_questions=[q])
            _post(topic, None, "[b] 遅れた返事", reply_to=q)

        assert _wait(A, _posts) == (0, "")

    def test_my_own_reply_to_my_question_does_not_wake(self, clis):
        act, topic = _activity(), _board()
        me = _window(clis, A, act)
        q = _post(topic, me, "[a] 問い", question_to="なし")

        assert _wait(A, lambda: _post(topic, me, "[a] 自分で補足", reply_to=q)) == (0, "")

    def test_reply_already_delivered_in_a_response_does_not_wake(self, clis):
        act, topic = _activity(), _board()
        me = _window(clis, A, act)
        q = _post(topic, me, "[a] 問い", question_to="なし")

        def reply_then_call():
            _post(topic, None, "[b] 返事", reply_to=q)
            assert _take_notice(me)

        assert _wait(A, reply_then_call) == (0, "")

    def test_reply_marked_by_the_upgrade_still_wakes_the_asker(self, clis):
        act, topic = _activity(), _board()
        me = _window(clis, A, act)
        q = _post(topic, me, "[a] 問い", question_to="なし")

        def reply_before_the_upgrade():
            r = _post(topic, None, "[b] 返事", reply_to=q)
            conn = get_connection()
            conn.execute("UPDATE board_replies SET delivered_at = CURRENT_TIMESTAMP WHERE log_id = ?", (r,))
            conn.commit()
            conn.close()

        assert _wait(A, reply_before_the_upgrade)[0] == 2

    def test_question_past_its_deadline_wakes_the_asker_once(self, clis):
        act, topic = _activity(), _board()
        me = _window(clis, A, act)
        q = _post(topic, me, "[a] どっち?", question_to="なし")
        r = _post(topic, None, "[b] 右", reply_to=q)
        ask_wake.claim(r, A, "board")
        assert _wait(A) == (0, "")

        code, stderr = _wait(A, lambda: _pass_deadline(q))

        assert code == 2 and "どっち?" in stderr and f"log {r}" in stderr and "closes_questions" in stderr
        assert _wait(A) == (0, "")
        # 起きて知ったので、次の応答では繰り返さない
        assert _take_notice(me) is None

    def test_deadline_does_not_wake_a_window_talking_with_a_human(self, clis):
        act, topic = _activity(), _board()
        me = _window(clis, A, act)
        _pass_deadline(_post(topic, me, "[a] どっち?", question_to="なし"))
        session_ledger_service.record_human_prompt(A)

        assert _wait(A) == (0, "")

    @pytest.mark.parametrize("asker_open", [True, False])
    def test_deadline_of_a_closed_window_wakes_the_same_activity(self, clis, asker_open):
        act, topic = _activity(), _board()
        gone = _window(clis, "gone", act, title="前の窓")
        _window(clis, A, act)
        _pass_deadline(_post(topic, gone, "[x] どっち?", question_to="なし"))
        if not asker_open:
            session_ledger_service.mark_ended(gone, "unregister")

        assert _wait(A)[0] == (0 if asker_open else 2)

    def test_second_post_with_the_same_title_wakes(self, clis, tmp_path):
        act, topic = _activity(), _board()
        me = _window(clis, A, act)
        q = _post(topic, me, "[a] 問い", question_to="なし")
        first = _post(topic, None, "[b] 返事", reply_to=q)
        ask_wake.claim(first, A, "board")
        transcript = tmp_path / "t.jsonl"
        made = {}

        def post():
            made["id"] = _post(topic, None, "[b] 返事", reply_to=q)
            # 1通目を読んだ行と、2通目の番号だけがある行・番号を含む長い数の行
            transcript.write_text(
                _read_line(first, "[b] 返事")
                + json.dumps({"n": made["id"]}) + "\n"
                + _read_line(int(f"{made['id']}0"), "[b] 返事"),
                encoding="utf-8",
            )

        code, stderr = _wait(A, post, transcript=str(transcript))
        assert code == 2 and f"log {made['id']}" in stderr

    @pytest.mark.parametrize(("padding_before", "code"), [(True, 0), (False, 2)])
    def test_only_the_tail_of_the_transcript_counts_as_read(
        self, clis, tmp_path, monkeypatch, padding_before, code
    ):
        monkeypatch.setattr(waiter, "TRANSCRIPT_TAIL_BYTES", 1000)
        act, topic = _activity(), _board()
        _window(clis, A, act)
        other = _window(clis, B, _activity(), title="別の作業")
        transcript = tmp_path / "t.jsonl"

        def post():
            line = _read_line(_post(topic, other, "[b] 問い", question_to="設定を直す"), "[b] 問い")
            padding = "x" * 2000 + "\n"
            transcript.write_text(padding + line if padding_before else line + padding, encoding="utf-8")

        assert _wait(A, post, transcript=str(transcript))[0] == code


def _answered_unclaimed(minutes_ago: int) -> int:
    """よその作業を止めていた、回答からminutes_ago分たったask。拾い方は前から入っている。"""
    import os

    old = time.time() - 86400
    ask_wake.pickup_since(0.0, kind="idle")
    os.utime(ask_wake._dir("ask_claims").parent / f"since_idle_{ask_wake._db_key()}", (old, old))
    ask_id = _ask(_activity())
    ask_service.answer_ask(ask_id, "それで")
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE asks SET answered_at = datetime('now', ?) WHERE id = ?",
            (f"-{minutes_ago} minutes", ask_id),
        )
        conn.commit()
    finally:
        conn.close()
    return ask_id


def _idle_window(session: str) -> int:
    act = _activity()
    HookState(session).set_checked_in_activity(act)
    return act


def _stop_after(session: str, loops: int, *, start: float = 1000.0) -> tuple[int, str]:
    """loops周まで待って、起きなければ次のStopに置き換わって抜ける。"""
    effects = [None] * loops + [lambda: HookState(session).set_ask_waiter_gen("newer")]
    sleep, now = _clock(*effects, start=start)
    return _run_waiter(session, sleep=sleep, now=now)


class TestIdlePickup:
    def test_unrelated_window_takes_answer_left_for_five_minutes(self):
        ask_id = _answered_unclaimed(6)
        _idle_window(A)
        code, stderr = _stop_after(A, 3)
        assert code == 2 and f"#{ask_id}" in stderr
        assert ask_wake.idle_claims_due(1e12) == [(ask_id, A)]

    def test_claim_of_closed_window_goes_back(self, clis):
        ask_id = _answered_unclaimed(6)
        _idle_window(A)
        clis["bridge-a"] = {"cli_session_id": A, "cli_pid": 4242, "name": "cli", "cwd": "/x"}
        session_ledger_service.register(
            "bridge-a", id_kind="bridge", harness="claude_code", host="h", mode="interactive"
        )
        assert _stop_after(A, 3)[0] == 2
        # 引き取った窓が生きているうちは、ほかの窓は印を戻さない
        _idle_window(B)
        assert _stop_after(B, 2, start=2000.0) == (0, "")
        assert ask_wake.is_claimed(ask_id)
        # 引き取った窓が閉じたら、ほかの窓が戻して引き取る
        session_ledger_service.mark_ended("bridge-a", "unregister")
        assert _stop_after(B, 4, start=2100.0)[0] == 2
        assert ask_wake.idle_claims_due(1e12) == [(ask_id, B)]

    def test_fresh_answer_is_left_to_its_own_windows(self):
        ask_id = _answered_unclaimed(4)
        _idle_window(A)
        assert _stop_after(A, 3) == (0, "")
        assert not ask_wake.is_claimed(ask_id)

    def test_only_the_window_that_stopped_last_takes_it(self):
        ask_id = _answered_unclaimed(6)
        _idle_window(A)
        # 別の作業で、この窓より後にターンを終えた待機がいる
        ask_wake.register_waiter(_activity(), B, "gb", 5000.0)
        assert _stop_after(A, 3) == (0, "")
        assert not ask_wake.is_claimed(ask_id)

    def test_claim_goes_back_once_when_the_window_does_not_triage(self):
        ask_id = _answered_unclaimed(6)
        _idle_window(A)
        assert _stop_after(A, 3)[0] == 2
        # 10分たたないうちの次のStopでは戻さない
        assert _stop_after(A, 2, start=1100.0) == (0, "")
        assert ask_wake.is_claimed(ask_id)
        # 10分後も振り分けていなければ戻し、同じ窓はもう起きない
        assert _stop_after(A, 2, start=2000.0) == (0, "")
        assert not ask_wake.is_claimed(ask_id)
        _idle_window(B)
        assert _stop_after(B, 3, start=2100.0)[0] == 2
        # 戻すのは1回だけ
        assert _stop_after(B, 2, start=5000.0) == (0, "")
        assert ask_wake.is_claimed(ask_id)

    def test_triaged_answer_keeps_its_claim(self):
        ask_id = _answered_unclaimed(6)
        _idle_window(A)
        assert _stop_after(A, 3)[0] == 2
        ask_service.triage_ask(ask_id, "dismiss", dismiss_reason="対応済み")
        assert _stop_after(A, 2, start=2000.0) == (0, "")
        assert ask_wake.is_claimed(ask_id)
        assert ask_wake.idle_claims_due(1e12) == []

    def test_own_activity_answer_wakes_as_own_work(self):
        ask_id = _answered_unclaimed(6)
        conn = get_connection()
        try:
            act = conn.execute("SELECT activity_id FROM ask_blocks WHERE ask_id = ?", (ask_id,)).fetchone()[0]
        finally:
            conn.close()
        HookState(A).set_checked_in_activity(act)
        code, stderr = _stop_after(A, 3)
        assert code == 2 and f"#{ask_id}" in stderr
        assert ask_wake.is_claimed(ask_id)
        assert ask_wake.idle_claims_due(1e12) == []

    def test_window_that_already_knows_the_answer_does_not_block_others(self):
        ask_id = _answered_unclaimed(6)
        _idle_window(A)
        ask_wake.register_waiter(_activity(), B, "gb", 5000.0)
        HookState(B).mark_asks_delivered([ask_id])
        assert _stop_after(A, 3)[0] == 2

    def test_waits_longer_while_the_asking_window_is_alive(self):
        ask_id = _answered_unclaimed(6)
        session_ledger_service.register(
            "asker-bridge", id_kind="bridge", harness="claude_code", host="h", mode="interactive"
        )
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO ask_requesters (ask_id, requester_session_id) VALUES (?, 'asker-bridge')",
                (ask_id,),
            )
            conn.commit()
        finally:
            conn.close()
        _idle_window(A)
        assert _stop_after(A, 3) == (0, "")
        assert not ask_wake.is_claimed(ask_id)
