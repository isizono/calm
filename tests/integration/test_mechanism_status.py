"""仕組みの状態（get_mechanism_status）と、手入れの1行の知らせのテスト。道具の呼び出しで見る。"""
import asyncio
import contextlib

import pytest
from fastmcp import Client

from src.db import get_connection
from src.infra import session_identity
from src.main import mcp
from src.middleware import warning_middleware
from src.middleware.mechanism_notice_middleware import NOTICE_KEY
from src.services import feedback_service, skill_card_service
from src.services.activity_service import add_activity
from src.services.discussion_log_service import add_logs
from src.services.topic_service import add_topic

pytestmark = pytest.mark.usefixtures("lessons_without_examples")

BRIDGE = "bridge-1"
CLI = "cli-1"


@pytest.fixture(autouse=True)
def _db(temp_db, disable_embedding, monkeypatch):
    for name in ("CALM_TELEMETRY", "CALM_BETA"):
        monkeypatch.delenv(name, raising=False)
    _connect(monkeypatch, {session_identity.BRIDGE_SESSION_HEADER: BRIDGE})
    _session()


def _connect(monkeypatch, headers: dict[str, str]) -> None:
    monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)
    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers", lambda **_: headers)


@pytest.fixture
def hookless(monkeypatch):
    _connect(monkeypatch, {"mcp-session-id": "connection-1"})


def _run(sql: str, *params) -> None:
    with contextlib.closing(get_connection()) as conn:
        conn.execute(sql, params)
        conn.commit()


def _session(bridge: str = BRIDGE, cli: str = CLI, mode: str = "interactive", harness: str = "claude_code",
             human: bool = True) -> None:
    _run(
        "INSERT OR REPLACE INTO sessions (session_id, id_kind, harness, cli_session_id, mode, last_tool_call_at, "
        "last_human_prompt_at) VALUES (?, 'bridge', ?, ?, ?, CURRENT_TIMESTAMP, CASE WHEN ? THEN CURRENT_TIMESTAMP END)",
        bridge, harness, cli, mode, human,
    )


def _hook_ran(days_ago: int = 0) -> None:
    _run(
        "INSERT OR REPLACE INTO feedback_output_cursor (session_id, updated_at) VALUES (?, datetime('now', ?))",
        CLI, f"-{days_ago} days",
    )


def _lesson(name: str = "no-force-push", delivered: int = 0, overridden: int = 0) -> None:
    result = feedback_service.write_feedback_entry(
        name=name, action="create", body="強制pushしない", strength="block", timing="pre_tool",
        condition={"tool": "Bash", "all": []},
    )
    assert result["ok"], result
    _run("UPDATE feedback_entries SET delivered_count = ?, overridden_count = ? WHERE name = ?", delivered, overridden, name)


def _card() -> None:
    result = skill_card_service.write_skill_card(
        action="create", name="release", title="リリースする", body="手順", summary="リリースの手順", kind="skill",
        triggers={"keywords": ["リリース"]}, origin="ai", tags=["domain:test"],
    )
    assert result["ok"], result


def _call(tool: str, **arguments) -> dict:
    async def run():
        async with Client(mcp) as client:
            return (await client.call_tool(tool, arguments, raise_on_error=False)).structured_content

    return asyncio.run(run())


def _status(name: str) -> dict:
    (entry,) = _call("get_mechanism_status", name=name)["mechanisms"]
    return entry


# ---- 0件の訳 ----


def test_every_mechanism_says_why_it_has_no_count():
    result = _call("get_mechanism_status")
    assert result["connection"]["kind"] == "claude_code"
    entries = {m["name"]: m for m in result["mechanisms"]}
    assert {m["zero_reason"] for m in entries.values()} <= {
        "switched_off", "not_reachable", "no_occasion", "not_counted", "unexplained"
    }
    assert entries["asks"]["zero_reason"] == "no_occasion"
    assert entries["close-answers"]["zero_reason"] == "not_reachable"
    assert entries["absent-ask"]["zero_reason"] == "switched_off"
    assert entries["preblock"]["zero_reason"] == "not_counted"
    assert result["upkeep"] == []


def test_lesson_switched_off():
    _lesson()
    _run("UPDATE feedback_switch SET mode = 'off'")
    entry = _status("lessons")
    assert (entry["enabled"], entry["zero_reason"]) == (False, "switched_off")


def test_lesson_does_not_reach_a_connection_without_hooks(hookless):
    _lesson()
    entry = _status("lessons")
    assert (entry["reaches_this_connection"], entry["zero_reason"]) == (False, "not_reachable")
    assert _status("asks")["reaches_this_connection"] is True


def test_lesson_does_not_reach_a_remote_server(monkeypatch):
    monkeypatch.setattr(warning_middleware, "HOOKS_CARRY_STOPS", False)
    assert _call("get_mechanism_status", name="lessons")["connection"]["kind"] == "remote"
    assert _status("lessons")["zero_reason"] == "not_reachable"


def test_tool_failure_lesson_reaches_codex():
    _session(harness="codex")
    _hook_ran()
    result = feedback_service.write_feedback_entry(
        name="old-flag", action="create", body="旧フラグは無い", strength="notify", timing="tool_fail",
        condition={"tool": "Bash", "all": []},
    )
    assert result["ok"], result
    result = _call("get_mechanism_status", name="lessons")
    assert result["connection"]["kind"] == "codex"
    assert result["lessons"][0]["zero_reason"] == "no_occasion"
    assert not any("Codex" in name for name in result["mechanisms"][0]["not_counted_on"])


def test_silent_hook_is_told_apart_from_no_occasion():
    _lesson()
    assert _status("lessons")["zero_reason"] == "unexplained"
    _hook_ran()
    assert _status("lessons")["zero_reason"] == "no_occasion"


def test_long_work_after_the_last_prompt_is_not_a_silent_hook():
    _lesson()
    _hook_ran(days_ago=8)
    _run("UPDATE sessions SET last_human_prompt_at = datetime('now', '-8 days')")
    assert _upkeep() == []
    _run("UPDATE sessions SET last_human_prompt_at = NULL")
    assert len(_upkeep()) == 1


def test_new_card_is_not_reported_as_broken_before_the_next_prompt(monkeypatch):
    monkeypatch.setenv("CALM_BETA", "skill-cards")
    _hook_ran()
    _run("UPDATE sessions SET last_human_prompt_at = datetime('now', '-1 hour')")
    _card()
    assert _status("skill-cards")["zero_reason"] == "no_occasion"
    _run("UPDATE skill_cards SET created_at = datetime('now', '-2 hours')")
    assert _status("skill-cards")["zero_reason"] == "unexplained"


@pytest.mark.parametrize(
    ("human_voice", "tool_days_ago", "reason"),
    [(1, 0, "unexplained"), (0, 0, "no_occasion"), (1, 4, "no_occasion")],
)
def test_warning_is_unexplained_only_when_it_was_due(activity, human_voice, tool_days_ago, reason):
    _run("INSERT INTO decisions (title, decision, reason) VALUES ('決定', '決めた', 'わけ')")
    _run(
        "INSERT INTO warnings (decision_id, role, activity_id, human_voice, created_at) "
        "VALUES ((SELECT MAX(id) FROM decisions), 'partner', ?, ?, datetime('now', '-3 days'))", activity, human_voice,
    )
    _opened(activity, days_ago=5, last_tool_days_ago=tool_days_ago)
    assert _status("warnings")["zero_reason"] == reason


def test_totals_from_before_the_delivery_record_are_not_reported_as_zero():
    _lesson(delivered=5)
    _hook_ran()
    entry = _status("lessons")
    assert (entry["zero_reason"], entry["delivered"]["total"]) == ("not_counted", 5)


def _opened(activity_id: int, days_ago: int, last_tool_days_ago: int = 0) -> None:
    _run(
        "UPDATE sessions SET last_checkin_activity_id = ?, last_checkin_at = datetime('now', ?), "
        "last_tool_call_at = datetime('now', ?)", activity_id, f"-{days_ago} days", f"-{last_tool_days_ago} days",
    )


def test_answer_is_unexplained_only_after_someone_opened_the_work_and_left_it(activity):
    _run(
        "INSERT INTO asks (question, fingerprint, status, answer_body, answered_at) "
        "VALUES ('どちらにする?', 'f', 'answered', 'A', datetime('now', '-3 days'))"
    )
    _run("INSERT INTO ask_blocks (ask_id, activity_id) VALUES (1, ?)", activity)
    _opened(activity, days_ago=5)
    assert _status("answer-handover")["zero_reason"] == "no_occasion"
    _opened(activity, days_ago=2)
    assert _status("answer-handover")["zero_reason"] == "unexplained"
    _run("UPDATE asks SET triage = 'dismiss', triaged_at = CURRENT_TIMESTAMP, status = 'dismissed'")
    entry = _status("answer-handover")
    assert "zero_reason" not in entry
    assert entry["delivered"]["recent"] == 1


# ---- 数 ----


def test_usage_is_counted_only_when_telemetry_is_on(monkeypatch):
    _run("INSERT INTO search_telemetry (query, parameters, result_count, caller_session_id) VALUES ('q', '{}', 1, ?)", BRIDGE)
    off = _status("search")
    assert (off["counting"], off["zero_reason"]) == (False, "not_counted")
    assert "delivered" not in off
    monkeypatch.setenv("CALM_TELEMETRY", "true")
    on = _status("search")
    assert on["delivered"] == {"recent": 1, "total": 1, "recent_by": {"human": 1, "automatic": 0, "unknown": 0}}


def test_lesson_counts_have_no_history_but_tell_kind_of_window_and_outcome():
    _hook_ran()
    _lesson(delivered=30)
    _run(
        "UPDATE feedback_entries SET last_delivered_at = CURRENT_TIMESTAMP, delivered_human = 5, delivered_automatic = 3, "
        "reviewed_delivered = 20, outcome_stopped = 1, outcome_fixed = 2, outcome_unchanged = 1"
    )
    result = _call("get_mechanism_status", name="lessons")
    (entry,) = result["mechanisms"]
    assert "zero_reason" not in entry
    assert entry["delivered"] == {"recent": None, "total": 30}
    assert entry["total_by"] == {"human": 5, "automatic": 3, "unknown": 22}
    assert entry["outcomes"] == {"stopped": 1, "fixed": 2, "unchanged": 1, "unknown": 6}
    assert (entry["used"]["total"], entry["since_review"], entry["enough_data"]) == (3, 10, False)
    assert result["lessons"][0]["outcomes"] == entry["outcomes"]
    _run("UPDATE feedback_entries SET last_delivered_at = datetime('now', '-40 days')")
    (entry,) = _call("get_mechanism_status", name="lessons")["mechanisms"]
    assert (entry["delivered"]["recent"], entry["zero_reason"]) == (0, "no_occasion")


def test_counts_are_split_by_who_was_in_the_window(monkeypatch):
    monkeypatch.setenv("CALM_TELEMETRY", "true")
    assert _status("search")["zero_reason"] == "not_counted"
    _session("bridge-2", "cli-2", mode="headless")
    _session("bridge-3", "cli-3", human=False)
    for caller in (BRIDGE, BRIDGE, f"{BRIDGE}:agent-1", "bridge-2", "bridge-3", "gone"):
        _run("INSERT INTO search_telemetry (query, parameters, result_count, caller_session_id) VALUES ('q', '{}', 1, ?)", caller)
    assert _status("search")["delivered"]["recent_by"] == {"human": 2, "automatic": 2, "unknown": 2}


def test_automatic_closes_are_counted_as_automatic():
    activity_id = add_activity(title="古い作業", description="d", tags=["domain:test", "intent:discuss"], check_in=False)["activity_id"]
    _run("UPDATE activities SET status = 'completed', closed_at = CURRENT_TIMESTAMP, closed_by = 'auto' WHERE id = ?", activity_id)
    assert _status("auto-close")["delivered"]["recent_by"] == {"human": 0, "automatic": 1, "unknown": 0}


def test_bad_arguments():
    assert _call("get_mechanism_status", name="nope")["error"]["code"] == "NOT_FOUND"
    assert _call("get_mechanism_status", days=0)["error"]["code"] == "VALIDATION_ERROR"


# ---- 手入れする物 ----


def _upkeep() -> list[str]:
    return [u["what"] for u in _call("get_mechanism_status")["upkeep"]]


def test_lesson_pushed_through_most_of_the_time_needs_upkeep_until_reviewed():
    _hook_ran()
    _lesson(delivered=70, overridden=61)
    (what,) = _upkeep()
    assert "no-force-push" in what and "70回" in what and "61回" in what
    assert feedback_service.add_feedback_note("no-force-push", "note", "場面を絞った")["ok"]
    assert _upkeep() == []


def test_few_or_zero_deliveries_never_ask_for_upkeep():
    _hook_ran()
    _lesson(delivered=19, overridden=19)
    _lesson("never-delivered")
    assert _upkeep() == []


def test_repeated_stumble_needs_upkeep_after_a_day():
    _hook_ran()
    _lesson()
    assert feedback_service.add_feedback_note("no-force-push", "stumble", "またやった")["ok"]
    assert _upkeep() == []
    _run(
        "INSERT INTO feedback_notes (entry_id, kind, body, created_at) "
        "VALUES (1, 'stumble', '前にもやった', datetime('now', '-2 days'))"
    )
    assert len(_upkeep()) == 1
    assert feedback_service.add_feedback_note("no-force-push", "note", "直した")["ok"]
    assert feedback_service.add_feedback_note("no-force-push", "stumble", "直した後にまた")["ok"]
    assert _upkeep() == []


def test_hook_that_stopped_running_needs_upkeep():
    _hook_ran(days_ago=8)
    assert len(_upkeep()) == 1
    _hook_ran()
    assert _upkeep() == []


def test_card_never_opened_after_many_pointers_needs_upkeep(monkeypatch):
    monkeypatch.setenv("CALM_BETA", "skill-cards")
    _hook_ran()
    _card()
    _run("UPDATE skill_cards SET updated_at = datetime('now', '-2 days')")
    for i in range(20):
        _run("INSERT INTO skill_card_deliveries (session_id, card_id, prompt_seq, mode) VALUES (?, 1, ?, 'pointer')", CLI, i)
    assert len(_upkeep()) == 1
    _run("UPDATE skill_cards SET last_opened_at = CURRENT_TIMESTAMP")
    assert _upkeep() == []


# ---- 1行の知らせ ----


@pytest.fixture
def needs_upkeep():
    _hook_ran()
    _lesson(delivered=70, overridden=61)


@pytest.fixture
def activity() -> int:
    topic = add_topic(title="話題", description="説明", tags=["domain:test"])["topic_id"]
    return add_activity(
        title="書き出しを直す", description="d", tags=["domain:test", "intent:discuss"],
        related=[{"type": "topic", "ids": [topic]}], check_in=False,
    )["activity_id"]


def test_notice_comes_first_when_opening_work_and_only_once_a_week(needs_upkeep, activity):
    opened = _call("check_in", activity_id=activity)
    assert next(iter(opened)) == NOTICE_KEY
    assert "no-force-push" in opened[NOTICE_KEY]
    assert NOTICE_KEY not in _call("check_in", activity_id=activity)
    _run("UPDATE mechanism_notices SET shown_at = datetime('now', '-8 days')")
    assert NOTICE_KEY in _call("check_in", activity_id=activity)


def test_notice_is_not_shown_when_it_cannot_be_remembered(needs_upkeep, activity):
    _run(
        "CREATE TRIGGER no_notice BEFORE INSERT ON mechanism_notices BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )
    opened = _call("check_in", activity_id=activity)
    assert "error" not in opened
    assert NOTICE_KEY not in opened


def test_notice_moves_on_to_what_was_not_shown_yet(needs_upkeep, activity):
    _lesson("other-lesson", delivered=40, overridden=30)
    assert "no-force-push" in _call("check_in", activity_id=activity)[NOTICE_KEY]
    _run("UPDATE mechanism_notices SET shown_at = datetime('now', '-8 days')")
    assert "other-lesson" in _call("check_in", activity_id=activity)[NOTICE_KEY]


def test_notice_comes_with_new_records_from_others(needs_upkeep, activity):
    _run("INSERT INTO mechanism_notices (item) VALUES ('x')")
    _call("check_in", activity_id=activity)
    _run("DELETE FROM mechanism_notices")
    assert NOTICE_KEY not in _call("get_config")
    with contextlib.closing(get_connection()) as conn:
        topic = conn.execute("SELECT MAX(id) FROM discussion_topics").fetchone()[0]
    add_logs([{"title": "別の窓の記録", "content": "本文", "tags": ["domain:test"], "topic_id": topic}])
    result = _call("get_config")
    assert "delta" in result
    assert next(iter(result)) == NOTICE_KEY


def test_notice_reaches_a_connection_without_hooks(needs_upkeep, activity, hookless):
    assert NOTICE_KEY in _call("check_in", activity_id=activity)


def test_no_notice_when_nothing_needs_upkeep(activity):
    _hook_ran()
    assert NOTICE_KEY not in _call("check_in", activity_id=activity)


def test_no_notice_for_unattended_windows(needs_upkeep, activity):
    _session(mode="headless")
    assert NOTICE_KEY not in _call("check_in", activity_id=activity)
    _session()
    assert NOTICE_KEY not in _call("check_in", activity_id=activity, **{session_identity.AGENT_ID_ARG: "agent-1"})
    assert NOTICE_KEY in _call("check_in", activity_id=activity)
