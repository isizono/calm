"""hooks/absent_ask_hook.py / absent_ask_session_end_hook.py の単体テスト。

DBは実SQLite（temp_db）。main()のsleep/now引数を差し替えて時間経過を再現する。
"""
import io
import json
import sqlite3
from unittest.mock import patch

import pytest

from hooks import absent_ask_hook as hook
from hooks import absent_ask_session_end_hook as end_hook
from hooks.hook_state import HookState
from src.services import ask_service
from src.services.activity_service import add_activity, update_activity

SESSION = "sess-absent"

REQUEST_MESSAGE = "テストを直しました。\n\n## 依頼\n- 本番の設定を変えてよいか教えてください"


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch, temp_db, disable_embedding):
    monkeypatch.setenv("HOOK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CALM_DB_PATH", temp_db)
    monkeypatch.delenv("CLAUDE_PID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ATTENDED", raising=False)
    monkeypatch.delenv("CALM_ABSENT_ASK_MINUTES", raising=False)
    original = HookState.BASE_DIR
    HookState.BASE_DIR = tmp_path / "state"
    HookState.BASE_DIR.mkdir(parents=True, exist_ok=True)
    yield
    HookState.BASE_DIR = original


def _checked_in_activity() -> int:
    act = add_activity(
        title="設定を直す", description="d", tags=["domain:test"], check_in=False
    )["activity_id"]
    HookState(SESSION).set_checked_in_activity(act)
    return act


def _clock(*side_effects, start=1000.0, step=60.0):
    """sleepのたびに時計をstep秒進め、side_effectsを順に1つずつ実行する。"""
    clock = [start]
    calls = []

    def _sleep(_seconds):
        calls.append(_seconds)
        idx = len(calls) - 1
        if idx < len(side_effects) and side_effects[idx] is not None:
            side_effects[idx]()
        clock[0] += step
        if len(calls) > 10000:
            raise RuntimeError("runaway wait")

    _sleep.calls = calls
    return _sleep, (lambda: clock[0])


def _run_stop(payload: dict, *, sleep, now) -> tuple[int, str]:
    stderr = io.StringIO()
    with patch.object(hook.sys, "stdin", io.StringIO(json.dumps(payload))), \
         patch.object(hook.sys, "stderr", stderr):
        code = hook.main(sleep=sleep, now=now)
    return code, stderr.getvalue()


def _stop_payload(message: str | None = REQUEST_MESSAGE, **extra) -> dict:
    payload = {"session_id": SESSION, "hook_event_name": "Stop", "cwd": "/work"}
    if message is not None:
        payload["last_assistant_message"] = message
    payload.update(extra)
    return payload


def _asks(db_path: str) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT id, question, status, notify_wanted FROM asks ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


class TestExtractRequest:
    @pytest.mark.parametrize(
        "message",
        [
            "本文\n\n## 依頼\n- Aを決めてください",
            "本文\n\n**依頼**\n- Aを決めてください",
            "本文\n\n【依頼】\n- Aを決めてください",
            "本文\n\n依頼:\n- Aを決めてください",
        ],
    )
    def test_heading_forms(self, message):
        assert hook.extract_request(message) == "- Aを決めてください"

    def test_inline_form(self):
        assert hook.extract_request("本文\n依頼: Aを決めてください") == "Aを決めてください"

    def test_question_in_body_is_not_a_request(self):
        assert hook.extract_request("Aにしますか？Bにしますか？\n進めておきます。") is None

    def test_sentence_starting_with_keyword_is_not_a_request(self):
        assert hook.extract_request("依頼された件は終わりました。") is None

    def test_empty_section_is_none(self):
        assert hook.extract_request("本文\n## 依頼\n") is None

    def test_last_section_wins(self):
        msg = "## 依頼\n古い\n\n本文\n## 依頼\n新しい"
        assert hook.extract_request(msg) == "新しい"


class TestLastAssistantText:
    def test_reads_last_assistant_text_after_last_prompt(self, tmp_path):
        path = tmp_path / "t.jsonl"
        entries = [
            {"type": "user", "message": {"content": "やって"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "途中"}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "最後\n## 依頼\nX"}]}},
        ]
        path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries))
        assert hook.last_assistant_text(str(path)) == "最後\n## 依頼\nX"

    def test_none_when_prompt_is_last(self, tmp_path):
        path = tmp_path / "t.jsonl"
        path.write_text(json.dumps({"type": "user", "message": {"content": "hi"}}))
        assert hook.last_assistant_text(str(path)) is None


class TestCreatesAskWhenUserStaysAway:
    def test_creates_ask_after_threshold_and_wakes_on_answer(self, temp_db):
        act = _checked_in_activity()
        created = {}

        def _answer():
            ask_id = HookState(SESSION).get_absent_ask_ids()[0]
            created["id"] = ask_id
            ask_service.answer_ask(ask_id, "変えてよい")

        # 15分=15回のsleep(60秒刻み)で閾値。16回目のsleepの中で回答する
        sleep, now = _clock(*([None] * 15), _answer)
        code, stderr = _run_stop(_stop_payload(), sleep=sleep, now=now)

        assert code == 2
        assert f"#{created['id']}" in stderr
        ask = ask_service.get_asks(ids=[created["id"]], status=None)["asks"][0]
        assert ask["question"] == "- 本番の設定を変えてよいか教えてください"
        assert "stop-escalation" in ask["tags"]
        assert "domain:test" in ask["tags"]
        assert [b["title"] for b in ask["blocks"]] == ["設定を直す"]
        assert "15分返事が無かった" in ask["context"]
        assert ask["requesters"] == [SESSION]
        state = HookState(SESSION)
        assert state.get_tracked_ask_ids() == []
        assert state.get_absent_ask_ids() == []
        assert act

    def test_no_request_section_does_nothing(self, temp_db):
        _checked_in_activity()
        sleep, now = _clock()
        code, _ = _run_stop(_stop_payload("終わりました。"), sleep=sleep, now=now)
        assert code == 0
        assert sleep.calls == []
        assert _asks(temp_db) == []

    def test_without_checked_in_activity_does_nothing(self, temp_db):
        sleep, now = _clock()
        code, _ = _run_stop(_stop_payload(), sleep=sleep, now=now)
        assert code == 0
        assert _asks(temp_db) == []

    def test_completed_activity_does_nothing(self, temp_db):
        act = _checked_in_activity()
        update_activity(act, status="completed")
        sleep, now = _clock()
        code, _ = _run_stop(_stop_payload(), sleep=sleep, now=now)
        assert code == 0
        assert _asks(temp_db) == []

    def test_threshold_zero_disables(self, temp_db, monkeypatch):
        _checked_in_activity()
        monkeypatch.setenv("CALM_ABSENT_ASK_MINUTES", "0")
        sleep, now = _clock()
        code, _ = _run_stop(_stop_payload(), sleep=sleep, now=now)
        assert code == 0
        assert sleep.calls == []
        assert HookState(SESSION).get_absent_ask_pending() is None

    def test_subagent_and_unattended_do_nothing(self, temp_db, monkeypatch):
        _checked_in_activity()
        sleep, now = _clock()
        assert _run_stop(_stop_payload(agent_type="x"), sleep=sleep, now=now)[0] == 0
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ATTENDED", "0")
        assert _run_stop(_stop_payload(), sleep=sleep, now=now)[0] == 0
        assert sleep.calls == []

    def test_replaces_previous_auto_ask(self, temp_db):
        _checked_in_activity()
        first = {}

        def _stop_after_creation():
            first["id"] = HookState(SESSION).get_absent_ask_ids()[0]
            HookState(SESSION).set_absent_ask_gen("next")  # 次のStopが来た

        # 1回目: 閾値で作って、回答待ちの間に世代が変わっても待ち続ける。claude終了で抜ける
        sleep, now = _clock(*([None] * 15), _stop_after_creation, None)
        with patch.object(hook, "_ask_status", side_effect=["open", "open", "withdrawn"]):
            _run_stop(_stop_payload(), sleep=sleep, now=now)
        # 2回目: 新しい依頼で作り直すと、前の自動askは取り下げられる
        sleep, now = _clock(*([None] * 15), None)
        with patch.object(hook, "_ask_status", return_value="withdrawn"):
            _run_stop(
                _stop_payload("続き\n## 依頼\n別のこと"), sleep=sleep, now=now
            )
        rows = _asks(temp_db)
        assert [(r[1], r[2]) for r in rows] == [
            ("- 本番の設定を変えてよいか教えてください", "withdrawn"),
            ("別のこと", "open"),
        ]


class TestUserComesBack:
    def test_new_generation_stops_waiting_before_creation(self, temp_db):
        _checked_in_activity()
        sleep, now = _clock(lambda: hook.on_user_returned(SESSION))
        code, _ = _run_stop(_stop_payload(), sleep=sleep, now=now)
        assert code == 0
        assert _asks(temp_db) == []
        assert len(sleep.calls) == 1

    def test_user_return_withdraws_open_auto_ask(self, temp_db):
        _checked_in_activity()
        sleep, now = _clock(*([None] * 15), lambda: hook.on_user_returned(SESSION))
        code, stderr = _run_stop(_stop_payload(), sleep=sleep, now=now)
        assert code == 0
        assert stderr == ""
        rows = _asks(temp_db)
        assert len(rows) == 1 and rows[0][2] == "withdrawn"
        assert HookState(SESSION).get_tracked_ask_ids() == []


class TestSessionEnds:
    def test_claude_exit_while_waiting_creates_silent_ask(self, temp_db, monkeypatch):
        _checked_in_activity()
        monkeypatch.setenv("CLAUDE_PID", "999999")
        alive = iter([True, True, False])
        monkeypatch.setattr(hook, "is_process_alive", lambda _pid: next(alive))
        sleep, now = _clock()
        code, _ = _run_stop(_stop_payload(), sleep=sleep, now=now)
        assert code == 0
        rows = _asks(temp_db)
        assert len(rows) == 1
        assert rows[0][2] == "open" and rows[0][3] == 0

    def _run_end(self, reason: str) -> int:
        payload = {"session_id": SESSION, "hook_event_name": "SessionEnd", "reason": reason}
        with patch.object(end_hook.sys, "stdin", io.StringIO(json.dumps(payload))):
            return end_hook.main()

    def _leave_pending(self):
        state = HookState(SESSION)
        state.set_absent_ask_gen("g1")
        state.set_absent_ask_pending(
            {"gen": "g1", "request": "Aを決めて", "message": "m\n## 依頼\nAを決めて", "cwd": "/w", "minutes": 15}
        )

    def test_session_end_turns_pending_request_into_silent_ask(self, temp_db):
        _checked_in_activity()
        self._leave_pending()
        assert self._run_end("prompt_input_exit") == 0
        rows = _asks(temp_db)
        assert [(r[1], r[2], r[3]) for r in rows] == [("Aを決めて", "open", 0)]
        ask = ask_service.get_asks(ids=[rows[0][0]], status=None)["asks"][0]
        assert "セッションが終わった" in ask["context"]
        assert HookState(SESSION).get_absent_ask_pending() is None

    def test_clear_does_not_create(self, temp_db):
        _checked_in_activity()
        self._leave_pending()
        assert self._run_end("clear") == 0
        assert _asks(temp_db) == []

    def test_pending_is_claimed_once(self, temp_db):
        _checked_in_activity()
        self._leave_pending()
        assert hook.create_auto_ask(SESSION, "g1", notify=False) is not None
        assert hook.create_auto_ask(SESSION, "g1", notify=False) is None
        assert len(_asks(temp_db)) == 1
