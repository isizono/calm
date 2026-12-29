"""Codexの会話の記録から、ツールの失敗と自分の文を読んで教訓を届けるテスト。

hookに、Codexが送るイベントと、Codexの形の記録（公開ソースのprotocol/src/items.rs）を渡して見る。
"""
import contextlib
import io
import json
import sys
from pathlib import Path

import pytest

_HOOKS_DIR = Path(__file__).resolve().parents[2] / "hooks"
if str(_HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(_HOOKS_DIR))

import feedback_hook as hook  # type: ignore  # noqa: E402

from src.db import get_connection  # noqa: E402
from src.services import feedback_service as fs  # noqa: E402

pytestmark = pytest.mark.usefixtures("lessons_without_examples")

FAILED = "直前のツール失敗に関連する過去の躓き"
OLD_FLAG = {"tool": "Bash", "all": [{"field": "error", "op": "regex", "value": "unknown flag"}]}


def _create(name: str, body: str, **fields) -> None:
    result = fs.write_feedback_entry(name=name, action="create", body=body, **fields)
    assert result["ok"], result


def _query(sql: str) -> dict:
    with contextlib.closing(get_connection()) as conn:
        return dict(conn.execute(sql).fetchone())


class Codex:
    """1つのCodexのセッション。記録に行を足し、hookにイベントを流す。"""

    def __init__(self, path: Path, monkeypatch, capsys):
        self.path, self.monkeypatch, self.capsys, self.turn = path, monkeypatch, capsys, 0
        path.write_text("")

    def record(self, item: dict) -> None:
        line = {"timestamp": "t", "type": "event_msg", "payload": {"type": "item_completed", "item": item}}
        with self.path.open("a") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")

    def ran(self, command: str, output: str = "", status: str = "failed") -> None:
        self.record({
            "type": "CommandExecution", "id": f"c{self.path.stat().st_size}", "command": ["/bin/bash", "-lc", command],
            "cwd": "/repo", "source": "agent", "status": status, "aggregated_output": output,
            "exit_code": 0 if status == "completed" else 1,
        })

    def send(self, event: str, **fields) -> str:
        payload = {
            "hook_event_name": event, "session_id": "cx", "turn_id": f"t{self.turn}", "cwd": "/repo",
            "transcript_path": str(self.path), **fields,
        }
        self.monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        hook.main()
        return json.dumps(json.loads(self.capsys.readouterr().out or "{}"), ensure_ascii=False)

    def says(self, prompt: str = "続けて") -> str:
        self.turn += 1
        return self.send("UserPromptSubmit", prompt=prompt)

    def before(self, command: str, **fields) -> str:
        return self.send("PreToolUse", tool_name="Bash", tool_input={"command": command}, **fields)


@pytest.fixture
def codex(temp_db, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CALM_DB_PATH", temp_db)
    monkeypatch.setenv("CALM_HARNESS", "codex")
    session = Codex(tmp_path / "rollout.jsonl", monkeypatch, capsys)
    _create("old-flag", "旧フラグは無くなった", strength="notify", timing="tool_fail", condition=OLD_FLAG)
    session.says("始めて")
    return session


def test_failure_lesson_arrives_before_the_next_tool_once(codex):
    codex.ran("tool --old", "unknown flag: --old")
    out = codex.before("ls")
    assert FAILED in out and "旧フラグは無くなった" in out
    assert codex.before("ls") == "{}"
    # 同じ番でまた同じ失敗をしても繰り返さず、次の番の失敗ではまた届く
    codex.ran("tool --old", "unknown flag: --old")
    assert codex.before("ls") == "{}"
    codex.says()
    codex.ran("tool --old", "unknown flag: --old")
    assert "旧フラグは無くなった" in codex.before("ls")
    assert _query("SELECT delivered_count AS n FROM feedback_entries") == {"n": 2}


def test_failure_lesson_arrives_with_the_next_prompt(codex):
    codex.ran("tool --old", "unknown flag: --old")
    assert "旧フラグは無くなった" in codex.says()
    assert codex.before("ls") == "{}"


@pytest.mark.parametrize("status", ["completed", "declined"])
def test_only_failures_deliver(codex, status):
    codex.ran("tool --old", "unknown flag: --old", status=status)
    assert codex.before("ls") == "{}"


def test_failures_before_the_first_hook_are_not_dug_up(codex):
    codex.ran("tool --old", "unknown flag: --old")
    assert codex.before("ls", session_id="resumed") == "{}"


def test_blocked_call_leaves_the_failure_for_the_next_hook(codex):
    _create("no-force", "強制pushしない", strength="block", timing="pre_tool",
            condition={"tool": "Bash", "all": [{"field": "command", "op": "regex", "value": "--force"}]})
    codex.ran("tool --old", "unknown flag: --old")
    blocked = codex.before("git push --force")
    assert "deny" in blocked and "旧フラグ" not in blocked
    # 同じ引数での押し切りは通り、そこに届く
    passed = codex.before("git push --force")
    assert "deny" not in passed and "旧フラグは無くなった" in passed


def test_subagent_and_parent_are_read_separately(codex, tmp_path):
    codex.ran("tool --old", "unknown flag: --old")
    child = tmp_path / "child.jsonl"
    child.write_text("")
    sub = {"agent_id": "a1", "agent_type": "worker", "transcript_path": str(child)}
    assert codex.before("ls", **sub) == "{}"
    assert "旧フラグは無くなった" in codex.before("ls")


def test_unmatched_failure_asks_once_to_write_the_lesson_down(codex):
    codex.ran("make", "boom")
    assert hook.BOOTSTRAP_MESSAGE in codex.before("ls")
    codex.ran("make", "boom")
    assert codex.before("ls") == "{}"


def test_outcome_of_a_failure_lesson_is_settled(codex):
    codex.ran("tool run --old", "unknown flag: --old")
    codex.before("ls")
    codex.before("tool run --new")
    assert _query("SELECT outcome_fixed AS n FROM feedback_entries") == {"n": 1}


def test_failed_patch_is_matched_and_its_retry_is_settled(codex):
    _create("patch-context", "読み直してから当てる", strength="notify", timing="tool_fail",
            condition={"tool": "apply_patch", "all": []})
    codex.record({
        "type": "FileChange", "id": "p1", "status": "failed", "stdout": "", "stderr": "denied",
        "changes": {"/repo/src/a.py": {"type": "update", "unified_diff": "@@", "move_path": None}},
    })
    assert "読み直してから当てる" in codex.before("cat src/a.py")
    codex.send("PreToolUse", tool_name="apply_patch",
               tool_input={"command": "*** Begin Patch\n*** Update File: src/a.py\n@@\n*** End Patch"})
    assert _query("SELECT outcome_fixed AS n FROM feedback_entries WHERE name = 'patch-context'") == {"n": 1}


def test_patch_rejected_before_it_ran_delivers_without_waiting_for_an_outcome(codex):
    _create("patch-context", "読み直してから当てる", strength="notify", timing="tool_fail",
            condition={"tool": "apply_patch", "all": []})
    line = {"type": "response_item", "payload": {
        "type": "custom_tool_call_output", "call_id": "c", "output": "apply_patch verification failed: no match"}}
    with codex.path.open("a") as f:
        f.write(json.dumps(line) + "\n")
    assert "読み直してから当てる" in codex.before("ls")
    assert _query("SELECT COUNT(*) AS n FROM feedback_outcome_waits") == {"n": 0}


def test_note_on_own_words_reaches_codex(codex):
    _create("no-guess", "推測で書かない", strength="notify", timing="output",
            condition={"tool": None, "all": [{"field": "text", "op": "regex", "value": "おそらく"}]})
    codex.says()
    codex.record({"type": "AgentMessage", "id": "m", "content": [{"type": "Text", "text": "おそらく動きます"}]})
    assert "推測で書かない" in codex.says()


def test_claude_code_does_not_read_failures_from_the_transcript(codex, monkeypatch):
    monkeypatch.delenv("CALM_HARNESS")
    codex.path.write_text("")
    for entry in (
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "x", "name": "Bash", "input": {"command": "tool --old"}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "x", "is_error": True, "content": "unknown flag"}]}},
    ):
        with codex.path.open("a") as f:
            f.write(json.dumps(entry) + "\n")
    assert codex.before("ls") == "{}"
    assert codex.says() == "{}"


@pytest.mark.parametrize("line", [
    b"{broken", b"\xff\xfe", b"[1]", b'{"type": ["x"], "payload": 1}', b"[" * 100_000,
    b'{"type": "event_msg", "payload": {"type": "item_completed", "item": '
    b'{"type": "CommandExecution", "id": ["x"], "source": ["x"], "status": ["x"], "command": [1, null]}}}',
    b'{"type": "event_msg", "payload": {"type": "item_completed", "item": '
    b'{"type": "FileChange", "id": ["x"], "changes": ["x"], "status": "failed", "stderr": 1}}}',
    b'{"type": "event_msg", "payload": {"type": "item_completed", "item": '
    b'{"type": "McpToolCall", "id": {}, "arguments": 1, "status": "failed", "result": {"content": [1, {"text": 2}]}}}}',
])
def test_broken_line_does_not_stop_later_lessons(codex, line):
    with codex.path.open("ab") as f:
        f.write(line + b"\n")
    codex.before("ls")
    codex.ran("tool --old", "unknown flag: --old")
    assert "旧フラグは無くなった" in codex.before("ls")


def test_half_written_line_is_read_once_it_is_finished(codex):
    codex.ran("tool --old", "unknown flag: --old")
    whole = codex.path.read_bytes()
    codex.path.write_bytes(whole[:-20])
    assert codex.before("ls") == "{}"
    codex.path.write_bytes(whole)
    assert "旧フラグは無くなった" in codex.before("ls")


def test_line_separator_inside_a_text_does_not_split_the_line(codex):
    codex.ran("tool --old", "log\u2028unknown flag: --old\x85")
    assert "旧フラグは無くなった" in codex.before("ls")
