"""警告の結末を分けるテスト: 外れ・用済み・返事不明・読まれた印なしを、本当に返さなかった分と別に数えること"""
import contextlib
import json
import time

import pytest
from fastmcp.tools import ToolResult

from src.db import get_connection
from src.middleware import warning_middleware
from src.services import session_ledger_service, signal_service, warning_service
from src.services.activity_service import add_activity
from src.services.decision_service import add_decisions
from src.services.goal_service import set_goal
from src.services.relation_service import add_relation, remove_relation
from src.services.retract_service import retract
from src.services.topic_service import add_topic


@pytest.fixture(autouse=True)
def _auto(disable_embedding, temp_db, monkeypatch, tmp_path):
    monkeypatch.setattr(warning_middleware, "HOOKS_CARRY_STOPS", True)
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)


def _sql(query: str, *params):
    with contextlib.closing(get_connection()) as conn:
        rows = [tuple(r) for r in conn.execute(query, params).fetchall()]
        conn.commit()
        return rows


def _activity(title: str) -> int:
    return add_activity(title, "d", ["domain:test"], check_in=False)["activity_id"]


def _session(name: str, activity: int, harness: str = "claude_code") -> None:
    _sql(
        "INSERT INTO sessions (session_id, id_kind, harness, cli_session_id, last_checkin_activity_id) "
        "VALUES (?, 'bridge', ?, ?, ?)",
        f"win-{name}", harness, f"cli-{name}", activity,
    )


@pytest.fixture
def line():
    """窓Aの作業と窓Bの作業がある線。"""
    root, a, b = _activity("統合"), _activity("priorityを足す"), _activity("summaryを作る")
    set_goal(root, {"new": {"handle": "line-o", "statement": "s", "conditions": [
        {"statement": "a", "actor": "claude", "bound": {"type": "activity", "id": a}},
        {"statement": "b", "actor": "claude", "bound": {"type": "activity", "id": b}},
    ]}})
    _sql("UPDATE activities SET status = 'completed' WHERE id = ?", root)
    _session("a", a)
    _session("b", b)
    topic = add_topic(title="todo", description="d", tags=["domain:test"])["topic_id"]
    return {"a": a, "b": b, "topic": topic}


def _decide(line, text="priority を足す", session: str | None = "win-a", supersedes=None, human=True) -> dict:
    item = {"topic_id": line["topic"], "decision": text, "reason": "r"}
    if human:
        item["ask"] = {"decided_by": "human", "question": "どうする？", "chosen": text}
    if supersedes:
        item["supersedes"] = supersedes
    result = add_decisions([item], caller_session_id=session)
    assert not result["errors"], result["errors"]
    return result["created"][0]


def _call(session: str, called_at: float | None = None) -> ToolResult:
    result = ToolResult(structured_content={"ok": True})
    warning_middleware.deliver(session, result, called_at=called_at)
    return result


def _partner(did: int, col: str):
    return _sql(f"SELECT {col} FROM warnings WHERE decision_id = ? AND role = 'partner'", did)[0][0]


def _writer(did: int, col: str):
    return _sql(f"SELECT {col} FROM warnings WHERE decision_id = ? AND role = 'writer'", did)[0][0]


def _reply(wid: int, verdict: str, session: str | None) -> dict:
    with contextlib.closing(get_connection()) as conn:
        out = warning_service.reply(conn, wid, verdict, "理由", session, 0 if verdict == "conflict" else None)
        conn.commit()
        return out


def _stats() -> dict:
    return signal_service.get_signals(include_stats=True)["stats"].get("warning_outcomes")


def _missed_signals(status: str = "new") -> list[dict]:
    return signal_service.get_signals(status=status, kind="custom:unanswered_warning")["signals"]


# --- 外れ ---


def test_off_target_is_counted_apart_from_compatible_and_from_misses(line):
    did = _decide(line)["decision_id"]
    text = _call("win-b").content[0].text
    _reply(_partner(did, "id"), "off_target", "win-b")

    assert "off_target" in text
    assert "pending_warnings" not in _call("win-b").structured_content
    stats = _stats()
    assert stats["by_window"]["claude_code"]["off_target"] == 1
    assert "missed" not in stats["by_window"]["claude_code"]
    assert stats["off_target_by_match"]["line"] == {"off_target": 1, "judged": 1, "rate": 1.0}
    # 書いた窓には、両立するとの違いが分かる言葉で見える
    assert "「当たっていない」" in _call("win-a").content[0].text


def test_off_target_reply_can_be_rewritten(line):
    did = _decide(line)["decision_id"]
    _reply(_partner(did, "id"), "off_target", "win-b")
    _reply(_partner(did, "id"), "conflict", "win-b")

    assert (_partner(did, "verdict"), _partner(did, "off_target")) == ("conflict", 0)


@pytest.mark.parametrize(("judged", "off", "limit"), [(9, 9, 3), (10, 5, 1), (10, 4, 3)])
def test_near_partners_are_narrowed_only_when_enough_of_them_were_off_target(line, monkeypatch, judged, off, limit):
    acts = [_activity(f"近い作業{i}") for i in range(4)]
    dids = [_decide(line, f"d{i}")["decision_id"] for i in range(judged)]
    for i, did in enumerate(dids):
        _sql(
            "UPDATE warnings SET match_kind = 'near', verdict = 'compatible', off_target = ?, replied_at = CURRENT_TIMESTAMP "
            "WHERE decision_id = ? AND role = 'partner'",
            int(i < off), did,
        )
    monkeypatch.setattr(
        "src.services.search_service.find_related_records",
        lambda *a, **k: [{"type": "activity", "id": i, "distance": 0.0} for i in acts],
    )

    with contextlib.closing(get_connection()) as conn:
        found = warning_service.find_partners(conn, dids[0], line["a"], [0.0])

    # 線の相手は絞らず、記録の近さだけの相手は近い順に残す
    assert found == {line["b"]: "line", **dict.fromkeys(acts[:limit], "near")}


# --- 用済み ---


@pytest.mark.parametrize("how", ["retract", "add_decisions", "add_relation"])
def test_missed_warning_of_a_gone_decision_becomes_obsolete(line, how):
    did = _decide(line)["decision_id"]
    _call("win-b")
    assert warning_service.count_unanswered_for_cli("cli-b", line["b"]) == 1
    assert len(_missed_signals()) == 1

    if how == "retract":
        retract("decision", [did])
    elif how == "add_decisions":
        _decide(line, "priority はやめる", supersedes=[did])
    else:
        other = _decide(line, "priority はやめる", human=False)["decision_id"]
        add_relation("decision", other, [{"type": "decision", "ids": [did]}], "supersedes")

    assert _partner(did, "obsolete_cause") == ("retracted" if how == "retract" else "superseded")
    assert _partner(did, "missed_cause") == "received_no_reply"  # 数えた記録は残す
    assert _missed_signals() == []
    assert _stats()["by_window"]["claude_code"].get("missed") is None
    assert _stats()["by_window"]["claude_code"]["obsolete"] >= 1


def test_superseded_decision_is_no_longer_asked_about(line):
    did = _decide(line)["decision_id"]
    new = _decide(line, "priority はやめる", supersedes=[did])["decision_id"]

    text = _call("win-b").content[0].text

    assert f"warning_id={_partner(new, 'id')}" in text
    assert f"warning_id={_partner(did, 'id')}" not in text


def test_obsolete_mark_is_undone_when_the_decision_comes_back(line):
    did = _decide(line)["decision_id"]
    _call("win-b")
    warning_service.count_unanswered_for_cli("cli-b", line["b"])
    new = _decide(line, "priority はやめる", supersedes=[did], human=False)["decision_id"]
    assert _partner(did, "obsolete_cause") == "superseded"

    retract("decision", [new])  # 置き換えた側が取り下げられた
    assert _partner(did, "obsolete_at") is None
    assert len(_missed_signals()) == 1

    retract("decision", [new], undo=True)
    assert _partner(did, "obsolete_cause") == "superseded"
    remove_relation("decision", new, [{"type": "decision", "ids": [did]}], "supersedes")
    assert _partner(did, "obsolete_at") is None


def test_answered_warning_stays_answered_when_the_decision_is_gone(line):
    did = _decide(line)["decision_id"]
    _reply(_partner(did, "id"), "conflict", "win-b")
    retract("decision", [did])

    assert _partner(did, "obsolete_at") is None
    assert _stats()["by_window"]["claude_code"]["replied"] == 1


# --- 返事不明 ---


def test_decision_without_window_identity_starts_unknown_and_asks_in_the_same_response(line):
    # 相手を見つける線が無い呼び出しなので、前の決定を置き換えて相手を見つける
    first = _decide(line)["decision_id"]
    add_relation("activity", line["b"], [{"type": "topic", "ids": [line["topic"]]}])
    created = _decide(line, "priority はやめる", session=None, supersedes=[first], human=False)
    did = created["decision_id"]

    assert _writer(did, "missed_cause") == "unknown_no_identity"
    assert _writer(did, "window_kind") == "unidentified"
    note = created["conflict_check"]["note"]
    assert f"warning_id={_writer(did, 'id')}" in note and "summaryを作る" in note
    assert _missed_signals() == []
    assert _stats()["by_window"]["unidentified"] == {"unknown": 1}

    _reply(_writer(did, "id"), "compatible", None)
    assert _stats()["by_window"]["unidentified"] == {"replied": 1, "miss_rate": 0.0}


def test_window_missing_from_the_ledger_becomes_unknown_only_after_a_while(line):
    did = _decide(line)["decision_id"]
    _sql("UPDATE warnings SET session_id = 'connector' WHERE decision_id = ? AND role = 'writer'", did)
    _call("connector")
    _stats()
    assert _writer(did, "missed_cause") is None

    _sql("UPDATE warnings SET last_shown_at = datetime('now', '-25 hours') WHERE decision_id = ?", did)
    _call("connector")  # 使い続けている窓は、見せた時刻が進むので待つ
    _stats()
    assert _writer(did, "missed_cause") is None

    _sql("UPDATE warnings SET last_shown_at = datetime('now', '-25 hours') WHERE decision_id = ?", did)
    assert _stats()["by_window"]["unlisted"] == {"unknown": 1}
    assert _writer(did, "missed_cause") == "unknown_unlisted"
    assert _missed_signals() == []


@pytest.mark.parametrize(("harness", "reason", "cause"), [
    ("codex", "ttl", "unknown_codex_closed"),
    ("codex", "unregister", "window_closed"),
    ("claude_code", "ttl", "window_closed"),
])
def test_only_codex_window_closed_by_the_ledger_is_unknown(line, harness, reason, cause):
    _sql("UPDATE sessions SET harness = ? WHERE session_id = 'win-b'", harness)
    did = _decide(line)["decision_id"]

    session_ledger_service.mark_ended("win-b", reason)

    assert _partner(did, "missed_cause") == cause
    assert len(_missed_signals()) == (0 if cause.startswith("unknown") else 1)


def test_unknown_codex_window_that_comes_back_and_ends_its_turn_is_counted(line):
    _sql("UPDATE sessions SET harness = 'codex' WHERE session_id = 'win-b'")
    did = _decide(line)["decision_id"]
    _call("win-b")
    session_ledger_service.mark_ended("win-b", "ttl")

    assert warning_service.count_unanswered_for_cli("cli-b", line["b"]) == 1
    assert _partner(did, "missed_cause") == "received_no_reply"
    assert _missed_signals()[0]["context"]["window_kind"] == "codex"


# --- 届いた後の動き ---


def test_window_that_died_right_after_delivery_is_told_from_one_that_read_and_left(line):
    did = _decide(line)["decision_id"]
    _call("win-b")
    _call("win-b", called_at=time.time() - 60)  # 警告が届く前に始めた、並んだ呼び出し
    assert _partner(did, "read_at") is None
    session_ledger_service.mark_ended("win-b", "ttl")

    assert _partner(did, "missed_cause") == "no_read_mark"
    assert _missed_signals()[0]["context"]["fault"] == "unread"
    counts = _stats()["by_window"]["claude_code"]
    assert counts["unread"] == 1 and "missed" not in counts


def test_window_that_called_again_after_delivery_is_a_miss_when_it_closes(line):
    did = _decide(line)["decision_id"]
    _call("win-b")
    _call("win-b", called_at=time.time() + 5)
    session_ledger_service.mark_ended("win-b", "ttl")

    assert _partner(did, "missed_cause") == "window_closed"
    assert _stats()["by_window"]["claude_code"]["missed"] == 1


def test_window_closed_at_server_start_is_counted_once_it_does_not_come_back(line):
    did = _decide(line)["decision_id"]
    _call("win-b")
    _sql("UPDATE sessions SET ended_at = CURRENT_TIMESTAMP, ended_reason = 'stale_on_startup' WHERE session_id = 'win-b'")
    _stats()
    assert _partner(did, "missed_cause") is None  # 心拍が届けば戻る窓なので、しばらく待つ

    _sql("UPDATE sessions SET ended_at = datetime('now', '-2 hours') WHERE session_id = 'win-b'")
    _stats()
    assert _partner(did, "missed_cause") == "no_read_mark"


def test_warning_nobody_could_receive_is_grouped_by_the_reason_it_could_not_be_delivered(line):
    _sql("UPDATE sessions SET ended_at = CURRENT_TIMESTAMP, ended_reason = 'unregister' WHERE session_id = 'win-b'")
    did = _decide(line)["decision_id"]

    stats = _stats()
    assert stats["undelivered_by_reason"] == {"window_closed": 1}
    assert stats["by_window"]["none"] == {"undelivered": 1}

    # 後から作業に入った窓に届けば、その窓の結末に数え直す
    _session("b2", line["b"])
    _call("win-b2")
    warning_service.count_unanswered_for_cli("cli-b2", line["b"])
    assert _partner(did, "missed_cause") == "received_no_reply"
    assert "undelivered_by_reason" not in _stats()


def test_signal_context_keeps_what_is_needed_to_split_the_misses(line):
    _decide(line)
    _call("win-b")
    warning_service.count_unanswered_for_cli("cli-b", line["b"])

    ctx = json.loads(_sql("SELECT context FROM signal_events WHERE kind = 'custom:unanswered_warning'")[0][0])
    assert ctx["window_kind"] == "claude_code" and ctx["fault"] == "silent"
    assert "unreachable_reason" in ctx


def test_no_warnings_means_no_outcome_stats():
    assert _stats() is None


# --- 読み取りの道・人の指示を壊さないこと ---


def _stale_window(session: str = "win-b") -> None:
    _sql(
        "UPDATE sessions SET ended_at = datetime('now', '-2 hours'), ended_reason = 'stale_on_startup' WHERE session_id = ?",
        session,
    )


def test_failing_to_settle_breaks_neither_the_list_nor_the_next_warning(line, monkeypatch):
    did = _decide(line)["decision_id"]
    _call("win-b")
    _stale_window()

    def boom(conn, sid, **_):
        conn.execute("UPDATE warnings SET missed_at = CURRENT_TIMESTAMP, missed_cause = 'window_closed' WHERE delivered_session_id = ?", (sid,))
        raise ValueError("boom")

    monkeypatch.setattr(session_ledger_service, "count_on_close", boom)

    assert "error" not in signal_service.get_signals()
    assert _partner(did, "missed_cause") is None  # 途中まで書いた分は戻す
    assert "conflict_check" in _decide(line, "別の決定")


def test_reading_signals_does_not_wait_for_another_writer_when_nothing_is_to_settle(line):
    _decide(line)
    with contextlib.closing(get_connection()) as other:
        other.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        assert "error" not in signal_service.get_signals(include_stats=True)
        assert time.monotonic() - started < 2  # 鍵を待つと busy_timeout の5秒かかる
        other.rollback()


def test_settling_twice_counts_a_miss_once(line):
    _decide(line)
    _call("win-b")
    _call("win-b", called_at=time.time() + 5)
    _stale_window()

    _stats()
    _stats()

    signals = _missed_signals()
    assert [s["occurrence_count"] for s in signals] == [1]


def test_human_stop_still_reaches_the_window_when_its_decision_is_rewritten(line):
    did = _decide(line, human=False)["decision_id"]
    _sql("DELETE FROM warnings")
    _sql(
        "INSERT INTO warnings (decision_id, role, activity_id, session_id, human_voice, human_words) "
        "VALUES (?, 'partner', ?, 'win-a', 1, 'それは止めて')", did, line["b"],
    )

    def pending() -> list[str]:
        with contextlib.closing(get_connection()) as conn:
            return [i["human_words"] for i in warning_service.pending_for_session(conn, "win-b") if i.get("human_words")]

    _decide(line, "書き直した決定", supersedes=[did], human=False)
    assert pending() == ["それは止めて"]

    retract("decision", [did])
    assert pending() == []


@pytest.mark.parametrize("harness", ["claude_code", "codex"])
@pytest.mark.parametrize("how", ["unregister", "idle"])
def test_warnings_left_unanswered_are_counted_however_the_window_closes(line, how, harness):
    _sql("UPDATE sessions SET harness = ? WHERE session_id = 'win-b'", harness)
    did = _decide(line)["decision_id"]
    _call("win-b")

    if how == "unregister":
        session_ledger_service.mark_ended("win-b", "unregister")
    else:
        _sql(
            "UPDATE sessions SET last_tool_call_at = NULL, last_heartbeat_at = "
            "CASE session_id WHEN 'win-b' THEN datetime('now', '-2 hours') ELSE CURRENT_TIMESTAMP END"
        )
        session_ledger_service.close_idle_sessions()

    assert _partner(did, "missed_at") is not None
    # Codexは窓の終わりを知らせないので、期限で閉じた分は見逃しに数えない
    assert len(_missed_signals()) == (0 if (how, harness) == ("idle", "codex") else 1)
