"""feedback_service（get_feedback_entries・write_feedback_entry・add_feedback_note）の単体テスト。"""
import pytest

from src.db import get_connection
from src.services import feedback_service as fs


def _create(name="stump-1", **overrides) -> dict:
    fields = {
        "name": name,
        "action": "create",
        "body": "テスト本文",
        "strength": "notify",
        "timing": "utterance",
        "condition": {"tool": None, "all": [{"field": "prompt", "op": "len_gt", "value": 0}]},
    }
    fields.update(overrides)
    return fs.write_feedback_entry(**fields)


class TestGetFeedbackEntries:
    def test_empty_when_no_entries(self, temp_db):
        result = fs.get_feedback_entries()
        assert result == {"ok": True, "entries": []}

    def test_returns_created_entry_with_empty_notes_and_zero_read_mark(self, temp_db):
        _create()
        result = fs.get_feedback_entries()
        assert len(result["entries"]) == 1
        entry = result["entries"][0]
        assert entry["name"] == "stump-1"
        assert entry["notes"] == []
        assert entry["read_mark"] == 0
        assert entry["delivered_count"] == 0
        assert entry["overridden_count"] == 0
        assert entry["deleted_at"] is None

    def test_name_filter_exact_match(self, temp_db):
        _create("entry-a")
        _create("entry-b")
        result = fs.get_feedback_entries(name="entry-a")
        assert [e["name"] for e in result["entries"]] == ["entry-a"]

    def test_query_filter_matches_body(self, temp_db):
        _create("entry-a", body="キャッシュの罠")
        _create("entry-b", body="無関係な内容")
        result = fs.get_feedback_entries(query="キャッシュ")
        assert [e["name"] for e in result["entries"]] == ["entry-a"]

    def test_query_filter_matches_ref(self, temp_db):
        _create("entry-a", ref="https://example.com/incident-123")
        _create("entry-b")
        result = fs.get_feedback_entries(query="incident-123")
        assert [e["name"] for e in result["entries"]] == ["entry-a"]

    def test_deleted_excluded_by_default(self, temp_db):
        _create("to-delete")
        fs.write_feedback_entry(name="to-delete", action="delete", read_mark=0)
        result = fs.get_feedback_entries()
        assert result["entries"] == []

    def test_deleted_included_when_requested(self, temp_db):
        _create("to-delete")
        fs.write_feedback_entry(name="to-delete", action="delete", read_mark=0)
        result = fs.get_feedback_entries(include_deleted=True)
        assert len(result["entries"]) == 1
        assert result["entries"][0]["deleted_at"] is not None

    def test_notes_and_read_mark_reflect_added_notes(self, temp_db):
        _create("with-notes")
        fs.add_feedback_note(name="with-notes", kind="stumble", body="1回目の躓き")
        add_result = fs.add_feedback_note(name="with-notes", kind="note", body="補足")
        result = fs.get_feedback_entries(name="with-notes")
        entry = result["entries"][0]
        assert [n["kind"] for n in entry["notes"]] == ["stumble", "note"]
        assert entry["read_mark"] == add_result["read_mark"]


class TestWriteFeedbackEntryCreate:
    def test_create_notify_utterance_succeeds(self, temp_db):
        result = _create()
        assert result["ok"] is True
        assert result["entry"]["strength"] == "notify"
        assert result["entry"]["timing"] == "utterance"

    def test_create_block_pre_tool_succeeds(self, temp_db):
        result = _create(
            name="block-entry",
            strength="block",
            timing="pre_tool",
            condition={"tool": "Bash", "all": []},
        )
        assert result["ok"] is True
        assert result["entry"]["strength"] == "block"

    def test_invalid_action_rejected(self, temp_db):
        result = fs.write_feedback_entry(name="x", action="upsert")
        assert result["ok"] is False
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_invalid_name_pattern_rejected(self, temp_db):
        result = _create(name="Bad Name!")
        assert result["ok"] is False
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_duplicate_active_name_rejected(self, temp_db):
        _create("dup")
        result = _create("dup")
        assert result["ok"] is False
        assert result["error"]["code"] == "DUPLICATE"

    def test_empty_body_rejected(self, temp_db):
        result = _create(body="   ")
        assert result["ok"] is False
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_body_over_100_chars_rejected(self, temp_db):
        result = _create(body="a" * 101)
        assert result["ok"] is False
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_ref_over_500_chars_rejected(self, temp_db):
        result = _create(ref="a" * 501)
        assert result["ok"] is False
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_strength_timing_mismatch_rejected(self, temp_db):
        result = _create(strength="block", timing="utterance")
        assert result["ok"] is False
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_invalid_condition_regex_rejected(self, temp_db):
        result = _create(condition={"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "("}]})
        assert result["ok"] is False
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_block_with_no_tool_and_empty_all_rejected(self, temp_db):
        result = _create(strength="block", timing="pre_tool", condition={"tool": None, "all": []})
        assert result["ok"] is False
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_rejected_create_does_not_write_row(self, temp_db):
        _create("dup")
        _create("dup")  # DUPLICATE、書き込まれない
        conn = get_connection()
        try:
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM feedback_entries WHERE name = 'dup'"
            ).fetchone()["n"]
        finally:
            conn.close()
        assert count == 1


class TestWriteFeedbackEntryRevival:
    def test_revival_requires_read_mark(self, temp_db):
        _create("revive-me")
        fs.write_feedback_entry(name="revive-me", action="delete", read_mark=0)
        result = fs.write_feedback_entry(
            name="revive-me",
            action="create",
            body="新しい本文",
            strength="notify",
            timing="utterance",
            condition={"tool": None, "all": []},
            read_mark=None,
        )
        assert result["ok"] is False
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_revival_with_wrong_read_mark_rejected_as_conflict(self, temp_db):
        _create("revive-me")
        fs.write_feedback_entry(name="revive-me", action="delete", read_mark=0)
        result = fs.write_feedback_entry(
            name="revive-me",
            action="create",
            body="新しい本文",
            strength="notify",
            timing="utterance",
            condition={"tool": None, "all": []},
            read_mark=999,
        )
        assert result["ok"] is False
        assert result["error"]["code"] == "CONFLICT"

    def test_revival_with_wrong_read_mark_and_invalid_body_rejected_as_conflict(self, temp_db):
        """read_markとbodyの両方が不正な入力では、内容検証より先にread_mark検証が
        走りCONFLICTを返す(_apply_updateと同じ優先順位。claude-reviewが指摘した
        変更経路間の非対称性の解消を確認する)。"""
        _create("revive-me")
        fs.write_feedback_entry(name="revive-me", action="delete", read_mark=0)
        result = fs.write_feedback_entry(
            name="revive-me",
            action="create",
            body="",  # 不正(非空文字列でない)
            strength="notify",
            timing="utterance",
            condition={"tool": None, "all": []},
            read_mark=999,  # 不正(古い)
        )
        assert result["ok"] is False
        assert result["error"]["code"] == "CONFLICT"

    def test_revival_with_correct_read_mark_clears_deleted_at_and_keeps_notes(self, temp_db):
        _create("revive-me")
        note_result = fs.add_feedback_note(name="revive-me", kind="stumble", body="躓いた")
        del_result = fs.write_feedback_entry(
            name="revive-me", action="delete", read_mark=note_result["read_mark"]
        )
        assert del_result["ok"] is True
        current_mark = del_result["entry"]["read_mark"]
        result = fs.write_feedback_entry(
            name="revive-me",
            action="create",
            body="新しい本文",
            strength="notify",
            timing="utterance",
            condition={"tool": None, "all": []},
            read_mark=current_mark,
        )
        assert result["ok"] is True
        assert result["entry"]["deleted_at"] is None
        assert result["entry"]["body"] == "新しい本文"
        assert len(result["entry"]["notes"]) == 1  # ノートは引き継がれる

    def test_revival_keeps_delivered_and_overridden_counts(self, temp_db):
        _create("revive-me")
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE feedback_entries SET delivered_count = 5, overridden_count = 2 WHERE name = 'revive-me'"
            )
            conn.commit()
        finally:
            conn.close()
        fs.write_feedback_entry(name="revive-me", action="delete", read_mark=0)
        result = fs.write_feedback_entry(
            name="revive-me",
            action="create",
            body="新しい本文",
            strength="notify",
            timing="utterance",
            condition={"tool": None, "all": []},
            read_mark=0,
        )
        assert result["entry"]["delivered_count"] == 5
        assert result["entry"]["overridden_count"] == 2


class TestWriteFeedbackEntryUpdate:
    def test_update_with_correct_read_mark_succeeds(self, temp_db):
        _create("upd")
        result = fs.write_feedback_entry(
            name="upd",
            action="update",
            body="直した本文",
            strength="notify",
            timing="utterance",
            condition={"tool": None, "all": []},
            read_mark=0,
        )
        assert result["ok"] is True
        assert result["entry"]["body"] == "直した本文"

    def test_update_with_wrong_read_mark_rejected_as_conflict(self, temp_db):
        _create("upd")
        result = fs.write_feedback_entry(
            name="upd",
            action="update",
            body="直した本文",
            strength="notify",
            timing="utterance",
            condition={"tool": None, "all": []},
            read_mark=999,
        )
        assert result["ok"] is False
        assert result["error"]["code"] == "CONFLICT"

    def test_update_with_wrong_read_mark_and_invalid_body_rejected_as_conflict(self, temp_db):
        """read_markとbodyの両方が不正な入力でもCONFLICTが優先される
        (revival側と同じ優先順位であることの確認)。"""
        _create("upd")
        result = fs.write_feedback_entry(
            name="upd",
            action="update",
            body="",  # 不正(非空文字列でない)
            strength="notify",
            timing="utterance",
            condition={"tool": None, "all": []},
            read_mark=999,  # 不正(古い)
        )
        assert result["ok"] is False
        assert result["error"]["code"] == "CONFLICT"

    def test_update_after_reading_correct_mark_from_note_succeeds(self, temp_db):
        _create("upd")
        note_result = fs.add_feedback_note(name="upd", kind="note", body="経緯")
        result = fs.write_feedback_entry(
            name="upd",
            action="update",
            body="直した本文",
            strength="notify",
            timing="utterance",
            condition={"tool": None, "all": []},
            read_mark=note_result["read_mark"],
        )
        assert result["ok"] is True

    def test_update_nonexistent_name_rejected_as_not_found(self, temp_db):
        result = fs.write_feedback_entry(
            name="ghost",
            action="update",
            body="x",
            strength="notify",
            timing="utterance",
            condition={"tool": None, "all": []},
            read_mark=0,
        )
        assert result["ok"] is False
        assert result["error"]["code"] == "NOT_FOUND"

    def test_update_deleted_entry_rejected_as_not_found(self, temp_db):
        _create("del-then-upd")
        fs.write_feedback_entry(name="del-then-upd", action="delete", read_mark=0)
        result = fs.write_feedback_entry(
            name="del-then-upd",
            action="update",
            body="x",
            strength="notify",
            timing="utterance",
            condition={"tool": None, "all": []},
            read_mark=0,
        )
        assert result["ok"] is False
        assert result["error"]["code"] == "NOT_FOUND"

    def test_update_preserves_delivered_and_overridden_counts(self, temp_db):
        _create("upd")
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE feedback_entries SET delivered_count = 3, overridden_count = 1 WHERE name = 'upd'"
            )
            conn.commit()
        finally:
            conn.close()
        result = fs.write_feedback_entry(
            name="upd",
            action="update",
            body="直した本文",
            strength="notify",
            timing="utterance",
            condition={"tool": None, "all": []},
            read_mark=0,
        )
        assert result["entry"]["delivered_count"] == 3
        assert result["entry"]["overridden_count"] == 1


class TestWriteFeedbackEntryDelete:
    def test_delete_with_correct_read_mark_sets_deleted_at(self, temp_db):
        _create("del")
        result = fs.write_feedback_entry(name="del", action="delete", read_mark=0)
        assert result["ok"] is True
        assert result["entry"]["deleted_at"] is not None

    def test_delete_with_wrong_read_mark_rejected_as_conflict(self, temp_db):
        _create("del")
        result = fs.write_feedback_entry(name="del", action="delete", read_mark=999)
        assert result["ok"] is False
        assert result["error"]["code"] == "CONFLICT"

    def test_delete_nonexistent_name_rejected_as_not_found(self, temp_db):
        result = fs.write_feedback_entry(name="ghost", action="delete", read_mark=0)
        assert result["ok"] is False
        assert result["error"]["code"] == "NOT_FOUND"

    def test_delete_already_deleted_rejected_as_not_found(self, temp_db):
        _create("del-twice")
        fs.write_feedback_entry(name="del-twice", action="delete", read_mark=0)
        result = fs.write_feedback_entry(name="del-twice", action="delete", read_mark=0)
        assert result["ok"] is False
        assert result["error"]["code"] == "NOT_FOUND"

    def test_delete_keeps_notes(self, temp_db):
        _create("del-with-notes")
        fs.add_feedback_note(name="del-with-notes", kind="stumble", body="躓いた")
        result = fs.write_feedback_entry(name="del-with-notes", action="delete", read_mark=1)
        assert result["ok"] is True
        assert len(result["entry"]["notes"]) == 1


class TestAddFeedbackNote:
    def test_add_note_to_active_entry_succeeds(self, temp_db):
        _create("note-target")
        result = fs.add_feedback_note(name="note-target", kind="stumble", body="躓いた")
        assert result["ok"] is True
        assert result["note"]["kind"] == "stumble"
        assert result["read_mark"] == 1

    def test_add_note_does_not_require_read_mark_argument(self, temp_db):
        """add_feedback_noteはread_mark引数を取らない(いつでも書ける)。"""
        _create("note-target")
        result = fs.add_feedback_note(name="note-target", kind="note", body="経緯メモ")
        assert result["ok"] is True

    def test_add_note_to_deleted_entry_succeeds(self, temp_db):
        _create("deleted-target")
        fs.write_feedback_entry(name="deleted-target", action="delete", read_mark=0)
        result = fs.add_feedback_note(name="deleted-target", kind="note", body="削除後の観測")
        assert result["ok"] is True

    def test_add_note_to_nonexistent_name_rejected(self, temp_db):
        result = fs.add_feedback_note(name="ghost", kind="note", body="x")
        assert result["ok"] is False
        assert result["error"]["code"] == "NOT_FOUND"

    def test_invalid_kind_rejected(self, temp_db):
        _create("note-target")
        result = fs.add_feedback_note(name="note-target", kind="warning", body="x")
        assert result["ok"] is False
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_empty_body_rejected(self, temp_db):
        _create("note-target")
        result = fs.add_feedback_note(name="note-target", kind="note", body="   ")
        assert result["ok"] is False
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_body_over_500_chars_rejected(self, temp_db):
        _create("note-target")
        result = fs.add_feedback_note(name="note-target", kind="note", body="a" * 501)
        assert result["ok"] is False
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_notes_accumulate_and_read_mark_increases(self, temp_db):
        _create("note-target")
        r1 = fs.add_feedback_note(name="note-target", kind="stumble", body="1回目")
        r2 = fs.add_feedback_note(name="note-target", kind="stumble", body="2回目")
        assert r2["read_mark"] > r1["read_mark"]

    def test_no_hint_key_when_no_pending_stumbles(self, temp_db):
        """未処理の躓きが無いとき(note追加)のadd_feedback_noteの戻り値は、keyが3つのみ。"""
        _create("note-target")
        r = fs.add_feedback_note(name="note-target", kind="note", body="メモ")
        assert set(r) == {"ok", "note", "read_mark"}

    def test_hint_key_appears_on_1st_pending_stumble(self, temp_db):
        _create("note-target")
        r1 = fs.add_feedback_note(name="note-target", kind="stumble", body="1回目")
        assert "未処理の躓き1件" in r1["hint"]
        r2 = fs.add_feedback_note(name="note-target", kind="stumble", body="2回目")
        assert "未処理の躓き2件" in r2["hint"]

    def test_pending_stumbles_do_not_mix_across_entries(self, temp_db):
        """複数エントリがDBに同居するとき、hintの件数計算は対象エントリ自身の
        pending_stumblesだけを見る(他エントリの分が混ざらない)。
        PENDING_STUMBLES_SQLの相関条件(n.entry_id = e.id)が正しく効いていることの
        回帰検知。"""
        _create("entry-a")
        _create("entry-b")
        for i in range(3):
            note = fs.add_feedback_note(name="entry-b", kind="stumble", body=f"B{i}")
            assert note["ok"], note
        # entry-aは1件だけ。相関がずれてentry-bの3件と合算されると"4件"になる。
        r = fs.add_feedback_note(name="entry-a", kind="stumble", body="A1")
        assert r["ok"], r
        assert "未処理の躓き1件" in r["hint"]

    def test_hint_key_absent_when_note_added(self, temp_db):
        """noteを足す呼び出し自体ではhintは付かない(pending stumblesの計算はnote挿入後を基準にする)。"""
        _create("note-target")
        fs.add_feedback_note(name="note-target", kind="stumble", body="1回目")
        fs.add_feedback_note(name="note-target", kind="stumble", body="2回目")
        fs.add_feedback_note(name="note-target", kind="stumble", body="3回目")
        r_note = fs.add_feedback_note(name="note-target", kind="note", body="対応した")
        assert "hint" not in r_note


class TestBodyLimit:
    """本文50字の上限は、新規作成と本文を変える更新にだけ掛かる。"""

    _COND = {"tool": None, "all": [{"field": "prompt", "op": "len_gt", "value": 0}]}

    def _insert_legacy(self, name: str, body: str) -> None:
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO feedback_entries (name, body, strength, timing, condition_json) "
                "VALUES (?, ?, 'notify', 'utterance', ?)",
                (name, body, '{"tool": null, "all": []}'),
            )
            conn.commit()
        finally:
            conn.close()

    def _update(self, name: str, body: str, **overrides) -> dict:
        fields = {
            "name": name, "action": "update", "body": body, "strength": "notify",
            "timing": "utterance", "condition": self._COND, "read_mark": 0,
        }
        fields.update(overrides)
        return fs.write_feedback_entry(**fields)

    def test_create_with_51_chars_rejected_and_message_points_to_ref(self, temp_db):
        result = _create(body="あ" * 51)
        assert result["ok"] is False
        assert result["error"]["code"] == "VALIDATION_ERROR"
        assert "ref" in result["error"]["message"]

    def test_create_with_50_chars_accepted(self, temp_db):
        assert _create(body="あ" * 50)["ok"] is True

    def test_update_changing_body_to_over_50_rejected(self, temp_db):
        _create("upd-long")
        assert self._update("upd-long", "あ" * 51)["ok"] is False

    def test_update_keeping_legacy_long_body_passes(self, temp_db):
        legacy = "あ" * 90
        self._insert_legacy("legacy", legacy)
        result = self._update("legacy", legacy, condition={"tool": None, "all": []})
        assert result["ok"] is True
        assert result["entry"]["body"] == legacy

    def test_update_editing_legacy_body_to_another_long_body_rejected(self, temp_db):
        self._insert_legacy("legacy", "あ" * 90)
        assert self._update("legacy", "い" * 90)["ok"] is False

    def test_output_timing_entry_can_be_created(self, temp_db):
        result = _create(
            "out-1", timing="output",
            condition={"tool": None, "all": [{"field": "text", "op": "regex", "value": "既に記録"}]},
        )
        assert result["ok"] is True
        assert result["entry"]["timing"] == "output"

    def test_output_timing_rejects_prompt_field(self, temp_db):
        result = _create("out-2", timing="output")  # field='prompt'のまま
        assert result["ok"] is False

    def test_output_timing_with_block_strength_rejected(self, temp_db):
        result = _create(
            "out-3", strength="block", timing="output",
            condition={"tool": None, "all": [{"field": "text", "op": "regex", "value": "x"}]},
        )
        assert result["ok"] is False


_UTT = {"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "foo"}]}


def _names(result: dict) -> list[str]:
    return [e["name"] for e in result["entries"]]


class TestGetFeedbackEntriesQuery:
    def test_query_matches_entry_name(self, temp_db):
        _create("zsh-equals-expansion", body="区切り行は引用符で囲む")
        _create("other", body="無関係")
        assert _names(fs.get_feedback_entries(query="zsh")) == ["zsh-equals-expansion"]

    def test_query_matches_note_body(self, temp_db):
        _create("pane-limit", body="済んだ役を止めて空ける")
        _create("other", body="無関係")
        fs.add_feedback_note("pane-limit", "stumble", "no space for new pane で失敗")
        assert _names(fs.get_feedback_entries(query="no space for new pane")) == ["pane-limit"]

    def test_query_matches_condition(self, temp_db):
        _create("rm-guard", strength="block", timing="pre_tool",
                condition={"tool": "Bash", "all": [{"field": "command", "op": "regex", "value": "rm -rf"}]})
        _create("other", body="無関係")
        assert _names(fs.get_feedback_entries(query="rm")) == ["rm-guard"]

    def test_query_words_are_anded_across_fields(self, temp_db):
        """空白で区切った語はそれぞれどこかに含まれればよく、全部の語を満たすものだけ返す。"""
        _create("tmux-split", body="paneが切れる")
        _create("tmux-other", body="別の話")
        assert _names(fs.get_feedback_entries(query="pane tmux")) == ["tmux-split"]

    @pytest.mark.parametrize("query", ["_", "%", "a_c"])
    def test_like_wildcards_are_literal(self, temp_db, query):
        _create("abc", body="abc の話", condition={"tool": None, "all": []})
        _create("xyz", body="xyz", condition={"tool": None, "all": []})
        assert _names(fs.get_feedback_entries(query=query)) == []

    def test_literal_underscore_still_matches(self, temp_db):
        _create("snake", body="tool_input を見る", condition={"tool": None, "all": []})
        _create("other", body="toolinput", condition={"tool": None, "all": []})
        assert _names(fs.get_feedback_entries(query="tool_input")) == ["snake"]


class TestGetFeedbackEntriesFilters:
    def test_summary_shape(self, temp_db):
        _create("summed", body="一言", ref="長い経緯", strength="block", timing="pre_tool",
                condition={"tool": "Bash", "all": [{"field": "command", "op": "regex", "value": "x"}]})
        fs.add_feedback_note("summed", "stumble", "踏んだ")
        note = fs.add_feedback_note("summed", "stumble", "また踏んだ")

        result = fs.get_feedback_entries(detail="summary")

        assert result == {"ok": True, "entries": [{
            "name": "summed", "body": "一言", "strength": "block", "timing": "pre_tool", "tool": "Bash",
            "delivered_count": 0, "overridden_count": 0, "pending_stumbles": 2, "notes_count": 2,
            "read_mark": note["read_mark"],
        }]}

    def test_summary_read_mark_is_accepted_by_update(self, temp_db):
        _create("upd")
        fs.add_feedback_note("upd", "note", "経緯")
        mark = fs.get_feedback_entries(name="upd", detail="summary")["entries"][0]["read_mark"]
        assert fs.write_feedback_entry(name="upd", action="update", body="直した", read_mark=mark)["ok"] is True

    def test_timing_and_strength_filters(self, temp_db):
        _create("utt")
        _create("fail", timing="tool_fail", condition={"tool": None, "all": []})
        _create("blk", strength="block", timing="pre_tool", condition={"tool": "Bash", "all": []})
        assert _names(fs.get_feedback_entries(timing="tool_fail")) == ["fail"]
        assert _names(fs.get_feedback_entries(strength="block")) == ["blk"]

    def test_tool_filter_matches_tool_regex_and_skips_null_tool(self, temp_db):
        _create("bash-only", timing="tool_fail", condition={"tool": "Bash", "all": []})
        _create("calm-all", timing="tool_fail", condition={"tool": "mcp__calm__.*", "all": []})
        _create("any-tool", timing="tool_fail", condition={"tool": None, "all": []})
        assert _names(fs.get_feedback_entries(tool="mcp__calm__search")) == ["calm-all"]
        assert _names(fs.get_feedback_entries(tool="Bash")) == ["bash-only"]

    def test_needs_attention(self, temp_db):
        for name in ("pending", "never", "pushed", "healthy", "noted", "new-stumble"):
            _create(name)
        fs.add_feedback_note("pending", "stumble", "踏んだ")
        fs.add_feedback_note("new-stumble", "stumble", "まだ配達されていないのに踏んだ")
        fs.add_feedback_note("noted", "stumble", "踏んだ")
        fs.add_feedback_note("noted", "note", "条件を直した")
        conn = get_connection()
        try:
            conn.execute("UPDATE feedback_entries SET delivered_count = 3 WHERE name IN ('pending', 'healthy', 'noted')")
            conn.execute("UPDATE feedback_entries SET delivered_count = 10, overridden_count = 6 WHERE name = 'pushed'")
            conn.commit()
        finally:
            conn.close()

        assert _names(fs.get_feedback_entries(needs_attention=True)) == ["never", "new-stumble", "pending", "pushed"]
        assert _names(fs.get_feedback_entries(needs_attention="stumble")) == ["new-stumble", "pending"]
        assert _names(fs.get_feedback_entries(needs_attention="undelivered")) == ["never", "new-stumble"]
        assert _names(fs.get_feedback_entries(needs_attention="overridden")) == ["pushed"]

    @pytest.mark.parametrize("kwargs", [{"needs_attention": "later"}, {"detail": "brief"}, {"timing": "later"}, {"strength": "hard"}])
    def test_invalid_filter_values_rejected(self, temp_db, kwargs):
        result = fs.get_feedback_entries(**kwargs)
        assert result["ok"] is False
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_query_count_does_not_grow_with_entries(self, temp_db, monkeypatch):
        """ノートはエントリごとに引かず、件数によらず同じ回数のクエリで返す。"""
        def count_statements() -> int:
            statements: list[str] = []
            original = fs.get_connection

            def traced():
                conn = original()
                conn.set_trace_callback(statements.append)
                return conn

            monkeypatch.setattr(fs, "get_connection", traced)
            fs.get_feedback_entries()
            monkeypatch.setattr(fs, "get_connection", original)
            return len(statements)

        _create("one")
        fs.add_feedback_note("one", "note", "n")
        single = count_statements()
        for i in range(5):
            _create(f"more-{i}")
            fs.add_feedback_note(f"more-{i}", "note", "n")
        assert count_statements() == single


class TestWriteFeedbackEntryPartialUpdate:
    def test_update_without_ref_keeps_ref(self, temp_db):
        _create("keep-ref", ref="踏み跡: 大事な経緯")
        result = fs.write_feedback_entry(name="keep-ref", action="update", body="直した本文", read_mark=0)
        assert result["entry"]["ref"] == "踏み跡: 大事な経緯"

    def test_empty_ref_clears_ref(self, temp_db):
        _create("clear-ref", ref="消す参照")
        result = fs.write_feedback_entry(name="clear-ref", action="update", ref="", read_mark=0)
        assert result["entry"]["ref"] is None

    def test_update_without_condition_keeps_condition(self, temp_db):
        """conditionを省いた更新は、条件を全件当たりにせず今の条件を保つ。"""
        _create("narrow", condition=_UTT)
        result = fs.write_feedback_entry(name="narrow", action="update", body="直した本文", read_mark=0)
        assert result["entry"]["condition"] == _UTT
        assert result["entry"]["strength"] == "notify"
        assert result["entry"]["timing"] == "utterance"

    def test_update_only_condition_keeps_body(self, temp_db):
        _create("cond-only", body="元の本文")
        cond = {"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "bar"}]}
        result = fs.write_feedback_entry(name="cond-only", action="update", condition=cond, read_mark=0)
        assert (result["entry"]["body"], result["entry"]["condition"]) == ("元の本文", cond)

    def test_timing_change_revalidates_kept_condition(self, temp_db):
        """timingだけ変えると、保った条件を新しいtimingで検査し直す(outputのfieldは'text'だけ)。"""
        _create("move", condition=_UTT)
        result = fs.write_feedback_entry(name="move", action="update", timing="output", read_mark=0)
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_update_with_nothing_to_change_rejected(self, temp_db):
        _create("idle")
        result = fs.write_feedback_entry(name="idle", action="update", read_mark=0)
        assert result["error"]["code"] == "VALIDATION_ERROR"


class TestWriteFeedbackEntryCreateCondition:
    def test_create_without_condition_rejected(self, temp_db):
        result = fs.write_feedback_entry(name="all-fail", action="create", body="本文", strength="notify",
                                         timing="tool_fail")
        assert result["error"]["code"] == "VALIDATION_ERROR"
        assert fs.get_feedback_entries(include_deleted=True)["entries"] == []

    def test_create_with_explicit_empty_condition_matches_all(self, temp_db):
        result = _create("explicit-all", timing="tool_fail", condition={})
        assert result["entry"]["condition"] == {"tool": None, "all": []}


class TestWriteFeedbackEntryWarnings:
    def test_unresolvable_tool_fail_field_is_warned_but_written(self, temp_db):
        result = _create("dead-field", timing="tool_fail",
                         condition={"tool": "Bash", "all": [{"field": "output", "op": "regex", "value": "Bootstrap"}]})
        assert result["ok"] is True
        assert len(result["warnings"]) == 1
        assert "'output'" in result["warnings"][0]

    def test_utterance_regex_on_nonhuman_marker_is_warned(self, temp_db):
        cond = {"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "^\\s*<cross-session-message"}]}
        result = _create("dead-utt", condition=cond)
        assert result["ok"] is True
        assert len(result["warnings"]) == 1

    def test_update_reports_warnings_for_kept_condition_too(self, temp_db):
        _create("dead-kept", timing="tool_fail",
                condition={"tool": "Bash", "all": [{"field": "stdout", "op": "regex", "value": "x"}]})
        result = fs.write_feedback_entry(name="dead-kept", action="update", body="直した", read_mark=0)
        assert len(result["warnings"]) == 1

    def test_no_warnings_key_when_condition_resolves(self, temp_db):
        result = _create("live", condition=_UTT)
        assert "warnings" not in result


class TestWriteFeedbackEntrySimilar:
    def test_create_reports_similar_existing_entry(self, temp_db):
        _create("tmux-pane-limit", body="tmuxのpaneが足りないときは済んだ役を止める")
        _create("unrelated", body="まったく別のこと")
        result = _create("tmux-pane-full", body="tmuxのpaneが足りないときは済んだ役を止めて空ける")
        assert [s["name"] for s in result["similar"]] == ["tmux-pane-limit"]
        assert result["similar"][0]["body"] == "tmuxのpaneが足りないときは済んだ役を止める"

    def test_no_similar_key_when_nothing_is_close(self, temp_db):
        _create("tmux-pane-limit", body="tmuxのpaneが足りないときは済んだ役を止める")
        result = _create("zsh-quote", body="区切り行は引用符で囲む")
        assert "similar" not in result


class TestWriteFeedbackEntryRecoveryHints:
    def test_duplicate_returns_existing_read_mark_and_notes(self, temp_db):
        _create("dup")
        note = fs.add_feedback_note("dup", "stumble", "踏んだ")
        result = _create("dup")
        assert result["error"]["code"] == "DUPLICATE"
        assert result["error"]["read_mark"] == note["read_mark"]
        assert [n["body"] for n in result["error"]["notes"]] == ["踏んだ"]

    def test_create_on_deleted_name_without_read_mark_says_how_to_revive(self, temp_db):
        _create("gone")
        fs.write_feedback_entry(name="gone", action="delete", read_mark=0)
        result = _create("gone")
        assert result["error"]["code"] == "VALIDATION_ERROR"
        assert "削除済み" in result["error"]["message"]
        assert result["error"]["read_mark"] == 0
        revived = _create("gone", read_mark=result["error"]["read_mark"])
        assert revived["entry"]["deleted_at"] is None

    def test_update_of_deleted_entry_says_it_is_deleted(self, temp_db):
        _create("gone")
        fs.write_feedback_entry(name="gone", action="delete", read_mark=0)
        result = fs.write_feedback_entry(name="gone", action="update", body="x", read_mark=0)
        assert result["error"]["code"] == "NOT_FOUND"
        assert "削除済み" in result["error"]["message"]

    def test_add_note_not_found_suggests_close_names(self, temp_db):
        _create("tmux-pane-limit")
        _create("zsh-quote")
        result = fs.add_feedback_note("tmux-pane", "stumble", "踏んだ")
        assert result["error"]["code"] == "NOT_FOUND"
        assert result["error"]["candidates"] == ["tmux-pane-limit"]

    def test_add_note_not_found_without_close_names_has_no_candidates(self, temp_db):
        _create("zsh-quote")
        result = fs.add_feedback_note("kubernetes", "stumble", "踏んだ")
        assert result["error"]["code"] == "NOT_FOUND"
        assert "candidates" not in result["error"]


def test_a_lesson_with_stored_examples_can_be_read_and_changed(temp_db):
    """場面の例が必須だった間に書かれた教訓も、例を渡さずに引けて条件を直せる。例の値は消さない。"""
    stored = '{"hit": ["push --force", "push -f"], "miss": ["push", "pull"]}'
    assert _create()["ok"]
    conn = get_connection()
    conn.execute("UPDATE feedback_entries SET examples_json = ?", (stored,))
    conn.commit()
    conn.close()

    changed = {"tool": None, "all": [{"field": "prompt", "op": "regex", "value": "reset --hard"}]}
    result = fs.write_feedback_entry(name="stump-1", action="update", condition=changed, read_mark=0)
    assert result["ok"], result
    entry = fs.get_feedback_entries(name="stump-1")["entries"][0]
    assert entry["condition"] == changed
    assert "examples" not in entry
    conn = get_connection()
    kept = conn.execute("SELECT examples_json FROM feedback_entries").fetchone()[0]
    conn.close()
    assert kept == stored
