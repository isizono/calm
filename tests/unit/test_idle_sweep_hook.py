"""hooks/idle_sweep_hook.py の単体テスト。

main()のsleep/now引数を差し替えて時間経過を再現する。DBには触れない。
"""
import io
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from hooks import idle_sweep_hook as hook
from hooks.hook_state import HookState

SESSION = "sess-idle"


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("HOOK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("CLAUDE_PID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ATTENDED", raising=False)
    monkeypatch.delenv("CALM_IDLE_SWEEP_MINUTES", raising=False)
    # 掃除はベータ機能。このファイルは機能を有効にした前提で確かめる
    monkeypatch.setenv("CALM_BETA", "idle-sweep")
    original = HookState.BASE_DIR
    HookState.BASE_DIR = tmp_path / "state"
    HookState.BASE_DIR.mkdir(parents=True, exist_ok=True)
    yield
    HookState.BASE_DIR = original


def _user(text, uid, **extra):
    return {"type": "user", "uuid": uid, "message": {"role": "user", "content": text}, **extra}


def _assistant(text="了解", tool_use=None, uid="a"):
    content = [{"type": "text", "text": text}]
    if tool_use is not None:
        content.append(tool_use)
    return {"type": "assistant", "uuid": uid, "message": {"role": "assistant", "content": content}}


def _skill_call(skill="calm:sync-memory"):
    return {"type": "tool_use", "id": "t1", "name": "Skill", "input": {"skill": skill, "args": "--minimal"}}


def _write_transcript(tmp_path, entries) -> str:
    path = tmp_path / "transcript.jsonl"
    path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n", encoding="utf-8")
    return str(path)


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


def _run_stop(transcript_path, *, sleep, now, **extra) -> tuple[int, str]:
    payload = {"session_id": SESSION, "hook_event_name": "Stop", "transcript_path": transcript_path}
    payload.update(extra)
    stderr = io.StringIO()
    with patch.object(hook.sys, "stdin", io.StringIO(json.dumps(payload))), \
         patch.object(hook.sys, "stderr", stderr):
        code = hook.main(sleep=sleep, now=now)
    return code, stderr.getvalue()


class TestPendingHumanTurn:
    def test_human_turn_without_sweep_is_pending(self, tmp_path):
        entries = [_user("PRを見て", "u1"), _assistant()]
        assert hook.pending_human_turn(entries) == "u1"

    def test_sweep_after_last_human_turn_clears(self, tmp_path):
        entries = [_user("PRを見て", "u1"), _assistant(tool_use=_skill_call())]
        assert hook.pending_human_turn(entries) is None

    def test_typed_sync_memory_command_clears(self, tmp_path):
        text = "<command-name>/calm:sync-memory</command-name><command-args>--minimal</command-args>"
        entries = [_user("PRを見て", "u1"), _user(text, "u2")]
        assert hook.pending_human_turn(entries) is None

    def test_human_turn_after_sweep_is_pending_again(self, tmp_path):
        entries = [
            _user("PRを見て", "u1"),
            _assistant(tool_use=_skill_call(), uid="a1"),
            _user("次これ", "u2"),
            _assistant(uid="a2"),
        ]
        assert hook.pending_human_turn(entries) == "u2"

    def test_injected_turns_and_own_wake_are_not_human(self, tmp_path):
        entries = [
            _user("<task-notification>done</task-notification>", "u1"),
            _user(hook.SWEEP_MARKER + "（30分）…", "u2"),
            _user("スキル本文", "u3", isMeta=True),
            {"type": "user", "uuid": "u4", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}},
        ]
        assert hook.pending_human_turn(entries) is None

    def test_command_key_variant_clears(self, tmp_path):
        call = {"type": "tool_use", "id": "t1", "name": "Skill", "input": {"command": "sync-memory"}}
        entries = [_user("PRを見て", "u1"), _assistant(tool_use=call)]
        assert hook.pending_human_turn(entries) is None

    def test_compact_summary_and_sidechain_are_not_human(self, tmp_path):
        entries = [
            _user("PRを見て", "u1"),
            _assistant(tool_use=_skill_call(), uid="a1"),
            _user("This session is being continued...", "u2", isCompactSummary=True),
            _user("サブエージェントへの指示", "u3", isSidechain=True),
        ]
        assert hook.pending_human_turn(entries) is None

    def test_other_skill_does_not_clear(self, tmp_path):
        entries = [_user("PRを見て", "u1"), _assistant(tool_use=_skill_call("calm:recording"))]
        assert hook.pending_human_turn(entries) == "u1"


class TestMain:
    def test_fires_after_threshold_with_minimal_instruction(self, tmp_path):
        path = _write_transcript(tmp_path, [_user("PRを見て", "u1"), _assistant()])
        sleep, now = _clock()
        code, err = _run_stop(path, sleep=sleep, now=now)
        assert code == 2
        assert "sync-memory" in err and "30分" in err
        # 人が戻ったときに会話の末尾へ報告が残らないよう、無言の形で回させる
        assert "--silent" in err
        # 30分を60秒刻みで進めるので、30回sleepしてから起こす
        assert len(sleep.calls) == 30
        assert HookState(SESSION).get_idle_sweep_fired() == "u1"
        assert HookState(SESSION).get_idle_sweep_gen() is None

    def test_same_human_turn_fires_only_once(self, tmp_path):
        path = _write_transcript(tmp_path, [_user("PRを見て", "u1"), _assistant()])
        sleep, now = _clock()
        assert _run_stop(path, sleep=sleep, now=now)[0] == 2
        # 起こされたセッションがsync-memoryを回さずに止まった
        path = _write_transcript(tmp_path, [
            _user("PRを見て", "u1"), _assistant(uid="a1"),
            _user(hook.SWEEP_MARKER + "（30分）…", "u2"), _assistant(uid="a2"),
        ])
        sleep2, now2 = _clock()
        assert _run_stop(path, sleep=sleep2, now=now2) == (0, "")
        assert sleep2.calls == []

    def test_no_wait_when_already_swept(self, tmp_path):
        path = _write_transcript(tmp_path, [_user("PRを見て", "u1"), _assistant(tool_use=_skill_call())])
        sleep, now = _clock()
        assert _run_stop(path, sleep=sleep, now=now) == (0, "")
        assert sleep.calls == []

    def test_next_stop_supersedes_waiting_hook(self, tmp_path):
        path = _write_transcript(tmp_path, [_user("PRを見て", "u1"), _assistant()])
        state = HookState(SESSION)
        sleep, now = _clock(None, lambda: state.set_idle_sweep_gen("newer"))
        assert _run_stop(path, sleep=sleep, now=now) == (0, "")
        assert state.get_idle_sweep_fired() is None

    def test_user_prompt_clears_gen_and_stops_wait(self, tmp_path):
        path = _write_transcript(tmp_path, [_user("PRを見て", "u1"), _assistant()])
        state = HookState(SESSION)
        sleep, now = _clock(None, state.clear_idle_sweep_gen)
        assert _run_stop(path, sleep=sleep, now=now) == (0, "")

    def test_session_gone_stops_wait(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_PID", "4242")
        path = _write_transcript(tmp_path, [_user("PRを見て", "u1"), _assistant()])
        sleep, now = _clock()
        with patch.object(hook, "is_process_alive", return_value=False):
            assert _run_stop(path, sleep=sleep, now=now) == (0, "")

    @pytest.mark.parametrize("extra,env", [
        ({"agent_type": "general-purpose"}, {}),
        ({}, {"CLAUDE_CODE_SESSION_ATTENDED": "0"}),
        ({}, {"CALM_IDLE_SWEEP_MINUTES": "0"}),
    ])
    def test_disabled_cases(self, tmp_path, monkeypatch, extra, env):
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        path = _write_transcript(tmp_path, [_user("PRを見て", "u1"), _assistant()])
        sleep, now = _clock()
        assert _run_stop(path, sleep=sleep, now=now, **extra) == (0, "")
        assert sleep.calls == []

    def test_no_gen_file_left_when_not_waiting(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_PID", "4242")
        path = _write_transcript(tmp_path, [_user("PRを見て", "u1"), _assistant(tool_use=_skill_call())])
        sleep, now = _clock()
        assert _run_stop(path, sleep=sleep, now=now) == (0, "")
        assert not list(HookState.BASE_DIR.glob("idle_sweep_gen_*"))

    def test_scan_reports_unfinished_turn(self):
        tool = {"type": "tool_use", "id": "t2", "name": "Bash", "input": {}}
        assert hook.scan_transcript([_user("PRを見て", "u1"), _assistant(tool_use=tool)]) == ("u1", False)
        assert hook.scan_transcript([_user("PRを見て", "u1"), _assistant()]) == ("u1", True)

    def test_custom_minutes(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CALM_IDLE_SWEEP_MINUTES", "5")
        path = _write_transcript(tmp_path, [_user("PRを見て", "u1"), _assistant()])
        sleep, now = _clock()
        code, err = _run_stop(path, sleep=sleep, now=now)
        assert code == 2 and "5分" in err
        assert len(sleep.calls) == 5

    def test_transcript_growth_stops_wait(self, tmp_path):
        """世代が変わらないままターンが動いた（次の発話が先に処理された等）ら降りる。"""
        raw = [_user("PRを見て", "u1"), _assistant()]
        path = _write_transcript(tmp_path, raw)

        def _append():
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(_user("続けて", "u9"), ensure_ascii=False) + "\n")

        sleep, now = _clock(None, _append)
        assert _run_stop(path, sleep=sleep, now=now) == (0, "")
        assert HookState(SESSION).get_idle_sweep_fired() is None

    def test_system_entries_after_stop_do_not_stop_wait(self, tmp_path):
        path = _write_transcript(tmp_path, [_user("PRを見て", "u1"), _assistant()])

        def _append():
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"type": "system", "subtype": "turn_duration"}) + "\n")

        sleep, now = _clock(_append)
        assert _run_stop(path, sleep=sleep, now=now)[0] == 2

    def test_gen_is_per_process_so_clear_in_new_session_cancels(self, tmp_path, monkeypatch):
        """/clearでsession_idが変わっても、同じプロセスのSessionStart・発話で古い待ちが降りる。"""
        monkeypatch.setenv("CLAUDE_PID", "4242")
        path = _write_transcript(tmp_path, [_user("PRを見て", "u1"), _assistant()])
        sleep, now = _clock(None, lambda: HookState.cancel_idle_sweep("new-session-after-clear"))
        with patch.object(hook, "is_process_alive", return_value=True):
            assert _run_stop(path, sleep=sleep, now=now) == (0, "")

    @pytest.mark.parametrize("tail", [
        _assistant(tool_use={"type": "tool_use", "id": "t2", "name": "Agent", "input": {}}, uid="a9"),
        _user("待ち行列の次の発話", "u9"),
    ])
    def test_no_wait_when_next_turn_already_started(self, tmp_path, tail):
        """非同期のhookが動き出す前に次のターンが始まっていたら待たない。"""
        path = _write_transcript(tmp_path, [_user("PRを見て", "u1"), _assistant(), tail])
        sleep, now = _clock()
        assert _run_stop(path, sleep=sleep, now=now) == (0, "")
        assert sleep.calls == []

    @pytest.mark.parametrize("appended", [
        _user("<command-name>/model</command-name>", "c1"),
        _user("<local-command-stdout>Set model</local-command-stdout>", "c2"),
        _user("スキル本文", "m1", isMeta=True),
        _assistant(uid="side", text="サブエージェント") | {"isSidechain": True},
        _assistant(uid="late") | {"timestamp": "2000-01-01T00:00:00.000Z"},
    ])
    def test_entries_that_do_not_move_the_turn(self, tmp_path, appended):
        """ローカルコマンド・注入・サイドチェーン・Stop前に書かれた応答では待ちを降りない。"""
        path = _write_transcript(tmp_path, [_user("PRを見て", "u1"), _assistant()])

        def _append():
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(appended, ensure_ascii=False) + "\n")

        sleep, now = _clock(_append)
        assert _run_stop(path, sleep=sleep, now=now)[0] == 2

    def test_missing_transcript_is_quiet(self, tmp_path):
        sleep, now = _clock()
        assert _run_stop(str(tmp_path / "nope.jsonl"), sleep=sleep, now=now) == (0, "")


def test_sweep_flags_are_defined_by_sync_memory():
    # 起こすときに渡すフラグは、sync-memory skillがそれぞれ節を持って定義しているものだけにする
    skill = (Path(__file__).resolve().parents[2] / "skills" / "sync-memory" / "SKILL.md").read_text()
    defined = set(re.findall(r"^#+ .*`(--[a-z-]+)`", skill, re.MULTILINE))
    used = set()
    for flags in (hook._SWEEP_FLAGS, hook._SWEEP_FLAGS + " " + hook.RECORDER_FLAG):
        used |= set(re.findall(r"--[a-z-]+", hook._SWEEP_TEMPLATE.format(minutes=30, flags=flags)))
    assert hook.RECORDER_FLAG in used and used <= defined


@pytest.mark.parametrize("attached", [True, False])
def test_recorder_flag_follows_attachment(tmp_path, monkeypatch, attached):
    # 記録役が付いているセッションだけ、記録役との分担を指示するフラグを足す
    asked = []
    monkeypatch.setattr(hook, "is_recorder_attached", lambda sid: asked.append(sid) or attached)
    path = _write_transcript(tmp_path, [_user("PRを見て", "u1"), _assistant()])
    sleep, now = _clock()
    code, err = _run_stop(path, sleep=sleep, now=now)
    assert code == 2
    assert (hook.RECORDER_FLAG in err) is attached
    assert asked == [SESSION]


def test_idle_sweep_is_off_unless_listed_in_calm_beta(monkeypatch):
    monkeypatch.delenv("CALM_BETA", raising=False)
    assert hook.threshold_minutes() == 0
    monkeypatch.setenv("CALM_BETA", "idle-sweep")
    assert hook.threshold_minutes() == hook.DEFAULT_MINUTES


def test_transcript_moved_without_since_counts_turn_without_timestamp(tmp_path):
    # since が無いとき（掃除の基準時刻なし）は、時刻の無い応答も「動いた」と数える
    path = tmp_path / "t.jsonl"
    path.write_text(json.dumps({"type": "assistant", "message": {"content": "ok"}}) + "\n", encoding="utf-8")
    assert hook._transcript_moved(str(path), 0) is True


def test_transcript_moved_ignores_turn_older_than_since(tmp_path):
    # since より前の時刻が付いた応答は、今回のターンの動きとして数えない
    path = tmp_path / "t.jsonl"
    old = {"type": "assistant", "timestamp": "2026-01-01T00:00:00Z", "message": {"content": "ok"}}
    path.write_text(json.dumps(old) + "\n", encoding="utf-8")
    since = datetime(2026, 6, 1, tzinfo=UTC).timestamp()
    assert hook._transcript_moved(str(path), 0, since) is False
