"""食い違いの警告と返事の欄のテスト

決定を書いたとき食い違うかもしれない作業（同じ線・置き換える決定の作業）に返事の欄を置くこと、
人の声の決定だけを相手の窓へ届けること、返事待ちを応答の先頭に置き続けること、返事を受けること、
返事のないままターンを終えた・窓が閉じた警告を返らない警告として台帳に数えることを見る。
"""
import contextlib
import json
import os
import time

import pytest
from fastmcp.tools import ToolResult

from src.db import get_connection
from src.middleware import warning_middleware
from src.services import session_ledger_service, warning_service
from src.services.activity_service import add_activity
from src.services.decision_service import add_decisions
from src.services.goal_service import set_goal
from src.services.topic_service import add_topic


@pytest.fixture(autouse=True)
def _auto(disable_embedding, monkeypatch, tmp_path):
    from hooks.hook_state import HookState

    # リモートサーバーを組み立てるテストが同じプロセスで先に走ると、この印が False のまま残る
    monkeypatch.setattr(warning_middleware, "HOOKS_CARRY_STOPS", True)
    monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
    # 会話の記録を実機の ~/.claude から読まない
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)


def _sql(query: str, *params):
    with contextlib.closing(get_connection()) as conn:
        rows = conn.execute(query, params).fetchall()
        conn.commit()
        return rows


def _activity(title: str) -> int:
    return add_activity(title, "d", ["domain:test"], check_in=False)["activity_id"]


def _session(session_id: str, activity: int | None, cli: str | None = None) -> None:
    _sql(
        "INSERT INTO sessions (session_id, id_kind, cli_session_id, last_checkin_activity_id) VALUES (?, 'bridge', ?, ?)",
        session_id, cli, activity,
    )


@pytest.fixture
def line(temp_db):
    """統合の作業の下に、窓Aの作業と窓Bの作業がある線。窓Aと窓Bは生きている。"""
    root, a, b = _activity("統合"), _activity("priorityを足す"), _activity("summaryを作る")
    set_goal(root, {"new": {"handle": "line-w", "statement": "s", "conditions": [
        {"statement": "a", "actor": "claude", "bound": {"type": "activity", "id": a}},
        {"statement": "b", "actor": "claude", "bound": {"type": "activity", "id": b}},
    ]}})
    _session("win-a", a, cli="cli-a")
    _session("win-b", b, cli="cli-b")
    topic = add_topic(title="todo", description="d", tags=["domain:test"])["topic_id"]
    return {"root": root, "a": a, "b": b, "topic": topic}


def _decide(topic: int, text: str, session: str, decided_by: str | None = "human", supersedes=None) -> dict:
    item = {"topic_id": topic, "decision": text, "reason": "r"}
    if decided_by:
        item["ask"] = {"decided_by": decided_by, "question": "どうする？", "chosen": text}
    if supersedes:
        item["supersedes"] = supersedes
    result = add_decisions([item], caller_session_id=session)
    assert not result["errors"], result["errors"]
    return result["created"][0]


def _rows(decision_id: int):
    return {
        (r[0], r[1]): r[2:]
        for r in _sql(
            "SELECT role, activity_id, human_voice, verdict, missed_cause FROM warnings WHERE decision_id = ?",
            decision_id,
        )
    }


def _deliver(session: str) -> ToolResult:
    result = ToolResult(structured_content={"ok": True})
    warning_middleware.deliver(session, result)
    return result


def _has_warning(result: ToolResult) -> bool:
    return any(c.text.startswith("⚠️ [確かめ中の決定]") for c in result.content)


def test_human_decision_opens_reply_slots_for_writer_and_open_line_partners(line):
    created = _decide(line["topic"], "tasks.json の各タスクに priority を足す", "win-a")

    rows = _rows(created["decision_id"])
    assert rows == {
        ("writer", line["a"]): (1, None, None),
        ("partner", line["root"]): (1, None, "no_live_window"),
        ("partner", line["b"]): (1, None, None),
    }
    assert created["conflict_check"]["state"] == "確かめ中"
    assert set(created["conflict_check"]["partners"]) == {"統合", "summaryを作る"}
    assert "reply_warning" in created["conflict_check"]["note"]


def test_no_partner_means_no_warning_and_no_checking_mark(temp_db, monkeypatch):
    monkeypatch.setattr("src.services.decision_service.generate_and_store_embedding", lambda *a: [0.0] * 384)
    monkeypatch.setattr("src.services.search_service.find_related_records", lambda *a, **k: [])
    a = _activity("ひとりの作業")
    _session("solo", a)
    topic = add_topic(title="t", description="d", tags=["domain:test"])["topic_id"]

    created = _decide(topic, "priority を足す", "solo")

    assert created["conflict_check"] == {"result": "いなかった"}
    assert _sql("SELECT COUNT(*) FROM warnings")[0][0] == 0


def test_partner_window_gets_warning_at_head_until_it_replies(line):
    did = _decide(line["topic"], "tasks.json に priority を足す", "win-a")["decision_id"]
    wid = _sql("SELECT id FROM warnings WHERE decision_id = ? AND activity_id = ?", did, line["b"])[0][0]

    first, second = _deliver("win-b"), _deliver("win-b")
    with contextlib.closing(get_connection()) as conn:
        warning_service.reply(conn, wid, "conflict", "summary は3項目だけを読む", "win-b", 0)
        conn.commit()
    after = _deliver("win-b")

    assert first.content[0].text.startswith("⚠️ [確かめ中の決定]")
    assert f"warning_id={wid}" in first.content[0].text
    # 構造化された値だけを窓に見せる Claude Code にも、同じ文が値の先頭で届く
    assert list(first.structured_content)[0] == "warnings_text"
    assert first.structured_content["warnings_text"] == first.content[0].text
    assert "supersede" not in first.content[0].text.split("返事:")[1].split("\n")[0]
    assert second.content[0].text.startswith("⚠️ [確かめ中の決定]")
    assert not _has_warning(after)
    assert _sql("SELECT delivered_session_id FROM warnings WHERE id = ?", wid)[0][0] == "win-b"


def test_writer_sees_partner_reply_in_its_pending_warning(line):
    did = _decide(line["topic"], "tasks.json に priority を足す", "win-a")["decision_id"]
    wid_b = _sql("SELECT id FROM warnings WHERE decision_id = ? AND activity_id = ?", did, line["b"])[0][0]
    with contextlib.closing(get_connection()) as conn:
        warning_service.reply(conn, wid_b, "conflict", "summary は3項目だけを読む", "win-b", 0)
        conn.commit()

    text = _deliver("win-a").content[0].text

    assert "あなたが書いた決定「tasks.json に priority を足す」" in text
    assert "「summaryを作る」" in text
    assert "「食い違う」（summary は3項目だけを読む）" in text


def test_decision_without_human_voice_is_not_sent_to_partner_but_writer_is_asked(line):
    did = _decide(line["topic"], "priority は数字で持つ", "win-a", decided_by="claude")["decision_id"]

    assert _rows(did)[("partner", line["b"])] == (0, None, None)
    assert not _has_warning(_deliver("win-b"))
    assert "「summaryを作る」" in _deliver("win-a").content[0].text


def test_human_supersede_marks_writer_reply_and_partner_of_old_decision(line):
    old_topic = add_topic(title="形", description="d", tags=["domain:test"])["topic_id"]
    other = add_activity(
        "tasks.json の形を守る", "d", ["domain:test"], related=[{"type": "topic", "ids": [old_topic]}], check_in=False
    )["activity_id"]
    old = _decide(old_topic, "tasks.json の形は変えない", "win-b")["decision_id"]

    created = _decide(line["topic"], "tasks.json に priority を足す", "win-a", supersedes=[old])
    did = created["decision_id"]

    rows = _rows(did)
    assert rows[("writer", line["a"])][1] == "supersede"
    assert ("partner", other) in rows
    # 書いた窓の返事は済んでいるので、返事を書く案内は出さない
    assert created["conflict_check"]["state"] == "確かめ中"
    assert "note" not in created["conflict_check"]


def test_reply_rejects_unknown_verdict_and_partner_supersede(line):
    did = _decide(line["topic"], "priority を足す", "win-a")["decision_id"]
    wid_b = _sql("SELECT id FROM warnings WHERE decision_id = ? AND activity_id = ?", did, line["b"])[0][0]
    with contextlib.closing(get_connection()) as conn:
        with pytest.raises(ValueError):
            warning_service.reply(conn, wid_b, "maybe", "x", "win-b")
        with pytest.raises(ValueError):
            warning_service.reply(conn, wid_b, "supersede", "x", "win-b")
        with pytest.raises(ValueError):
            warning_service.reply(conn, wid_b, "compatible", "  ", "win-b")
        with pytest.raises(LookupError):
            warning_service.reply(conn, 9999, "compatible", "x", "win-b")


def test_only_the_writer_or_a_window_on_the_partner_activity_can_reply(line):
    did = _decide(line["topic"], "priority を足す", "win-a")["decision_id"]
    wid_a = _sql("SELECT id FROM warnings WHERE decision_id = ? AND role = 'writer'", did)[0][0]
    wid_b = _sql("SELECT id FROM warnings WHERE decision_id = ? AND activity_id = ?", did, line["b"])[0][0]
    with contextlib.closing(get_connection()) as conn:
        with pytest.raises(ValueError):
            warning_service.reply(conn, wid_b, "compatible", "相手の欄を書いた窓が埋める", "win-a")
        with pytest.raises(ValueError):
            warning_service.reply(conn, wid_a, "compatible", "書いた窓の欄を相手が埋める", "win-b")
        warning_service.reply(conn, wid_b, "conflict", "summary は3項目だけを読む", "win-b", 0)
        warning_service.reply(conn, wid_a, "compatible", "確かめた", "win-a")
        conn.commit()
    rows = _sql("SELECT role, replied_session_id FROM warnings WHERE id IN (?, ?) ORDER BY role", wid_b, wid_a)
    assert [tuple(r) for r in rows] == [("partner", "win-b"), ("writer", "win-a")]


def _unanswered():
    return [
        (r[0], json.loads(r[1]))
        for r in _sql("SELECT summary, context FROM signal_events WHERE kind = 'custom:unanswered_warning' ORDER BY id")
    ]


def test_turn_end_without_reply_counts_unanswered_once_with_cause(line):
    did = _decide(line["topic"], "tasks.json に priority を足す", "win-a")["decision_id"]
    _deliver("win-b")

    assert warning_service.count_unanswered_for_cli("cli-b", line["b"]) == 1
    assert warning_service.count_unanswered_for_cli("cli-b", line["b"]) == 0
    assert warning_service.count_unanswered_for_cli("cli-a", line["a"]) == 1

    got = _unanswered()
    assert [c["cause"] for _, c in got] == ["received_no_reply", "writer_no_reply"]
    assert got[0][0] == "返らない警告: 決定「tasks.json に priority を足す」→ 作業「summaryを作る」（受けたのに返さなかった）"
    assert all(c["role"] in ("partner", "writer") for _, c in got)
    assert _rows(did)[("partner", line["b"])][2] == "received_no_reply"


def test_turn_end_before_the_warning_reached_the_window_is_counted_as_such(line):
    _decide(line["topic"], "tasks.json に priority を足す", "win-a")

    warning_service.count_unanswered_for_cli("cli-b", line["b"])

    assert [c["cause"] for _, c in _unanswered()] == ["ended_before_delivery"]


def test_replied_warning_is_not_counted(line):
    did = _decide(line["topic"], "tasks.json に priority を足す", "win-a")["decision_id"]
    wid_b = _sql("SELECT id FROM warnings WHERE decision_id = ? AND activity_id = ?", did, line["b"])[0][0]
    with contextlib.closing(get_connection()) as conn:
        warning_service.reply(conn, wid_b, "compatible", "summary は別リポジトリで関係ない", "win-b")
        conn.commit()

    assert warning_service.count_unanswered_for_cli("cli-b", line["b"]) == 0


def test_warning_of_retracted_decision_is_not_counted(line):
    from src.services.retract_service import retract

    did = _decide(line["topic"], "tasks.json に priority を足す", "win-a")["decision_id"]
    assert "error" not in retract("decision", [did])

    # 取り消した決定の警告は窓に出ないので、返せなかったものとして数えない
    assert warning_service.count_unanswered_for_cli("cli-b", line["b"]) == 0
    assert _unanswered() == []


def test_window_closing_counts_its_unanswered_warnings(line):
    _decide(line["topic"], "tasks.json に priority を足す", "win-a")

    session_ledger_service.mark_ended("win-b", "unregister")

    assert [c["cause"] for _, c in _unanswered()] == ["window_closed"]


def test_idle_remote_window_closed_by_the_sweep_counts_its_unanswered_warnings(line):
    # 心拍の無い接続の行はunregisterが来ず、動きの無い行を閉じる掃除だけが閉じる
    _decide(line["topic"], "tasks.json に priority を足す", "win-a")
    _sql("UPDATE sessions SET last_tool_call_at = datetime('now', '-61 minutes') WHERE session_id = 'win-b'")
    _sql("UPDATE sessions SET last_tool_call_at = CURRENT_TIMESTAMP WHERE session_id = 'win-a'")

    assert session_ledger_service.close_idle_sessions() == 1

    assert [c["cause"] for _, c in _unanswered()] == ["window_closed"]


def test_window_closing_counts_even_if_a_killed_window_row_on_the_same_work_is_left_open(line):
    # 前に殺された窓の行は、心拍が途絶えたまま ended_at が空で残る。生きていないので作業宛ての分を預けない
    _session("win-b-killed", line["b"])
    _sql("UPDATE sessions SET last_heartbeat_at = datetime('now', '-1 hour') WHERE session_id = 'win-b-killed'")
    _decide(line["topic"], "tasks.json に priority を足す", "win-a")

    session_ledger_service.mark_ended("win-b", "unregister")

    assert [c["cause"] for _, c in _unanswered()] == ["window_closed"]


def test_window_closing_counts_even_if_a_killed_window_still_has_a_fresh_heartbeat(line, monkeypatch):
    # 殺された直後の窓は心拍の期限内に残る。同じマシンでCLIのプロセスが無ければ生きた窓に数えない
    import socket

    from src.infra import lock_file

    dead_pid = 4242
    monkeypatch.setattr(lock_file, "is_process_alive", lambda pid: pid != dead_pid)
    _session("win-b-killed", line["b"])
    _sql(
        "UPDATE sessions SET last_heartbeat_at = CURRENT_TIMESTAMP, cli_pid = ?, host = ? WHERE session_id = 'win-b-killed'",
        dead_pid, socket.gethostname(),
    )
    _decide(line["topic"], "tasks.json に priority を足す", "win-a")

    session_ledger_service.mark_ended("win-b", "unregister")

    assert [c["cause"] for _, c in _unanswered()] == ["window_closed"]


def test_window_closing_leaves_work_addressed_warning_to_a_live_window_on_the_same_work(line):
    import os
    import socket

    _session("win-b2", line["b"])
    _sql(
        "UPDATE sessions SET last_heartbeat_at = CURRENT_TIMESTAMP, cli_pid = ?, host = ? WHERE session_id = 'win-b2'",
        os.getpid(), socket.gethostname(),
    )
    _decide(line["topic"], "tasks.json に priority を足す", "win-a")

    session_ledger_service.mark_ended("win-b", "unregister")

    assert _unanswered() == []


def _reach(decision_id: int) -> dict[int, str | None]:
    return dict(
        tuple(r) for r in _sql(
            "SELECT activity_id, unreachable_reason FROM warnings WHERE decision_id = ? AND role = 'partner'", decision_id
        )
    )


def _unreachable(decision_id: int) -> list[dict]:
    with contextlib.closing(get_connection()) as conn:
        return warning_service.unreachable_partners(conn, decision_id)


def test_writer_is_asked_to_check_the_partner_nobody_can_wake(line):
    did = _decide(line["topic"], "tasks.json に priority を足す", "win-a")["decision_id"]

    assert _reach(did) == {line["root"]: "no_window", line["b"]: None}
    assert _unreachable(did) == [
        {"activity_id": line["root"], "title": "統合", "reason": "no_window", "topic_id": None}
    ]
    # 書いた窓の返事待ちの文に、書き置きの道具つきで載る
    assert "add_relation" in _deliver("win-a").content[0].text
    # 相手に届いたら、代わりに確かめてもらう頼みは消える
    _session("win-root", line["root"])
    _deliver("win-root")
    assert _unreachable(did) == []
    assert "add_relation" not in _deliver("win-a").content[0].text


def test_unreachable_partner_note_points_to_the_topic_of_its_activity(line):
    old_topic = add_topic(title="形", description="d", tags=["domain:test"])["topic_id"]
    add_activity(
        "tasks.json の形を守る", "d", ["domain:test"], related=[{"type": "topic", "ids": [old_topic]}], check_in=False
    )
    old = _decide(old_topic, "tasks.json の形は変えない", "win-b")["decision_id"]

    created = _decide(line["topic"], "tasks.json に priority を足す", "win-a", supersedes=[old])

    # 書いた窓の返事は済んでいて返事待ちが出ないので、書き込みの応答で頼む
    targets = {t["title"]: t["topic_id"] for t in _unreachable(created["decision_id"])}
    assert targets["tasks.json の形を守る"] == old_topic
    assert f"topic_id={old_topic}" in created["conflict_check"]["unreachable"]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("ended_at = CURRENT_TIMESTAMP, ended_reason = 'unregister'", "window_closed"),
        ("ended_at = CURRENT_TIMESTAMP, ended_reason = 'unregister', mode = 'headless'", "headless"),
        ("mode = 'headless'", "headless"),
        ("harness = 'codex'", "no_hook"),
        ("id_kind = 'ephemeral'", "no_hook"),
        ("last_human_prompt_at = datetime('now', '-2 days')", "waiter_expired"),
        ("last_human_prompt_at = datetime('now', '-20 minutes')", "not_waiting"),
        ("last_human_prompt_at = datetime('now', '-2 minutes')", None),
        ("last_human_prompt_at = datetime('now', '-2 days'), last_tool_call_at = CURRENT_TIMESTAMP", None),
    ],
)
def test_reason_a_partner_window_cannot_be_woken(line, change, reason):
    _sql(f"UPDATE sessions SET {change} WHERE session_id = 'win-b'")

    did = _decide(line["topic"], "tasks.json に priority を足す", "win-a")["decision_id"]

    assert _reach(did)[line["b"]] == reason


def test_on_a_remote_server_no_window_can_be_woken(line, monkeypatch):
    monkeypatch.setattr(warning_middleware, "HOOKS_CARRY_STOPS", False)

    did = _decide(line["topic"], "tasks.json に priority を足す", "win-a")["decision_id"]

    assert _reach(did)[line["b"]] == "no_hook"


def _stop(cli: str, activity: int, ago: float) -> None:
    """ago 秒前にターンを終えて待機を張り、いまも待機が生きている状態にする。"""
    from hooks import ask_wake

    now = time.time()
    ask_wake.register_waiter(activity, cli, "g", now - ago)
    assert ask_wake.beat(activity, cli, "g", now, now - ago)


def test_quiet_window_with_a_live_waiter_can_be_woken(line):
    _sql("UPDATE sessions SET last_human_prompt_at = datetime('now', '-3 hours') WHERE session_id = 'win-b'")
    _stop("cli-b", line["b"], ago=2 * 3600)

    did = _decide(line["topic"], "tasks.json に priority を足す", "win-a")["decision_id"]

    assert _reach(did)[line["b"]] is None


def test_waiter_left_from_before_an_interrupted_turn_does_not_count(line):
    # 待機を張った後に人が話しかけ、そのターンが中断された。待機は残っているが、窓は起きない
    _stop("cli-b", line["b"], ago=2 * 3600)
    _sql("UPDATE sessions SET last_human_prompt_at = datetime('now', '-1 hours') WHERE session_id = 'win-b'")

    did = _decide(line["topic"], "tasks.json に priority を足す", "win-a")["decision_id"]

    assert [t["reason"] for t in _unreachable(did) if t["activity_id"] == line["b"]] == ["not_waiting"]


def test_window_still_writing_its_transcript_is_in_the_middle_of_a_turn(line, tmp_path):
    _sql("UPDATE sessions SET last_human_prompt_at = datetime('now', '-1 hours') WHERE session_id = 'win-b'")
    transcript = tmp_path / ".claude" / "projects" / "p" / "cli-b.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("{}\n", encoding="utf-8")

    writing = _decide(line["topic"], "tasks.json に priority を足す", "win-a")["decision_id"]
    os.utime(transcript, (time.time() - 1800,) * 2)
    silent = _decide(line["topic"], "tasks.json に owner を足す", "win-a")["decision_id"]

    assert (_reach(writing)[line["b"]], _reach(silent)[line["b"]]) == (None, "not_waiting")


@pytest.mark.parametrize("wakeable_first", [True, False])
@pytest.mark.parametrize("state", ["waiting", "in_turn"])
def test_one_reachable_window_is_enough_in_any_order(line, state, wakeable_first):
    if state == "waiting":
        _sql("UPDATE sessions SET last_human_prompt_at = datetime('now', '-3 hours') WHERE session_id = 'win-b'")
        _stop("cli-b", line["b"], ago=2 * 3600)
    else:
        _sql("UPDATE sessions SET last_human_prompt_at = datetime('now', '-1 minutes') WHERE session_id = 'win-b'")
    _session("win-b-codex", line["b"])
    _sql("UPDATE sessions SET harness = 'codex' WHERE session_id = 'win-b-codex'")

    ids = ["win-b", "win-b-codex"] if wakeable_first else ["win-b-codex", "win-b"]
    with contextlib.closing(get_connection()) as conn:
        assert warning_service._why_unreachable(conn, line["b"], ids, "win-a") is None
        assert warning_service._why_unreachable(conn, line["b"], ["win-b-codex"], "win-a") == "no_hook"


def test_decision_without_human_voice_has_no_unreachable_partner(line):
    did = _decide(line["topic"], "priority は数字で持つ", "win-a", decided_by="claude")["decision_id"]

    assert set(_reach(did).values()) == {None}


def test_window_that_only_told_the_human_can_mark_it_in_one_call(line):
    did = _decide(line["topic"], "tasks.json に priority を足す", "win-a")["decision_id"]
    wid = _sql("SELECT id FROM warnings WHERE decision_id = ? AND activity_id = ?", did, line["b"])[0][0]
    with contextlib.closing(get_connection()) as conn, pytest.raises(ValueError):
        warning_service.reply(conn, wid, "in_conversation", "まだ読んでいない", "win-b")
    first = _deliver("win-b").content[0].text
    warning_service.count_unanswered_for_cli("cli-b", line["b"])
    second = _deliver("win-b").content[0].text

    assert "in_conversation" not in first
    assert f'warning_id={wid}, verdict="in_conversation"' in second
    with contextlib.closing(get_connection()) as conn:
        warning_service.reply(conn, wid, "in_conversation", "列が増えても影響しないと伝えた", "win-b")
        conn.commit()

    assert not _has_warning(_deliver("win-b"))
    row = _sql(
        "SELECT verdict, replied_at, answered_in_conversation_at IS NOT NULL, replied_session_id FROM warnings WHERE id = ?",
        wid,
    )[0]
    assert tuple(row) == (None, None, 1, "win-b")
    assert "列が増えても影響しないと伝えた" in _deliver("win-a").content[0].text


def test_only_the_window_that_got_the_warning_can_mark_the_conversation(line):
    did = _decide(line["topic"], "tasks.json に priority を足す", "win-a")["decision_id"]
    wid = _sql("SELECT id FROM warnings WHERE decision_id = ? AND activity_id = ?", did, line["b"])[0][0]
    _session("win-b2", line["b"])
    _deliver("win-b")

    with contextlib.closing(get_connection()) as conn:
        with pytest.raises(ValueError):
            warning_service.reply(conn, wid, "in_conversation", "伝えた", "win-b2")
        # 返事なら、同じ作業のほかの窓も書ける
        assert warning_service.reply(conn, wid, "compatible", "影響しない", "win-b2")["verdict"] == "compatible"


def test_conversation_mark_does_not_overwrite_a_reply(line):
    did = _decide(line["topic"], "tasks.json に priority を足す", "win-a")["decision_id"]
    wid = _sql("SELECT id FROM warnings WHERE decision_id = ? AND activity_id = ?", did, line["b"])[0][0]
    _deliver("win-b")
    with contextlib.closing(get_connection()) as conn:
        warning_service.reply(conn, wid, "conflict", "3項目だけを読む", "win-b", 0)
        with pytest.raises(ValueError):
            warning_service.reply(conn, wid, "in_conversation", "伝えた", "win-b")


def _asked(decision_id: int):
    return {
        (r[0], r[1]): r[2:]
        for r in _sql(
            "SELECT role, activity_id, asked_human_text, missed_cause FROM warnings WHERE decision_id = ?",
            decision_id,
        )
    }


def test_turn_end_asking_human_about_the_warning_is_not_counted(line):
    did = _decide(line["topic"], "tasks.json の各タスクに priority を足す", "win-a")["decision_id"]
    _deliver("win-b")
    ask = "決めてほしいこと: priority を足すと summary が落ちる。summary 側を直すか、priority をやめるか"

    assert warning_service.count_unanswered_for_cli("cli-b", line["b"], ask) == 0
    assert warning_service.count_unanswered_for_cli("cli-b", line["b"], None) == 0

    assert _unanswered() == []
    assert _asked(did)[("partner", line["b"])] == (ask, None)


def test_writer_asking_human_about_the_partner_side_is_not_counted(line):
    did = _decide(line["topic"], "tasks.json の各タスクに priority を足す", "win-a")["decision_id"]
    _deliver("win-a")

    ask = "決めてほしいこと: summary を作る作業が3項目だけを読む前提なら、priority を足してよいか"
    assert warning_service.count_unanswered_for_cli("cli-a", line["a"], ask) == 0

    assert _unanswered() == []
    assert _asked(did)[("writer", line["a"])] == (ask, None)


def test_turn_end_asking_human_something_unrelated_is_counted_as_such(line):
    did = _decide(line["topic"], "tasks.json の各タスクに priority を足す", "win-a")["decision_id"]
    _deliver("win-b")
    ask = "決めてほしいこと: summaryを作る の作業を完了にしてよいか"

    assert warning_service.count_unanswered_for_cli("cli-b", line["b"], ask) == 1

    got = _unanswered()
    assert [(c["cause"], c["fault"]) for _, c in got] == [("asked_unrelated", "silent")]
    assert got[0][0] == "返らない警告: 決定「tasks.json の各タスクに priority を足す」→ 作業「summaryを作る」（人に問うたが警告と関係ない頼み）"
    assert _asked(did)[("partner", line["b"])] == (ask, "asked_unrelated")


def test_asking_human_before_the_warning_reached_the_window_is_counted_as_undelivered(line):
    did = _decide(line["topic"], "tasks.json の各タスクに priority を足す", "win-a")["decision_id"]

    ask = "決めてほしいこと: priority を足すと summary が落ちる。どうするか"
    assert warning_service.count_unanswered_for_cli("cli-b", line["b"], ask) == 1

    assert [(c["cause"], c["fault"]) for _, c in _unanswered()] == [("ended_before_delivery", "undelivered")]
    assert _asked(did)[("partner", line["b"])] == (None, "ended_before_delivery")
