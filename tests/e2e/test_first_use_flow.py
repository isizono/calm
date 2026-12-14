"""未check-inの一言と書き換え後の催促を、StopとUserPromptSubmitのhookを順に流して確かめる。

stateを直接書き換えず、同じstateディレクトリに対して実際にhookを交互に起動する。
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hooks import stop_hook, user_prompt_submit_hook

_ROOT = Path(__file__).resolve().parents[2]
_SID = "flow-session"
_CHECK_IN = "mcp__plugin_calm_calm__check_in"
_ADD_ACTIVITY = "mcp__plugin_calm_calm__add_activity"
_REMINDER = user_prompt_submit_hook._FIRST_USE_REMINDER_LEAD


def _user(text="直して"):
    return {"type": "user", "message": {"content": [{"type": "text", "text": text}]}}


def _skill_user(name="calm:check-in"):
    return {
        "type": "user",
        "message": {"role": "user", "content": f"<command-name>/{name}</command-name>"},
    }


def _assistant(text="", tool=None, tool_input=None, use_id="tu_1"):
    content = [{"type": "text", "text": text}] if text else []
    if tool:
        content.append({"type": "tool_use", "name": tool, "input": tool_input or {}, "id": use_id})
    return {"type": "assistant", "message": {"content": content}}


def _result(use_id="tu_1", content="{}", is_error=False):
    block = {"type": "tool_result", "tool_use_id": use_id, "content": content}
    if is_error:
        block["is_error"] = True
    return {"type": "user", "message": {"content": [block]}}


class _Session:
    def __init__(self, tmp_path):
        self.state_dir = tmp_path / "state"
        self.state_dir.mkdir()
        self.transcript = tmp_path / "transcript.jsonl"
        self.entries: list[dict] = []
        self.env = {
            **os.environ,
            "HOOK_STATE_DIR": str(self.state_dir),
            "DISCUSSION_DB_PATH": str(tmp_path / "isolated.db"),
        }
        self.env.pop("OW_ROLE", None)

    def add(self, *entries):
        self.entries.extend(entries)
        self.transcript.write_text("".join(json.dumps(e) + "\n" for e in self.entries))

    def _run(self, script, **payload):
        out = subprocess.run(
            [sys.executable, script],
            input=json.dumps({"session_id": _SID, "transcript_path": str(self.transcript), **payload}),
            capture_output=True, text=True, cwd=str(_ROOT), env=self.env,
        )
        assert out.stdout.strip(), out.stderr
        return json.loads(out.stdout)

    def stop(self, **payload):
        return self._run("hooks/stop_hook.py", **payload)

    def prompt(self, text="続きを", **payload) -> str:
        out = self._run("hooks/user_prompt_submit_hook.py", prompt=text, **payload)
        return out.get("hookSpecificOutput", {}).get("additionalContext", "")


@pytest.fixture
def session(tmp_path):
    return _Session(tmp_path)


class TestNoFalseReminderAfterCheckIn:
    def test_reminder_is_shown_without_checkin(self, session):
        session.add(_user(), _assistant("はい"))
        session.stop()
        assert _REMINDER in session.prompt()

    def test_after_checkin_in_skill_turn(self, session):
        session.add(
            _skill_user(),
            _assistant(tool=_CHECK_IN, tool_input={"activity_id": 5}),
            _result(),
            _assistant("再開しました"),
        )
        assert session.stop() == {}
        assert _REMINDER not in session.prompt()

    def test_after_add_activity_following_block(self, session):
        session.add(
            _user(),
            _assistant(tool="Edit", tool_input={"file_path": "a.py"}),
            _result(),
            _assistant("直しました"),
        )
        assert session.stop()["decision"] == "block"
        session.add(
            _assistant(tool=_ADD_ACTIVITY, tool_input={"title": "x"}, use_id="tu_2"),
            _result("tu_2"),
            _assistant("残しました"),
        )
        assert session.stop() == {}
        assert _REMINDER not in session.prompt()

    def test_after_resume_with_empty_state(self, session):
        session.add(
            _user("前回"),
            _assistant(tool=_CHECK_IN, tool_input={"activity_id": 5}),
            _result(),
            _assistant("はい"),
        )
        assert _REMINDER not in session.prompt()

    def test_failed_checkin_still_reminds(self, session):
        session.add(
            _user(),
            _assistant(tool=_CHECK_IN, tool_input={"activity_id": 5}),
            _result(is_error=True),
            _assistant("失敗"),
        )
        assert _REMINDER in session.prompt()

    def test_unreadable_transcript_still_reminds(self, session):
        assert _REMINDER in session.prompt(transcript_path=str(session.state_dir / "none.jsonl"))
        assert _REMINDER in session.prompt(transcript_path="")


class TestRecorderSession:
    def _cwd(self, session):
        return str(session.state_dir / "recorder_runs" / "work")

    def test_no_reminder(self, session):
        assert _REMINDER not in session.prompt(cwd=self._cwd(session))

    def test_no_early_block_after_write(self, session):
        session.add(
            _user(), _assistant(tool="Edit", tool_input={"file_path": "a.py"}), _result(), _assistant("x")
        )
        assert session.stop(cwd=self._cwd(session)) == {}

    def test_normal_cwd_still_blocks(self, session):
        session.add(
            _user(), _assistant(tool="Edit", tool_input={"file_path": "a.py"}), _result(), _assistant("x")
        )
        assert session.stop(cwd=str(session.state_dir))["decision"] == "block"


class TestClaudeDirWritesNotCounted:
    @pytest.mark.parametrize(
        "path",
        [
            "/Users/u/.claude/projects/p/memory/note.md",
            "/Users/u/.claude/plans/plan.md",
            "/repo/.claude/settings.json",
            "C:\\Users\\u\\.claude\\plans\\p.md",
        ],
    )
    def test_no_block(self, session, path):
        session.add(_user(), _assistant(tool="Write", tool_input={"file_path": path}), _result(), _assistant("x"))
        assert session.stop() == {}

    @pytest.mark.parametrize(
        "path", ["/repo/.claude-notes/a.md", "/repo/.claude/worktrees/w/src/a.py"]
    )
    def test_work_files_still_count(self, session, path):
        session.add(
            _user(),
            _assistant(tool="Write", tool_input={"file_path": path}),
            _result(),
            _assistant("x"),
        )
        assert session.stop()["decision"] == "block"


class TestBashWrites:
    @pytest.mark.parametrize(
        "command",
        [
            "sed -i 's/a/b/' report.py",
            "sed -i '' -e 's/a/b/' report.py",
            "python3 - <<'E'\np='report.py'\ns=open(p).read()\nopen(p,'w',encoding='utf-8').write(s)\nE",
            "python3 -c \"from pathlib import Path; Path('a.py').write_text('x')\"",
        ],
    )
    def test_in_place_edit_blocks(self, session, command):
        session.add(_user(), _assistant(tool="Bash", tool_input={"command": command}), _result(), _assistant("x"))
        assert session.stop()["decision"] == "block"

    @pytest.mark.parametrize(
        "command",
        ["git status", "sed -n 1,5p a.py", "python3 -c \"print(open('a.csv', 'r').read())\"", "pytest > /tmp/log.txt"],
    )
    def test_reading_or_logging_does_not_block(self, session, command):
        session.add(_user(), _assistant(tool="Bash", tool_input={"command": command}), _result(), _assistant("x"))
        assert session.stop() == {}


def test_reminder_count_equals_stop_grace():
    assert user_prompt_submit_hook._FIRST_USE_REMINDER_TURNS == stop_hook._CHECKIN_DEFER_TURNS
