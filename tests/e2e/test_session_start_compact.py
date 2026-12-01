"""hooks/session_start_hook.py の E2E テスト（stdin→stdout）。

起動には tests.helpers の共有ヘルパーを使う（HOOK_STATE_DIR等が隔離される）。
"""
import pytest

from hooks.hook_state import HookState
from src.db import get_connection, init_database
from src.services import goal_service
from tests.helpers import run_session_start_hook, run_session_start_hook_process

SESSION_ID = "sess-compact"
TRANSCRIPT = "/tmp/example-transcript.jsonl"


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    db_path = str(tmp_path / "t.db")
    monkeypatch.setenv("DISCUSSION_DB_PATH", db_path)
    monkeypatch.setenv("CALM_DB_PATH", db_path)
    init_database()
    return db_path


def _seed_activity(title: str) -> int:
    conn = get_connection()
    try:
        activity_id = conn.execute(
            "INSERT INTO activities (title, description, status) VALUES (?, 'd', 'in_progress')",
            (title,),
        ).lastrowid
        conn.commit()
        return activity_id
    finally:
        conn.close()


def _check_in_state(tmp_path, monkeypatch, activity_id: int) -> dict:
    """HookStateにcheck-in先を書き、hookに渡すenvを返す。"""
    state_dir = tmp_path / "hook-state"
    monkeypatch.setattr(HookState, "BASE_DIR", state_dir)
    HookState(SESSION_ID).set_checked_in_activity(activity_id)
    return {"HOOK_STATE_DIR": str(state_dir)}


def _payload(source: str | None) -> dict:
    return {"session_id": SESSION_ID, "source": source, "transcript_path": TRANSCRIPT}


def _context(result: dict) -> str:
    return result["hookSpecificOutput"]["additionalContext"]


def test_compact_shows_position_and_transcript_path(temp_db, tmp_path, monkeypatch):
    activity_id = _seed_activity("[作業] compact後に戻る仕事")
    set_result = goal_service.set_goal(
        activity_id,
        {"new": {
            "handle": "compact-position",
            "statement": "終わる",
            "conditions": [{"statement": "テストが通る", "actor": "claude"}],
        }},
    )
    assert "error" not in set_result
    env = _check_in_state(tmp_path, monkeypatch, activity_id)

    context = _context(run_session_start_hook(temp_db, extra_env=env, stdin_payload=_payload("compact")))

    lines = context.splitlines()
    assert lines[0] == "check_in中のアクティビティ: [作業] compact後に戻る仕事（in_progress）"
    assert lines[1] == "goal: active"
    assert lines[2].startswith("次の一手: ")
    assert "テストが通る" in lines[2]
    assert lines[-1] == f"このセッションのtranscript path: {TRANSCRIPT}"


def test_compact_without_check_in_shows_only_transcript_path(temp_db):
    context = _context(run_session_start_hook(temp_db, stdin_payload=_payload("compact")))

    assert context == f"このセッションのtranscript path: {TRANSCRIPT}"


@pytest.mark.parametrize("source", ["startup", "resume", "clear", None])
def test_other_sources_emit_nothing(temp_db, tmp_path, monkeypatch, source):
    env = _check_in_state(tmp_path, monkeypatch, _seed_activity("[作業] 出さない"))

    assert run_session_start_hook(temp_db, extra_env=env, stdin_payload=_payload(source)) == {}


@pytest.mark.parametrize("broken", [False, True], ids=["db_absent", "db_broken"])
def test_compact_with_unusable_db_is_silent_success(tmp_path, monkeypatch, broken):
    db_path = tmp_path / "x.db"
    if broken:
        db_path.write_text("not a database")
    env = _check_in_state(tmp_path, monkeypatch, 1)

    result = run_session_start_hook_process(
        str(db_path), extra_env={**env, "CALM_DB_PATH": str(db_path)}, stdin_payload=_payload("compact")
    )

    assert result.returncode == 0
    assert result.stderr == ""
    assert TRANSCRIPT in result.stdout
    assert db_path.exists() == broken


def test_invalid_stdin_emits_nothing(temp_db):
    assert run_session_start_hook(temp_db, stdin_payload=None) == {}
