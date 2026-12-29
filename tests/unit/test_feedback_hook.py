"""hooks/feedback_hook.py の単体テスト。

DBは実SQLite（temp_db、全migration適用）を使う。エントリの用意は
feedback_serviceの実関数（write_feedback_entry）で行い、hook自体は
main()にstdin JSONを流し込みstdoutのJSONを検証する（test_preblock_hook.pyと
同じ、sys.stdin monkeypatch + capsysのin-processパターン）。
"""
import io
import json
import sqlite3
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


@pytest.fixture
def db(monkeypatch, temp_db):
    """temp_dbはDISCUSSION_DB_PATHを設定するので、hookが読むCALM_DB_PATHへも
    明示的に向ける（env_compatのフォールバック順に頼らない、既存hookテストと同じ手法）。"""
    monkeypatch.setenv("CALM_DB_PATH", temp_db)
    return temp_db


def _run_main_with_event(event: dict, capsys) -> dict:
    """stdin に event を流して main() を呼び、stdout 出力を dict として返す。"""
    sys.stdin = io.StringIO(json.dumps(event))
    try:
        hook.main()
    finally:
        sys.stdin = sys.__stdin__
    captured = capsys.readouterr()
    text = captured.out.strip()
    if not text or text == "{}":
        return {}
    return json.loads(text)


def _create_entry(name: str, **overrides) -> dict:
    fields = {
        "name": name,
        "action": "create",
        "body": "テスト知見",
        "strength": "notify",
        "timing": "utterance",
        "condition": {"tool": None, "all": []},
    }
    fields.update(overrides)
    result = fs.write_feedback_entry(**fields)
    assert result["ok"], result
    return result


def _row(name: str):
    conn = get_connection()
    try:
        return conn.execute("SELECT * FROM feedback_entries WHERE name = ?", (name,)).fetchone()
    finally:
        conn.close()


def _shown_lines(body: str) -> list[str]:
    return [line for line in body.splitlines() if line.startswith("- ")]


# ---------------------------------------------------------------------------
# 純粋関数
# ---------------------------------------------------------------------------


class TestSelectShown:
    def test_respects_max_shown(self):
        candidates = [{"id": i} for i in range(5)]
        shown = hook._select_shown(candidates, budget_chars=1000, render=lambda c: "x")
        assert len(shown) == hook.MAX_SHOWN

    def test_respects_char_budget(self):
        candidates = [{"id": 1}]
        shown = hook._select_shown(candidates, budget_chars=5, render=lambda c: "x" * 6)
        assert shown == []

    def test_stops_once_budget_exceeded_even_if_a_later_entry_would_fit(self):
        candidates = [{"id": 1}, {"id": 2}]
        render_map = {1: "x" * 10, 2: "y"}
        shown = hook._select_shown(candidates, budget_chars=5, render=lambda c: render_map[c["id"]])
        assert shown == []

    def test_entries_within_budget_are_all_included(self):
        candidates = [{"id": 1}, {"id": 2}]
        shown = hook._select_shown(candidates, budget_chars=100, render=lambda c: "xx")
        assert len(shown) == 2


class TestExtractErrorText:
    def test_tool_error_key(self):
        assert hook._extract_error_text({"tool_error": "boom"}) == "boom"

    def test_error_key(self):
        assert hook._extract_error_text({"error": "boom"}) == "boom"

    def test_tool_response_dict_with_error(self):
        assert hook._extract_error_text({"tool_response": {"error": "boom"}}) == "boom"

    def test_tool_response_dict_with_message(self):
        assert hook._extract_error_text({"tool_response": {"message": "boom"}}) == "boom"

    def test_tool_response_dict_fallback_is_json(self):
        result = hook._extract_error_text({"tool_response": {"success": False}})
        assert "success" in result

    def test_tool_response_string(self):
        assert hook._extract_error_text({"tool_response": "boom"}) == "boom"

    def test_nothing_present_returns_empty_string(self):
        assert hook._extract_error_text({}) == ""


class TestFingerprint:
    def test_key_order_does_not_affect_fingerprint(self):
        assert hook._fingerprint({"a": 1, "b": 2}) == hook._fingerprint({"b": 2, "a": 1})

    def test_different_value_changes_fingerprint(self):
        assert hook._fingerprint({"a": 1}) != hook._fingerprint({"a": 2})


class TestModeOn:
    """_mode_on: DB接続失敗以外の『不正値』系(テーブル未作成・行欠落・mode='off')を

    生sqlite3接続で直接再現する（CHECK制約により'observe'等の不正値は書き込み
    自体ができないため、値の不正の代表としてoffと行欠落を検証する）。
    """

    def test_table_missing_is_off(self, tmp_path):
        conn = sqlite3.connect(str(tmp_path / "no-table.db"))
        conn.row_factory = sqlite3.Row
        assert hook._mode_on(conn) is False
        conn.close()

    def test_row_missing_is_off(self, db):
        conn = get_connection()
        try:
            conn.execute("DELETE FROM feedback_switch")
            conn.commit()
        finally:
            conn.close()
        conn = get_connection()
        try:
            assert hook._mode_on(conn) is False
        finally:
            conn.close()

    def test_mode_off_is_off(self, db):
        conn = get_connection()
        try:
            conn.execute("UPDATE feedback_switch SET mode = 'off'")
            conn.commit()
        finally:
            conn.close()
        conn = get_connection()
        try:
            assert hook._mode_on(conn) is False
        finally:
            conn.close()

    def test_mode_on_is_on(self, db):
        conn = get_connection()
        try:
            assert hook._mode_on(conn) is True
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# main() 経由の結合テスト
# ---------------------------------------------------------------------------


class TestMainDispatch:
    def test_malformed_stdin_json_emits_empty(self, capsys):
        sys.stdin = io.StringIO("{not valid json")
        try:
            hook.main()
        finally:
            sys.stdin = sys.__stdin__
        assert capsys.readouterr().out.strip() == "{}"

    def test_unknown_event_name_emits_empty(self, db, capsys):
        out = _run_main_with_event({"hook_event_name": "SomeOtherEvent", "session_id": "s1"}, capsys)
        assert out == {}


class TestFailOpen:
    """DB接続不可・テーブル未作成はすべてfail-open（何も出さず終了）。"""

    def test_missing_tables_fails_open_for_all_three_events(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("CALM_DB_PATH", str(tmp_path / "empty-no-migrations.db"))
        cases = [
            {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "help"},
            {
                "hook_event_name": "PostToolUseFailure",
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {},
                "error": "boom",
            },
            {
                "hook_event_name": "PreToolUse",
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {"command": "rm -rf /"},
            },
        ]
        for event in cases:
            assert _run_main_with_event(event, capsys) == {}, event["hook_event_name"]


class TestUserPromptSubmit:
    def test_no_session_id_emits_empty(self, db, capsys):
        out = _run_main_with_event({"hook_event_name": "UserPromptSubmit", "prompt": "help"}, capsys)
        assert out == {}

    def test_mode_off_emits_empty(self, db, capsys):
        _create_entry(
            "stump-a",
            condition={"tool": None, "all": [{"field": "prompt", "op": "len_gt", "value": 0}]},
        )
        conn = get_connection()
        try:
            conn.execute("UPDATE feedback_switch SET mode = 'off'")
            conn.commit()
        finally:
            conn.close()
        out = _run_main_with_event(
            {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "hello"}, capsys
        )
        assert out == {}

    def test_no_matching_entry_emits_empty(self, db, capsys):
        out = _run_main_with_event(
            {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "hello"}, capsys
        )
        assert out == {}

    def test_matching_entry_delivered_and_counted(self, db, capsys):
        _create_entry(
            "stump-a",
            body="躓きメモ",
            condition={"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "help"}]},
        )
        out = _run_main_with_event(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "s1",
                "prompt_id": "p1",
                "prompt": "please help",
            },
            capsys,
        )
        spec = out["hookSpecificOutput"]
        assert spec["hookEventName"] == "UserPromptSubmit"
        assert "躓きメモ" in spec["additionalContext"]
        assert "1回目" in spec["additionalContext"]
        assert _row("stump-a")["delivered_count"] == 1

    def test_second_call_same_prompt_id_is_suppressed(self, db, capsys):
        _create_entry(
            "stump-a",
            condition={"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "help"}]},
        )
        event = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s1",
            "prompt_id": "p1",
            "prompt": "please help",
        }
        _run_main_with_event(event, capsys)
        out = _run_main_with_event(event, capsys)
        assert out == {}
        assert _row("stump-a")["delivered_count"] == 1

    def _say(self, capsys, prompt: str, n: int, session_id: str = "s1") -> bool:
        out = _run_main_with_event(
            {"hook_event_name": "UserPromptSubmit", "session_id": session_id, "prompt_id": f"p{n}", "prompt": prompt},
            capsys,
        )
        return out != {}

    def test_same_entry_is_not_repeated_until_n_turns_pass(self, db, capsys):
        """同じ話題が続いても毎ターンは出ず、間隔が空けば同じセッションでもう一度届く。transcriptが無くても数える。"""
        cond = {"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "help"}]}
        _create_entry("stump-a", condition=cond)
        hits = [self._say(capsys, "help", i) for i in range(hook.COOLDOWN_TURNS + 1)]
        assert hits == [True] + [False] * (hook.COOLDOWN_TURNS - 1) + [True]
        assert _row("stump-a")["delivered_count"] == 2

    def test_turns_without_a_match_count_toward_the_interval(self, db, capsys):
        cond = {"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "help"}]}
        _create_entry("stump-a", condition=cond)
        assert self._say(capsys, "help", 0)
        for i in range(1, hook.COOLDOWN_TURNS):
            assert not self._say(capsys, "別の話", i)
        assert self._say(capsys, "help", hook.COOLDOWN_TURNS)

    def test_interval_is_per_entry_and_per_session(self, db, capsys):
        for name, word in (("stump-a", "help"), ("stump-b", "deploy")):
            _create_entry(name, condition={"tool": None, "all": [{"field": "prompt", "op": "regex", "value": word}]})
        assert self._say(capsys, "help", 0)
        assert self._say(capsys, "deploy", 1)
        assert self._say(capsys, "help", 0, session_id="s2")

    def test_subagent_is_counted_apart_from_its_parent(self, db, capsys):
        """親に届いた直後でもサブエージェントには届き、別のサブエージェントにも届く"""
        _create_entry("stump-a", condition={"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "help"}]})
        assert self._say(capsys, "help", 0)
        event = {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "help", "agent_type": "scout"}
        hits = [
            _run_main_with_event({**event, "prompt_id": f"a{i}", "agent_id": agent}, capsys) != {}
            for i, agent in enumerate(("a1", "a1", "a2"))
        ]
        assert hits == [True, False, True]

    def test_at_most_3_entries_shown(self, db, capsys):
        for i in range(5):
            _create_entry(
                f"stump-{i}",
                condition={"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "help"}]},
            )
        out = _run_main_with_event(
            {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "help"}, capsys
        )
        body = out["hookSpecificOutput"]["additionalContext"]
        assert len(_shown_lines(body)) == 3

    def test_entries_dropped_by_cap_are_not_counted_as_delivered(self, db, capsys):
        """#8: 件数上限で落ちた分はdelivered_countを増やさない。"""
        for i in range(5):
            _create_entry(
                f"stump-{i}",
                condition={"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "help"}]},
            )
        _run_main_with_event(
            {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "help"}, capsys
        )
        counts = [_row(f"stump-{i}")["delivered_count"] for i in range(5)]
        assert sorted(counts) == [0, 0, 1, 1, 1]

    def test_deleted_entry_is_not_matched(self, db, capsys):
        """#4: deleted_atの付いたエントリは配達にも照合にも使われない。"""
        _create_entry(
            "stump-a",
            condition={"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "help"}]},
        )
        del_result = fs.write_feedback_entry(name="stump-a", action="delete", read_mark=0)
        assert del_result["ok"], del_result
        out = _run_main_with_event(
            {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "please help"}, capsys
        )
        assert out == {}

    def test_broken_regex_entry_is_skipped_others_still_evaluated(self, db, capsys):
        """#7: 保存済みエントリの正規表現評価で例外が出たら、そのエントリだけ
        スキップし、他のエントリの評価は継続する。write時の検証をすり抜けた
        想定として、正規表現の妥当性チェックを経由しない生SQLで壊れた値を仕込む。"""
        _create_entry(
            "broken",
            condition={"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "help"}]},
        )
        _create_entry(
            "healthy",
            body="正常な知見",
            condition={"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "help"}]},
        )
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE feedback_entries SET condition_json = ? WHERE name = 'broken'",
                (json.dumps({"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "("}]}),),
            )
            conn.commit()
        finally:
            conn.close()
        out = _run_main_with_event(
            {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "please help"}, capsys
        )
        assert "正常な知見" in out["hookSpecificOutput"]["additionalContext"]
        assert _row("broken")["delivered_count"] == 0
        assert _row("healthy")["delivered_count"] == 1


class TestPostToolUseFailure:
    def test_no_session_id_emits_empty(self, db, capsys):
        out = _run_main_with_event({"hook_event_name": "PostToolUseFailure"}, capsys)
        assert out == {}

    def test_no_matching_entry_triggers_bootstrap_once_per_session(self, db, capsys):
        event = {
            "hook_event_name": "PostToolUseFailure",
            "session_id": "s1",
            "tool_name": "Bash",
            "tool_input": {},
            "error": "boom",
        }
        out1 = _run_main_with_event(event, capsys)
        assert "write_feedback_entry" in out1["hookSpecificOutput"]["additionalContext"]
        out2 = _run_main_with_event(event, capsys)
        assert out2 == {}

    def test_matching_entry_is_delivered(self, db, capsys):
        _create_entry(
            "fail-a",
            body="タイムアウトの躓き",
            timing="tool_fail",
            condition={"tool": None, "all": [{"field": "error", "op": "regex", "value": "timeout"}]},
        )
        out = _run_main_with_event(
            {
                "hook_event_name": "PostToolUseFailure",
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {},
                "error": "connection timeout",
            },
            capsys,
        )
        assert "タイムアウトの躓き" in out["hookSpecificOutput"]["additionalContext"]
        assert _row("fail-a")["delivered_count"] == 1

    def test_matched_but_all_suppressed_by_turn_mark_emits_empty_without_bootstrap(self, db, capsys):
        _create_entry(
            "fail-a",
            timing="tool_fail",
            condition={"tool": None, "all": [{"field": "error", "op": "regex", "value": "timeout"}]},
        )
        event = {
            "hook_event_name": "PostToolUseFailure",
            "session_id": "s1",
            "prompt_id": "p1",
            "tool_name": "Bash",
            "tool_input": {},
            "error": "connection timeout",
        }
        _run_main_with_event(event, capsys)  # 1回目: 配達・turn_mark登録
        out = _run_main_with_event(event, capsys)  # 2回目: shownは空(matchedは非0)
        assert out == {}
        conn = get_connection()
        try:
            seen = conn.execute(
                "SELECT 1 FROM feedback_bootstrap_seen WHERE session_id = ?", ("s1",)
            ).fetchone()
        finally:
            conn.close()
        assert seen is None  # matched非0のときbootstrapは出さない


class TestPreToolUse:
    def test_no_matching_block_entry_emits_empty(self, db, capsys):
        out = _run_main_with_event(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {"command": "ls"},
            },
            capsys,
        )
        assert out == {}

    def test_first_hit_denies_and_registers_hold(self, db, capsys):
        _create_entry(
            "danger", strength="block", timing="pre_tool", condition={"tool": "Bash", "all": []}
        )
        out = _run_main_with_event(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {"command": "rm -rf /"},
            },
            capsys,
        )
        spec = out["hookSpecificOutput"]
        assert spec["permissionDecision"] == "deny"
        assert _row("danger")["delivered_count"] == 1
        conn = get_connection()
        try:
            hold = conn.execute(
                "SELECT fingerprint FROM feedback_holds WHERE session_id = ?", ("s1",)
            ).fetchone()
        finally:
            conn.close()
        assert hold is not None

    def test_same_args_second_call_pushes_through(self, db, capsys):
        """1回止めの往復(#1/#2/#3の中核): 同じ引数の再実行で押し切られる。"""
        _create_entry(
            "danger", strength="block", timing="pre_tool", condition={"tool": "Bash", "all": []}
        )
        event = {
            "hook_event_name": "PreToolUse",
            "session_id": "s1",
            "tool_name": "Bash",
            "tool_input": {"command": "rm -rf /"},
        }
        _run_main_with_event(event, capsys)
        out = _run_main_with_event(event, capsys)
        assert out == {}
        row = _row("danger")
        assert row["overridden_count"] == 1
        assert row["delivered_count"] == 1  # 押し切り時はdelivered_countを増やさない
        conn = get_connection()
        try:
            hold = conn.execute(
                "SELECT 1 FROM feedback_holds WHERE session_id = ?", ("s1",)
            ).fetchone()
        finally:
            conn.close()
        assert hold is None

    def test_different_args_blocks_again_with_replaced_fingerprint(self, db, capsys):
        """引数が1文字でも異なれば再度ブロックする(#1)。"""
        _create_entry(
            "danger", strength="block", timing="pre_tool", condition={"tool": "Bash", "all": []}
        )
        first = {
            "hook_event_name": "PreToolUse",
            "session_id": "s1",
            "tool_name": "Bash",
            "tool_input": {"command": "rm -rf /a"},
        }
        second = {
            "hook_event_name": "PreToolUse",
            "session_id": "s1",
            "tool_name": "Bash",
            "tool_input": {"command": "rm -rf /b"},
        }
        _run_main_with_event(first, capsys)
        out = _run_main_with_event(second, capsys)
        spec = out["hookSpecificOutput"]
        assert spec["permissionDecision"] == "deny"
        row = _row("danger")
        assert row["delivered_count"] == 2
        assert row["overridden_count"] == 0
        # 保留は直近(second)の指紋に置き換わっているため、firstで再度呼んでも
        # まだ押し切れない(複数指紋の同時保持はしない)
        third = _run_main_with_event(first, capsys)
        assert third["hookSpecificOutput"]["permissionDecision"] == "deny"
        # 保留はfirstの指紋に置き換わった。直近と同じfirstを再送すれば今度は押し切れる
        fourth = _run_main_with_event(first, capsys)
        assert fourth == {}
        assert _row("danger")["overridden_count"] == 1

    def test_multiple_blocking_entries_combined_into_a_single_deny(self, db, capsys):
        """#3: 複数のblockエントリに同時に当たったら、全部の理由をまとめて1回で止める。"""
        _create_entry(
            "danger-a",
            strength="block",
            timing="pre_tool",
            body="危険A",
            condition={"tool": "Bash", "all": []},
        )
        _create_entry(
            "danger-b",
            strength="block",
            timing="pre_tool",
            body="危険B",
            condition={"tool": "Bash", "all": []},
        )
        out = _run_main_with_event(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {"command": "rm -rf /"},
            },
            capsys,
        )
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        assert "危険A" in reason
        assert "危険B" in reason
        assert _row("danger-a")["delivered_count"] == 1
        assert _row("danger-b")["delivered_count"] == 1

    def test_all_blocking_entries_pushed_through_simultaneously_emits_empty(self, db, capsys):
        """#3: 再実行のときは、当たった全エントリの押し切られた回数を1ずつ増やす。"""
        _create_entry(
            "danger-a", strength="block", timing="pre_tool", condition={"tool": "Bash", "all": []}
        )
        _create_entry(
            "danger-b", strength="block", timing="pre_tool", condition={"tool": "Bash", "all": []}
        )
        event = {
            "hook_event_name": "PreToolUse",
            "session_id": "s1",
            "tool_name": "Bash",
            "tool_input": {"command": "rm -rf /"},
        }
        _run_main_with_event(event, capsys)
        out = _run_main_with_event(event, capsys)
        assert out == {}
        assert _row("danger-a")["overridden_count"] == 1
        assert _row("danger-b")["overridden_count"] == 1

    def test_subagent_shares_parent_session_id_can_push_through(self, db, capsys):
        """#2: サブエージェントは親と同じsession_idとして扱われる。同じsession_idで
        同じ引数の呼び出しが来れば(呼び出し元がサブエージェントであっても)通す。"""
        _create_entry(
            "danger", strength="block", timing="pre_tool", condition={"tool": "Bash", "all": []}
        )
        event = {
            "hook_event_name": "PreToolUse",
            "session_id": "shared-session",
            "tool_name": "Bash",
            "tool_input": {"command": "rm -rf /"},
        }
        _run_main_with_event(event, capsys)  # 親での初回ブロック
        out = _run_main_with_event(event, capsys)  # 同一session_idでの再実行
        assert out == {}
        assert _row("danger")["overridden_count"] == 1

    def test_deleted_block_entry_does_not_block(self, db, capsys):
        """#4: deleted_atの付いたエントリは配達にも照合にも使われない。"""
        _create_entry(
            "danger", strength="block", timing="pre_tool", condition={"tool": "Bash", "all": []}
        )
        del_result = fs.write_feedback_entry(name="danger", action="delete", read_mark=0)
        assert del_result["ok"], del_result
        out = _run_main_with_event(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {"command": "rm -rf /"},
            },
            capsys,
        )
        assert out == {}

    def test_over_3_blocking_entries_all_denied_but_reason_capped_at_3(self, db, capsys):
        """#16: 判定(deny)は当たった全件を反映し、理由文への表示は3件までに絞る。
        表示から落ちたブロック対象もholdへの登録・denyの判定自体には反映される。"""
        for i in range(4):
            _create_entry(
                f"danger-{i}",
                strength="block",
                timing="pre_tool",
                body=f"危険{i}",
                condition={"tool": "Bash", "all": []},
            )
        event = {
            "hook_event_name": "PreToolUse",
            "session_id": "s1",
            "tool_name": "Bash",
            "tool_input": {"command": "rm -rf /"},
        }
        out = _run_main_with_event(event, capsys)
        spec = out["hookSpecificOutput"]
        assert spec["permissionDecision"] == "deny"
        reason = spec["permissionDecisionReason"]
        assert len(_shown_lines(reason)) == 3
        # 4件目は理由文には出ないが、holdは登録されdelivered_countは増えない
        assert _row("danger-3")["delivered_count"] == 0
        conn = get_connection()
        try:
            hold = conn.execute(
                "SELECT 1 FROM feedback_holds WHERE session_id = ? AND entry_id = ?",
                ("s1", _row("danger-3")["id"]),
            ).fetchone()
        finally:
            conn.close()
        assert hold is not None
        # 4件目も、同じ引数で再実行すれば(holdが効いて)押し切られる
        out2 = _run_main_with_event(event, capsys)
        assert out2 == {}
        assert _row("danger-3")["overridden_count"] == 1


def _backdate_updated_at(name: str) -> None:
    conn = get_connection()
    try:
        conn.execute("UPDATE feedback_entries SET updated_at = '2020-01-01 00:00:00' WHERE name = ?", (name,))
        conn.commit()
    finally:
        conn.close()


class TestDeliveryDoesNotTouchUpdatedAt:
    """配達・押し切りは回数だけを数え、updated_at（エントリを書き換えた時刻）は動かさない。"""

    def test_utterance_delivery_keeps_updated_at(self, db, capsys):
        _create_entry(
            "deliver-me",
            body="配達される本文",
            condition={"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "foo"}]},
        )
        _backdate_updated_at("deliver-me")

        out = _run_main_with_event(
            {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt_id": "p", "prompt": "foo bar"},
            capsys,
        )

        assert "配達される本文" in out["hookSpecificOutput"]["additionalContext"]
        row = _row("deliver-me")
        assert row["delivered_count"] == 1
        assert row["updated_at"] == "2020-01-01 00:00:00"

    def test_tool_fail_delivery_keeps_updated_at(self, db, capsys):
        _create_entry(
            "fail-me", timing="tool_fail",
            condition={"tool": "Bash", "all": [{"field": "error", "op": "regex", "value": "boom"}]},
        )
        _backdate_updated_at("fail-me")

        _run_main_with_event(
            {"hook_event_name": "PostToolUseFailure", "session_id": "s", "tool_name": "Bash",
             "tool_input": {"command": "x"}, "error": "boom"},
            capsys,
        )

        row = _row("fail-me")
        assert row["delivered_count"] == 1
        assert row["updated_at"] == "2020-01-01 00:00:00"

    def test_block_and_override_keep_updated_at(self, db, capsys):
        _create_entry("danger", strength="block", timing="pre_tool", condition={"tool": "Bash", "all": []})
        _backdate_updated_at("danger")
        event = {"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": "Bash",
                 "tool_input": {"command": "rm -rf /"}}

        _run_main_with_event(event, capsys)
        _run_main_with_event(event, capsys)

        row = _row("danger")
        assert (row["delivered_count"], row["overridden_count"]) == (1, 1)
        assert row["updated_at"] == "2020-01-01 00:00:00"


class TestBlockOverrideRateHint:
    def test_deny_reason_suggests_review_when_overridden_more_than_half(self, db, capsys):
        """10回以上止めて半分を超えて押し切られているblockは、止めるときに見直しを促す。"""
        _create_entry("noisy", strength="block", timing="pre_tool", condition={"tool": "Bash", "all": []})
        conn = get_connection()
        try:
            conn.execute("UPDATE feedback_entries SET delivered_count = 10, overridden_count = 6 WHERE name = 'noisy'")
            conn.commit()
        finally:
            conn.close()

        out = _run_main_with_event(
            {"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": "Bash",
             "tool_input": {"command": "ls"}},
            capsys,
        )

        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        assert "押し切り6/10回" in reason

    def test_deny_reason_has_no_override_line_when_rarely_overridden(self, db, capsys):
        _create_entry("quiet", strength="block", timing="pre_tool", condition={"tool": "Bash", "all": []})
        conn = get_connection()
        try:
            conn.execute("UPDATE feedback_entries SET delivered_count = 10, overridden_count = 2 WHERE name = 'quiet'")
            conn.commit()
        finally:
            conn.close()

        out = _run_main_with_event(
            {"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": "Bash",
             "tool_input": {"command": "ls"}},
            capsys,
        )

        assert "押し切り" not in out["hookSpecificOutput"]["permissionDecisionReason"]


class TestToolRegexCondition:
    def test_tool_fail_entry_with_tool_regex_is_delivered(self, db, capsys):
        """toolを正規表現で書いたエントリが、MCPツールの失敗に届く。"""
        _create_entry(
            "calm-session", body="セッションIDを確かめる", timing="tool_fail",
            condition={"tool": "mcp__claude_ai_calm__.*",
                       "all": [{"field": "error", "op": "regex", "value": "Missing session ID"}]},
        )

        out = _run_main_with_event(
            {"hook_event_name": "PostToolUseFailure", "session_id": "s", "tool_name": "mcp__claude_ai_calm__check_in",
             "tool_input": {}, "error": "Missing session ID"},
            capsys,
        )

        assert "セッションIDを確かめる" in out["hookSpecificOutput"]["additionalContext"]


class TestMaintenanceHintReviewLine:
    """配達回数だけを進めたいので、再配達の間隔に掛からないよう毎回別のセッションで送る。"""

    def test_review_line_appears_only_on_10th_delivery(self, db, capsys):
        _create_entry("stump-a", body="躓きメモ", condition={"tool": None, "all": []})
        for i in range(1, 10):
            out = _run_main_with_event(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": f"s{i}",
                    "prompt_id": f"p{i}",
                    "prompt": "hello",
                },
                capsys,
            )
            body = out["hookSpecificOutput"]["additionalContext"]
            assert "見直し時期" not in body, f"{i}回目で出てはいけない"
        out = _run_main_with_event(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "s10",
                "prompt_id": "p10",
                "prompt": "hello",
            },
            capsys,
        )
        body = out["hookSpecificOutput"]["additionalContext"]
        assert "見直し時期" in body

    def test_delivered_count_marker_appears_only_on_entry_line(self, db, capsys):
        _create_entry("stump-a", body="躓きメモ", condition={"tool": None, "all": []})
        for i in range(1, 11):
            out = _run_main_with_event(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": f"s{i}",
                    "prompt_id": f"p{i}",
                    "prompt": "hello",
                },
                capsys,
            )
        body = out["hookSpecificOutput"]["additionalContext"]
        lines = body.splitlines()
        entry_lines = [line for line in lines if line.startswith("- ")]
        other_lines = [line for line in lines if not line.startswith("- ")]
        assert "(10回目)" in entry_lines[0]
        for line in other_lines:
            assert "回目" not in line


class TestMaintenanceHintPromoteLine:
    def test_promote_line_appears_after_1_stumble_and_clears_after_note(self, db, capsys):
        _create_entry("stump-a", body="躓きメモ", condition={"tool": None, "all": []})
        note = fs.add_feedback_note(name="stump-a", kind="stumble", body="踏んだ")
        assert note["ok"], note
        out = _run_main_with_event(
            {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt_id": "p1", "prompt": "hello"},
            capsys,
        )
        assert "未処理の躓き1件" in out["hookSpecificOutput"]["additionalContext"]

        note = fs.add_feedback_note(name="stump-a", kind="note", body="対応した")
        assert note["ok"], note
        out = _run_main_with_event(
            {"hook_event_name": "UserPromptSubmit", "session_id": "s2", "prompt_id": "p2", "prompt": "hello"},
            capsys,
        )
        assert "未処理の躓き" not in out["hookSpecificOutput"]["additionalContext"]

    def test_promote_line_counts_only_stumbles_after_last_note(self, db, capsys):
        _create_entry("stump-a", body="躓きメモ", condition={"tool": None, "all": []})
        for _ in range(3):
            fs.add_feedback_note(name="stump-a", kind="stumble", body="踏んだ")
        fs.add_feedback_note(name="stump-a", kind="note", body="対応した")
        fs.add_feedback_note(name="stump-a", kind="stumble", body="また踏んだ")
        out = _run_main_with_event(
            {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt_id": "p1", "prompt": "hello"},
            capsys,
        )
        assert "未処理の躓き1件" in out["hookSpecificOutput"]["additionalContext"]

    def test_pending_stumbles_do_not_mix_across_entries(self, db, capsys):
        """複数エントリがDBに同居し、それぞれstumble件数が異なるとき、格上げ行の
        件数は各エントリ自身のpending_stumblesだけを反映する(他エントリの分が
        混ざらない)。PENDING_STUMBLES_SQLの相関条件(n.entry_id = e.id)が正しく
        効いていることの回帰検知。"""
        _create_entry("entry-a", body="Aの躓き", condition={"tool": None, "all": []})
        _create_entry("entry-b", body="Bの躓き", condition={"tool": None, "all": []})
        for _ in range(3):
            note = fs.add_feedback_note(name="entry-a", kind="stumble", body="踏んだ")
            assert note["ok"], note
        note = fs.add_feedback_note(name="entry-b", kind="stumble", body="踏んだ")
        assert note["ok"], note

        out = _run_main_with_event(
            {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt_id": "p1", "prompt": "hello"},
            capsys,
        )
        body = out["hookSpecificOutput"]["additionalContext"]
        # 各エントリが自身の件数(a=3件、b=1件)で1行ずつ出る。
        # 相関がずれて両者のstumbleが合算されると"4件"になる。
        assert body.count("未処理の躓き") == 2
        assert "未処理の躓き3件" in body
        assert "未処理の躓き1件" in body
        assert "未処理の躓き4件" not in body

    def test_deny_reason_includes_promote_line(self, db, capsys):
        _create_entry(
            "danger", strength="block", timing="pre_tool", body="危険",
            condition={"tool": "Bash", "all": []},
        )
        for _ in range(3):
            note = fs.add_feedback_note(name="danger", kind="stumble", body="踏んだ")
            assert note["ok"], note
        out = _run_main_with_event(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {"command": "rm -rf /"},
            },
            capsys,
        )
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        assert "未処理の躓き3件" in reason


class TestAgentTypeDeliversBodyWithoutWritePrompts:
    """サブエージェント発(agent_typeがtruthy)でも、当たったnotifyエントリの本文は
    配達し、配達回数も数える。出さないのは書き込みを促す行（未処理の躓きの手入れの行・
    bootstrapの促し）だけである。実行直前の配達（block）は変わらず続く。"""

    def test_agent_type_delivers_utterance_body_without_hint(self, db, capsys):
        _create_entry(
            "stump-a",
            body="Aの躓き",
            condition={"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "help"}]},
        )
        for _ in range(3):
            assert fs.add_feedback_note(name="stump-a", kind="stumble", body="踏んだ")["ok"]
        event = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s1",
            "prompt_id": "p1",
            "prompt": "please help",
        }
        out = _run_main_with_event({**event, "agent_type": "general-purpose"}, capsys)
        body = out["hookSpecificOutput"]["additionalContext"]
        assert "Aの躓き" in body
        assert "未処理の躓き" not in body
        assert _row("stump-a")["delivered_count"] == 1

    def test_without_agent_type_utterance_keeps_hint(self, db, capsys):
        _create_entry(
            "stump-a",
            body="Aの躓き",
            condition={"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "help"}]},
        )
        for _ in range(3):
            assert fs.add_feedback_note(name="stump-a", kind="stumble", body="踏んだ")["ok"]
        out = _run_main_with_event(
            {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt_id": "p1", "prompt": "please help"},
            capsys,
        )
        assert "未処理の躓き3件" in out["hookSpecificOutput"]["additionalContext"]

    def test_agent_delivery_does_not_consume_parent_turn_mark(self, db, capsys):
        _create_entry(
            "stump-a",
            body="Aの躓き",
            condition={"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "help"}]},
        )
        event = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s1",
            "prompt_id": "p1",
            "prompt": "please help",
        }
        out = _run_main_with_event({**event, "agent_type": "general-purpose", "agent_id": "a1"}, capsys)
        assert "Aの躓き" in out["hookSpecificOutput"]["additionalContext"]
        # 同じ区切りで親にも届く
        out = _run_main_with_event(event, capsys)
        assert "Aの躓き" in out["hookSpecificOutput"]["additionalContext"]

    def test_agent_type_delivers_tool_fail_body_without_hint(self, db, capsys):
        _create_entry(
            "fail-a",
            body="タイムアウトの躓き",
            timing="tool_fail",
            condition={"tool": None, "all": [{"field": "error", "op": "regex", "value": "timeout"}]},
        )
        for _ in range(3):
            assert fs.add_feedback_note(name="fail-a", kind="stumble", body="踏んだ")["ok"]
        out = _run_main_with_event(
            {
                "hook_event_name": "PostToolUseFailure",
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {},
                "error": "connection timeout",
                "agent_type": "general-purpose",
            },
            capsys,
        )
        body = out["hookSpecificOutput"]["additionalContext"]
        assert "タイムアウトの躓き" in body
        assert "未処理の躓き" not in body
        assert _row("fail-a")["delivered_count"] == 1

    def test_agent_type_without_match_gets_no_bootstrap(self, db, capsys):
        out = _run_main_with_event(
            {
                "hook_event_name": "PostToolUseFailure",
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {},
                "error": "boom",
                "agent_type": "general-purpose",
            },
            capsys,
        )
        assert out == {}
        # 親セッションの促しは消費されない
        parent = _run_main_with_event(
            {
                "hook_event_name": "PostToolUseFailure",
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {},
                "error": "boom",
            },
            capsys,
        )
        assert "get_feedback_entries" in parent["hookSpecificOutput"]["additionalContext"]

    def test_agent_type_does_not_suppress_pre_tool_block(self, db, capsys):
        _create_entry(
            "danger", strength="block", timing="pre_tool", condition={"tool": "Bash", "all": []}
        )
        out = _run_main_with_event(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {"command": "rm -rf /"},
                "agent_type": "general-purpose",
            },
            capsys,
        )
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


    def test_agent_type_pre_tool_block_omits_hint(self, db, capsys):
        _create_entry(
            "danger", strength="block", timing="pre_tool", body="危険",
            condition={"tool": "Bash", "all": []},
        )
        for _ in range(3):
            assert fs.add_feedback_note(name="danger", kind="stumble", body="踏んだ")["ok"]
        out = _run_main_with_event(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {"command": "rm -rf /"},
                "agent_type": "general-purpose",
            },
            capsys,
        )
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        assert "危険" in reason
        assert "未処理の躓き" not in reason


class TestNonhumanTurnSuppressesUtteranceDelivery:
    """prompt本文に中継・通知のマーカーが含まれるUserPromptSubmitは、
    agent_typeキーが無くても発話タイミングの配達を止める。"""

    def test_cross_session_relay_prompt_suppresses_delivery(self, db, capsys):
        _create_entry("stump-relay", condition={"tool": None, "all": []})
        prompt = (
            'Another Claude session sent a message:\n'
            '<agent-message from="abc">report body</agent-message>'
        )
        out = _run_main_with_event(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "s1",
                "prompt_id": "p1",
                "prompt": prompt,
            },
            capsys,
        )
        assert out == {}
        assert _row("stump-relay")["delivered_count"] == 0

    def test_task_notification_prompt_suppresses_delivery(self, db, capsys):
        _create_entry("stump-task", condition={"tool": None, "all": []})
        prompt = "<task-notification>\n<status>completed</status>\n</task-notification>"
        out = _run_main_with_event(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "s1",
                "prompt_id": "p1",
                "prompt": prompt,
            },
            capsys,
        )
        assert out == {}
        assert _row("stump-task")["delivered_count"] == 0

    def test_plain_human_prompt_still_delivered(self, db, capsys):
        """マーカーを含まない通常の発話では、従来通り配達される（回帰確認）。"""
        _create_entry("stump-human", condition={"tool": None, "all": []})
        _run_main_with_event(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "s1",
                "prompt_id": "p1",
                "prompt": "これはふつうの発話です",
            },
            capsys,
        )
        assert _row("stump-human")["delivered_count"] == 1


# ---------------------------------------------------------------------------
# outputタイミング（Claude自身の直前の出力文への照合）
# ---------------------------------------------------------------------------

_OUTPUT_COND = {"tool": None, "all": [{"field": "text", "op": "regex", "value": "既に記録"}]}


def _assistant_line(*blocks: dict) -> str:
    return json.dumps({"type": "assistant", "message": {"content": list(blocks)}}, ensure_ascii=False) + "\n"


def _append(path: Path, data: str) -> None:
    with open(path, "ab") as f:
        f.write(data.encode("utf-8"))


def _ups(capsys, transcript: Path, *, prompt: str = "次の発話", prompt_id: str = "p", session_id: str = "s-out") -> dict:
    return _run_main_with_event(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": session_id,
            "prompt_id": prompt_id,
            "prompt": prompt,
            "transcript_path": str(transcript),
        },
        capsys,
    )


@pytest.fixture
def transcript(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_text("")
    return path


class TestOutputTiming:
    def _entry(self, name="out-1"):
        return _create_entry(name, timing="output", condition=_OUTPUT_COND, body="再発ならnoteを残す")

    def test_matching_assistant_text_delivered_on_next_prompt(self, db, capsys, transcript):
        self._entry()
        _ups(capsys, transcript, prompt_id="p0")  # 既読位置の初期化
        _append(transcript, _assistant_line({"type": "text", "text": "それは既に記録済みです"}))
        out = _ups(capsys, transcript, prompt_id="p1")
        body = out["hookSpecificOutput"]["additionalContext"]
        assert "再発ならnoteを残す" in body
        assert _row("out-1")["delivered_count"] == 1

    def test_only_assistant_text_blocks_are_matched(self, db, capsys, transcript):
        self._entry()
        _ups(capsys, transcript, prompt_id="p0")
        _append(transcript, _assistant_line(
            {"type": "thinking", "thinking": "既に記録"},
            {"type": "tool_use", "name": "Bash", "input": {"command": "echo 既に記録"}},
        ))
        _append(transcript, json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "content": "既に記録"}]}}) + "\n")
        _append(transcript, json.dumps({"type": "user", "message": {"content": [
            {"type": "text", "text": "既に記録"}]}}, ensure_ascii=False) + "\n")
        assert _ups(capsys, transcript, prompt_id="p1") == {}
        assert _row("out-1")["delivered_count"] == 0

    def test_partial_line_is_not_read_and_resumes_next_call(self, db, capsys, transcript):
        self._entry()
        _ups(capsys, transcript, prompt_id="p0")
        line = _assistant_line({"type": "text", "text": "既に記録済み"})
        _append(transcript, line[:20])  # 書きかけ（改行未到達）
        assert _ups(capsys, transcript, prompt_id="p1") == {}
        _append(transcript, line[20:])
        out = _ups(capsys, transcript, prompt_id="p2")
        assert "再発ならnoteを残す" in out["hookSpecificOutput"]["additionalContext"]

    def test_already_read_text_is_not_matched_again(self, db, capsys, transcript, monkeypatch):
        monkeypatch.setattr(hook, "COOLDOWN_TURNS", 0)
        self._entry()
        _ups(capsys, transcript, prompt_id="p0")
        _append(transcript, _assistant_line({"type": "text", "text": "既に記録済み"}))
        assert _ups(capsys, transcript, prompt_id="p1") != {}
        assert _ups(capsys, transcript, prompt_id="p2") == {}

    def test_history_before_first_sight_is_not_matched(self, db, capsys, transcript):
        self._entry()
        _append(transcript, _assistant_line({"type": "text", "text": "既に記録済み"}))
        assert _ups(capsys, transcript, prompt_id="p0") == {}
        assert _row("out-1")["delivered_count"] == 0

    def test_cursor_stores_offset_only_not_text(self, db, capsys, transcript):
        self._entry()
        _ups(capsys, transcript, prompt_id="p0")
        _append(transcript, _assistant_line({"type": "text", "text": "既に記録済み"}))
        _ups(capsys, transcript, prompt_id="p1")
        conn = get_connection()
        try:
            row = conn.execute("SELECT * FROM feedback_output_cursor WHERE session_id = 's-out'").fetchone()
        finally:
            conn.close()
        assert row["byte_offset"] == transcript.stat().st_size
        assert "既に記録" not in json.dumps(dict(row), ensure_ascii=False)

    def test_cooldown_suppresses_redelivery_until_n_turns_pass(self, db, capsys, transcript):
        self._entry()
        _ups(capsys, transcript, prompt_id="p0")
        hits = []
        for i in range(1, hook.COOLDOWN_TURNS + 2):
            _append(transcript, _assistant_line({"type": "text", "text": "既に記録済み"}))
            hits.append(_ups(capsys, transcript, prompt_id=f"p{i}") != {})
        # 1回目は届き、N-1回は抑えられ、N回後にまた届く
        assert hits == [True] + [False] * (hook.COOLDOWN_TURNS - 1) + [True]

    def test_history_before_the_transcript_appears_is_not_matched(self, db, capsys, transcript):
        """transcriptの場所が届かないターンが先にあっても、初めて見たときは末尾から始める"""
        self._entry()
        event = {"hook_event_name": "UserPromptSubmit", "session_id": "s-out", "prompt_id": "p0", "prompt": "x"}
        _run_main_with_event(event, capsys)
        _append(transcript, _assistant_line({"type": "text", "text": "既に記録済み"}))
        assert _ups(capsys, transcript, prompt_id="p1") == {}

    def test_cooldown_is_per_session(self, db, capsys, transcript):
        self._entry()
        for sid in ("s-a", "s-b"):
            _ups(capsys, transcript, session_id=sid, prompt_id="p0")
        _append(transcript, _assistant_line({"type": "text", "text": "既に記録済み"}))
        assert _ups(capsys, transcript, session_id="s-a", prompt_id="p1") != {}
        assert _ups(capsys, transcript, session_id="s-b", prompt_id="p1") != {}

    def test_delivered_on_nonhuman_turn(self, db, capsys, transcript):
        self._entry()
        _ups(capsys, transcript, prompt_id="p0")
        _append(transcript, _assistant_line({"type": "text", "text": "既に記録済み"}))
        out = _ups(capsys, transcript, prompt_id="p1", prompt="<task-notification>done</task-notification>")
        assert "再発ならnoteを残す" in out["hookSpecificOutput"]["additionalContext"]

    def test_utterance_entry_still_suppressed_on_nonhuman_turn(self, db, capsys, transcript):
        _create_entry("utt-1", condition={"tool": None, "all": []})
        out = _ups(capsys, transcript, prompt="<task-notification>done</task-notification>")
        assert out == {}
        assert _row("utt-1")["delivered_count"] == 0

    def test_subagent_prompt_does_not_deliver_output(self, db, capsys, transcript):
        self._entry()
        _ups(capsys, transcript, prompt_id="p0")
        _append(transcript, _assistant_line({"type": "text", "text": "既に記録済み"}))
        out = _run_main_with_event(
            {"hook_event_name": "UserPromptSubmit", "session_id": "s-out", "prompt_id": "p1",
             "prompt": "x", "transcript_path": str(transcript), "agent_type": "builder"},
            capsys,
        )
        assert out == {}
