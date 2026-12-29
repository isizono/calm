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
from hooks import ask_notify_section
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
    # 時計を60秒刻みで進めるテストは15分を前提に組んであるので、待ち時間は15分に固定する
    # （既定値は台帳との一致をTestDefaultMinutesで確かめる）
    monkeypatch.setenv("CALM_ABSENT_ASK_MINUTES", "15")
    # 依頼欄の自動askはベータ機能。このファイルは機能を有効にした前提で確かめる
    monkeypatch.setenv("CALM_BETA", "absent-ask")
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


def _leave_pending(request: str = "Aを決めて", gen: str = "g1") -> None:
    """Stop hookが依頼を見つけて待ち始めた状態を作る。"""
    state = HookState(SESSION)
    state.set_absent_ask_gen(gen)
    state.set_absent_ask_pending(
        {"gen": gen, "request": request, "message": f"m\n## 依頼\n{request}", "cwd": "/w", "minutes": 15}
    )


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

    def test_decision_line_inside_a_request_section_keeps_the_whole_section(self):
        message = (
            "直しました。\n\n## 依頼\n"
            "calmのfix/xブランチで請求書の送付を止めています。\n"
            "決めてほしいこと: 今月分を送るか来月に回すか\n"
            "A: 送る\nB: 待つ\nおすすめ: A"
        )
        request = hook.extract_request(message)
        assert request.startswith("calmのfix/xブランチで請求書の送付を止めています。")
        assert "決めてほしいこと: 今月分を送るか来月に回すか" in request
        assert hook.extract_choices(request) == ["A: 送る", "B: 待つ"]

    def test_decision_line_does_not_reach_back_past_the_nearest_heading(self):
        message = (
            "確認事項:\n- 前提をそろえた\n\n"
            "**報告**\n長い報告の本文。\nここも報告。\n\n"
            "判断待ち: Aでよいか"
        )
        assert hook.extract_request(message) == "Aでよいか"

    def test_decision_line_under_another_heading_stays_inline(self):
        message = "## 依頼\n- 別件\n\n## 結果\n報告の本文。\n判断待ち: Aでよいか"
        assert hook.extract_request(message) == "Aでよいか"

    def test_inline_form(self):
        assert hook.extract_request("本文\n依頼: Aを決めてください") == "Aを決めてください"

    def test_question_in_body_is_not_a_request(self):
        msg = "Aにしますか？Bにしますか？\n\nAで進めておきます。"
        assert hook.extract_request(msg) is None

    def test_last_paragraph_question_is_a_request(self):
        msg = "テストを直しました。\n\n本番の設定も変えてよい？"
        assert hook.extract_request(msg) == "本番の設定も変えてよい？"

    def test_quoted_question_mark_is_not_a_request(self):
        assert hook.extract_request("直しました。\n\n画面の文言を「保存する？」にしました。") is None

    def test_report_heading_blocks_paragraph_fallback(self):
        assert hook.extract_request("## まとめ\n\nどれも直りました。次はどうする？") is None

    @pytest.mark.parametrize(
        "body",
        ["なし", "- なし", "特になし", "ありません。", "特にありません", "ないです",
         "今のところなし", "なし（このまま進めます）"],
    )
    def test_none_section_is_none(self, body):
        assert hook.extract_request(f"本文\n\n## 依頼\n{body}") is None

    def test_section_stops_at_next_heading(self):
        msg = "本文\n## 依頼\nAを決めて\n\n## 補足\n長い補足"
        assert hook.extract_request(msg) == "Aを決めて"

    def test_inline_none_followed_by_paragraph(self):
        assert hook.extract_request("本文\n依頼: なし\n\n以上で完了です。") is None

    def test_inline_body_stops_at_blank_line_and_next_label(self):
        assert hook.extract_request("質問: Aでいい？\n回答: Aにした") == "Aでいい？"
        assert hook.extract_request("依頼: Aを決めて\n\n以上です。") == "Aを決めて"

    def test_bare_keyword_line_is_not_a_heading(self):
        assert hook.extract_request("質問\nこの件は片付いた。") is None

    @pytest.mark.parametrize(
        "last",
        ["方針はもう決めてある。", "これでいいはず。", "詳細は https://example.com/?x=1 にある。",
         "なぜ落ちたのか？ 原因は設定の抜けだった。", "してほしいと言っていた整理を終えた。"],
    )
    def test_paragraph_fallback_ignores_non_requests(self, last):
        assert hook.extract_request(f"作業しました。\n\n{last}") is None

    @pytest.mark.parametrize(
        "last", ["どっちにする？", "Aで進めていいか教えてください。", "どれにするか決めてほしいな"]
    )
    def test_paragraph_fallback_picks_requests(self, last):
        assert hook.extract_request(f"作業しました。\n\n{last}") == last

    @pytest.mark.parametrize("heading", ["## 確認のお願い", "## 判断してほしいこと", "**質問**"])
    def test_keyword_variants(self, heading):
        assert hook.extract_request(f"本文\n\n{heading}\nAかBか") == "AかBか"

    def test_sentence_starting_with_keyword_is_not_a_request(self):
        assert hook.extract_request("依頼された件は終わりました。") is None

    def test_empty_section_is_none(self):
        assert hook.extract_request("本文\n## 依頼\n") is None

    @pytest.mark.parametrize(
        "message",
        [
            "本文\n\n## 依頼\n宛先: 別の窓のClaude\n移行の手順を確かめてほしい",
            "本文\n\n## 依頼\n\n**宛先**：Codex\nA: 読む\nB: 読まない",
            "本文\n\n## 依頼\n**宛先:** Claude\n手順を見て",
            "本文\n\n## 依頼\n`宛先: Claude`\n手順を見て",
            "本文\n\n## 依頼\n- 宛先: 移行担当の窓\n手順を見て",
            "本文\n\n## 依頼\n宛先: Claude、Codex\n手順を見て",
            "本文\n\n依頼:\n宛先: Claude\n手順を確かめてください",
            "本文\n\n宛先: Claude\n依頼: 手順を確かめてください",
            "直しました。\n\n宛先: Claude\n手順を確かめてもらえますか？",
        ],
    )
    def test_request_only_to_claude_is_not_picked(self, message):
        assert hook.extract_request(message) is None

    @pytest.mark.parametrize(
        "body",
        [
            "移行の手順を確かめてほしい",
            "宛先: 窓口の担当\n確かめて",
            "宛先: 同窓会の幹事\n確かめて",
            "宛先: Claudeとユーザー\n確かめて",
            "宛先: Claudeと運営\n確かめて",
            "宛先: いしぞのさん、Claude\n確かめて",
            "宛先: Claude Code担当の田中\n確かめて",
            "宛先: このセッションを開いている方\n確かめて",
            "公開してよいか\n宛先: Claude\n手順を確かめて",
            "宛先: Claude\n手順を確かめて\n\n公開してもいいですか？",
            "宛先: Claude\n手順を確かめて\nユーザーへ: 公開してよいか教えて",
            "宛先: Claude\n手順を確かめて\n確認事項: 公開してよいか",
            "宛先: Claude\n手順を確かめて\n決めてもらいたいこと: 公開してよいか",
            "宛先: Claude\n手順を確かめて\n### いしぞのさんへ\n公開してよいか",
            "宛先: Claude\n手順を確かめて\n宛先: あなた\n公開してよいか",
        ],
    )
    def test_request_that_may_be_for_a_human_is_picked(self, body):
        assert hook.extract_request(f"本文\n\n## 依頼\n{body}") == body

    @pytest.mark.parametrize(
        "message, expected",
        [
            ("宛先: Claude\n\n決めてほしいこと: 公開してよいか", "公開してよいか"),
            ("宛先: Claude\n決めてほしいこと: 公開してよいか", "公開してよいか"),
            ("送信しました。\n- 件名: x\n- 宛先: Claude Code\n依頼: 公開してよいか", "公開してよいか"),
            ("## 送ったもの\n宛先: 別の窓のClaude\n\n依頼: 公開してよいか", "公開してよいか"),
            ("宛先: Claude\n依頼: 手順を見て\n\n公開してもいいですか？", "手順を見て"),
        ],
    )
    def test_human_request_near_an_addressee_line_is_picked(self, message, expected):
        assert hook.extract_request(message) == expected

    def test_claude_only_section_keeps_an_earlier_human_section(self):
        message = "## 依頼\n公開してよいか\n\n## お願い\n宛先: Claude\n手順を確かめて"
        assert hook.extract_request(message) == "公開してよいか"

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

    def test_reads_codex_transcript(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CALM_HARNESS", "codex")
        path = tmp_path / "rollout.jsonl"
        items = [
            {"type": "UserMessage", "id": "1", "content": [{"type": "text", "text": "やって"}]},
            {"type": "AgentMessage", "id": "2", "content": [{"type": "Text", "text": "## 依頼\nX"}]},
        ]
        path.write_text("\n".join(
            json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": i}}) for i in items))
        assert hook.last_assistant_text(str(path)) == "## 依頼\nX"

    def test_reads_only_the_tail_of_a_long_transcript(self, tmp_path, monkeypatch):
        path = tmp_path / "t.jsonl"
        old = json.dumps({"type": "assistant", "message": {"content": "前"}}) + "\n"
        last = json.dumps({"type": "assistant", "message": {"content": "後"}}, ensure_ascii=False) + "\n"
        path.write_text(old * 20_000 + last, encoding="utf-8")
        harness = type(hook.select_harness())
        parsed, to_entry = [], harness.to_entry
        monkeypatch.setattr(harness, "to_entry", staticmethod(lambda raw: parsed.append(raw) or to_entry(raw)))
        assert hook.last_assistant_text(str(path)) == "後"
        assert len(parsed) == 1


def _auto_ids() -> list[int]:
    return hook.open_auto_ask_ids(SESSION)


QUESTION = "（設定を直す）- 本番の設定を変えてよいか教えてください"


class TestCreatesAskWhenUserStaysAway:
    def test_creates_ask_after_threshold_and_wakes_on_answer(self, temp_db):
        act = _checked_in_activity()
        created = {}

        def _answer():
            ask_id = _auto_ids()[0]
            created["id"] = ask_id
            ask_service.answer_ask(ask_id, "変えてよい")

        # 15分=15回のsleep(60秒刻み)で閾値。16回目のsleepの中で回答する
        sleep, now = _clock(*([None] * 15), _answer)
        code, stderr = _run_stop(_stop_payload(), sleep=sleep, now=now)

        assert code == 2
        assert f"#{created['id']}" in stderr
        ask = ask_service.get_asks(ids=[created["id"]], status=None)["asks"][0]
        assert ask["question"] == QUESTION
        assert "stop-escalation" in ask["tags"]
        assert "domain:test" in ask["tags"]
        assert [b["title"] for b in ask["blocks"]] == ["設定を直す"]
        assert "15分返事が無かった" in ask["context"]
        assert ask["requesters"] == [SESSION]
        state = HookState(SESSION)
        assert state.get_tracked_ask_ids() == []
        assert act

    def test_no_wake_when_already_reported_on_next_prompt(self, temp_db):
        _checked_in_activity()

        def _answer_and_report():
            ask_id = _auto_ids()[0]
            ask_service.answer_ask(ask_id, "変えてよい")
            HookState(SESSION).mark_asks_delivered([ask_id])  # 一覧で先に知らせた

        sleep, now = _clock(*([None] * 15), _answer_and_report)
        code, stderr = _run_stop(_stop_payload(), sleep=sleep, now=now)
        assert code == 0
        assert stderr == ""

    def test_request_only_to_claude_does_nothing(self, temp_db):
        _checked_in_activity()
        sleep, now = _clock()
        code, _ = _run_stop(_stop_payload("## 依頼\n宛先: 別の窓のClaude\n手順を確かめて"), sleep=sleep, now=now)
        assert code == 0
        assert sleep.calls == []
        assert _asks(temp_db) == []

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
            first["id"] = _auto_ids()[0]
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
            (QUESTION, "withdrawn"),
            ("（設定を直す）別のこと", "open"),
        ]

    def test_same_request_again_keeps_one_open_ask(self, temp_db):
        _checked_in_activity()
        for _ in range(2):
            sleep, now = _clock(*([None] * 15), None)
            with patch.object(hook, "_ask_status", return_value="withdrawn"):
                _run_stop(_stop_payload(), sleep=sleep, now=now)
        rows = _asks(temp_db)
        assert [(r[1], r[2]) for r in rows] == [(QUESTION, "open")]

    def test_does_not_take_over_another_sessions_ask(self, temp_db):
        act = _checked_in_activity()
        other = ask_service.add_ask(
            QUESTION, blocks=[act], tags=["domain:test"], session_id="other-session"
        )["id"]
        sleep, now = _clock(*([None] * 15), lambda: hook.on_user_returned(SESSION))
        _run_stop(_stop_payload(), sleep=sleep, now=now)
        rows = {r[0]: r[2] for r in _asks(temp_db)}
        assert rows == {other: "open"}
        assert _auto_ids() == []

    def test_failed_creation_keeps_pending(self, temp_db, monkeypatch):
        _checked_in_activity()
        state = HookState(SESSION)
        state.set_absent_ask_gen("g1")
        pending = {"gen": "g1", "request": "Aを決めて", "message": "m", "cwd": "/w", "minutes": 15}
        state.set_absent_ask_pending(pending)
        monkeypatch.setattr(
            ask_service, "add_ask", lambda *a, **k: {"error": {"code": "DATABASE_ERROR", "message": "x"}}
        )
        assert hook.create_auto_ask(SESSION, "g1", session_ended=True) is None
        assert state.get_absent_ask_pending() == pending

    def test_user_returning_during_creation_withdraws(self, temp_db, monkeypatch):
        _checked_in_activity()
        state = HookState(SESSION)
        state.set_absent_ask_gen("g1")
        state.set_absent_ask_pending(
            {"gen": "g1", "request": "Aを決めて", "message": "m", "cwd": "/w", "minutes": 15}
        )
        real_add = ask_service.add_ask

        def _add_then_user_returns(*a, **k):
            result = real_add(*a, **k)
            hook.on_user_returned(SESSION)
            return result

        monkeypatch.setattr(ask_service, "add_ask", _add_then_user_returns)
        assert hook.create_auto_ask(SESSION, "g1") is None
        assert [r[2] for r in _asks(temp_db)] == ["withdrawn"]


class TestNonHumanTurn:
    def test_request_survives_a_background_report_turn(self, temp_db):
        """裏の作業の報告ターンをはさんでも、前の依頼を待ち始めた時刻ごと引き継ぐ。"""
        _checked_in_activity()
        # 1回目のStop: 依頼を置いて5分待ったところで次のStop（報告への応答）が来る
        holder = {}

        def _next_stop():
            sleep2, now2 = _clock(*([None] * 9), None, start=1000.0 + 5 * 60)
            with patch.object(hook, "_ask_status", return_value="withdrawn"):
                holder["code"] = _run_stop(_stop_payload("報告を読みました。"), sleep=sleep2, now=now2)[0]
            holder["sleeps"] = len(sleep2.calls)

        sleep, now = _clock(*([None] * 4), _next_stop, start=1000.0)
        code, _ = _run_stop(_stop_payload(), sleep=sleep, now=now)
        assert code == 0  # 世代が変わったので1回目は降りる
        rows = _asks(temp_db)
        assert [(r[1], r[2]) for r in rows] == [(QUESTION, "open")]
        # 2回目は残り10分（60秒×10回）だけ待って作る
        assert holder["sleeps"] == 10

    def test_claude_only_request_keeps_the_earlier_human_one(self, temp_db):
        """Claude宛てだけの依頼で終わるターンをはさんでも、人への依頼は待ち続ける。"""
        _checked_in_activity()
        holder = {}

        def _next_stop():
            sleep2, now2 = _clock(*([None] * 9), None, start=1000.0 + 5 * 60)
            with patch.object(hook, "_ask_status", return_value="withdrawn"):
                _run_stop(_stop_payload("## 依頼\n宛先: Claude\n手順を確かめて"), sleep=sleep2, now=now2)
            holder["sleeps"] = len(sleep2.calls)

        sleep, now = _clock(*([None] * 4), _next_stop, start=1000.0)
        _run_stop(_stop_payload(), sleep=sleep, now=now)
        assert [(r[1], r[2]) for r in _asks(temp_db)] == [(QUESTION, "open")]
        assert holder["sleeps"] == 10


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
    def test_claude_exit_while_waiting_creates_notifying_ask(self, temp_db, monkeypatch):
        _checked_in_activity()
        monkeypatch.setenv("CLAUDE_PID", "999999")
        alive = iter([True, True, False])
        monkeypatch.setattr(hook, "is_process_alive", lambda _pid: next(alive))
        sleep, now = _clock()
        code, _ = _run_stop(_stop_payload(), sleep=sleep, now=now)
        assert code == 0
        rows = _asks(temp_db)
        assert len(rows) == 1
        # 回答はこの作業で最後に動いた窓が拾う（終わった窓は起こせない）ので通知を望む
        assert rows[0][2] == "open" and rows[0][3] == 1
        assert HookState(SESSION).get_tracked_ask_ids() == []

    def _run_end(self, reason: str) -> int:
        payload = {"session_id": SESSION, "hook_event_name": "SessionEnd", "reason": reason}
        with patch.object(end_hook.sys, "stdin", io.StringIO(json.dumps(payload))):
            return end_hook.main()

    def _leave_pending(self):
        _leave_pending()

    def test_session_end_turns_pending_request_into_notifying_ask(self, temp_db):
        _checked_in_activity()
        self._leave_pending()
        assert self._run_end("prompt_input_exit") == 0
        rows = _asks(temp_db)
        assert [(r[1], r[2], r[3]) for r in rows] == [("（設定を直す）Aを決めて", "open", 1)]
        ask = ask_service.get_asks(ids=[rows[0][0]], status=None)["asks"][0]
        assert "セッションが終わった" in ask["context"]
        assert HookState(SESSION).get_absent_ask_pending() is None

    def test_clear_does_not_create(self, temp_db):
        _checked_in_activity()
        self._leave_pending()
        assert self._run_end("clear") == 0
        assert _asks(temp_db) == []
        assert HookState(SESSION).get_absent_ask_pending() is None

    def test_clear_withdraws_open_auto_ask(self, temp_db):
        _checked_in_activity()
        self._leave_pending()
        hook.create_auto_ask(SESSION, "g1")
        assert self._run_end("clear") == 0
        assert [r[2] for r in _asks(temp_db)] == ["withdrawn"]

    def test_pending_is_claimed_once(self, temp_db):
        _checked_in_activity()
        self._leave_pending()
        assert hook.create_auto_ask(SESSION, "g1", session_ended=True) is not None
        assert hook.create_auto_ask(SESSION, "g1", session_ended=True) is None
        assert len(_asks(temp_db)) == 1


class TestYieldsToLastWindow:
    def test_auto_ask_answer_goes_to_newer_window_then_stops(self, temp_db):
        from hooks import ask_wake

        act = _checked_in_activity()
        other = {}
        clock = {}

        def _answer():
            ask_id = _auto_ids()[0]
            other["id"] = ask_id
            ask_wake.register_waiter(act, "sess-other", "go", clock["now"]())
            ask_service.answer_ask(ask_id, "変えてよい")

        def _other_wakes():
            t = clock["now"]() + 30
            ask_wake.beat(act, "sess-other", "go", t, t)
            assert ask_wake.decide_for_waiter(other["id"], [act], "sess-other", "go", t) == "wake"

        def _beat():
            # 時計はこの直後に1周ぶん進むので、その先の時刻で生存の印を付ける
            t = clock["now"]() + 30
            ask_wake.beat(act, "sess-other", "go", t, t)

        effects = [None] * 15 + [_answer, _beat, _other_wakes]
        sleep, now = _clock(*effects)
        clock["now"] = now
        code, stderr = _run_stop(_stop_payload(), sleep=sleep, now=now)
        assert (code, stderr) == (0, "")
        assert other["id"] not in HookState(SESSION).get_delivered_ask_ids()


class TestDefaultMinutes:
    def test_default_matches_the_registry(self, monkeypatch):
        # 台帳（設定一覧・docsの表の元）とフックの既定値がずれていないこと
        from src.config_registry import ENV_VARS

        registered = next(v.default for v in ENV_VARS if v.name == "CALM_ABSENT_ASK_MINUTES")
        monkeypatch.delenv("CALM_ABSENT_ASK_MINUTES", raising=False)
        assert hook.threshold_minutes() == int(registered)


class TestExtractChoices:
    def test_choice_lines_become_labels(self):
        request = (
            "PRを作ってよいか決めてください。\n"
            "- A: このままpushしてPRを作る — 良い点：今日レビューに出せる / 悪い点：diff未確認\n"
            "- B: diffを見てから作る — 良い点：安全 / 悪い点：半日遅れる\n"
            "おすすめ: B"
        )
        assert hook.extract_choices(request) == [
            "A: このままpushしてPRを作る",
            "B: diffを見てから作る",
        ]

    def test_bold_and_fullwidth_colon(self):
        request = "**A**：残す\n**B**：消す\n**C**：stgだけ残す\n**D**：保留\n**E**：聞き直す"
        assert hook.extract_choices(request) == ["A: 残す", "B: 消す", "C: stgだけ残す", "D: 保留"]

    def test_single_choice_is_not_choices(self):
        assert hook.extract_choices("- A: 残す\nどうしますか？") is None

    def test_plain_request_has_no_choices(self):
        assert hook.extract_choices("- 本番の設定を変えてよいか教えてください") is None

    def test_long_label_is_cut_to_100(self):
        request = "- A: " + "あ" * 200 + "\n- B: 短い"
        labels = hook.extract_choices(request)
        assert labels is not None and len(labels[0]) == 100 and labels[0].endswith("…")


class TestRepoNameFromRemote:
    """実際のgitで場所を取る経路は tests/e2e/test_absent_ask_git_location.py で確かめる。"""

    @pytest.mark.parametrize(
        "url",
        [
            "git@github.com:acme/infra.git",
            "https://github.com/acme/infra",
            "https://github.com/acme/infra.git/",
            "ssh://git@github.com/acme/infra.git",
        ],
    )
    def test_owner_and_name(self, url):
        assert hook.repo_name_from_remote(url) == "acme/infra"

    def test_credentials_in_url_are_dropped(self):
        assert hook.repo_name_from_remote("https://user:ghp_SECRET@github.com/acme/infra.git") == "acme/infra"

    def test_unrecognised_url(self):
        assert hook.repo_name_from_remote("not a url") is None


class TestAskBody:
    """自動askを、その問いだけ読んで判断できる形で組む。"""

    def _create(self, pending_extra: dict, *, description: str = "d") -> dict:
        act = add_activity(
            title="設定を直す", description=description, tags=["domain:test"], check_in=False
        )["activity_id"]
        state = HookState(SESSION)
        state.set_checked_in_activity(act)
        state.set_absent_ask_gen("g1")
        state.set_absent_ask_pending(
            {"gen": "g1", "message": "本文\n## 依頼\n…", "cwd": "/w", "minutes": 10, **pending_extra}
        )
        ask_id = hook.create_auto_ask(SESSION, "g1")
        assert ask_id is not None
        return ask_service.get_asks(ids=[ask_id], status=None)["asks"][0]

    def test_question_head_has_activity_repo_and_branch(self, temp_db):
        ask = self._create({"request": "PRを作ってよいか", "repo": "acme/infra", "branch": "feat/x"})
        assert ask["question"] == "（設定を直す｜acme/infra・feat/x）PRを作ってよいか"

    def test_question_head_without_repo(self, temp_db):
        ask = self._create({"request": "PRを作ってよいか"})
        assert ask["question"] == "（設定を直す）PRを作ってよいか"

    def test_context_follows_ask_compose_layout(self, temp_db):
        ask = self._create(
            {"request": "PRを作ってよいか", "repo": "acme/infra", "branch": "feat/x"},
            description="## 背景\nstgとprdのロググループを整理する",
        )
        context = ask["context"]
        assert context.startswith("対象activity: 「設定を直す」\n\n## 背景\n")
        assert "10分返事が無かった" in context
        assert "- 作業場所：acme/infra・feat/x（/w）" in context
        assert "「設定を直す」が止まったまま" in context
        assert "## 作業の説明\n## 背景\nstgとprdのロググループを整理する" in context
        assert context.endswith("## 最後の応答\n本文\n## 依頼\n…")

    def test_choices_are_passed(self, temp_db):
        ask = self._create({"request": "どちらにしますか\n- A: 残す\n- B: 消す"})
        assert ask["choices"] == ["A: 残す", "B: 消す"]

    def test_long_parts_fit_the_limits(self, temp_db):
        ask = self._create(
            {"request": "x" * 600, "message": "m" * 9000, "repo": "acme/infra", "branch": "feat/x"},
            description="y" * 5000,
        )
        assert len(ask["question"]) <= hook.QUESTION_MAX_LEN
        assert len(ask["context"]) <= hook.CONTEXT_MAX_LEN
        assert "y" * 1000 in ask["context"] and "y" * 1300 not in ask["context"]

    def test_stop_records_repo_and_branch(self, temp_db, monkeypatch):
        monkeypatch.setattr(hook, "git_location", lambda cwd: ("acme/infra", "fix/y"))
        _checked_in_activity()
        sleep, now = _clock(*([None] * 15), lambda: hook.on_user_returned(SESSION))
        _run_stop(_stop_payload(), sleep=sleep, now=now)
        rows = _asks(temp_db)
        assert rows and rows[0][1].startswith("（設定を直す｜acme/infra・fix/y）")


class TestRequestSectionWithOptions:
    def test_subheadings_stay_in_the_section(self):
        message = "本文\n\n## 依頼\nどっちにする？\n### 選択肢\n- A: 残す\n- B: 消す\n### おすすめ\nA\n## まとめ\n済み"
        assert hook.extract_request(message) == "どっちにする？\n### 選択肢\n- A: 残す\n- B: 消す\n### おすすめ\nA"

    def test_same_level_heading_ends_the_section(self):
        assert hook.extract_request("本文\n\n## 依頼\n- 決めて\n# 次\nx") == "- 決めて"

    def test_inline_form_keeps_option_and_recommendation_lines(self):
        message = "本文\n\n依頼: ロググループを残すか決めてください\n- A: 残す\n- B: 消す\nおすすめ: A\n回答: なし"
        assert hook.extract_request(message) == (
            "ロググループを残すか決めてください\n- A: 残す\n- B: 消す\nおすすめ: A"
        )


class TestChoicesFalsePositives:
    def test_question_answer_lines_are_not_choices(self):
        assert hook.extract_choices("Q: 何を消す？\nA: ロググループ\nB案は無し") is None

    def test_eg_is_not_a_choice(self):
        assert hook.extract_choices("E.g. 例えば\nF.g. もう一つ") is None

    def test_hyphen_inside_label_is_kept(self):
        assert hook.extract_choices("- A: stg - prd を揃える\n- B: 揃えない") == [
            "A: stg - prd を揃える",
            "B: 揃えない",
        ]

    def test_command_option_inside_label_is_kept(self):
        assert hook.extract_choices("A: git push --force-with-lease する\nB: 新しいブランチで出し直す") == [
            "A: git push --force-with-lease する",
            "B: 新しいブランチで出し直す",
        ]

    def test_spaced_double_hyphen_still_separates_the_detail(self):
        assert hook.extract_choices("A: 残す -- 良い点: 戻せる\nB: 消す") == ["A: 残す", "B: 消す"]


class TestCarryOverAndRace:
    def test_textless_non_human_turn_carries_the_request(self, temp_db):
        # 文章を出さない放置時の掃除のターン: last_assistant_messageもtranscriptの文も無い
        _checked_in_activity()
        state = HookState(SESSION)
        state.set_absent_ask_gen("g0")
        state.set_absent_ask_pending({"gen": "g0", "request": "Aを決めて", "message": "m", "cwd": "/w",
                                      "minutes": 15, "since": 1000.0, "repo": "acme/infra", "branch": "feat/x"})
        sleep, now = _clock(*([None] * 15), lambda: hook.on_user_returned(SESSION), start=1000.0)
        _run_stop(_stop_payload(message=None), sleep=sleep, now=now)
        rows = _asks(temp_db)
        assert rows and rows[0][1] == "（設定を直す｜acme/infra・feat/x）Aを決めて"

    def test_git_result_is_not_written_after_the_user_returned(self, temp_db, monkeypatch):
        _checked_in_activity()

        def _slow_git(_cwd):
            hook.on_user_returned(SESSION)  # gitを待っている間に人が戻った
            return "acme/infra", "feat/x"

        monkeypatch.setattr(hook, "git_location", _slow_git)
        sleep, now = _clock()
        code, _ = _run_stop(_stop_payload(), sleep=sleep, now=now)
        assert code == 0
        assert HookState(SESSION).get_absent_ask_pending() is None
        assert _asks(temp_db) == []


class TestLongTitle:
    def test_long_title_does_not_push_out_the_request(self, temp_db):
        act = add_activity(title="t" * 40, description="d", tags=["domain:test"], check_in=False)["activity_id"]
        state = HookState(SESSION)
        state.set_checked_in_activity(act)
        state.set_absent_ask_gen("g1")
        state.set_absent_ask_pending({"gen": "g1", "request": "PRを作ってよいか", "message": "m",
                                      "cwd": "/" + "c" * 9000, "minutes": 10, "repo": "r" * 300, "branch": "b"})
        ask_id = hook.create_auto_ask(SESSION, "g1")
        ask = ask_service.get_asks(ids=[ask_id], status=None)["asks"][0]
        assert ask["question"].endswith("PRを作ってよいか")
        assert len(ask["context"]) <= hook.CONTEXT_MAX_LEN


class TestBetaSwitch:
    def test_disabled_unless_listed_in_calm_beta(self, monkeypatch):
        monkeypatch.delenv("CALM_BETA", raising=False)
        assert hook.threshold_minutes() == 0
        monkeypatch.setenv("CALM_BETA", "panes")
        assert hook.threshold_minutes() == 0
        monkeypatch.setenv("CALM_BETA", "panes, absent-ask")
        assert hook.threshold_minutes() == 15

    def _run_clear(self) -> int:
        payload = {"session_id": SESSION, "hook_event_name": "SessionEnd", "reason": "clear"}
        with patch.object(end_hook.sys, "stdin", io.StringIO(json.dumps(payload))):
            return end_hook.main()

    def test_leftover_auto_ask_is_withdrawn_after_turning_it_off(self, temp_db, monkeypatch):
        """ベータ機能を切った後でも、作り済みの自動askは人が戻れば（発話でも/clearでも）取り下げる。"""
        _checked_in_activity()
        _leave_pending()
        hook.create_auto_ask(SESSION, "g1")
        monkeypatch.delenv("CALM_BETA", raising=False)
        assert self._run_clear() == 0
        assert [r[2] for r in _asks(temp_db)] == ["withdrawn"]

    def test_clear_withdraws_leftover_auto_ask_over_a_remote_connection(self, temp_db):
        _checked_in_activity()
        _leave_pending()
        hook.create_auto_ask(SESSION, "g1")
        with patch.object(end_hook, "is_remote_connection", return_value=True):
            assert self._run_clear() == 0
        assert [r[2] for r in _asks(temp_db)] == ["withdrawn"]

    def test_user_return_withdraws_leftover_auto_ask_when_off(self, temp_db, monkeypatch):
        _checked_in_activity()
        _leave_pending("Bを決めて")
        hook.create_auto_ask(SESSION, "g1")
        monkeypatch.delenv("CALM_BETA", raising=False)
        hook.on_user_returned(SESSION)
        assert [r[2] for r in _asks(temp_db)] == ["withdrawn"]

    def test_turning_it_off_stops_a_request_already_waiting(self, temp_db, monkeypatch):
        """機能を切った後の最初の応答で、切る前から待っていた依頼は消え、askにならない。"""
        _checked_in_activity()
        _leave_pending()
        monkeypatch.delenv("CALM_BETA", raising=False)
        sleep, now = _clock()
        assert _run_stop(_stop_payload(), sleep=sleep, now=now)[0] == 0
        assert HookState(SESSION).get_absent_ask_pending() is None
        assert HookState(SESSION).get_absent_ask_gen() != "g1"
        assert hook.create_auto_ask(SESSION, "g1") is None
        assert _asks(temp_db) == []


class TestWithdrawKeepsTheWait:
    """自動askを下げても答えは確かめていないので、goalの待ちは残す。"""

    def _checked_in_with_goal(self) -> tuple[int, int]:
        from src.services import goal_service

        act = _checked_in_activity()
        result = goal_service.set_goal(
            act,
            {"new": {"handle": "keep-wait", "statement": "s",
                     "conditions": [{"statement": "c", "actor": "claude"}]}},
        )
        return act, result["goal"]["goal_id_raw"]

    def _human_conditions(self, goal_id: int) -> list[tuple]:
        from src.db import get_connection

        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT state, bound_type, bound_id FROM goal_conditions "
                "WHERE goal_id = ? AND actor = 'human' ORDER BY id",
                (goal_id,),
            ).fetchall()
            return [tuple(r) for r in rows]
        finally:
            conn.close()

    def _ask_and_return(self, message: str | None = None) -> None:
        payload = _stop_payload(message) if message else _stop_payload()
        sleep, now = _clock(*([None] * 15), lambda: hook.on_user_returned(SESSION))
        _run_stop(payload, sleep=sleep, now=now)

    def test_user_return_leaves_the_wait_open_and_shows_the_question(self, temp_db):
        _, goal_id = self._checked_in_with_goal()
        self._ask_and_return()

        assert [r[2] for r in _asks(temp_db)] == ["withdrawn"]
        assert self._human_conditions(goal_id) == [("open", None, None)]

        lines, ids = ask_notify_section.build_open_ask_reminder_lines(SESSION, "それでいいよ")
        assert "answers_asks" in lines[0]
        assert ids == [_asks(temp_db)[0][0]]
        assert "本番の設定を変えてよいか" in lines[1]

    def test_replaced_wait_is_told_once(self, temp_db):
        self._checked_in_with_goal()
        for message in (REQUEST_MESSAGE, "## 依頼\n公開してよいか"):
            sleep, now = _clock()
            _run_stop(_stop_payload(message), sleep=sleep, now=now)
        ask_service.answer_ask(_auto_ids()[0], "よい")

        lines, _ = ask_notify_section.build_open_ask_reminder_lines(SESSION)
        assert "resolves" in lines[0]
        assert lines[1].startswith("- 条件")
        assert "（goal keep-wait）" in lines[1]
        assert "本番の設定を変えてよいか" in lines[1]
        # 出力される前に落ちても次に知らせられるように、出力の後の印付けで消える
        assert ask_notify_section.build_open_ask_reminder_lines(SESSION)[0] == lines
        ask_notify_section.mark_open_asks_reminded(SESSION, [])
        assert ask_notify_section.build_open_ask_reminder_lines(SESSION) == ([], [])

    def test_asking_again_rebinds_the_same_wait(self, temp_db):
        _, goal_id = self._checked_in_with_goal()
        self._ask_and_return()
        # 同じ問いの積み直しを止める取り下げ直後の猶予を過ぎたことにする
        conn = sqlite3.connect(temp_db)
        conn.execute("UPDATE asks SET withdrawn_at = datetime('now', '-1 hour')")
        conn.commit()
        conn.close()
        sleep, now = _clock()
        _run_stop(_stop_payload(), sleep=sleep, now=now)

        ask_id = _auto_ids()[0]
        assert self._human_conditions(goal_id) == [("open", "ask", ask_id)]
        # 結び直した待ちは知らせない
        lines, _ = ask_notify_section.build_open_ask_reminder_lines(SESSION)
        assert not [line for line in lines if line.startswith("- 条件")]

    def test_replaced_by_a_newer_request_keeps_both_waits(self, temp_db):
        _, goal_id = self._checked_in_with_goal()
        sleep, now = _clock()
        _run_stop(_stop_payload(), sleep=sleep, now=now)
        sleep, now = _clock()
        _run_stop(_stop_payload("## 依頼\n公開してよいか"), sleep=sleep, now=now)

        new_id = _auto_ids()[0]
        assert self._human_conditions(goal_id) == [("open", None, None), ("open", "ask", new_id)]

    def test_withdrawn_as_unneeded_is_still_waived(self, temp_db):
        _, goal_id = self._checked_in_with_goal()
        sleep, now = _clock()
        _run_stop(_stop_payload(), sleep=sleep, now=now)
        ask_service.withdraw_ask(_auto_ids()[0], "用が済んだ", obsolete=True)

        assert [r[0] for r in self._human_conditions(goal_id)] == ["waived"]

    @pytest.mark.parametrize("source", ["compact", "resume"])
    def test_notice_survives_compact_and_resume(self, temp_db, source):
        self._checked_in_with_goal()
        self._ask_and_return()
        HookState.clear_for_source(SESSION, source)
        assert ask_notify_section.build_open_ask_reminder_lines(SESSION)[0]

    def test_long_question_stays_visible_in_check_in(self, temp_db):
        from src.db import get_connection
        from src.services import goal_service

        act, _ = self._checked_in_with_goal()
        self._ask_and_return("## 依頼\n公開してよいか" + "。背景の説明が続く" * 60)

        conn = get_connection()
        try:
            block = goal_service.build_goal_block_for_activity(conn, act)
        finally:
            conn.close()
        assert isinstance(block["remaining"], str)  # 畳まれても
        assert "公開してよいか" in block["unanswered"][0]["statement"]

    def test_reopen_rebinds_the_kept_wait(self, temp_db):
        _, goal_id = self._checked_in_with_goal()
        self._ask_and_return()
        ask_id = _asks(temp_db)[0][0]
        ask_service.reopen_ask(ask_id)
        assert self._human_conditions(goal_id) == [("open", "ask", ask_id)]

    def test_wait_survives_reopening_a_judged_goal(self, temp_db):
        from src.services import goal_service

        act, goal_id = self._checked_in_with_goal()

        def _judge_then_return():
            assert "error" not in goal_service.judge_goal(goal_id, "failed", "やめた", judged_by="human")
            hook.on_user_returned(SESSION)

        sleep, now = _clock(*([None] * 15), _judge_then_return)
        _run_stop(_stop_payload(), sleep=sleep, now=now)
        assert "error" not in goal_service.update_goal(goal_id, reopen_reason="やっぱり続ける")

        assert self._human_conditions(goal_id) == [("open", None, None)]

    def test_long_head_does_not_hide_the_question_in_the_notice(self, temp_db):
        _, goal_id = self._checked_in_with_goal()
        conn = sqlite3.connect(temp_db)
        conn.execute("UPDATE activities SET title = ?", ("とても長い作業名（括弧つき）" * 8,))
        conn.commit()
        conn.close()
        self._ask_and_return()

        lines, _ = ask_notify_section.build_open_ask_reminder_lines(SESSION)
        assert "本番の設定を変えてよいか" in lines[1]

    def test_rephrased_note_and_spacing_still_rebind_the_same_wait(self, temp_db):
        _, goal_id = self._checked_in_with_goal()
        self._ask_and_return()
        conn = sqlite3.connect(temp_db)
        conn.execute("UPDATE goal_conditions SET note = 'まだ未決着' WHERE actor = 'human'")
        conn.execute("UPDATE goal_conditions SET statement = statement || '  ' WHERE actor = 'human'")
        conn.execute("UPDATE asks SET withdrawn_at = datetime('now', '-1 hour')")
        conn.commit()
        conn.close()
        sleep, now = _clock()
        _run_stop(_stop_payload(), sleep=sleep, now=now)

        assert self._human_conditions(goal_id) == [("open", "ask", _auto_ids()[0])]

    def test_notice_is_capped_and_later_waits_are_told_next_time(self, temp_db):
        from hooks.hook_state import HookState
        from src.db import get_connection

        _, goal_id = self._checked_in_with_goal()
        conn = get_connection()
        try:
            for i in range(8):
                conn.execute(
                    "INSERT INTO goal_conditions (goal_id, statement, actor, state) VALUES (?, ?, 'human', 'open')",
                    (goal_id, f"問い{i}"),
                )
            conn.commit()
            ids = [r[0] for r in conn.execute("SELECT id FROM goal_conditions WHERE actor = 'human' ORDER BY id")]
        finally:
            conn.close()
        state = HookState(SESSION)
        state.add_absent_ask_kept_waits(ids[:7])

        lines, _ = ask_notify_section.build_open_ask_reminder_lines(SESSION)
        assert len([line for line in lines if line.startswith("- 条件")]) == 3
        assert lines[-1].startswith("- ほか4件")
        # 知らせを組んだ後に増えた分は、印付けで消えずに次の発話で知らせる
        state.add_absent_ask_kept_waits(ids[7:])
        ask_notify_section.mark_open_asks_reminded(SESSION, [])
        later, _ = ask_notify_section.build_open_ask_reminder_lines(SESSION)
        assert [line.startswith("- 条件") for line in later[1:]] == [True]

    @pytest.mark.parametrize("also_open", [False, True])
    def test_waits_that_no_longer_need_telling_are_dropped(self, temp_db, also_open):
        from hooks.hook_state import HookState
        from src.db import get_connection

        _, goal_id = self._checked_in_with_goal()
        conn = get_connection()
        try:
            ids = [
                conn.execute(
                    "INSERT INTO goal_conditions (goal_id, statement, actor, state, note) "
                    "VALUES (?, ?, 'human', ?, '要らなくなった')",
                    (goal_id, f"問い{i}", state),
                ).lastrowid
                for i, state in enumerate(["waived", "open" if also_open else "waived"])
            ]
            conn.commit()
        finally:
            conn.close()
        HookState(SESSION).add_absent_ask_kept_waits(ids)

        lines, _ = ask_notify_section.build_open_ask_reminder_lines(SESSION)
        ask_notify_section.mark_open_asks_reminded(SESSION, [])

        assert bool(lines) is also_open
        assert HookState(SESSION).get_absent_ask_kept_waits() == []

    def test_ask_reopened_while_judged_is_rebound_when_the_goal_reopens(self, temp_db):
        from src.services import ask_service, goal_service

        _, goal_id = self._checked_in_with_goal()
        self._ask_and_return()
        ask_id = _auto_ids()[0] if _auto_ids() else _asks(temp_db)[0][0]
        assert "error" not in goal_service.judge_goal(goal_id, "failed", "やめた", judged_by="human")
        assert "error" not in ask_service.reopen_ask(ask_id)
        assert "error" not in goal_service.update_goal(goal_id, reopen_reason="やっぱり続ける")

        assert self._human_conditions(goal_id) == [("open", "ask", ask_id)]


class TestUnansweredGoesBackToTheInbox:
    """人が戻って下げた問いは、その番の終わりまでに答えに結ばれなければ受け箱に戻る。"""

    def _returned(self) -> tuple[int, int]:
        activity_id = _checked_in_activity()
        _leave_pending()
        ask_id = hook.create_auto_ask(SESSION, "g1")
        hook.on_user_returned(SESSION)
        return activity_id, ask_id

    def _status(self, db_path: str) -> str:
        return _asks(db_path)[0][2]

    def test_unanswered_question_is_restored_once_and_not_taken_down_again(self, temp_db):
        activity_id, ask_id = self._returned()

        hook.restore_unanswered(SESSION)

        assert self._status(temp_db) == "open"
        assert HookState(SESSION).get_tracked_ask_ids() == [ask_id]
        assert HookState(SESSION).get_returned_asks() == {}
        conn = sqlite3.connect(temp_db)
        assert conn.execute("SELECT activity_id FROM ask_blocks WHERE ask_id = ?", (ask_id,)).fetchall() == [(activity_id,)]
        conn.close()
        hook.on_user_returned(SESSION)
        assert self._status(temp_db) == "open"

    @pytest.mark.parametrize(("request_text", "replaced"), [
        ("決めてほしいこと: 本番の設定変更を進めてよいですか", True),
        ("ログの保存期間を30日にしてよいか", False),
    ])
    def test_restored_question_is_replaced_only_when_asked_again(self, temp_db, request_text, replaced):
        _checked_in_activity()
        _leave_pending("本番の設定を変えてよいか決めてください")
        first = hook.create_auto_ask(SESSION, "g1")
        hook.on_user_returned(SESSION)
        hook.restore_unanswered(SESSION)

        _leave_pending(request_text, gen="g2")
        second = hook.create_auto_ask(SESSION, "g2")

        status = {r[0]: r[2] for r in _asks(temp_db)}
        assert status == {first: "withdrawn" if replaced else "open", second: "open"}

    def test_question_bound_to_a_decision_is_not_restored(self, temp_db):
        from src.services.decision_service import add_decisions
        from src.services.topic_service import add_topic

        _, ask_id = self._returned()
        topic_id = add_topic(title="t", description="d", tags=["domain:test"])["topic_id"]
        result = add_decisions([{"topic_id": topic_id, "decision": "Aにする", "reason": "r", "answers_asks": [ask_id]}])
        assert result["errors"] == []

        hook.restore_unanswered(SESSION)

        assert self._status(temp_db) == "promoted"

    def test_question_withdrawn_as_unneeded_is_not_restored(self, temp_db):
        _, ask_id = self._returned()
        assert "error" not in ask_service.withdraw_ask(ask_id, "もう要らない", obsolete=True)

        hook.restore_unanswered(SESSION)

        assert self._status(temp_db) == "withdrawn"

    def test_question_whose_wait_was_resolved_is_not_restored(self, temp_db):
        from src.services import goal_service
        from src.services.discussion_log_service import add_logs
        from src.services.topic_service import add_topic

        activity_id = _checked_in_activity()
        goal_service.set_goal(activity_id, {"new": {"handle": "h", "statement": "s", "conditions": [
            {"statement": "c", "actor": "claude"}]}})
        _leave_pending()
        hook.create_auto_ask(SESSION, "g1")
        hook.on_user_returned(SESSION)
        [condition_id] = next(iter(HookState(SESSION).get_returned_asks().values()))
        topic_id = add_topic(title="t", description="d", tags=["domain:test"])["topic_id"]
        result = add_logs([{"topic_id": topic_id, "title": "答え", "content": "A", "resolves": [condition_id]}])
        assert result["errors"] == []

        hook.restore_unanswered(SESSION)

        assert self._status(temp_db) == "withdrawn"

    def test_question_of_finished_work_is_not_restored(self, temp_db):
        from src.services.activity_service import update_activity

        activity_id, _ = self._returned()
        update_activity(activity_id, status="completed")

        hook.restore_unanswered(SESSION)

        assert self._status(temp_db) == "withdrawn"

    @pytest.mark.parametrize("source", ["compact", "resume"])
    def test_restore_survives_compact_and_resume(self, temp_db, source):
        self._returned()
        HookState.clear_for_source(SESSION, source)
        hook.restore_unanswered(SESSION)
        assert self._status(temp_db) == "open"

    def test_stop_hook_restores_at_the_end_of_the_turn(self, temp_db):
        from hooks import stop_hook

        self._returned()
        state = HookState(SESSION)
        stop_hook._safe_post_approve(state, [], "", session_id=SESSION, last_message=REQUEST_MESSAGE)

        assert self._status(temp_db) == "open"
        assert "本番の設定を変えてよいか" in state.get_last_request()

    def test_session_ending_mid_turn_restores(self, temp_db):
        self._returned()
        payload = {"session_id": SESSION, "hook_event_name": "SessionEnd", "reason": "prompt_input_exit"}
        with patch.object(end_hook.sys, "stdin", io.StringIO(json.dumps(payload))):
            assert end_hook.main() == 0
        assert self._status(temp_db) == "open"
