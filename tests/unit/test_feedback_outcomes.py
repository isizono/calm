"""配った教訓の結末（やめた・直した・そのまま・不明）のテスト。hookにイベントを順に流して見る。"""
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

FORCE_PUSH = {"tool": "Bash", "all": [{"field": "command", "op": "regex", "value": "push.*--force"}]}


@pytest.fixture(autouse=True)
def _db(monkeypatch, temp_db):
    monkeypatch.setenv("CALM_DB_PATH", temp_db)


def _create(name: str, **fields) -> None:
    result = fs.write_feedback_entry(name=name, action="create", body="テスト知見", **fields)
    assert result["ok"], result


def _send(event: str, capsys, monkeypatch, **fields) -> str:
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"hook_event_name": event, "session_id": "s1", **fields})))
    hook.main()
    return json.dumps(json.loads(capsys.readouterr().out or "{}"), ensure_ascii=False)


@pytest.fixture
def bash(capsys, monkeypatch):
    """Bashを実行する直前のイベントを流す。止められたらTrue。"""

    def run(command: str, **fields) -> bool:
        out = _send("PreToolUse", capsys, monkeypatch, tool_name="Bash", tool_input={"command": command}, **fields)
        return '"deny"' in out

    return run


def _outcomes() -> dict[str, int]:
    """決まった結末の回数と、まだ待っている配達の数。0は省く。"""
    with contextlib.closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT SUM(outcome_stopped) AS stopped, SUM(outcome_fixed) AS fixed, SUM(outcome_unchanged) AS unchanged, "
            "(SELECT COUNT(*) FROM feedback_outcome_waits) AS waiting FROM feedback_entries"
        ).fetchone()
    return {k: row[k] for k in row.keys() if row[k]}


@pytest.fixture
def no_force_push():
    _create("no-force-push", strength="block", timing="pre_tool", condition=FORCE_PUSH)


def test_same_call_again_is_unchanged(no_force_push, bash):
    assert bash("git push --force")
    assert _outcomes() == {"waiting": 1}
    assert not bash("git push --force")
    assert _outcomes() == {"unchanged": 1}


def test_same_command_without_the_problem_is_fixed(no_force_push, bash):
    assert bash("cd /repo && git push --force")
    assert not bash("GIT_TRACE=1 git push origin work")
    assert _outcomes() == {"fixed": 1}


def test_rewording_that_is_stopped_again_is_unchanged(no_force_push, bash):
    assert bash("git push --force")
    assert bash("git push origin work --force")
    assert _outcomes() == {"unchanged": 1, "waiting": 1}


def test_moving_on_to_other_work_is_stopped(no_force_push, bash):
    assert bash("git push --force")
    for i in range(hook.STOPPED_AFTER_CALLS - 1):
        bash(f"ls dir{i}")
    assert _outcomes() == {"waiting": 1}
    bash("cat file")
    assert _outcomes() == {"stopped": 1}


def test_calls_of_another_agent_do_not_decide(no_force_push, bash):
    assert bash("git push --force")
    bash("git push origin work", agent_id="a1", agent_type="helper")
    assert _outcomes() == {"waiting": 1}


def test_failed_tool_lesson_is_followed_too(bash, capsys, monkeypatch):
    _create("read-first", strength="notify", timing="tool_fail", condition={"tool": "Edit", "all": []})
    failed = {"file_path": "/repo/a.py", "old_string": "x"}
    out = _send("PostToolUseFailure", capsys, monkeypatch, tool_name="Edit", tool_input=failed, error="not found")
    assert "テスト知見" in out
    _send("PreToolUse", capsys, monkeypatch, tool_name="Edit", tool_input={**failed, "old_string": "y"})
    assert _outcomes() == {"fixed": 1}


def test_utterance_lesson_is_unknown_because_nothing_shows_the_result(capsys, monkeypatch):
    _create("on-talk", strength="notify", timing="utterance", condition={})
    assert "テスト知見" in _send("UserPromptSubmit", capsys, monkeypatch, prompt="直して", prompt_id="p1")
    assert _outcomes() == {}


def test_no_history_of_deliveries_is_left(no_force_push, bash):
    for i in range(6):
        bash(f"git push https://secret.example/{i} --force", agent_id=f"a{i}", agent_type="helper")
        bash("git push origin work", agent_id=f"a{i}", agent_type="helper")
    assert _outcomes() == {"fixed": 6}
    assert bash("git push --force https://secret.example/repo")
    with contextlib.closing(get_connection()) as conn:
        (row,) = conn.execute("SELECT * FROM feedback_outcome_waits").fetchall()
    assert not any("secret" in str(v) or "push" in str(v) for v in tuple(row))


def test_lesson_still_works_before_the_migration(no_force_push, bash):
    with contextlib.closing(get_connection()) as conn:
        conn.execute("DROP TABLE feedback_outcome_waits")
        for column in ("last_delivered_at", "delivered_human", "delivered_automatic"):
            conn.execute(f"ALTER TABLE feedback_entries DROP COLUMN {column}")
        conn.commit()
    assert bash("git push --force")
    assert not bash("git push --force")
    with contextlib.closing(get_connection()) as conn:
        assert tuple(conn.execute("SELECT delivered_count, overridden_count FROM feedback_entries").fetchone()) == (1, 1)


def test_waits_of_windows_that_ended_are_dropped(no_force_push, bash):
    bash("git push --force", session_id="ended")
    with contextlib.closing(get_connection()) as conn:
        conn.execute("UPDATE feedback_outcome_waits SET created_at = datetime('now', '-2 days')")
        conn.commit()
    bash("git push --force")
    assert _outcomes() == {"waiting": 1}


@pytest.mark.parametrize(
    ("mode", "spoke", "fields", "expected"),
    [
        ("interactive", True, {}, (1, 0)),
        ("interactive", False, {}, (0, 0)),
        ("headless", True, {}, (0, 1)),
        ("interactive", True, {"agent_id": "a1", "agent_type": "helper"}, (0, 1)),
        (None, False, {}, (0, 0)),
    ],
)
def test_deliveries_are_counted_by_kind_of_window(no_force_push, bash, mode, spoke, fields, expected):
    with contextlib.closing(get_connection()) as conn:
        if mode:
            conn.execute(
                "INSERT INTO sessions (session_id, id_kind, cli_session_id, mode, last_human_prompt_at) "
                "VALUES ('b1', 'bridge', 's1', ?, CASE WHEN ? THEN CURRENT_TIMESTAMP END)", (mode, spoke),
            )
        conn.commit()
    assert bash("git push --force", **fields)
    with contextlib.closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT delivered_human, delivered_automatic, last_delivered_at IS NOT NULL FROM feedback_entries"
        ).fetchone()
    assert tuple(row) == (*expected, 1)


@pytest.mark.parametrize("review", ["update", "note", "stumble"])
def test_reviewing_starts_the_counts_over_but_a_stumble_does_not(no_force_push, bash, review):
    bash("git push --force")
    bash("git push --force")
    if review == "update":
        read_mark = fs.get_feedback_entries(query="no-force-push")["entries"][0]["read_mark"]
        assert fs.write_feedback_entry(name="no-force-push", action="update", body="直した", read_mark=read_mark)["ok"]
    else:
        assert fs.add_feedback_note("no-force-push", review, "見た")["ok"]
    with contextlib.closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT delivered_count, reviewed_delivered, overridden_count, reviewed_overridden FROM feedback_entries"
        ).fetchone()
    assert tuple(row) == ((1, 0, 1, 0) if review == "stumble" else (1, 1, 1, 1))
    assert _outcomes() == ({"unchanged": 1} if review == "stumble" else {})
