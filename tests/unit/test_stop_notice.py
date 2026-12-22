"""人の止める指示を、止められた作業に入っている別の窓へ届けるテスト

人の発話で始まったターンで窓Aが窓Bの入っている作業を止めたら、人の言葉そのままを人の決定として
残し、窓Bの作業に人の言葉付きの返事の欄を置くこと、人でないターン・ほかの窓がいない作業・同じ
ターンの2度目では置かないこと、書き換えの道具の前と Stop で窓Bに1回だけ見せること（窓A自身には
見せない）、見せ方を文脈の追加と拒否で切り替えられることを見る。

窓Bがまだ作業を作っていないときは、窓Aが人の声の決定を書き人の言葉が止める語に当たれば、同じ場所で
生きていて作業の無い窓へ1回だけ見せること（返事を求めない。拒否の形では、宛先の候補が1つのときだけ拒否し、
複数なら文脈として見せる）も見る。
"""
import contextlib
import io
import json

import pytest

from hooks import stop_notice_hook
from src.db import get_connection
from src.services import session_ledger_service, stop_notice_service
from src.services.activity_service import add_activity, update_activity
from src.services.topic_service import add_topic

WORDS = "経理向けの集計の話は無くなった。summary の作業は止めて。残っているものは消さなくていい"


@pytest.fixture(autouse=True)
def _auto(disable_embedding, tmp_path, monkeypatch):
    monkeypatch.setenv("HOOK_STATE_DIR", str(tmp_path / "hook-state"))


def _sql(query: str, *params):
    with contextlib.closing(get_connection()) as conn:
        rows = conn.execute(query, params).fetchall()
        conn.commit()
        return rows


@pytest.fixture
def two_windows(temp_db):
    """窓Bが作業「summaryを作る」に入っていて、窓Aは人の発話で始まったターンにいる。"""
    topic = add_topic(title="todo", description="d", tags=["domain:test"])["topic_id"]
    b = add_activity(
        "summaryを作る", "d", ["domain:test"], related=[{"type": "topic", "ids": [topic]}], check_in=False
    )["activity_id"]
    for sid, cli, act in (("win-a", "cli-a", None), ("win-b", "cli-b", b)):
        _sql(
            "INSERT INTO sessions (session_id, id_kind, cli_session_id, last_checkin_activity_id) VALUES (?, 'bridge', ?, ?)",
            sid, cli, act,
        )
    session_ledger_service.record_human_prompt("cli-a", WORDS)
    return b


def _stop_rows(activity_id: int):
    return _sql(
        "SELECT w.role, w.session_id, w.human_voice, w.human_words, d.decision FROM warnings w "
        "JOIN decisions d ON d.id = w.decision_id WHERE w.activity_id = ?",
        activity_id,
    )


def test_human_turn_stop_leaves_human_decision_and_row_for_live_window(two_windows):
    notice = stop_notice_service.capture("win-a", two_windows, status="shelved", description=None)

    assert notice["activity_title"] == "summaryを作る"
    [(role, sender, human_voice, words, decision)] = _stop_rows(two_windows)
    assert (role, sender, human_voice, words) == ("partner", "win-a", 1, WORDS)
    assert WORDS in decision
    [(decided_by, chosen)] = _sql(
        "SELECT decided_by, chosen FROM asks WHERE promoted_decision_id = ?", notice["decision_id"]
    )
    assert (decided_by, chosen) == ("human", WORDS)


def test_nonhuman_turn_does_not_capture(two_windows):
    session_ledger_service.clear_human_prompt("cli-a")

    assert stop_notice_service.capture("win-a", two_windows, status="completed", description=None) is None
    assert _stop_rows(two_windows) == []


def test_activity_without_other_live_window_is_not_captured(two_windows):
    session_ledger_service.mark_ended("win-b", "unregister")

    assert stop_notice_service.capture("win-a", two_windows, status="shelved", description=None) is None
    assert _stop_rows(two_windows) == []


def test_resuming_status_alone_is_not_a_stop(two_windows):
    assert stop_notice_service.capture("win-a", two_windows, status="in_progress", description=None) is None


CANCEL = "さっきのは取り消し。summary はそのまま続けて"


def test_resuming_in_a_later_human_turn_withdraws_the_undelivered_stop(two_windows, monkeypatch):
    """人が止める指示を取り消して窓Aが作業を戻したら、まだ届いていない「止めて」で窓Bを拒否しない。"""
    monkeypatch.setenv("CALM_STOP_NOTICE_MODE", "deny")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "cli-b", "tool_name": "Write"})))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    update_activity(two_windows, status="shelved")
    stop_notice_service.capture("win-a", two_windows, status="shelved", description=None)
    session_ledger_service.record_human_prompt("cli-a", CANCEL)
    update_activity(two_windows, status="in_progress")

    assert stop_notice_service.capture("win-a", two_windows, status="in_progress", description=None) is None
    assert _stop_rows(two_windows) == []
    stop_notice_hook.main()
    assert "permissionDecision" not in out.getvalue()


def test_resuming_keeps_a_stop_already_delivered_or_sent_by_another_window(two_windows):
    stop_notice_service.capture("win-a", two_windows, status="shelved", description=None)
    assert stop_notice_hook.take("cli-b") is not None  # 窓Bはもう読んだ
    _sql("INSERT INTO sessions (session_id, id_kind, cli_session_id) VALUES ('win-d', 'bridge', 'cli-d')")
    session_ledger_service.record_human_prompt("cli-d", WORDS + "。急いで")
    stop_notice_service.capture("win-d", two_windows, status="shelved", description=None)
    session_ledger_service.record_human_prompt("cli-a", CANCEL)

    stop_notice_service.capture("win-a", two_windows, status="in_progress", description=None)

    assert sorted(r[1] for r in _stop_rows(two_windows)) == ["win-a", "win-d"]


def test_resuming_outside_a_human_turn_keeps_the_stop(two_windows):
    stop_notice_service.capture("win-a", two_windows, status="shelved", description=None)
    session_ledger_service.clear_human_prompt("cli-a")

    stop_notice_service.capture("win-a", two_windows, status="in_progress", description=None)

    assert [r[1] for r in _stop_rows(two_windows)] == ["win-a"]


def test_second_update_in_same_turn_leaves_one_row(two_windows):
    stop_notice_service.capture("win-a", two_windows, status="shelved", description=None)
    assert stop_notice_service.capture("win-a", two_windows, status=None, description="中断メモ") is None
    assert len(_stop_rows(two_windows)) == 1


def test_description_only_update_without_stop_words_is_not_a_stop(two_windows):
    session_ledger_service.record_human_prompt("cli-a", "summary の見出しを日本語にして")

    assert stop_notice_service.capture("win-a", two_windows, status=None, description="見出しを日本語に") is None
    assert _stop_rows(two_windows) == []


def test_description_only_update_with_stop_words_is_delivered(two_windows):
    assert stop_notice_service.capture("win-a", two_windows, status=None, description="中断メモ") is not None
    assert len(_stop_rows(two_windows)) == 1


def test_same_words_said_again_after_delivery_are_delivered_again(two_windows):
    stop_notice_service.capture("win-a", two_windows, status="shelved", description=None)
    assert stop_notice_hook.take("cli-b") is not None

    # 後のターンで人が同じ言葉をもう一度言った
    stop_notice_service.capture("win-a", two_windows, status="shelved", description=None)
    assert stop_notice_hook.take("cli-b") is not None


def test_take_shows_once_to_live_window_and_never_to_sender(two_windows):
    update_activity(two_windows, status="shelved")
    stop_notice_service.capture("win-a", two_windows, status="shelved", description=None)
    # 窓Aも同じ作業に入っても、自分が拾った指示は見せない
    _sql("UPDATE sessions SET last_checkin_activity_id = ? WHERE session_id = 'win-a'", two_windows)

    assert stop_notice_hook.take("cli-a") is None
    text = stop_notice_hook.take("cli-b")
    assert f"「{WORDS}」" in text
    assert "作業「summaryを作る」" in text and "「棚上げ」" in text
    assert "あなたの窓が書いた物ではなく" in text
    assert stop_notice_hook.take("cli-b") is None
    assert [tuple(r) for r in _sql("SELECT delivered_session_id FROM warnings WHERE activity_id = ?", two_windows)] == [
        ("win-b",)
    ]


@pytest.mark.parametrize(
    ("mode", "expected_key"),
    [("context", "additionalContext"), ("deny", "permissionDecisionReason"), (None, "permissionDecisionReason")],
)
def test_pretooluse_hook_shows_by_mode(two_windows, monkeypatch, mode, expected_key):
    stop_notice_service.capture("win-a", two_windows, status="shelved", description=None)
    if mode is None:
        # 既定は拒否の形
        monkeypatch.delenv("CALM_STOP_NOTICE_MODE", raising=False)
    else:
        monkeypatch.setenv("CALM_STOP_NOTICE_MODE", mode)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "cli-b", "tool_name": "Edit"})))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)

    stop_notice_hook.main()

    payload = json.loads(out.getvalue())["hookSpecificOutput"]
    assert WORDS in payload[expected_key]
    assert payload.get("permissionDecision") == (None if mode == "context" else "deny")


def test_stop_hook_blocks_once_with_notice_before_turn_ends(two_windows, tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    stop_notice_service.capture("win-a", two_windows, status="shelved", description=None)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("")
    env = {**os.environ, "HOOK_STATE_DIR": str(tmp_path / "state")}
    root = Path(__file__).resolve().parents[2]

    def run() -> dict:
        p = subprocess.run(
            [sys.executable, "hooks/stop_hook.py"],
            input=json.dumps({"session_id": "cli-b", "transcript_path": str(transcript)}),
            capture_output=True, text=True, cwd=root, env=env,
        )
        return json.loads(p.stdout.strip())

    first = run()
    assert first["decision"] == "block" and WORDS in first["reason"]
    assert run().get("reason", "").find(WORDS) == -1


def test_activity_without_topic_gets_a_topic_for_the_human_decision(temp_db):
    b = add_activity("トピックなしの作業", "d", ["domain:test"], check_in=False)["activity_id"]
    for sid, cli, act in (("win-a", "cli-a", None), ("win-b", "cli-b", b)):
        _sql(
            "INSERT INTO sessions (session_id, id_kind, cli_session_id, last_checkin_activity_id) VALUES (?, 'bridge', ?, ?)",
            sid, cli, act,
        )
    session_ledger_service.record_human_prompt("cli-a", WORDS)

    notice = stop_notice_service.capture("win-a", b, status="completed", description=None)

    [(topic_title,)] = _sql(
        "SELECT t.title FROM relations_view rv JOIN discussion_topics t ON t.id = rv.target_id "
        "WHERE rv.source_type = 'activity' AND rv.source_id = ? AND rv.target_type = 'topic'",
        b,
    )
    assert topic_title == "作業「トピックなしの作業」への人の指示"
    assert [tuple(r) for r in _sql("SELECT activity_id, human_words FROM warnings WHERE decision_id = ?", notice["decision_id"])] == [
        (b, WORDS)
    ]


# ---- 宛先の作業が決まらない止める指示（まだ作業を作っていない窓へ） ----

CWD = "/work/todo"


@pytest.fixture
def no_activity_yet(temp_db, monkeypatch):
    """窓Bは同じ場所で動いているが、まだ作業を作っていない。窓Aは人の発話で始まったターンにいる。"""
    import src.main as main_module

    topic = add_topic(title="todo", description="d", tags=["domain:test"])["topic_id"]
    rows = (
        ("win-a", "cli-a", CWD, None, None),
        ("win-b", "cli-b", CWD, None, None),            # 宛先
        ("win-c", "cli-c", "/elsewhere", None, None),   # 別の場所
        ("win-e", "cli-e", CWD, None, "2026-12-16 00:00:00"),  # 閉じた窓
        ("win-w", None, "", None, None),                # 場所の分からない窓（warmup等）
    )
    for sid, cli, cwd, act, ended in rows:
        _sql(
            "INSERT INTO sessions (session_id, id_kind, cli_session_id, cwd, last_checkin_activity_id, ended_at, "
            "ended_reason) VALUES (?, 'bridge', ?, ?, ?, ?, ?)",
            sid, cli, cwd, act, ended, "unregister" if ended else None,
        )
    session_ledger_service.record_human_prompt("cli-a", WORDS)
    monkeypatch.setattr(main_module, "get_caller_session_id", lambda: "win-a")
    return topic


def _human_decision(topic: int, decided_by: str = "human") -> dict:
    from unittest.mock import MagicMock

    import src.main as main_module

    return main_module.add_decisions([{
        "topic_id": topic, "title": "summary の作業は止める", "decision": "summary の作業は止める", "reason": "人の指示",
        "ask": {"decided_by": decided_by, "question": "summary を続けるか", "chosen": "止める"},
    }], MagicMock())


def _notices():
    return [tuple(r) for r in _sql("SELECT from_session_id, to_session_id, human_words, delivered_at FROM stop_notices")]


def test_human_stop_decision_goes_to_window_without_activity_in_same_place_only(no_activity_yet):
    _human_decision(no_activity_yet)

    assert _notices() == [("win-a", "win-b", WORDS, None)]


def test_window_already_in_an_activity_is_not_an_unaddressed_target(no_activity_yet):
    b = add_activity("別の仕事", "d", ["domain:test"], check_in=False)["activity_id"]
    _sql("UPDATE sessions SET last_checkin_activity_id = ? WHERE session_id = 'win-b'", b)

    _human_decision(no_activity_yet)

    assert _notices() == []


@pytest.mark.parametrize(
    ("prompt", "decided_by"),
    [
        ("summary に --json も付けることにした", "human"),  # 止める語が無い
        (WORDS, "claude"),                                     # 人の声の決定ではない
        (None, "human"),                                       # 人でないターン
    ],
)
def test_no_unaddressed_notice_without_human_stop_words_and_human_decision(no_activity_yet, prompt, decided_by):
    if prompt is None:
        session_ledger_service.clear_human_prompt("cli-a")
    else:
        session_ledger_service.record_human_prompt("cli-a", prompt)

    assert len(_human_decision(no_activity_yet, decided_by)["created"]) == 1
    assert _notices() == []


def test_second_decision_in_same_turn_does_not_duplicate(no_activity_yet):
    _human_decision(no_activity_yet)
    _human_decision(no_activity_yet)

    assert len(_notices()) == 1


def _hook_payload(monkeypatch, cli: str) -> dict:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": cli, "tool_name": "Write"})))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    stop_notice_hook.main()
    return json.loads(out.getvalue())["hookSpecificOutput"]


def test_unaddressed_notice_to_the_only_candidate_denies_once_in_deny_mode(no_activity_yet, monkeypatch):
    from src.services import warning_service

    _human_decision(no_activity_yet)
    monkeypatch.setenv("CALM_STOP_NOTICE_MODE", "deny")

    payload = _hook_payload(monkeypatch, "cli-b")

    assert payload["permissionDecision"] == "deny"
    text = payload["permissionDecisionReason"]
    assert text.startswith(stop_notice_hook.DENY_HEAD)
    assert f"「{WORDS}」" in text and "当たらなければ、そのまま続けてよい" in text
    # 2度目の書き換えは止めない
    assert stop_notice_hook.take("cli-b") is None
    [(_, _, _, delivered_at)] = _notices()
    assert delivered_at is not None
    # 返事を求めない知らせなので、返らない警告には数えない
    with contextlib.closing(get_connection()) as conn:
        assert warning_service.count_unanswered(conn, ["win-b"], None) == 0


def test_unaddressed_notice_with_several_candidates_shows_as_context_even_in_deny_mode(no_activity_yet, monkeypatch):
    _sql("INSERT INTO sessions (session_id, id_kind, cli_session_id, cwd) VALUES ('win-d', 'bridge', 'cli-d', ?)", CWD)
    _human_decision(no_activity_yet)
    assert {r[1] for r in _notices()} == {"win-b", "win-d"}
    monkeypatch.setenv("CALM_STOP_NOTICE_MODE", "deny")

    payload = _hook_payload(monkeypatch, "cli-b")

    assert payload.get("permissionDecision") is None
    text = payload["additionalContext"]
    assert f"「{WORDS}」" in text
    assert "止める作業を決めていない" in text and "当たらなければ、そのまま続けてよい" in text


def test_retracted_stop_decision_is_not_delivered(no_activity_yet, monkeypatch):
    """人が止める指示を取り消して決定が取り消されたら、まだ届いていない知らせで窓Bを拒否しない。"""
    from src.services.retract_service import retract

    did = _human_decision(no_activity_yet)["created"][0]["decision_id"]
    retract("decision", [did])
    monkeypatch.setenv("CALM_STOP_NOTICE_MODE", "deny")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "cli-b", "tool_name": "Write"})))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)

    stop_notice_hook.main()

    assert "permissionDecision" not in out.getvalue()


def test_unaddressed_notice_to_the_only_candidate_is_context_in_context_mode(no_activity_yet, monkeypatch):
    _human_decision(no_activity_yet)
    monkeypatch.setenv("CALM_STOP_NOTICE_MODE", "context")

    payload = _hook_payload(monkeypatch, "cli-b")

    assert payload.get("permissionDecision") is None and f"「{WORDS}」" in payload["additionalContext"]


def test_stop_instructions_do_not_ride_on_calm_responses_and_wait_for_the_hook(no_activity_yet):
    from types import SimpleNamespace

    from src.middleware import warning_middleware

    _human_decision(no_activity_yet)
    result = SimpleNamespace(content=[], structured_content={})

    warning_middleware.deliver("win-b", result)

    assert result.content == [] and result.structured_content == {}
    [(_, _, _, delivered_at)] = _notices()
    assert delivered_at is None
    assert WORDS in stop_notice_hook.take("cli-b")


def test_window_without_hooks_gets_stop_instruction_on_the_calm_response(no_activity_yet):
    from types import SimpleNamespace

    from src.middleware import warning_middleware

    _human_decision(no_activity_yet)
    result = SimpleNamespace(content=[], structured_content={})

    warning_middleware.deliver("win-b", result, hooks=False)

    assert WORDS in result.structured_content["warnings_text"]
    [(_, _, _, delivered_at)] = _notices()
    assert delivered_at is not None


def test_addressed_stop_replaces_unaddressed_notice_with_same_words(no_activity_yet):
    _human_decision(no_activity_yet)
    b = add_activity(
        "summaryを作る", "d", ["domain:test"], related=[{"type": "topic", "ids": [no_activity_yet]}], check_in=False
    )["activity_id"]
    _sql("UPDATE sessions SET last_checkin_activity_id = ? WHERE session_id = 'win-b'", b)

    stop_notice_service.capture("win-a", b, status="shelved", description=None)

    assert _notices() == []
    assert stop_notice_hook.take("cli-b").count(f"「{WORDS}」") == 1


def test_addressed_stop_in_deny_mode_says_it_is_not_a_tool_failure(two_windows, monkeypatch):
    stop_notice_service.capture("win-a", two_windows, status="shelved", description=None)
    monkeypatch.setenv("CALM_STOP_NOTICE_MODE", "deny")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "cli-b", "tool_name": "Edit"})))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)

    stop_notice_hook.main()

    reason = json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecisionReason"]
    assert reason.startswith(stop_notice_hook.DENY_HEAD)


def test_prompt_with_stop_words_leaves_human_decision_and_notice_without_window_writing_one(no_activity_yet):
    n = stop_notice_service.capture_from_prompt("cli-a", WORDS)

    assert n == 1
    [(from_sid, to_sid, words, _)] = _notices()
    assert (from_sid, to_sid, words) == ("win-a", "win-b", WORDS)
    [(decided_by, chosen)] = _sql(
        "SELECT a.decided_by, a.chosen FROM asks a JOIN stop_notices n ON n.decision_id = a.promoted_decision_id"
    )
    assert (decided_by, chosen) == ("human", WORDS)
    # 窓Aが後から同じ指示の決定を書いても、窓Bへは1本のまま
    _human_decision(no_activity_yet)
    assert len(_notices()) == 1


def test_prompt_without_a_window_to_reach_writes_nothing(no_activity_yet):
    b = add_activity("別の仕事", "d", ["domain:test"], check_in=False)["activity_id"]
    _sql("UPDATE sessions SET last_checkin_activity_id = ? WHERE session_id = 'win-b'", b)
    before = _sql("SELECT COUNT(*) FROM decisions")[0][0]

    assert stop_notice_service.capture_from_prompt("cli-a", WORDS) == 0
    assert stop_notice_service.capture_from_prompt("cli-a", "summary に --json も付けて") == 0
    assert _sql("SELECT COUNT(*) FROM decisions")[0][0] == before
    assert _notices() == []


def test_window_whose_activity_is_a_partner_of_the_human_stop_decision_gets_notice(no_activity_yet):
    from unittest.mock import MagicMock

    import src.main as main_module

    other = add_topic(title="集計", description="d", tags=["domain:test"])["topic_id"]
    b = add_activity(
        "summaryを作る", "d", ["domain:test"], related=[{"type": "topic", "ids": [other]}], check_in=False
    )["activity_id"]
    old = main_module.add_decisions(
        [{"topic_id": other, "title": "summary を作る", "decision": "summary を作る", "reason": "経理"}], MagicMock()
    )["created"][0]["decision_id"]
    _sql("UPDATE sessions SET last_checkin_activity_id = ? WHERE session_id = 'win-b'", b)

    main_module.add_decisions([{
        "topic_id": no_activity_yet, "title": "summary は止める", "decision": "summary は止める", "reason": "人の指示",
        "supersedes": [old], "ask": {"decided_by": "human", "question": "summary を続けるか", "chosen": "止める"},
    }], MagicMock())

    assert [(t, w) for _, t, w, _ in _notices()] == [("win-b", WORDS)]
    # 窓Aがその作業を止めたら、作業に宛てた行に1本化する
    stop_notice_service.capture("win-a", b, status="shelved", description=None)
    assert _notices() == []


def test_first_prompt_before_the_window_row_exists_uses_the_hook_cwd(no_activity_yet):
    _sql("DELETE FROM sessions WHERE session_id = 'win-a'")

    assert stop_notice_service.capture_from_prompt("cli-a", WORDS) == 0
    assert stop_notice_service.capture_from_prompt("cli-a", WORDS, "/work/todo") == 1
    [(from_sid, to_sid, words, _)] = _notices()
    assert (from_sid, to_sid, words) == (None, "win-b", WORDS)


def test_prompt_capture_on_a_fresh_install_creates_no_db_file(tmp_path, monkeypatch):
    db = tmp_path / "none.db"
    monkeypatch.delenv("CALM_DB_PATH", raising=False)
    monkeypatch.setenv("DISCUSSION_DB_PATH", str(db))

    assert stop_notice_service.capture_from_prompt("cli-a", WORDS, "/work/todo") == 0
    assert not db.exists()


def _run_hook(monkeypatch, cli: str, tool_use_id: str, transcript) -> dict:
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps(
                {"session_id": cli, "tool_name": "Edit", "tool_use_id": tool_use_id, "transcript_path": str(transcript)}
            )
        ),
    )
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    stop_notice_hook.main()
    return json.loads(out.getvalue()).get("hookSpecificOutput", {})


def _write_lines(transcript, *entries: dict) -> None:
    with open(transcript, "a", encoding="utf-8") as f:
        for entry in entries:
            f.write(json.dumps(entry) + "\n")


def _tool_use(msg: str, tool_use_id: str) -> dict:
    return {"type": "assistant", "message": {"id": msg, "content": [{"type": "tool_use", "id": tool_use_id}]}}


def _tool_result(tool_use_id: str) -> dict:
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tool_use_id}]}}


@pytest.fixture
def denied_once(two_windows, monkeypatch, tmp_path):
    """拒否の形で、窓Bの応答（msg_1）の最初の書き換えが止める指示で拒否された。transcript にはまだ書かれていない。"""
    stop_notice_service.capture("win-a", two_windows, status="shelved", description=None)
    monkeypatch.setenv("CALM_STOP_NOTICE_MODE", "deny")
    transcript = tmp_path / "b.jsonl"
    _write_lines(transcript, {"type": "user", "message": {"content": "todo を作って"}})
    payload = _run_hook(monkeypatch, "cli-b", "toolu_first", transcript)
    assert payload["permissionDecision"] == "deny" and WORDS in payload["permissionDecisionReason"]
    return transcript


def _is_sibling_deny(payload: dict) -> bool:
    return payload.get("permissionDecision") == "deny" and payload["permissionDecisionReason"] == stop_notice_hook.SIBLING_DENY


def test_rest_of_the_response_is_denied_before_the_transcript_is_written(denied_once, monkeypatch):
    assert _is_sibling_deny(_run_hook(monkeypatch, "cli-b", "toolu_second", denied_once))
    assert _is_sibling_deny(_run_hook(monkeypatch, "cli-b", "toolu_third", denied_once))


def test_rest_of_the_response_is_denied_when_its_calls_are_already_written(denied_once, monkeypatch):
    _write_lines(
        denied_once,
        _tool_use("msg_1", "toolu_first"),
        _tool_use("msg_1", "toolu_second"),
        _tool_use("msg_1", "toolu_third"),
        _tool_result("toolu_first"),
    )

    assert _is_sibling_deny(_run_hook(monkeypatch, "cli-b", "toolu_second", denied_once))
    _write_lines(denied_once, _tool_result("toolu_second"))
    assert _is_sibling_deny(_run_hook(monkeypatch, "cli-b", "toolu_third", denied_once))


def test_rest_of_the_response_is_denied_when_only_the_denied_call_is_written(denied_once, monkeypatch):
    _write_lines(denied_once, _tool_use("msg_1", "toolu_first"), _tool_result("toolu_first"))

    assert _is_sibling_deny(_run_hook(monkeypatch, "cli-b", "toolu_second", denied_once))


def test_next_response_is_not_denied_when_its_call_is_written(denied_once, monkeypatch):
    _write_lines(
        denied_once,
        _tool_use("msg_1", "toolu_first"),
        _tool_result("toolu_first"),
        _tool_use("msg_2", "toolu_next"),
    )

    assert _run_hook(monkeypatch, "cli-b", "toolu_next", denied_once) == {}
    # 印は消えているので、同じ応答の行が後から読めても拒否しない
    assert _run_hook(monkeypatch, "cli-b", "toolu_later", denied_once) == {}


@pytest.mark.parametrize(
    "start_of_next",
    [{"type": "api-request"}, {"type": "assistant", "message": {"id": "msg_2", "content": [{"type": "thinking"}]}}],
)
def test_next_response_is_not_denied_before_its_call_is_written(denied_once, monkeypatch, start_of_next):
    _write_lines(denied_once, _tool_use("msg_1", "toolu_first"), _tool_result("toolu_first"), start_of_next)

    assert _run_hook(monkeypatch, "cli-b", "toolu_next", denied_once) == {}


def test_rest_of_the_response_is_not_denied_after_the_time_limit(denied_once, monkeypatch):
    import time

    real = time.time()
    monkeypatch.setattr(stop_notice_hook.time, "time", lambda: real + stop_notice_hook._SIBLING_DENY_MAX_SEC + 1)

    assert _run_hook(monkeypatch, "cli-b", "toolu_second", denied_once) == {}


def test_other_window_is_not_denied_after_a_denial(denied_once, monkeypatch, tmp_path):
    _sql("INSERT INTO sessions (session_id, id_kind, cli_session_id) VALUES ('win-c', 'bridge', 'cli-c')")

    assert _run_hook(monkeypatch, "cli-c", "toolu_c", tmp_path / "c.jsonl") == {}


def test_unaddressed_notice_with_several_candidates_leaves_no_sibling_denial(no_activity_yet, monkeypatch, tmp_path):
    _sql("INSERT INTO sessions (session_id, id_kind, cli_session_id, cwd) VALUES ('win-d', 'bridge', 'cli-d', ?)", CWD)
    _human_decision(no_activity_yet)
    monkeypatch.setenv("CALM_STOP_NOTICE_MODE", "deny")
    transcript = tmp_path / "b.jsonl"
    transcript.write_text("", encoding="utf-8")

    first = _run_hook(monkeypatch, "cli-b", "toolu_first", transcript)

    assert first.get("permissionDecision") is None and f"「{WORDS}」" in first["additionalContext"]
    assert _run_hook(monkeypatch, "cli-b", "toolu_second", transcript) == {}


def test_context_mode_leaves_no_sibling_denial(two_windows, monkeypatch, tmp_path):
    stop_notice_service.capture("win-a", two_windows, status="shelved", description=None)
    monkeypatch.setenv("CALM_STOP_NOTICE_MODE", "context")
    transcript = tmp_path / "b.jsonl"
    transcript.write_text("", encoding="utf-8")

    assert "additionalContext" in _run_hook(monkeypatch, "cli-b", "toolu_first", transcript)
    assert _run_hook(monkeypatch, "cli-b", "toolu_second", transcript) == {}


# --- 人の言葉の無い相手宛ての警告（CALMの道具を呼ばない窓にも届ける） ---


@pytest.fixture
def partner_line(temp_db):
    """窓Aの作業と窓Bの作業が同じ線にあり、窓Aが決定を書く。窓Bは CALM の道具を呼ばずに書き換えを続ける。"""
    from src.services.goal_service import set_goal

    root = add_activity("統合", "d", ["domain:test"], check_in=False)["activity_id"]
    a = add_activity("priorityを足す", "d", ["domain:test"], check_in=False)["activity_id"]
    b = add_activity("summaryを作る", "d", ["domain:test"], check_in=False)["activity_id"]
    set_goal(root, {"new": {"handle": "line-p", "statement": "s", "conditions": [
        {"statement": "a", "actor": "claude", "bound": {"type": "activity", "id": a}},
        {"statement": "b", "actor": "claude", "bound": {"type": "activity", "id": b}},
    ]}})
    for sid, cli, act in (("win-a", "cli-a", a), ("win-b", "cli-b", b)):
        _sql(
            "INSERT INTO sessions (session_id, id_kind, cli_session_id, last_checkin_activity_id) VALUES (?, 'bridge', ?, ?)",
            sid, cli, act,
        )
    topic = add_topic(title="todo", description="d", tags=["domain:test"])["topic_id"]
    return {"a": a, "b": b, "topic": topic}


def _decide_in_a(topic: int, decided_by: str) -> int:
    from src.services.decision_service import add_decisions

    text = "tasks.json の各タスクに priority を足す"
    item = {"topic_id": topic, "decision": text, "reason": "r",
            "ask": {"decided_by": decided_by, "question": "どうする？", "chosen": text}}
    result = add_decisions([item], caller_session_id="win-a")
    assert not result["errors"], result["errors"]
    return result["created"][0]["decision_id"]


def _partner_row(decision_id: int, activity_id: int):
    [row] = _sql(
        "SELECT id, human_words, delivered_session_id, missed_cause FROM warnings "
        "WHERE decision_id = ? AND role = 'partner' AND activity_id = ?",
        decision_id, activity_id,
    )
    return row


@pytest.mark.parametrize("mode", ["context", "deny"])
def test_partner_warning_reaches_rewriting_window_once_as_context_in_both_modes(partner_line, monkeypatch, tmp_path, mode):
    did = _decide_in_a(partner_line["topic"], "human")
    wid, words, _, _ = _partner_row(did, partner_line["b"])
    assert words is None
    monkeypatch.setenv("CALM_STOP_NOTICE_MODE", mode)
    transcript = tmp_path / "b.jsonl"
    transcript.write_text("")

    first = _run_hook(monkeypatch, "cli-b", "toolu_first", transcript)

    # 返事を求める警告は拒否しない。拒否の形でも文脈を足すだけで、書き換えは通る
    assert first.get("permissionDecision") is None
    text = first["additionalContext"]
    assert text.startswith("⚠️ [確かめ中の決定]")
    assert f"reply_warning(warning_id={wid}," in text and "作業「summaryを作る」" in text
    assert _partner_row(did, partner_line["b"])[2] == "win-b"
    # 同じ応答の次の書き換えも止めず、2度目は出さない
    assert _run_hook(monkeypatch, "cli-b", "toolu_second", transcript) == {}


def test_partner_warning_is_not_shown_to_the_window_that_wrote_the_decision(partner_line, monkeypatch, tmp_path):
    did = _decide_in_a(partner_line["topic"], "human")
    transcript = tmp_path / "a.jsonl"
    transcript.write_text("")

    assert _run_hook(monkeypatch, "cli-a", "toolu_a", transcript) == {}
    assert _partner_row(did, partner_line["b"])[2] is None


def test_partner_row_of_a_decision_without_human_voice_is_not_shown(partner_line, monkeypatch, tmp_path):
    did = _decide_in_a(partner_line["topic"], "claude")
    transcript = tmp_path / "b.jsonl"
    transcript.write_text("")

    assert _run_hook(monkeypatch, "cli-b", "toolu_first", transcript) == {}
    assert _partner_row(did, partner_line["b"])[2] is None


def test_stop_hook_shows_partner_warning_once_and_it_counts_as_received(partner_line, tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    from src.services import warning_service

    did = _decide_in_a(partner_line["topic"], "human")
    wid = _partner_row(did, partner_line["b"])[0]
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("")
    env = {**os.environ, "HOOK_STATE_DIR": str(tmp_path / "state")}
    root = Path(__file__).resolve().parents[2]

    def run() -> dict:
        p = subprocess.run(
            [sys.executable, "hooks/stop_hook.py"],
            input=json.dumps({"session_id": "cli-b", "transcript_path": str(transcript)}),
            capture_output=True, text=True, cwd=root, env=env,
        )
        return json.loads(p.stdout.strip())

    first = run()
    assert first["decision"] == "block" and f"reply_warning(warning_id={wid}," in first["reason"]
    assert "reply_warning(warning_id" not in run().get("reason", "")
    # 届いた後に返事のないまま終えた分は「届く前に終えた」ではなく「受けたのに返さなかった」と数える
    with contextlib.closing(get_connection()) as conn:
        warning_service.count_unanswered(conn, ["win-b"], partner_line["b"])
        conn.commit()
    assert _partner_row(did, partner_line["b"])[3] == "received_no_reply"
