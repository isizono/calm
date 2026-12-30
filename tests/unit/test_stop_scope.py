"""止める知らせを、下の作業の窓と手伝い役まで届け、範囲・取り下げ・再開・返事を運ぶテスト

親の窓が作業「出荷」に入り、その下の作業「通知」を窓Cが進めている。人が親の窓で止めたときに
誰に何が見えるかを、書き換えの道具の前のhook・Stop相当の take・CALMの応答の先頭で見る。
"""
import contextlib
import io
import json
import os
import socket
from types import SimpleNamespace

import pytest

from hooks import stop_notice_hook
from hooks.hook_state import HookState
from src.db import get_connection
from src.middleware import warning_middleware
from src.services import (
    session_ledger_service,
    stop_notice_service,
    warning_service,
)
from src.services.activity_service import add_activity, update_activity
from src.services.goal_service import set_goal
from src.services.topic_service import add_topic

WORDS = "集計はそのままでいい。通知の所だけ止めて。文面を見直したい"
QUOTE = "通知の所だけ止めて"
SCOPE = "通知の送信まわりの書き換え"
RESUME = "文面が決まったから通知も再開して"


@pytest.fixture(autouse=True)
def _auto(disable_embedding, tmp_path, monkeypatch):
    monkeypatch.setenv("HOOK_STATE_DIR", str(tmp_path / "hook-state"))
    monkeypatch.setattr(HookState, "BASE_DIR", tmp_path / "hook-state")
    monkeypatch.delenv("CALM_STOP_NOTICE_MODE", raising=False)


def _sql(query: str, *params):
    with contextlib.closing(get_connection()) as conn:
        rows = [tuple(r) for r in conn.execute(query, params).fetchall()]
        conn.commit()
        return rows


def _window(sid: str, cli: str, activity: int | None, **cols) -> None:
    values = {"session_id": sid, "id_kind": "bridge", "cli_session_id": cli, "last_checkin_activity_id": activity, **cols}
    _sql(f"INSERT INTO sessions ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", *values.values())


@pytest.fixture
def family(temp_db):
    topic = add_topic(title="出荷", description="d", tags=["domain:test"])["topic_id"]
    parent = add_activity("出荷", "d", ["domain:test"], related=[{"type": "topic", "ids": [topic]}], check_in=False)["activity_id"]
    child = add_activity("通知", "d", ["domain:test"], check_in=False)["activity_id"]
    for a in (parent, child):
        update_activity(a, status="in_progress")
    set_goal(parent, {"new": {"handle": "ship", "statement": "s", "conditions": [
        {"statement": "c", "actor": "claude", "bound": {"type": "activity", "id": child}},
    ]}})
    _window("win-p", "cli-p", parent)
    session_ledger_service.record_human_prompt("cli-p", WORDS)
    return SimpleNamespace(parent=parent, child=child)


@pytest.fixture
def with_child(family):
    _window("win-c", "cli-c", family.child)
    return family


def _capture(activity: int, sid: str | None = "win-p", **kw):
    return stop_notice_service.capture(sid, activity, **{"status": None, "description": None, **kw})


def _hook(monkeypatch, cli: str, tool: str = "Edit", **extra) -> dict:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": cli, "tool_name": tool, **extra})))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    stop_notice_hook.main()
    return json.loads(out.getvalue()).get("hookSpecificOutput", {})


def _agent(monkeypatch, agent: str = "ag1", cli: str = "cli-p", **extra) -> dict:
    return _hook(monkeypatch, cli, agent_id=agent, agent_type="general-purpose", **extra)


def _head(sid: str, hooks: bool = True) -> str:
    result = SimpleNamespace(content=[], structured_content={})
    warning_middleware.deliver(sid, result, hooks=hooks)
    return result.structured_content.get("warnings_text", "")


def _later_words(words: str) -> None:
    session_ledger_service.record_human_prompt("cli-p", words)


# ---- 宛先 ----


def test_stop_on_the_parent_reaches_the_window_on_the_child_activity(with_child, monkeypatch):
    update_activity(with_child.parent, status="shelved")
    notice = _capture(with_child.parent, status="shelved")

    assert "作業「通知」の窓" in notice["note"]
    shown = _hook(monkeypatch, "cli-c")
    assert shown["permissionDecision"] == "deny"
    text = shown["permissionDecisionReason"]
    assert "作業「出荷」について言いました" in text and "「通知」は、その下の作業" in text
    assert "「棚上げ」" in text and f"「{WORDS}」" in text
    # 親の作業の窓（止めた本人）には出ない
    assert _hook(monkeypatch, "cli-p") == {}


def test_closing_a_finished_parent_does_not_stop_the_child(with_child):
    _later_words("確認した。これで大丈夫")
    assert _capture(with_child.parent, status="completed") is None
    assert _sql("SELECT COUNT(*) FROM warnings") == [(0,)]


def test_child_in_progress_without_a_window_is_told_to_the_stopping_window(family):
    notice = _capture(family.parent, status="shelved")
    assert "下の作業「通知」" in notice["note"] and "誰にも届けていません" in notice["note"]
    assert _sql("SELECT COUNT(*) FROM warnings") == [(0,)]


def test_pausing_own_work_with_nothing_below_stays_silent(family):
    update_activity(family.child, status="completed")
    assert _capture(family.parent, status="pending") is None


def test_window_closed_in_the_ledger_but_still_running_is_reached(family, monkeypatch, tmp_path):
    cli_dir = tmp_path / "cli-sessions"
    cli_dir.mkdir()
    monkeypatch.setenv("CALM_CLAUDE_SESSIONS_DIR", str(cli_dir))
    _window("win-c", "cli-c", family.child, cli_pid=os.getpid(), host=socket.gethostname(),
            ended_at="2026-01-01 00:00:00", ended_reason="ttl")
    assert "誰にも届けていません" in _capture(family.parent, status="shelved")["note"]

    (cli_dir / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid(), "name": "n", "sessionId": "cli-c"}))
    _later_words(WORDS + "。急いで")
    assert "decision_id" in _capture(family.parent, status="shelved")
    assert _hook(monkeypatch, "cli-c")["permissionDecision"] == "deny"


def test_window_whose_launcher_was_replaced_is_reached_and_can_reply(family, monkeypatch):
    _window("win-c", "cli-c", family.child, ended_at="2026-01-01 00:00:00", ended_reason="superseded")
    _window("win-c2", "cli-c", None)
    _capture(family.parent, status="shelved")

    assert _hook(monkeypatch, "cli-c")["permissionDecision"] == "deny"
    [(wid,)] = _sql("SELECT id FROM warnings WHERE role = 'partner'")
    with contextlib.closing(get_connection()) as conn:
        warning_service.reply(conn, wid, "conflict", "止めた", "win-c2")
        conn.commit()


def test_window_that_moved_to_another_activity_is_not_reached(family):
    other = add_activity("別の仕事", "d", ["domain:test"], check_in=False)["activity_id"]
    _window("win-c", "cli-c", family.child, ended_at="2026-01-01 00:00:00", ended_reason="superseded")
    _window("win-c2", "cli-c", other)
    assert "誰にも届けていません" in _capture(family.parent, status="shelved")["note"]


# ---- 手伝い役 ----


def test_own_subagent_is_stopped_once_without_using_the_windows_delivery(family, monkeypatch):
    assert _agent(monkeypatch) == {}
    notice = _capture(family.parent, status="shelved")
    assert "この窓の手伝い役" in notice["note"]

    shown = _agent(monkeypatch)
    assert shown["permissionDecision"] == "deny"
    assert WORDS in shown["permissionDecisionReason"] and "済んだ所とまだの所" in shown["permissionDecisionReason"]
    assert _agent(monkeypatch) == {}


def test_subagent_of_a_receiving_window_and_the_window_itself_are_both_stopped(with_child, monkeypatch):
    for agent in ("ag1", "ag2"):
        assert _agent(monkeypatch, agent, "cli-c") == {}
    _capture(with_child.parent, status="shelved")

    assert _agent(monkeypatch, "ag1", "cli-c")["permissionDecision"] == "deny"
    assert _sql("SELECT delivered_at FROM warnings WHERE role = 'partner'") == [(None,)]
    assert _hook(monkeypatch, "cli-c")["permissionDecision"] == "deny"
    # 親が先に読んでも、その前から動いている別の手伝い役には届く
    assert _agent(monkeypatch, "ag2", "cli-c")["permissionDecision"] == "deny"


def test_subagent_started_after_the_window_knew_is_not_stopped(family, monkeypatch):
    _agent(monkeypatch)
    _capture(family.parent, status="shelved")
    _sql("UPDATE warnings SET created_at = datetime('now', '-1 minute')")
    assert _agent(monkeypatch, "started-later") == {}


def test_finished_subagent_does_not_count_as_running(family, monkeypatch):
    update_activity(family.child, status="completed")
    _agent(monkeypatch)
    _agent(monkeypatch, hook_event_name="SubagentStop")
    assert _capture(family.parent, status="shelved") is None


def test_rest_of_the_subagents_response_is_also_denied(family, monkeypatch, tmp_path):
    parent = tmp_path / "cli-p.jsonl"
    parent.write_text("")
    own = tmp_path / "cli-p" / "subagents" / "agent-ag1.jsonl"
    own.parent.mkdir(parents=True)
    own.write_text("")
    _agent(monkeypatch)
    _capture(family.parent, status="shelved")
    calls = {"transcript_path": str(parent)}

    assert WORDS in _agent(monkeypatch, tool_use_id="t1", **calls)["permissionDecisionReason"]
    assert _agent(monkeypatch, tool_use_id="t2", **calls)["permissionDecisionReason"] == stop_notice_hook.SIBLING_DENY
    # 親の窓の呼び出しは巻き込まない
    assert _hook(monkeypatch, "cli-p", tool_use_id="t3", **calls) == {}
    own.write_text("".join(json.dumps(e) + "\n" for e in (
        {"type": "assistant", "message": {"id": "m1", "content": [{"type": "tool_use", "id": "t1"}]}},
        {"type": "assistant", "message": {"id": "m2", "content": [{"type": "tool_use", "id": "t4"}]}},
    )))
    assert _agent(monkeypatch, tool_use_id="t4", **calls) == {}


@pytest.mark.parametrize("end", ["narrow", "resume"])
def test_stopped_subagent_hears_that_the_stop_changed(family, monkeypatch, end):
    _agent(monkeypatch)
    _capture(family.parent, status="shelved")
    _agent(monkeypatch)
    if end == "narrow":
        _capture(family.parent, quote=QUOTE, scope=SCOPE)
    else:
        _later_words(RESUME)
        _capture(family.parent, status="in_progress")

    shown = _agent(monkeypatch)
    assert "permissionDecision" not in shown
    assert (SCOPE if end == "narrow" else "もう効いていません") in shown["additionalContext"]
    assert _agent(monkeypatch) == {}


# ---- 範囲 ----


def test_stopping_window_is_asked_for_the_scope_until_it_answers(with_child):
    _capture(with_child.parent, status="shelved")
    ask = _head("win-p")
    assert "stop_quote=" in ask and "stop_scope=" in ask and f"activity_id={with_child.parent}" in ask
    assert _head("win-p") == ask

    _capture(with_child.parent, quote=QUOTE, scope=SCOPE)
    assert _head("win-p") == ""


def test_scope_returned_before_delivery_replaces_the_full_words(with_child, monkeypatch):
    _capture(with_child.parent, status="shelved")
    _capture(with_child.parent, quote=QUOTE, scope=SCOPE)

    text = _hook(monkeypatch, "cli-c")["permissionDecisionReason"]
    assert f"「{QUOTE}」" in text and f"止める範囲: {SCOPE}" in text and "範囲の外は続ける" in text
    assert "集計はそのまま" not in text
    assert _hook(monkeypatch, "cli-c") == {}
    [(decision,)] = _sql("SELECT decision FROM decisions")
    assert SCOPE in decision


def test_scope_returned_after_delivery_reaches_the_stopped_window_without_denying(with_child, monkeypatch):
    _capture(with_child.parent, status="shelved")
    _hook(monkeypatch, "cli-c")
    _capture(with_child.parent, quote=QUOTE, scope=SCOPE)

    shown = _hook(monkeypatch, "cli-c")
    assert "permissionDecision" not in shown
    assert SCOPE in shown["additionalContext"] and "範囲の外は続けて" in shown["additionalContext"]
    assert _hook(monkeypatch, "cli-c") == {}


def test_one_call_can_stop_with_the_scope(with_child, monkeypatch):
    _capture(with_child.parent, description="通知は中断", quote=QUOTE, scope=SCOPE)
    assert SCOPE in _hook(monkeypatch, "cli-c")["permissionDecisionReason"]
    assert _head("win-p") == ""


def test_quote_must_be_the_humans_own_words(with_child):
    _capture(with_child.parent, status="shelved")

    def check(quote, scope, hookless=False):
        return stop_notice_service.check_scope("win-p", with_child.parent, quote, scope, hookless=hookless)

    assert "控えに無い" in check("通知を全部消して", SCOPE)
    assert check("通知の所だけ\n止めて", SCOPE) is None
    assert "両方渡す" in check("", SCOPE)
    assert check("", stop_notice_service.SCOPE_WITHDRAW) is None
    # 範囲を返す前に人が次の話をしても、止めたときの発言と照らす
    _later_words("ところで明日の予定は？")
    assert check(QUOTE, SCOPE) is None


def test_withdrawn_stop_disappears_and_the_stopped_window_may_go_on(with_child, monkeypatch):
    _capture(with_child.parent, status="shelved")
    _hook(monkeypatch, "cli-c")
    _capture(with_child.parent, scope=stop_notice_service.SCOPE_WITHDRAW)

    assert "取り下げました" in _hook(monkeypatch, "cli-c")["additionalContext"]
    assert _sql("SELECT retracted_at IS NOT NULL FROM decisions") == [(1,)]
    assert _head("win-p") == ""


def test_withdrawn_before_delivery_never_shows(with_child, monkeypatch):
    _capture(with_child.parent, status="shelved")
    _capture(with_child.parent, scope=stop_notice_service.SCOPE_WITHDRAW)
    assert _hook(monkeypatch, "cli-c") == {}


# ---- 返事と再開 ----


def test_reply_travels_back_to_the_stopping_window_once(with_child, monkeypatch):
    _capture(with_child.parent, status="shelved", quote=QUOTE, scope=SCOPE)
    _hook(monkeypatch, "cli-c")
    [(wid,)] = _sql("SELECT id FROM warnings WHERE role = 'partner'")
    with contextlib.closing(get_connection()) as conn:
        warning_service.reply(conn, wid, "conflict", "済んだ所: 件名／まだの所: 本文", "win-c")
        conn.commit()

    text = _head("win-p")
    assert "作業「通知」の窓から: 済んだ所: 件名／まだの所: 本文" in text
    assert _head("win-p") == "" and stop_notice_hook.take("cli-p") is None

    with contextlib.closing(get_connection()) as conn:
        warning_service.reply(conn, wid, "conflict", "全部済んだ", "win-c")
        conn.commit()
    assert "作業「通知」の窓から: 全部済んだ" in _head("win-p")


def test_resume_in_a_later_turn_reaches_the_stopped_window(with_child, monkeypatch):
    _capture(with_child.parent, status="shelved")
    _hook(monkeypatch, "cli-c")
    _later_words(RESUME)
    notice = _capture(with_child.parent, status="in_progress")
    assert "再開" in notice["note"]

    assert RESUME in stop_notice_hook.take("cli-c")
    assert stop_notice_hook.take("cli-c") is None
    # もう返事は求めず、返さなかったとも数えない
    with contextlib.closing(get_connection()) as conn:
        assert warning_service.pending_for_session(conn, "win-c") == []
        assert warning_service.count_unanswered(conn, ["win-c"], with_child.child) == 0


def test_setting_in_progress_in_the_same_turn_is_not_a_resume(with_child, monkeypatch):
    _capture(with_child.parent, status="shelved")
    _capture(with_child.parent, status="in_progress")
    assert _hook(monkeypatch, "cli-c")["permissionDecision"] == "deny"


def test_check_in_after_the_human_resumes_reaches_the_stopped_window(with_child, monkeypatch):
    from src import main

    monkeypatch.setattr(main, "get_caller_session_id", lambda: "win-p")
    monkeypatch.setattr(main, "get_bridge_session_id", lambda: "win-p")
    main.update_activity(with_child.parent, status="pending")
    _hook(monkeypatch, "cli-c")
    # 止めたのと同じ発話のターンで入り直しても、再開ではない
    assert "stop_notice" not in main.check_in(with_child.parent)
    main.update_activity(with_child.parent, status="pending")
    _later_words(RESUME)
    assert "再開" in main.check_in(with_child.parent)["stop_notice"]
    assert RESUME in stop_notice_hook.take("cli-c")


def test_in_progress_on_an_activity_that_never_paused_is_not_a_resume(with_child, monkeypatch):
    """一部だけ止めた作業は進行中のまま。別の話のターンで進行中と書いても、止めた所は再開しない。"""
    _capture(with_child.parent, description="通知は中断", quote=QUOTE, scope=SCOPE)
    _hook(monkeypatch, "cli-c")
    _later_words("集計の列を1つ足して")
    note = _capture(with_child.parent, status="in_progress", prev_status="in_progress")["note"]
    assert 'stop_scope="再開"' in note
    assert stop_notice_hook.take("cli-c") is None


def test_rewriting_an_already_paused_activity_is_not_a_new_stop(with_child):
    _later_words("資料の題を直しておいて")
    assert _capture(with_child.parent, status="pending", description="d2", prev_status="pending") is None
    assert _sql("SELECT COUNT(*) FROM warnings") == [(0,)]


# ---- 止める語が当たっただけのとき・範囲が広がったとき・見えなくなっただけのとき ----


def test_stop_word_with_only_a_description_edit_does_not_stop_children_or_subagents(with_child, monkeypatch):
    _agent(monkeypatch)
    _later_words("表はやめて箇条書きにして")
    note = _capture(with_child.parent, description="箇条書き")["note"]
    assert "届けていません" in note and "stop_quote=" in note
    assert _agent(monkeypatch) == {} and _hook(monkeypatch, "cli-c") == {}
    assert _sql("SELECT COUNT(*) FROM decisions") == [(0,)]


def test_description_edit_stops_the_same_activity_first_and_the_rest_when_the_scope_returns(with_child, monkeypatch):
    _window("win-q", "cli-q", with_child.parent)
    _agent(monkeypatch)
    assert "範囲が返るまで届けません" in _capture(with_child.parent, description="中断")["note"]
    assert _hook(monkeypatch, "cli-q")["permissionDecision"] == "deny"
    assert _agent(monkeypatch) == {} and _hook(monkeypatch, "cli-c") == {}

    assert "作業「通知」の窓にも届けます" in _capture(with_child.parent, quote=QUOTE, scope=SCOPE)["note"]
    assert SCOPE in _hook(monkeypatch, "cli-c")["permissionDecisionReason"]
    assert SCOPE in _agent(monkeypatch)["permissionDecisionReason"]


def test_closing_finished_work_with_another_window_does_not_stop_own_subagents(family, monkeypatch):
    _window("win-q", "cli-q", family.parent)
    _agent(monkeypatch)
    _later_words("確認した。これで大丈夫")
    _capture(family.parent, status="completed")
    assert _agent(monkeypatch) == {}
    assert _hook(monkeypatch, "cli-q")["permissionDecision"] == "deny"


@pytest.mark.parametrize("wider", [stop_notice_service.SCOPE_ALL, "通知と集計の書き換え"])
def test_changed_scope_is_denied_again_for_the_window_and_the_subagent(with_child, monkeypatch, wider):
    _agent(monkeypatch, "ag1", "cli-c")
    _capture(with_child.parent, status="shelved", quote=QUOTE, scope=SCOPE)
    _agent(monkeypatch, "ag1", "cli-c")
    _hook(monkeypatch, "cli-c")
    _capture(with_child.parent, quote=QUOTE, scope=wider)

    # hookのある窓には、CALMの応答では見せずhookに残す
    assert _head("win-c") == ""
    for shown in (_hook(monkeypatch, "cli-c"), _agent(monkeypatch, "ag1", "cli-c")):
        assert shown["permissionDecision"] == "deny"
        assert wider in shown["permissionDecisionReason"]
        assert ("範囲の外は続けて" in shown["permissionDecisionReason"]) == (wider != stop_notice_service.SCOPE_ALL)
    assert _hook(monkeypatch, "cli-c") == {} and _agent(monkeypatch, "ag1", "cli-c") == {}


def test_answering_all_tells_the_subagent_nothing_new(family, monkeypatch):
    _agent(monkeypatch)
    _capture(family.parent, status="shelved")
    _agent(monkeypatch)
    _capture(family.parent, quote=QUOTE, scope=stop_notice_service.SCOPE_ALL)
    assert _agent(monkeypatch) == {}


def test_short_quote_of_a_new_stop_does_not_rewrite_an_older_one(with_child, monkeypatch):
    _capture(with_child.parent, status="shelved", quote=QUOTE, scope=SCOPE)
    _hook(monkeypatch, "cli-c")
    _later_words("やっぱり全部止めて")
    _capture(with_child.parent, quote="止めて", scope=stop_notice_service.SCOPE_ALL)
    assert "やっぱり" not in _sql("SELECT decision FROM decisions ORDER BY id")[0][0]
    assert _hook(monkeypatch, "cli-c")["permissionDecision"] == "deny"


def test_stop_corrected_after_a_withdrawal_in_the_same_turn_is_delivered(with_child, monkeypatch):
    _capture(with_child.parent, status="shelved")
    _capture(with_child.parent, scope=stop_notice_service.SCOPE_WITHDRAW)
    _capture(with_child.parent, quote=QUOTE, scope=SCOPE)
    assert SCOPE in _hook(monkeypatch, "cli-c")["permissionDecisionReason"]


def test_subagent_is_not_told_to_go_on_when_its_window_moves_to_another_activity(family, monkeypatch):
    other = add_activity("別の仕事", "d", ["domain:test"], check_in=False)["activity_id"]
    _agent(monkeypatch)
    _capture(family.parent, status="shelved")
    _agent(monkeypatch)
    _sql("UPDATE sessions SET last_checkin_activity_id = ? WHERE session_id = 'win-p'", other)
    assert _agent(monkeypatch) == {}
    # 戻っても同じ指示をもう一度は出さず、再開は届く
    _sql("UPDATE sessions SET last_checkin_activity_id = ? WHERE session_id = 'win-p'", family.parent)
    assert _agent(monkeypatch) == {}
    _later_words(RESUME)
    _capture(family.parent, status="in_progress")
    assert "もう効いていません" in _agent(monkeypatch)["additionalContext"]


def test_window_in_the_child_that_stops_the_parent_stops_its_own_subagents(family, monkeypatch):
    _sql("UPDATE sessions SET last_checkin_activity_id = ? WHERE session_id = 'win-p'", family.child)
    # 止めた窓自身が下の作業を進めているので、窓が見つからないとは言わない
    assert _capture(family.parent, status="shelved") is None
    _agent(monkeypatch)
    _later_words(WORDS + "。急いで")
    assert "この窓の手伝い役" in _capture(family.parent, status="shelved")["note"]
    assert _agent(monkeypatch)["permissionDecision"] == "deny"


def test_subagent_that_has_not_used_a_tool_yet_is_stopped(family, monkeypatch):
    _agent(monkeypatch, hook_event_name="SubagentStart")
    assert "この窓の手伝い役" in _capture(family.parent, status="shelved")["note"]
    assert _agent(monkeypatch)["permissionDecision"] == "deny"


def test_compaction_of_the_window_does_not_make_running_subagents_look_new(family, monkeypatch):
    _agent(monkeypatch)
    _capture(family.parent, status="shelved")
    before = HookState("cli-p").for_agent("ag1").get_agent_seen()
    HookState.clear_for_source("cli-p", "compact")
    assert HookState("cli-p").for_agent("ag1").get_agent_seen() == before
    HookState.clear_for_source("cli-p", "startup")
    assert HookState("cli-p").for_agent("ag1").get_agent_seen() is None


def test_scope_is_no_longer_asked_once_the_notice_is_too_old_to_narrow(with_child):
    _capture(with_child.parent, status="shelved")
    _sql("UPDATE warnings SET created_at = datetime('now', '-8 days')")
    assert _head("win-p") == ""


# ---- 発言の控えが無い窓（リモート接続） ----


@pytest.mark.parametrize("sid", ["remote-1", None])
def test_remote_stop_waits_for_the_quote_and_is_marked_as_relayed(with_child, sid):
    asked = _capture(with_child.child, sid, status="shelved", hookless=True)
    assert "まだ何も届けていません" in asked["note"] and "stop_quote=" in asked["note"]
    assert _sql("SELECT COUNT(*) FROM warnings") == [(0,)]

    assert stop_notice_service.check_scope(sid, with_child.child, QUOTE, SCOPE, hookless=True) is None
    _capture(with_child.child, sid, quote=QUOTE, scope=SCOPE, hookless=True)
    text = stop_notice_hook.take("cli-c")
    assert "遠隔の窓が伝えた人の言葉" in text and f"「{QUOTE}」" in text and SCOPE in text
    assert "遠隔の窓が伝えた人の言葉" in _sql("SELECT decision FROM decisions")[0][0]

    hint = _capture(with_child.child, sid, status="in_progress", hookless=True)
    assert 'stop_scope="再開"' in hint["note"]
    _capture(with_child.child, sid, quote=RESUME, scope=stop_notice_service.SCOPE_RESUME, hookless=True)
    assert RESUME in stop_notice_hook.take("cli-c")


def test_local_turn_without_human_words_neither_stops_nor_asks(with_child):
    session_ledger_service.clear_human_prompt("cli-p")
    assert _capture(with_child.child, status="shelved") is None
    assert "控えに無い" in stop_notice_service.check_scope("win-p", with_child.child, QUOTE, SCOPE, hookless=False)


def test_window_without_hooks_gets_the_stop_and_its_followups_on_responses(with_child):
    _capture(with_child.parent, status="shelved")
    assert WORDS in _head("win-c", hooks=False)
    _capture(with_child.parent, quote=QUOTE, scope=SCOPE)
    assert "範囲の外は続けて" in _head("win-c", hooks=False)


# ---- 道具の入口 ----


def test_tool_returns_only_the_notice_and_leaves_the_activity_alone(with_child, monkeypatch):
    from src import main

    monkeypatch.setattr(main, "get_caller_session_id", lambda: "win-p")
    monkeypatch.setattr(main, "get_bridge_session_id", lambda: "win-p")
    stopped = main.update_activity(with_child.parent, status="shelved")
    assert "stop_quote=" in stopped["stop_notice"]
    before = _sql("SELECT * FROM activities WHERE id = ?", with_child.parent)

    bad = main.update_activity(with_child.parent, stop_quote="言っていない言葉", stop_scope=SCOPE)
    assert bad["error"]["code"] == "VALIDATION_ERROR"
    ok = main.update_activity(with_child.parent, stop_quote=QUOTE, stop_scope=SCOPE)
    assert SCOPE in ok["stop_notice"]
    assert _sql("SELECT * FROM activities WHERE id = ?", with_child.parent) == before
