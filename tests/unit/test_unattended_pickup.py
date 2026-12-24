"""誰も片づけない回答と返事を記録役に渡す（unattended_pickup）のテスト。"""
import os
import time
from types import SimpleNamespace

import pytest

from hooks import ask_wake
from hooks.hook_state import HookState
from src.db import get_connection
from src.services import ask_service, discussion_log_service, unattended_pickup
from src.services.activity_service import add_activity
from src.services.topic_service import add_topic

LATER = unattended_pickup.DELAY_SECONDS + 60


@pytest.fixture(autouse=True)
def _state(temp_db, tmp_path, monkeypatch):
    monkeypatch.setattr(HookState, "BASE_DIR", tmp_path / "state")
    monkeypatch.setattr(unattended_pickup, "_claude_path", lambda: "/usr/bin/claude")
    # 仕組みを入れた後に保存された回答だけを拾うので、起点を先に作っておく
    ask_wake.pickup_since(time.time(), unattended_pickup.OWNER)
    marker = next((tmp_path / "state").glob("**/since_unattended_*"))
    os.utime(marker, (time.time() - 3600, time.time() - 3600))


def _answered_ask(question="どちらにする？") -> int:
    activity = add_activity(
        title="作業", description="d", tags=["domain:test"], check_in=False
    )
    assert "activity_id" in activity, activity
    activity = activity["activity_id"]
    ask_id = ask_service.add_ask(question, [activity], ["domain:test"])["id"]
    assert "error" not in ask_service.answer_ask(ask_id, "Aで")
    return ask_id


def _board_reply() -> int:
    topic = add_topic(title="掲示板", description="d", tags=["domain:test", "board"])["topic_id"]
    question = discussion_log_service.add_logs(
        [{"topic_id": topic, "content": "これどう？", "question_to": "なし"}]
    )["created"][0]["log_id"]
    reply = discussion_log_service.add_logs(
        [{"topic_id": topic, "content": "こうする", "reply_to": question}]
    )["created"][0]["log_id"]
    return reply


def _set_claim(kind, item_id, owner, age):
    assert ask_wake.claim(item_id, owner, kind)
    at = time.time() - age
    os.utime(ask_wake._claim_path(item_id, kind), (at, at))


def test_recent_answer_waits_for_windows():
    ask_id = _answered_ask()
    now = time.time()

    due, next_at = unattended_pickup._plan(now)

    assert due == []
    assert now < next_at <= now + unattended_pickup.DELAY_SECONDS
    assert not ask_wake.is_claimed(ask_id)


def test_answer_and_reply_left_alone_are_due():
    ask_id = _answered_ask()
    reply_id = _board_reply()

    due, _ = unattended_pickup._plan(time.time() + LATER)

    assert due == [("ask", ask_id), ("board", reply_id)]


def test_answer_from_before_the_feature_is_left():
    _answered_ask()
    marker = next(HookState.BASE_DIR.glob("**/since_unattended_*"))
    os.utime(marker, (time.time() + 60, time.time() + 60))

    assert unattended_pickup._plan(time.time() + LATER) == ([], None)


def test_fresh_claim_by_a_window_is_respected():
    ask_id = _answered_ask()
    reply_id = _board_reply()
    _set_claim("ask", ask_id, "window", age=-LATER)
    _set_claim("board", reply_id, "window", age=0)

    due, next_at = unattended_pickup._plan(time.time() + LATER)

    assert due == []
    assert next_at is not None


def test_reply_a_window_has_read_is_left():
    reply_id = _board_reply()
    ask_wake.mark_read(reply_id)

    assert unattended_pickup._plan(time.time() + LATER) == ([], None)


def test_stale_ask_claim_is_taken_over():
    ask_id = _answered_ask()
    _set_claim("ask", ask_id, "window", age=unattended_pickup.CLAIM_FRESH_SECONDS)

    due, _ = unattended_pickup._plan(time.time() + LATER)

    assert due == [("ask", ask_id)]
    assert unattended_pickup._take("ask", ask_id)
    assert ask_wake._claim_path(ask_id).read_text(encoding="utf-8") == unattended_pickup.OWNER


def test_each_item_is_handed_over_only_once():
    ask_id = _answered_ask()
    assert unattended_pickup._take("ask", ask_id)

    # 片づかずに終わると印を返し（窓が拾える）、記録役にはもう渡さない
    unattended_pickup._give_back([("ask", ask_id)], ok=True)

    assert not ask_wake.is_claimed(ask_id)
    assert unattended_pickup._plan(time.time() + LATER) == ([], None)
    assert not unattended_pickup._take("ask", ask_id)


def test_reply_with_nothing_to_record_stays_taken():
    reply_id = _board_reply()
    assert unattended_pickup._take("board", reply_id)

    unattended_pickup._give_back([("board", reply_id)], ok=True)
    assert ask_wake.is_claimed(reply_id, "board")

    unattended_pickup._give_back([("board", reply_id)], ok=False)
    assert not ask_wake.is_claimed(reply_id, "board")


def test_claim_left_by_a_dead_run_is_returned():
    ask_id = _answered_ask()
    assert unattended_pickup._take("ask", ask_id)

    unattended_pickup._plan(time.time() + unattended_pickup.RUN_TIMEOUT_SECONDS + 1)

    assert not ask_wake.is_claimed(ask_id)


def test_no_claude_means_nothing_happens(monkeypatch):
    ask_id = _answered_ask()
    monkeypatch.setattr(unattended_pickup, "_claude_path", lambda: None)
    monkeypatch.setattr(unattended_pickup, "DELAY_SECONDS", 0)

    unattended_pickup._evaluate()

    assert not ask_wake.is_claimed(ask_id)
    assert not unattended_pickup.busy()


def test_launch_passes_only_record_tools(monkeypatch):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(unattended_pickup.subprocess, "run", fake_run)

    assert unattended_pickup._launch([("ask", 7), ("board", 9)])

    argv, kwargs = calls[0]
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--setting-sources") + 1] == "project"
    allowed = argv[argv.index("--allowedTools") + 1].split(",")
    assert all(name.startswith("mcp__calm__") for name in allowed)
    assert "mcp__calm__add_decisions" in allowed and "mcp__calm__add_ask" not in allowed
    assert "CLAUDECODE" not in kwargs["env"]
    assert "7" in kwargs["input"] and "9" in kwargs["input"]


def test_notify_does_nothing_until_a_server_enables_it():
    unattended_pickup.notify()
    assert not unattended_pickup.busy()


def test_opt_out(monkeypatch):
    monkeypatch.setenv(unattended_pickup.ENABLE_ENV, "0")
    unattended_pickup.enable()
    assert not unattended_pickup._enabled
    assert not unattended_pickup.busy()


def test_enabled_server_hands_an_old_answer_to_claude(monkeypatch):
    ask_id = _answered_ask()
    launched = []
    monkeypatch.setattr(unattended_pickup, "DELAY_SECONDS", 0)
    monkeypatch.setattr(unattended_pickup, "_launch", lambda items: launched.append(items) or True)
    monkeypatch.setattr(unattended_pickup, "_enabled", False)

    unattended_pickup.enable()
    deadline = time.time() + 10
    while (not launched or unattended_pickup.busy()) and time.time() < deadline:
        time.sleep(0.02)
    monkeypatch.setattr(unattended_pickup, "_enabled", False)

    assert launched == [[("ask", ask_id)]]
    conn = get_connection()
    try:
        assert conn.execute("SELECT triage FROM asks WHERE id = ?", (ask_id,)).fetchone()[0] is None
    finally:
        conn.close()
    assert not ask_wake.is_claimed(ask_id)
