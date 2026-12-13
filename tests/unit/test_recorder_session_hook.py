"""hooks/recorder_session_hook.py のユニットテスト。

subprocess.Popen（古い記録役の停止は切り離した`scripts/recorder.py`プロセス
として起動される）とpsutil（`process_start_signature`が内部で呼ぶ）を外部境界
としてmonkeypatchし、呼び出しの有無・引数を検証する。実際のtmux/claude
プロセスは一切起動しない。
"""
import io
import json
import subprocess
import sys
from unittest.mock import patch

import pytest

import hooks.recorder_session_hook as hook
from hooks.hook_state import HookState
from hooks.recorder_watch import run_dir_for
from src.infra import process_signature

# main()はWindowsでは先頭のガードで即return 0になる(tmux前提のため未対応)。
# その先の停止ロジックを検証するクラスはPOSIX専用になる。
_posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="main()はWindowsでは即returnするため、その先の挙動はPOSIX専用の検証になる"
)

_SID = "main-session-current"
_PID = 11111
_TRANSCRIPT = "/Users/x/.claude/projects/proj/main-session-current.jsonl"  # 実在しないパス

# process_start_signatureの既定の戻り値。current_pidと一致するrun.jsonの
# main_pid_started_atにもこの値を使うことで、「同一プロセス」として一致させる。
_STARTED_AT = "Thu Jul 24 09:32:04 2026"


class _FakeProcess:
    def __init__(self, signature: str):
        self._signature = signature

    def create_time(self):
        return self._signature


@pytest.fixture(autouse=True)
def _isolate_state(tmp_path, monkeypatch):
    monkeypatch.setattr(HookState, "BASE_DIR", tmp_path / "state")
    (tmp_path / "state" / "recorder_runs").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ATTENDED", "1")
    monkeypatch.setenv("CLAUDE_PID", str(_PID))

    monkeypatch.setattr(process_signature.psutil, "Process", lambda pid: _FakeProcess(_STARTED_AT))


@pytest.fixture
def calls(monkeypatch):
    """recorder.pyを呼ぶPopen呼び出しを時系列で記録する。停止は切り離し
    プロセスとしてPopen経由で起動されるため、Popen自体を外部境界として
    monkeypatchする。"""
    log: list[tuple[list[str], dict]] = []

    def _fake_popen(cmd, **kwargs):
        log.append((cmd, kwargs))
        return None

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    return log


def _stop_calls(log: list[tuple]) -> list[str]:
    """"stop"を呼んだ対象session_idの一覧を、呼ばれた順に返す。"""
    return [cmd[cmd.index("--session-id") + 1] for cmd, _ in log if cmd[2] == "stop"]


def _start_calls(log: list[tuple]) -> list[tuple]:
    """"start"呼び出しの(cmd, kwargs)一覧を、呼ばれた順に返す。"""
    return [(cmd, kwargs) for cmd, kwargs in log if cmd[2] == "start"]


def _write_run_json(
    sid_for_dir: str, *, main_sid: str, main_pid: int, main_pid_started_at: str = _STARTED_AT
) -> None:
    run_dir = run_dir_for(sid_for_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(
        json.dumps(
            {
                "main_sid": main_sid,
                "main_pid": main_pid,
                "main_pid_started_at": main_pid_started_at,
            }
        ),
        encoding="utf-8",
    )


def _run_hook(*, session_id: str = _SID, transcript_path: str = _TRANSCRIPT, cwd: str = "/some/cwd"):
    payload = {
        "session_id": session_id,
        "transcript_path": transcript_path,
        "cwd": cwd,
        "hook_event_name": "SessionStart",
        "source": "startup",
    }
    fake_stdin = io.StringIO(json.dumps(payload))
    with patch.object(hook.sys, "stdin", fake_stdin):
        return hook.main()


class TestNeverStarts:
    """記録役は引き継ぎのときに明示的に付けるもので、SessionStartでは起動しない。"""

    @_posix_only
    def test_fresh_session_starts_no_recorder_even_with_old_opt_in_env(self, monkeypatch, calls):
        """以前の自動起動の印（CALM_RECORDER=1）が環境に残っていても起動しない。"""
        monkeypatch.setenv("CALM_RECORDER", "1")
        code = _run_hook()
        assert code == 0
        assert calls == []

    @_posix_only
    def test_clear_stops_old_recorder_without_starting_a_new_one(self, calls):
        old_sid = "main-session-before-clear"
        _write_run_json(old_sid, main_sid=old_sid, main_pid=_PID)

        _run_hook(session_id=_SID)

        assert _start_calls(calls) == []
        assert _stop_calls(calls) == [old_sid]


class TestGating:
    def test_noop_on_windows(self, monkeypatch, calls):
        """記録役はtmux前提でWindowsには未対応。"""
        _write_run_json("main-session-before-clear", main_sid="main-session-before-clear", main_pid=_PID)
        monkeypatch.setattr(hook.sys, "platform", "win32")
        code = _run_hook()
        assert code == 0
        assert calls == []

    def test_noop_when_claude_pid_missing(self, monkeypatch, calls):
        _write_run_json("main-session-before-clear", main_sid="main-session-before-clear", main_pid=_PID)
        monkeypatch.delenv("CLAUDE_PID", raising=False)
        code = _run_hook()
        assert code == 0
        assert calls == []


class TestStaleDetection:
    """/clear・resumeで用済みになった古い記録役を止める。"""

    pytestmark = _posix_only

    def test_resume_same_sid_different_pid_stops_old(self, calls):
        """resume: session_idは維持され、main_pidだけ新しいプロセスのものに変わる。"""
        _write_run_json(_SID, main_sid=_SID, main_pid=99999)  # 旧プロセスのpid

        code = _run_hook(session_id=_SID)

        assert code == 0
        assert _stop_calls(calls) == [_SID]

    def test_compact_same_pid_same_sid_does_not_stop_anything(self, calls):
        """compact: main_pid・session_idともに不変。"""
        _write_run_json(_SID, main_sid=_SID, main_pid=_PID)

        _run_hook(session_id=_SID)

        assert calls == []

    def test_unrelated_run_json_for_other_pid_and_sid_is_left_alone(self, calls):
        _write_run_json("someone-elses-session", main_sid="someone-elses-session", main_pid=22222)

        _run_hook(session_id=_SID)

        assert calls == []

    def test_pid_match_with_different_start_signature_is_not_treated_as_stale(self, calls):
        """同pidだが起動時刻(process_start_signature)が食い違う場合はOSのpid
        再利用とみなし、無関係な古いsession_idをstale扱いしない。"""
        old_sid = "main-session-before-clear"
        _write_run_json(
            old_sid, main_sid=old_sid, main_pid=_PID,
            main_pid_started_at="Mon Jan 01 00:00:00 2020",
        )

        _run_hook(session_id=_SID)

        assert calls == []

    def test_stop_is_spawned_as_detached_process_not_blocking(self, calls):
        old_sid = "main-session-before-clear"
        _write_run_json(old_sid, main_sid=old_sid, main_pid=_PID)

        _run_hook(session_id=_SID)

        assert len(calls) == 1
        cmd, kwargs = calls[0]
        assert cmd[0].endswith(".venv/bin/python")
        assert cmd[1].endswith("scripts/recorder.py")
        assert cmd[2:] == ["stop", "--session-id", old_sid]
        assert kwargs["start_new_session"] is True
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["stdout"].name == str(run_dir_for(old_sid) / "autostart_stop.log")


class TestRecorderOwnDirGuard:
    def test_skips_when_cwd_is_under_a_recorder_run_dir(self, calls):
        """記録役自身のセッション（cwdがrecorder_runs配下）では何もしない。"""
        _write_run_json(_SID, main_sid=_SID, main_pid=99999)
        recorder_run_dir = run_dir_for("some-recorder-sid")
        recorder_run_dir.mkdir(parents=True, exist_ok=True)

        code = _run_hook(cwd=str(recorder_run_dir))

        assert code == 0
        assert calls == []


class TestErrorHandling:
    """何が起きてもexit 0にし、stdoutを汚さない。"""

    def test_malformed_hook_input_exits_zero(self):
        with patch.object(hook.sys, "stdin", io.StringIO("not json")):
            code = hook.main()
        assert code == 0

    @_posix_only
    def test_corrupt_existing_run_json_is_skipped_not_raised(self, calls):
        run_dir = run_dir_for("corrupt-sid")
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "run.json").write_text("{not valid json", encoding="utf-8")

        code = _run_hook()

        assert code == 0
        assert calls == []

    def test_emits_nothing_to_stdout(self, calls):
        _write_run_json(_SID, main_sid=_SID, main_pid=99999)
        fake_stdout = io.StringIO()
        with patch.object(hook.sys, "stdout", fake_stdout):
            _run_hook()
        assert fake_stdout.getvalue() == ""
