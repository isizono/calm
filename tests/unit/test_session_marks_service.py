"""目印の読み書き（src/services/session_marks_service.py）のテスト。実DB(temp_db)で確かめる。"""
import pytest

from src.db import get_connection
from src.infra.marks_protocol import EXCLUDE_REPOS_ENV
from src.services import session_ledger_service, session_marks_service


def _payload(**over):
    base = {
        "v": 1,
        "harness": "codex",
        "host": "devbox-1",
        "repo": "IsiZono/calm",
        "branch": "patrol-quick-probe",
        "files": ["src/work_board/patrol.py", "docs/a.md"],
        "cwd_miss": 0,
    }
    base.update(over)
    return base


def _marks(session_id: str) -> list[tuple]:
    return [(m["kind"], m["fingerprint"], m["label"]) for m in session_marks_service.get_session_marks(session_id)]


def _counters() -> dict[tuple[str, str], int]:
    return {(c["harness"], c["name"]): c["count"] for c in session_marks_service.get_counters()}


def _execute(sql: str, params=()) -> None:
    conn = get_connection()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def touched_session(temp_db):
    """ツール呼び出しで作られた台帳の行（harness・hostが空）。"""
    session_ledger_service.touch_tool_calls([("s1", "bridge")])
    return "s1"


class TestLauncherMarks:
    def test_writes_repo_branch_and_files_with_normalized_keys(self, touched_session):
        written = session_marks_service.apply_launcher_marks("s1", _payload())
        assert written == 4
        assert _marks("s1") == [
            ("branch", "isizono/calm:patrol-quick-probe", "patrol-quick-probe"),
            ("file", "isizono/calm:docs/a.md", "docs/a.md"),
            ("file", "isizono/calm:src/work_board/patrol.py", "src/work_board/patrol.py"),
            ("repo", "isizono/calm", "IsiZono/calm"),
        ]

    def test_replaces_the_set_and_removes_files_no_longer_changed(self, touched_session):
        session_marks_service.apply_launcher_marks("s1", _payload())
        session_marks_service.apply_launcher_marks(
            "s1", _payload(branch="other", files=["src/new.py"])
        )
        assert _marks("s1") == [
            ("branch", "isizono/calm:other", "other"),
            ("file", "isizono/calm:src/new.py", "src/new.py"),
            ("repo", "isizono/calm", "IsiZono/calm"),
        ]

    def test_leaving_the_repo_clears_launcher_marks_but_keeps_log_marks(self, touched_session):
        session_marks_service.apply_launcher_marks("s1", _payload())
        session_marks_service.add_log_marks("s1", ["KeyError: 'x'"], [])
        session_marks_service.apply_launcher_marks("s1", _payload(repo=None))
        assert [kind for kind, _, _ in _marks("s1")] == ["error"]

    def test_marks_of_other_sessions_are_untouched(self, touched_session):
        session_marks_service.apply_launcher_marks("s1", _payload())
        session_marks_service.apply_launcher_marks("s2", _payload(files=[]))
        assert len(_marks("s1")) == 4
        assert [kind for kind, _, _ in _marks("s2")] == ["branch", "repo"]

    def test_untrusted_files_are_rechecked(self, touched_session):
        session_marks_service.apply_launcher_marks(
            "s1", _payload(files=[".env.local", "/etc/hosts", "uv.lock", "src/ok.py"])
        )
        assert [fp for kind, fp, _ in _marks("s1") if kind == "file"] == ["isizono/calm:src/ok.py"]

    def test_worktrees_of_the_same_repo_are_merged_and_excluded_ones_are_left_out(self, touched_session, monkeypatch):
        monkeypatch.setenv(EXCLUDE_REPOS_ENV, "me/private")
        others = [
            {"repo": "isizono/calm", "branch": "x", "files": ["docs/a.md", "src/x.py"]},
            {"repo": "me/private", "branch": "main", "files": ["secret-plan.md"]},
        ]
        session_marks_service.apply_launcher_marks("s1", _payload(others=others))
        assert sorted(fp for _, fp, _ in _marks("s1")) == [
            "isizono/calm", "isizono/calm:docs/a.md", "isizono/calm:patrol-quick-probe",
            "isizono/calm:src/work_board/patrol.py", "isizono/calm:src/x.py", "isizono/calm:x",
        ]

    def test_excluded_repo_writes_nothing_and_clears_existing(self, touched_session, monkeypatch):
        session_marks_service.apply_launcher_marks("s1", _payload())
        monkeypatch.setenv(EXCLUDE_REPOS_ENV, "someone/else, isizono/CALM")
        assert session_marks_service.apply_launcher_marks("s1", _payload()) == 0
        assert _marks("s1") == []

    def test_fills_empty_harness_and_host_but_keeps_registered_ones(self, touched_session):
        session_ledger_service.register(
            "s2", id_kind="bridge", harness="claude_code", host="laptop", mode="interactive"
        )
        session_marks_service.apply_launcher_marks("s1", _payload())
        session_marks_service.apply_launcher_marks("s2", _payload())
        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT session_id, harness, host FROM sessions ORDER BY session_id"
            ).fetchall()
        finally:
            conn.close()
        assert [tuple(r) for r in rows] == [("s1", "codex", "devbox-1"), ("s2", "claude_code", "laptop")]

    def test_marks_carry_the_last_checked_in_activity(self, touched_session):
        _execute("UPDATE sessions SET last_checkin_activity_id = 77 WHERE session_id = 's1'")
        session_marks_service.apply_launcher_marks("s1", _payload(files=[]))
        assert {m["activity_id"] for m in session_marks_service.get_session_marks("s1")} == {77}

    def test_resend_refreshes_kept_marks_and_follows_a_new_activity_and_label(self, touched_session):
        """送り直しでは、残る目印の時刻と作業を1文で更新し、表示名が変わったものだけ書き直す。"""
        session_marks_service.apply_launcher_marks("s1", _payload())
        _execute("UPDATE session_marks SET updated_at = datetime('now', '-6 days')")
        _execute("UPDATE sessions SET last_checkin_activity_id = 9 WHERE session_id = 's1'")

        written, changed = session_marks_service.replace_launcher_marks("s1", _payload(repo="isizono/CALM"))

        assert (written, changed) == (4, False)
        marks = session_marks_service.get_session_marks("s1")
        assert {m["activity_id"] for m in marks} == {9}
        assert ("repo", "isizono/calm", "isizono/CALM") in _marks("s1")
        conn = get_connection()
        try:
            stale = conn.execute(
                "SELECT COUNT(*) FROM session_marks WHERE updated_at < datetime('now', '-1 day')"
            ).fetchone()[0]
        finally:
            conn.close()
        assert stale == 0

    def test_counts_marks_and_cwd_misses_per_runtime(self, touched_session):
        """読めなかった回は cwd_unavailable に、読めたと報告したヘッダーは cwd_read に数える
        （見回りが読めない回の割合を見る分母）。"""
        session_marks_service.apply_launcher_marks("s1", _payload(cwd_miss=3))
        session_marks_service.apply_launcher_marks("s1", _payload(harness="claude_code", files=[]))
        assert _counters() == {
            ("codex", "marks_written"): 4,
            ("codex", "cwd_unavailable"): 3,
            ("claude_code", "marks_written"): 2,
            ("claude_code", "cwd_read"): 1,
        }

    def test_malformed_payload_is_counted_as_rejected(self, touched_session):
        session_ledger_service.register(
            "s3", id_kind="bridge", harness="claude_code", host="laptop", mode="interactive"
        )
        assert session_marks_service.apply_launcher_marks("s3", {"v": 2}) == 0
        session_marks_service.count_rejected_header("unknown-session")
        assert _counters() == {("claude_code", "header_rejected"): 1, ("unknown", "header_rejected"): 1}


class TestLogMarks:
    def test_errors_and_resources_are_added_with_activity(self, touched_session):
        _execute("UPDATE sessions SET last_checkin_activity_id = 5 WHERE session_id = 's1'")
        written = session_marks_service.add_log_marks(
            "s1",
            ["ValueError: port could not be cast to integer: '8080'",
             "arn:aws:s3:::my-bucket/private/key.txt"],
            ["res:prod-db", "domain:calm"],
        )
        assert written == 3
        assert [(m["kind"], m["label"], m["activity_id"]) for m in session_marks_service.get_session_marks("s1")] == [
            ("error", "ValueError: port could not be cast to integer: <str>", 5),
            ("resource", "AWS s3 my-bucket/private/key.txt", 5),
            ("resource", "prod-db", 5),
        ]

    def test_log_marks_are_appended_not_replaced(self, touched_session):
        session_marks_service.add_log_marks("s1", ["KeyError: 'a'"], [])
        session_marks_service.add_log_marks("s1", ["TypeError: bad operand"], [])
        session_marks_service.add_log_marks("s1", ["KeyError: 'b'"], [])
        assert sorted(label for _, _, label in _marks("s1")) == ["KeyError: <str>", "TypeError: bad operand"]

    def test_text_without_marks_writes_nothing(self, touched_session):
        assert session_marks_service.add_log_marks("s1", ["方針を決めた"], ["domain:calm"]) == 0
        assert _marks("s1") == []
        assert _counters() == {}


class TestCleanup:
    def test_removes_old_log_marks_and_launcher_marks_of_ended_sessions(self, touched_session):
        session_marks_service.apply_launcher_marks("s1", _payload(files=[]))
        session_marks_service.add_log_marks("s1", ["KeyError: 'a'"], [])
        session_marks_service.apply_launcher_marks("gone", _payload(files=[]))
        _execute("UPDATE session_marks SET updated_at = datetime('now', '-8 days')")

        assert session_marks_service.cleanup_stale_marks() == 3
        # 生きているセッションの repo・branch は古くても残す（ヘッダーは変わったときしか来ない）
        assert [kind for kind, _, _ in _marks("s1")] == ["branch", "repo"]
        assert _marks("gone") == []

    def test_recent_marks_are_kept(self, touched_session):
        session_marks_service.add_log_marks("s1", ["KeyError: 'a'"], [])
        _execute("UPDATE session_marks SET updated_at = datetime('now', '-6 days')")
        assert session_marks_service.cleanup_stale_marks() == 0
        assert len(_marks("s1")) == 1
