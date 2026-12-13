"""hooks/hook_state.py のユニットテスト"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hooks.hook_state import HookState


@pytest.fixture
def hook_state(tmp_path, monkeypatch):
    monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
    return HookState("test-session-123")


class TestBlockCount:
    def test_get_returns_zero_when_no_file(self, hook_state):
        assert hook_state.get_block_count() == 0

    def test_increment(self, hook_state):
        assert hook_state.increment_block_count() == 1
        assert hook_state.increment_block_count() == 2

    def test_reset_then_get(self, hook_state):
        hook_state.increment_block_count()
        hook_state.increment_block_count()
        hook_state.reset_block_count()
        assert hook_state.get_block_count() == 0

    def test_corrupted_file_returns_zero(self, hook_state):
        path = hook_state._path("block_count")
        path.write_text("abc")
        assert hook_state.get_block_count() == 0


class TestTrackedAskIds:
    def test_get_returns_empty_list_when_no_file(self, hook_state):
        assert hook_state.get_tracked_ask_ids() == []

    def test_add_then_get(self, hook_state):
        hook_state.add_tracked_ask_ids([1, 2, 3])
        assert hook_state.get_tracked_ask_ids() == [1, 2, 3]

    def test_add_is_idempotent_on_duplicates(self, hook_state):
        hook_state.add_tracked_ask_ids([1, 2])
        hook_state.add_tracked_ask_ids([2, 3])
        assert hook_state.get_tracked_ask_ids() == [1, 2, 3]

    def test_add_empty_list_is_noop(self, hook_state):
        hook_state.add_tracked_ask_ids([1])
        hook_state.add_tracked_ask_ids([])
        assert hook_state.get_tracked_ask_ids() == [1]

    def test_remove_drops_specified_ids_only(self, hook_state):
        hook_state.add_tracked_ask_ids([1, 2, 3])
        hook_state.remove_tracked_ask_ids([2])
        assert hook_state.get_tracked_ask_ids() == [1, 3]

    def test_remove_all_deletes_file(self, hook_state):
        hook_state.add_tracked_ask_ids([1, 2])
        hook_state.remove_tracked_ask_ids([1, 2])
        assert hook_state.get_tracked_ask_ids() == []
        assert not hook_state._path("tracked_ask_ids").exists()

    def test_remove_nonexistent_id_is_noop(self, hook_state):
        hook_state.add_tracked_ask_ids([1])
        hook_state.remove_tracked_ask_ids([999])
        assert hook_state.get_tracked_ask_ids() == [1]

    def test_corrupted_line_is_skipped(self, hook_state):
        path = hook_state._path("tracked_ask_ids")
        path.write_text("1\nnot-an-int\n3\n")
        assert hook_state.get_tracked_ask_ids() == [1, 3]

    def test_cleared_by_clear_session(self, hook_state):
        hook_state.add_tracked_ask_ids([1, 2])
        HookState.clear_session("test-session-123")
        assert hook_state.get_tracked_ask_ids() == []


class TestTranscriptOffset:
    def test_get_returns_zero_when_no_file(self, hook_state):
        assert hook_state.get_transcript_offset() == 0

    def test_set_then_get(self, hook_state):
        hook_state.set_transcript_offset(12345)
        assert hook_state.get_transcript_offset() == 12345

    def test_corrupted_file_returns_zero(self, hook_state):
        path = hook_state._path("transcript_offset")
        path.write_text("abc")
        assert hook_state.get_transcript_offset() == 0


class TestSanitizeOffset:
    def test_get_returns_zero_when_no_file(self, hook_state):
        assert hook_state.get_sanitize_offset() == 0

    def test_set_then_get(self, hook_state):
        hook_state.set_sanitize_offset(67890)
        assert hook_state.get_sanitize_offset() == 67890

    def test_corrupted_file_returns_zero(self, hook_state):
        path = hook_state._path("sanitize_offset")
        path.write_text("not-an-int")
        assert hook_state.get_sanitize_offset() == 0

    def test_independent_of_transcript_offset(self, hook_state):
        hook_state.set_transcript_offset(100)
        hook_state.set_sanitize_offset(200)
        assert hook_state.get_transcript_offset() == 100
        assert hook_state.get_sanitize_offset() == 200


class TestSanitizeFailureCount:
    def test_get_returns_zero_when_no_file(self, hook_state):
        assert hook_state.get_sanitize_failure_count() == 0

    def test_set_then_get(self, hook_state):
        hook_state.set_sanitize_failure_count(2)
        assert hook_state.get_sanitize_failure_count() == 2

    def test_corrupted_file_returns_zero(self, hook_state):
        path = hook_state._path("sanitize_failure_count")
        path.write_text("not-an-int")
        assert hook_state.get_sanitize_failure_count() == 0

    def test_cleared_by_clear_session(self, hook_state, tmp_path):
        hook_state.set_sanitize_failure_count(3)
        HookState.clear_session("test-session-123")
        assert hook_state.get_sanitize_failure_count() == 0


class TestCurrentTurn:
    def test_get_returns_zero_when_no_file(self, hook_state):
        assert hook_state.get_current_turn() == 0

    def test_set_then_get(self, hook_state):
        hook_state.set_current_turn(5)
        assert hook_state.get_current_turn() == 5

    def test_corrupted_file_returns_zero(self, hook_state):
        path = hook_state._path("current_turn")
        path.write_text("abc")
        assert hook_state.get_current_turn() == 0


class TestCheckedInActivity:
    def test_get_returns_none_when_no_file(self, hook_state):
        assert hook_state.get_checked_in_activity() is None

    def test_set_then_get(self, hook_state):
        hook_state.set_checked_in_activity(42)
        assert hook_state.get_checked_in_activity() == 42


class TestEventsJsonl:
    def test_read_returns_empty_when_no_file(self, hook_state):
        assert hook_state.read_events() == []

    def test_append_then_read(self, hook_state):
        events = [
            {"e": "tool", "name": "add_decisions", "turn": 1},
            {"e": "meta", "topic": "test-topic", "turn": 1},
        ]
        hook_state.append_events(events)
        result = hook_state.read_events()
        assert len(result) == 2
        assert result[0]["e"] == "tool"
        assert result[1]["e"] == "meta"

    def test_append_is_additive(self, hook_state):
        hook_state.append_events([{"e": "tool", "name": "search", "turn": 1}])
        hook_state.append_events([{"e": "meta", "topic": "topic-a", "turn": 2}])
        result = hook_state.read_events()
        assert len(result) == 2

    def test_empty_list_does_not_create_file(self, hook_state):
        hook_state.append_events([])
        assert not hook_state.events_path.exists()

    def test_malformed_json_line_skipped(self, hook_state):
        with open(hook_state.events_path, "w") as f:
            f.write('{"e": "tool", "name": "search", "turn": 1}\n')
            f.write("not json\n")
            f.write('{"e": "meta", "topic": "t", "turn": 2}\n')
        result = hook_state.read_events()
        assert len(result) == 2

    def test_events_path(self, hook_state):
        assert hook_state.events_path.name == "events_test-session-123.jsonl"


class TestClearSession:
    def test_clears_all_state_files(self, tmp_path, monkeypatch):
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("sess-abc")

        # 全種類の状態ファイルを作成
        state.increment_block_count()
        state.set_transcript_offset(100)
        state.set_current_turn(3)
        state.set_checked_in_activity(42)
        state.append_events([{"e": "tool", "name": "search", "turn": 1}])

        # clear
        HookState.clear_session("sess-abc")

        # 全ファイルが消えている
        assert state.get_block_count() == 0
        assert state.get_transcript_offset() == 0
        assert state.get_current_turn() == 0
        assert state.get_checked_in_activity() is None
        assert state.read_events() == []

    @pytest.mark.skipif(os.name == "nt", reason="Windowsでは一時ファイルの持ち主の生死を判定しない")
    def test_removes_temp_files_left_by_dead_writers_only(self, tmp_path, monkeypatch):
        """置き換える前に止められたプロセスの一時ファイルは消し、生きているプロセスが
        書いている最中の一時ファイルは残す。"""
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        HookState("sess-tmp")
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        dead = tmp_path / f".block_count_sess-tmp.{proc.pid}.tmp"
        live = tmp_path / f".transcript_offset_sess-tmp.{os.getpid()}.tmp"
        dead.write_text("1")
        live.write_text("2")

        HookState.clear_session("sess-tmp")

        assert not dead.exists()
        assert live.exists()

    def test_clears_events_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("sess-events")
        state.append_events([{"e": "meta", "topic": "t", "turn": 1}])
        assert state.events_path.exists()

        HookState.clear_session("sess-events")
        assert not state.events_path.exists()

    def test_oserror_on_one_file_is_swallowed_and_others_still_removed(self, tmp_path, monkeypatch):
        """1ファイルのunlinkがOSError（Windowsの共有違反相当）を起こしても例外を
        外に出さず、残りのファイルは削除される。"""
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("sess-partial")
        state.increment_block_count()
        state.set_transcript_offset(100)
        locked_path = state._path("block_count")

        real_unlink = Path.unlink

        def flaky_unlink(self, *args, **kwargs):
            if self == locked_path:
                raise OSError(32, "The process cannot access the file")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", flaky_unlink)

        HookState.clear_session("sess-partial")

        assert locked_path.exists()
        assert state.get_transcript_offset() == 0

    def test_oserror_on_events_file_is_swallowed_and_others_still_removed(self, tmp_path, monkeypatch):
        """events.jsonlは命名規則が違うため個別にunlinkしている。そちらの
        unlinkがOSErrorを起こしても例外を外に出さず、残りのファイルは削除される。"""
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("sess-partial-events")
        state.set_transcript_offset(100)
        state.append_events([{"e": "meta", "topic": "t", "turn": 1}])
        events_path = state.events_path

        real_unlink = Path.unlink

        def flaky_unlink(self, *args, **kwargs):
            if self == events_path:
                raise OSError(32, "The process cannot access the file")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", flaky_unlink)

        HookState.clear_session("sess-partial-events")

        assert events_path.exists()
        assert state.get_transcript_offset() == 0


class TestClearSessionPreserve:
    """clear_session(preserve=...): 指定prefixのファイルをクリア対象から除外する。

    compact（セッションを継続したまま発火するイベント）で、pullに委ねるべき
    tracked_ask_idsのような情報をクリアしないための機構。
    """

    def test_preserve_excludes_specified_prefix(self, tmp_path, monkeypatch):
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("sess-preserve")
        state.add_tracked_ask_ids([1, 2])
        state.set_current_turn(5)

        HookState.clear_session("sess-preserve", preserve={"tracked_ask_ids"})

        assert state.get_tracked_ask_ids() == [1, 2]
        assert state.get_current_turn() == 0

    def test_preserve_events_keeps_events_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("sess-preserve-events")
        state.append_events([{"e": "meta", "topic": "t", "turn": 1}])

        HookState.clear_session("sess-preserve-events", preserve={"events"})

        assert state.events_path.exists()

    def test_no_preserve_arg_clears_everything(self, tmp_path, monkeypatch):
        """デフォルト（preserve未指定）は従来通り全削除する（後方互換）"""
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("sess-no-preserve")
        state.add_tracked_ask_ids([1, 2])

        HookState.clear_session("sess-no-preserve")

        assert state.get_tracked_ask_ids() == []


class TestSessionIdSlash:
    def test_slash_replaced_with_underscore(self, tmp_path, monkeypatch):
        """session_idに含まれる '/' がファイル名では '_' に置換される"""
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("user/session/123")
        state.set_current_turn(5)

        # ファイル名に '/' が含まれず '_' に置換されている
        expected_file = tmp_path / "current_turn_user_session_123"
        assert expected_file.exists()
        assert expected_file.read_text().strip() == "5"


class TestMainCli:
    def test_clear_via_cli(self, tmp_path, monkeypatch):
        """CLIのclearコマンドで全状態ファイルが削除される"""
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)

        # 状態ファイルを作成
        state = HookState("cli-test-sess")
        state.set_current_turn(3)
        state.increment_block_count()

        # ファイルが存在する
        assert state.get_current_turn() == 3
        assert state.get_block_count() == 1

        # CLIで clear を実行（HOOK_STATE_DIR環境変数でBASE_DIRをオーバーライド）
        project_root = Path(__file__).resolve().parents[2]
        input_json = json.dumps({"session_id": "cli-test-sess"})
        result = subprocess.run(
            [sys.executable, "hooks/hook_state.py", "clear"],
            input=input_json,
            capture_output=True,
            text=True,
            cwd=str(project_root),
            env={**os.environ, "HOOK_STATE_DIR": str(tmp_path)},
        )
        assert result.returncode == 0

        # CLIで実際にファイルが削除されたことを確認
        assert state.get_current_turn() == 0
        assert state.get_block_count() == 0

    @pytest.mark.parametrize("stdin_text", ["", "  \n", "not json"])
    def test_clear_with_empty_or_invalid_stdin_exits_quietly(self, tmp_path, monkeypatch, stdin_text):
        """stdinが空・JSONでないときは、トレースバックを出さず何も消さずに終了0で抜ける。"""
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("cli-keep")
        state.set_current_turn(2)
        project_root = Path(__file__).resolve().parents[2]
        result = subprocess.run(
            [sys.executable, "hooks/hook_state.py", "clear"],
            input=stdin_text,
            capture_output=True,
            text=True,
            cwd=str(project_root),
            env={**os.environ, "HOOK_STATE_DIR": str(tmp_path)},
        )
        assert result.returncode == 0
        assert result.stderr == ""
        assert state.get_current_turn() == 2

    def test_compact_source_preserves_tracked_ask_ids(self, tmp_path, monkeypatch):
        """source=compactのclear呼び出しでは、追跡中ask_id一覧（tracked_ask_ids）
        がクリアされない（compactはセッションを継続したまま発火するイベントで
        あるため）。他の状態は通常通りクリアされる"""
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("cli-compact-sess")
        state.set_current_turn(3)
        state.add_tracked_ask_ids([1, 2])

        project_root = Path(__file__).resolve().parents[2]
        input_json = json.dumps({"session_id": "cli-compact-sess", "source": "compact"})
        result = subprocess.run(
            [sys.executable, "hooks/hook_state.py", "clear"],
            input=input_json,
            capture_output=True,
            text=True,
            cwd=str(project_root),
            env={**os.environ, "HOOK_STATE_DIR": str(tmp_path)},
        )
        assert result.returncode == 0

        assert state.get_current_turn() == 0
        assert state.get_tracked_ask_ids() == [1, 2]

    def test_compact_source_preserves_notified_ask_ids(self, tmp_path, monkeypatch):
        """compactをまたいでも知らせ済みask_idとcheck-in先・時刻が残る（同じaskを二度
        知らせず、SessionStartのhookが並列でcheck-in先を読めるようにするため）。
        startup等では消える"""
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        project_root = Path(__file__).resolve().parents[2]

        def clear(session: str, source: str) -> None:
            result = subprocess.run(
                [sys.executable, "hooks/hook_state.py", "clear"],
                input=json.dumps({"session_id": session, "source": source}),
                capture_output=True,
                text=True,
                cwd=str(project_root),
                env={**os.environ, "HOOK_STATE_DIR": str(tmp_path)},
            )
            assert result.returncode == 0

        compact = HookState("cli-compact-notified")
        compact.add_notified_ask_ids([5, 7])
        compact.set_checked_in_activity(42)
        compact.set_checked_in_at("2026-10-04 05:12:33")
        clear("cli-compact-notified", "compact")
        assert compact.get_notified_ask_ids() == {5, 7}
        assert compact.get_checked_in_activity() == 42
        assert compact.get_checked_in_at() == "2026-10-04 05:12:33"

        startup = HookState("cli-startup-notified")
        startup.add_notified_ask_ids([5])
        clear("cli-startup-notified", "startup")
        assert startup.get_notified_ask_ids() == set()

    def test_compact_source_preserves_checkin_block_fired(self, tmp_path, monkeypatch):
        """check-in強制blockの発火済みはcompactをまたいで残る（compactのたびに
        もう一度blockしないため）。startup等では消える"""
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        project_root = Path(__file__).resolve().parents[2]

        def clear(session: str, source: str) -> None:
            result = subprocess.run(
                [sys.executable, "hooks/hook_state.py", "clear"],
                input=json.dumps({"session_id": session, "source": source}),
                capture_output=True,
                text=True,
                cwd=str(project_root),
                env={**os.environ, "HOOK_STATE_DIR": str(tmp_path)},
            )
            assert result.returncode == 0

        compact = HookState("cli-compact-block")
        compact.set_checkin_block_fired()
        clear("cli-compact-block", "compact")
        assert compact.get_checkin_block_fired() is True

        resume = HookState("cli-resume-block")
        resume.set_checkin_block_fired()
        clear("cli-resume-block", "resume")
        assert resume.get_checkin_block_fired() is False

    def test_compact_source_preserves_sanitize_state(self, tmp_path, monkeypatch):
        """source=compactのclear呼び出しでは、sanitize_backfill_hookの再開位置
        （sanitize_offset）と連続失敗回数（sanitize_failure_count）もクリア
        されない（これらが消えると冪等な再開とループ防止ガードがcompactごとに
        リセットされてしまうため）"""
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("cli-compact-sanitize-sess")
        state.set_sanitize_offset(123)
        state.set_sanitize_failure_count(2)

        project_root = Path(__file__).resolve().parents[2]
        input_json = json.dumps({"session_id": "cli-compact-sanitize-sess", "source": "compact"})
        result = subprocess.run(
            [sys.executable, "hooks/hook_state.py", "clear"],
            input=input_json,
            capture_output=True,
            text=True,
            cwd=str(project_root),
            env={**os.environ, "HOOK_STATE_DIR": str(tmp_path)},
        )
        assert result.returncode == 0

        assert state.get_sanitize_offset() == 123
        assert state.get_sanitize_failure_count() == 2

    def test_non_compact_source_clears_tracked_ask_ids(self, tmp_path, monkeypatch):
        """source=startup等の通常clearでは従来通りtracked_ask_idsもクリアされる
        （質問者セッションが実質終わった扱いとなり、以降の回収はpullに委ねる設計）"""
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("cli-startup-sess")
        state.add_tracked_ask_ids([1, 2])

        project_root = Path(__file__).resolve().parents[2]
        input_json = json.dumps({"session_id": "cli-startup-sess", "source": "startup"})
        result = subprocess.run(
            [sys.executable, "hooks/hook_state.py", "clear"],
            input=input_json,
            capture_output=True,
            text=True,
            cwd=str(project_root),
            env={**os.environ, "HOOK_STATE_DIR": str(tmp_path)},
        )
        assert result.returncode == 0
        assert state.get_tracked_ask_ids() == []


class TestClearForSource:
    """SessionStartのsourceごとに何が残るか（#911: resumeで未配達のnudgeが消えない）"""

    def test_resume_keeps_only_undelivered_nudges(self, tmp_path, monkeypatch):
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("resume-sess")
        state.set_current_turn(4)
        state.set_transcript_offset(1234)
        state.append_events(
            [
                {"e": "tool", "name": "add_logs", "turn": 1},
                {"e": "nudge", "type": "record_missing", "turn": 2, "consumed": True},
                {"e": "nudge", "type": "logs_sparse", "turn": 4, "topic_id": 9, "message": "m"},
            ]
        )

        HookState.clear_for_source("resume-sess", "resume")

        # 配達済みのnudgeとtoolイベントは消え、未配達のnudgeだけが残る
        assert state.read_events() == [
            {"e": "nudge", "type": "logs_sparse", "turn": 4, "topic_id": 9, "message": "m"},
        ]
        # transcriptの読み直し位置は消えるので、次のStopが先頭からイベントを作り直す
        assert state.get_current_turn() == 0
        assert state.get_transcript_offset() == 0

    def test_resume_without_pending_nudges_leaves_no_events_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("resume-empty")
        state.append_events([{"e": "nudge", "type": "record_missing", "turn": 2, "consumed": True}])

        HookState.clear_for_source("resume-empty", "resume")

        assert not state.events_path.exists()

    @pytest.mark.parametrize("source", ["startup", "clear", None])
    def test_other_sources_still_clear_nudges(self, tmp_path, monkeypatch, source):
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("other-sess")
        state.append_events([{"e": "nudge", "type": "record_missing", "turn": 2}])

        HookState.clear_for_source("other-sess", source)

        assert state.read_events() == []

    def test_compact_keeps_preserved_files_but_not_nudges(self, tmp_path, monkeypatch):
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("compact-sess")
        state.set_current_turn(3)
        state.append_events([{"e": "nudge", "type": "record_missing", "turn": 2}])
        preserved = tmp_path / "tracked_ask_ids_compact-sess"
        preserved.write_text("[7]", encoding="utf-8")

        HookState.clear_for_source("compact-sess", "compact")

        assert preserved.read_text(encoding="utf-8") == "[7]"
        assert state.get_current_turn() == 0
        assert state.read_events() == []


class TestDeliveredAskIds:
    def test_mark_delivered_records_and_untracks(self, hook_state):
        hook_state.add_tracked_ask_ids([1, 2, 3])
        hook_state.mark_asks_delivered([2])
        assert hook_state.get_delivered_ask_ids() == {2}
        assert hook_state.get_tracked_ask_ids() == [1, 3]

    def test_empty_is_noop(self, hook_state):
        hook_state.mark_asks_delivered([])
        assert hook_state.get_delivered_ask_ids() == set()


class TestClearCliResumeKeepsAskTracking:
    def _run_clear(self, tmp_path, session_id, source):
        project_root = Path(__file__).resolve().parents[2]
        return subprocess.run(
            [sys.executable, "hooks/hook_state.py", "clear"],
            input=json.dumps({"session_id": session_id, "source": source}),
            capture_output=True,
            text=True,
            cwd=str(project_root),
            env={**os.environ, "HOOK_STATE_DIR": str(tmp_path)},
        )

    def test_resume_keeps_tracked_notified_delivered_and_clears_the_rest(self, tmp_path, monkeypatch):
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("cli-resume-sess")
        state.set_current_turn(4)
        state.add_tracked_ask_ids([1, 2])
        state.add_notified_ask_ids([5])
        state.mark_asks_delivered([2])

        assert self._run_clear(tmp_path, "cli-resume-sess", "resume").returncode == 0

        assert state.get_tracked_ask_ids() == [1]
        assert state.get_notified_ask_ids() == {5}
        assert state.get_delivered_ask_ids() == {2}
        assert state.get_current_turn() == 0

    def test_resume_keeps_undelivered_nudge_and_recording_obligation_fired(self, tmp_path, monkeypatch):
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("cli-resume-nudge")
        state.set_recording_obligation_fired()
        state.set_transcript_offset(99)
        state.append_events(
            [
                {"e": "tool", "name": "add_logs", "turn": 1},
                {"e": "nudge", "type": "record_missing", "turn": 2, "consumed": True},
                {"e": "nudge", "type": "logs_sparse", "turn": 3, "message": "m"},
            ]
        )

        assert self._run_clear(tmp_path, "cli-resume-nudge", "resume").returncode == 0

        assert state.read_events() == [{"e": "nudge", "type": "logs_sparse", "turn": 3, "message": "m"}]
        assert state.get_recording_obligation_fired() is True
        assert state.get_transcript_offset() == 0

    def test_startup_clears_ask_tracking(self, tmp_path, monkeypatch):
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        state = HookState("cli-startup-sess")
        state.add_tracked_ask_ids([1])
        state.mark_asks_delivered([3])

        assert self._run_clear(tmp_path, "cli-startup-sess", "startup").returncode == 0

        assert state.get_tracked_ask_ids() == []
        assert state.get_delivered_ask_ids() == set()


class TestIdleSweepCancel:
    """放置時の掃除の待ちは、/clearでsession_idが変わっても同じプロセスなら降ろせる。"""

    def test_cli_clear_cancels_waiter_of_previous_session_in_same_process(self, tmp_path, monkeypatch):
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        monkeypatch.setenv("CLAUDE_PID", "777")
        HookState(HookState.idle_sweep_owner("old-sess")).set_idle_sweep_gen("g1")
        HookState("old-sess").set_idle_sweep_fired("u1")
        project_root = Path(__file__).resolve().parents[2]
        result = subprocess.run(
            [sys.executable, "hooks/hook_state.py", "clear"],
            input=json.dumps({"session_id": "new-sess", "source": "clear"}),
            capture_output=True,
            text=True,
            cwd=str(project_root),
            env={**os.environ, "HOOK_STATE_DIR": str(tmp_path), "CLAUDE_PID": "777"},
        )
        assert result.returncode == 0
        assert HookState("pid777").get_idle_sweep_gen() is None
        # 発話の識別子は古いセッションのもので、消さない
        assert HookState("old-sess").get_idle_sweep_fired() == "u1"

    def test_compact_preserves_idle_sweep_fired(self, tmp_path, monkeypatch):
        monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
        HookState("cmp-sess").set_idle_sweep_fired("u1")
        project_root = Path(__file__).resolve().parents[2]
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PID"}
        result = subprocess.run(
            [sys.executable, "hooks/hook_state.py", "clear"],
            input=json.dumps({"session_id": "cmp-sess", "source": "compact"}),
            capture_output=True,
            text=True,
            cwd=str(project_root),
            env={**env, "HOOK_STATE_DIR": str(tmp_path)},
        )
        assert result.returncode == 0
        assert HookState("cmp-sess").get_idle_sweep_fired() == "u1"

    def test_owner_falls_back_to_session_without_pid(self, monkeypatch):
        monkeypatch.delenv("CLAUDE_PID", raising=False)
        assert HookState.idle_sweep_owner("s1") == "s1"
