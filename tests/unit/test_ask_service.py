"""ask_service の単体テスト。

dedup（fingerprint一致・別ライフ判定）、状態遷移（open→answered→promoted/dismissed、
open→withdrawn）、TOCTOU回避（1段クエリUPDATEのrowcountチェック）、長さ上限、
duplicate blocksの静かなdedupeを検証する。
"""
import json

import pytest

from src.db import get_connection
from src.services import ask_notify
from src.services import ask_service as ak
from src.services.activity_service import add_activity, update_activity
from src.services.topic_service import add_topic


def _make_activity(title: str = "a1", status: str | None = None) -> int:
    activity_id = add_activity(
        title=title, description="d", tags=["domain:test"], check_in=False
    )["activity_id"]
    if status is not None:
        update_activity(activity_id, status=status)
    return activity_id


def _make_topic(title: str = "t1") -> int:
    return add_topic(title=title, description="d", tags=["domain:test"])["topic_id"]


class TestAddAskValidation:
    def test_empty_question_rejected(self, temp_db):
        act = _make_activity()
        result = ak.add_ask("   ", tags=["domain:test"], blocks=[act])
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_question_over_max_len_rejected(self, temp_db):
        act = _make_activity()
        result = ak.add_ask("x" * (ak.QUESTION_MAX_LEN + 1), tags=["domain:test"], blocks=[act])
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_context_over_max_len_rejected(self, temp_db):
        act = _make_activity()
        result = ak.add_ask("q", tags=["domain:test"], blocks=[act], context="x" * (ak.CONTEXT_MAX_LEN + 1))
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_empty_blocks_rejected(self, temp_db):
        result = ak.add_ask("q", tags=["domain:test"], blocks=[])
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_nonexistent_activity_in_blocks_rejected(self, temp_db):
        result = ak.add_ask("q", tags=["domain:test"], blocks=[999999])
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_all_blocks_completed_rejected(self, temp_db):
        act = _make_activity(status="completed")
        result = ak.add_ask("q", tags=["domain:test"], blocks=[act])
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_one_non_completed_block_among_completed_is_accepted(self, temp_db):
        completed = _make_activity("done", status="completed")
        open_act = _make_activity("open")
        result = ak.add_ask("q", tags=["domain:test"], blocks=[completed, open_act])
        assert "error" not in result

    def test_duplicate_activity_id_in_blocks_is_silently_deduped(self, temp_db):
        act = _make_activity()
        result = ak.add_ask("q", tags=["domain:test"], blocks=[act, act, act])
        assert "error" not in result

        conn = get_connection()
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM ask_blocks WHERE ask_id = ?", (result["id"],)
            ).fetchone()[0]
        finally:
            conn.close()
        assert count == 1

    def test_empty_tags_rejected(self, temp_db):
        act = _make_activity()
        result = ak.add_ask("q", tags=[], blocks=[act])
        assert result["error"]["code"] == "TAGS_REQUIRED"

    def test_tags_without_domain_rejected(self, temp_db):
        act = _make_activity()
        result = ak.add_ask("q", tags=["plain-tag"], blocks=[act])
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_invalid_tag_namespace_rejected(self, temp_db):
        act = _make_activity()
        result = ak.add_ask("q", tags=["bogus:tag"], blocks=[act])
        assert result["error"]["code"] == "INVALID_TAG_NAMESPACE"

    def test_invalid_kind_rejected(self, temp_db):
        act = _make_activity()
        result = ak.add_ask("q", tags=["domain:test"], blocks=[act], kind="bogus")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_default_kind_is_ask(self, temp_db):
        act = _make_activity()
        ak.add_ask("q", tags=["domain:test"], blocks=[act])
        listed = ak.get_asks()
        assert listed["asks"][0]["kind"] == "ask"

    def test_kind_meta_accepted(self, temp_db):
        act = _make_activity()
        ak.add_ask("q", tags=["domain:test", "meta-ask"], blocks=[act], kind="meta")
        listed = ak.get_asks(kind="meta")
        assert listed["asks"][0]["kind"] == "meta"

    @pytest.mark.parametrize("blocks", [None, []])
    def test_meta_without_blocks_accepted_and_listed(self, temp_db, blocks):
        result = ak.add_ask("q", tags=["domain:test"], blocks=blocks, kind="meta")
        assert "error" not in result, result
        listed = ak.get_asks(kind="meta")
        assert [a["id_raw"] for a in listed["asks"]] == [result["id"]]
        assert listed["asks"][0]["blocks"] == []

    def test_meta_with_nonexistent_block_still_rejected(self, temp_db):
        result = ak.add_ask("q", tags=["domain:test"], blocks=[999999], kind="meta")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_ask_without_blocks_rejected(self, temp_db):
        result = ak.add_ask("q", tags=["domain:test"], blocks=None)
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_tags_persisted_and_returned_by_get_asks(self, temp_db):
        act = _make_activity()
        ak.add_ask("q", tags=["domain:test", "plain-tag"], blocks=[act])
        listed = ak.get_asks()
        assert set(listed["asks"][0]["tags"]) == {"domain:test", "plain-tag"}


class TestAddAskChoices:
    def test_one_choice_accepted(self, temp_db):
        act = _make_activity()
        result = ak.add_ask("q", tags=["domain:test"], blocks=[act], choices=["A案"])
        assert "error" not in result
        listed = ak.get_asks()
        assert listed["asks"][0]["choices"] == ["A案"]

    def test_three_choices_accepted(self, temp_db):
        act = _make_activity()
        result = ak.add_ask(
            "q", tags=["domain:test"], blocks=[act], choices=["A案", "B案", "C案"]
        )
        assert "error" not in result
        listed = ak.get_asks()
        assert listed["asks"][0]["choices"] == ["A案", "B案", "C案"]

    def test_five_choices_rejected(self, temp_db):
        act = _make_activity()
        result = ak.add_ask(
            "q", tags=["domain:test"], blocks=[act], choices=["A", "B", "C", "D", "E"]
        )
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_empty_choices_list_rejected(self, temp_db):
        act = _make_activity()
        result = ak.add_ask("q", tags=["domain:test"], blocks=[act], choices=[])
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_choice_over_max_len_rejected(self, temp_db):
        act = _make_activity()
        result = ak.add_ask(
            "q", tags=["domain:test"], blocks=[act], choices=["x" * (ak.CHOICE_MAX_LEN + 1)]
        )
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_empty_string_choice_rejected(self, temp_db):
        act = _make_activity()
        result = ak.add_ask("q", tags=["domain:test"], blocks=[act], choices=["A案", "   "])
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_choices_omitted_defaults_to_null(self, temp_db):
        """choices未指定時の後方互換: 既存動作（選択肢なしask作成）に影響がないこと。"""
        act = _make_activity()
        result = ak.add_ask("q", tags=["domain:test"], blocks=[act])
        assert "error" not in result
        listed = ak.get_asks()
        assert listed["asks"][0]["choices"] is None

    def test_dedup_keeps_first_choices(self, temp_db):
        """dedup時（同一fingerprintのopen ask再post）は初回投入時のchoicesを保持する。"""
        act = _make_activity()
        ak.add_ask("same question", tags=["domain:test"], blocks=[act], choices=["A案", "B案"])
        result2 = ak.add_ask(
            "same question", tags=["domain:test"], blocks=[act], choices=["X案"]
        )
        assert result2["deduped"] is True
        listed = ak.get_asks()
        assert listed["asks"][0]["choices"] == ["A案", "B案"]


class TestAddAskDedup:
    def test_same_question_reuses_open_row(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("Should we do X?", tags=["domain:test"], blocks=[act])
        r2 = ak.add_ask("  should we do x?  ", tags=["domain:test"], blocks=[act])

        assert r2["id"] == r1["id"]
        assert r2["deduped"] is True
        assert r2["occurrence_count"] == 2

        conn = get_connection()
        try:
            total = conn.execute("SELECT COUNT(*) FROM asks").fetchone()[0]
        finally:
            conn.close()
        assert total == 1

    def test_dedup_unions_blocks_and_requesters(self, temp_db):
        act1 = _make_activity("a1")
        act2 = _make_activity("a2")
        ak.add_ask("same question", tags=["domain:test"], blocks=[act1], session_id="sess-1")
        ak.add_ask("same question", tags=["domain:test"], blocks=[act2], session_id="sess-2")

        listed = ak.get_asks()
        ask = listed["asks"][0]
        assert {b["id_raw"] for b in ask["blocks"]} == {act1, act2}
        assert set(ask["requesters"]) == {"sess-1", "sess-2"}

    def test_dedup_overwrites_context_last_write_wins(self, temp_db):
        act = _make_activity()
        ak.add_ask("same question", tags=["domain:test"], blocks=[act], context="first")
        ak.add_ask("same question", tags=["domain:test"], blocks=[act], context="second")

        listed = ak.get_asks()
        assert listed["asks"][0]["context"] == "second"

    def test_answered_ask_does_not_dedup_new_open_post(self, temp_db):
        """answered/promoted/dismissed/withdrawnの同一questionは別のライフとみなし新規行になる。"""
        act = _make_activity()
        r1 = ak.add_ask("same question", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "yes")

        r2 = ak.add_ask("same question", tags=["domain:test"], blocks=[act])

        assert r2["id"] != r1["id"]
        assert r2["deduped"] is False
        conn = get_connection()
        try:
            total = conn.execute("SELECT COUNT(*) FROM asks").fetchone()[0]
        finally:
            conn.close()
        assert total == 2

    def test_recent_withdraw_blocks_repost(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("same question", tags=["domain:test"], blocks=[act])
        ak.withdraw_ask(r1["id"], "posted by mistake")

        result = ak.add_ask("same question", tags=["domain:test"], blocks=[act])
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_repost_allowed_after_withdraw_cooldown_elapses(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("same question", tags=["domain:test"], blocks=[act])
        ak.withdraw_ask(r1["id"], "posted by mistake")

        conn = get_connection()
        try:
            conn.execute(
                "UPDATE asks SET withdrawn_at = datetime('now', '-10 minutes') WHERE id = ?",
                (r1["id"],),
            )
            conn.commit()
        finally:
            conn.close()

        result = ak.add_ask("same question", tags=["domain:test"], blocks=[act])
        assert "error" not in result
        assert result["id"] != r1["id"]

    def test_dedup_keeps_first_kind_and_ignores_repost_kind(self, temp_db):
        """dedup時（同一fingerprintのopen ask再post）はkindを無視し、初回投入時の
        値を保持する（判断が迷いうる点として採用した方針）。"""
        act = _make_activity()
        ak.add_ask("same question", tags=["domain:test"], blocks=[act], kind="ask")
        ak.add_ask("same question", tags=["domain:test"], blocks=[act], kind="meta")

        listed = ak.get_asks()
        assert listed["asks"][0]["kind"] == "ask"

    def test_dedup_keeps_first_tags_and_ignores_repost_tags(self, temp_db):
        """dedup時は今回渡したtagsを無視し、初回投入時のtagsを保持する。"""
        act = _make_activity()
        ak.add_ask("same question", tags=["domain:test"], blocks=[act])
        ak.add_ask("same question", tags=["domain:other"], blocks=[act])

        listed = ak.get_asks()
        assert listed["asks"][0]["tags"] == ["domain:test"]

    def test_repost_retries_tag_resolution_when_ask_has_no_tags_yet(self, temp_db):
        """タグ解決失敗によりask行だけ確定してタグが空のまま残った状態を、
        add_ask_with_connで直接（呼び出し元add_askのタグ解決処理を経由せず）
        再現し、その状態のaskへ同一questionを再postするとタグ解決が
        再試行され成功することを確認する（occurrence_countではなくask_tagsの
        実在で判定するようにした自己修復の契約）。"""
        act = _make_activity()
        conn = get_connection()
        try:
            created = ak.add_ask_with_conn(
                conn, "same question", blocks=[act], tags=["domain:test"], kind="ask"
            )
            conn.commit()
        finally:
            conn.close()
        ask_id = created["id"]

        conn = get_connection()
        try:
            tag_count = conn.execute(
                "SELECT COUNT(*) FROM ask_tags WHERE ask_id = ?", (ask_id,)
            ).fetchone()[0]
        finally:
            conn.close()
        assert tag_count == 0

        result = ak.add_ask("same question", tags=["domain:test", "retry-tag"], blocks=[act])
        assert result["id"] == ask_id
        assert result["deduped"] is True

        listed = ak.get_asks()
        assert set(listed["asks"][0]["tags"]) == {"domain:test", "retry-tag"}


class TestGetAsks:
    def test_default_filters_to_open_status(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")
        ak.add_ask("q2", tags=["domain:test"], blocks=[act])

        result = ak.get_asks()

        assert result["total_count"] == 1
        assert result["asks"][0]["question"] == "q2"

    def test_status_none_returns_all(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")
        ak.add_ask("q2", tags=["domain:test"], blocks=[act])

        result = ak.get_asks(status=None)

        assert result["total_count"] == 2

    @pytest.mark.parametrize("value", ["null", "NULL", "Null"])
    def test_status_string_null_treated_as_none(self, temp_db, value):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")
        ak.add_ask("q2", tags=["domain:test"], blocks=[act])

        result = ak.get_asks(status=value)

        assert result["total_count"] == 2

    def test_near_miss_status_string_returns_validation_error(self, temp_db):
        result = ak.get_asks(status="nul")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_blocking_activity_id_filter(self, temp_db):
        act1 = _make_activity("a1")
        act2 = _make_activity("a2")
        ak.add_ask("q1", tags=["domain:test"], blocks=[act1])
        ak.add_ask("q2", tags=["domain:test"], blocks=[act2])

        result = ak.get_asks(blocking_activity_id=act1)

        assert result["total_count"] == 1
        assert result["asks"][0]["question"] == "q1"

    def test_ids_filter_restricts_to_given_set(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.add_ask("q2", tags=["domain:test"], blocks=[act])
        ak.add_ask("q3", tags=["domain:test"], blocks=[act])

        result = ak.get_asks(status=None, ids=[r1["id"]])

        assert result["total_count"] == 1
        assert result["asks"][0]["question"] == "q1"

    def test_ids_filter_combines_with_status_default_open(self, temp_db):
        """statusは既定"open"のままなので、ids指定していてもanswered済みは
        除外される（呼び出し側がstatus=Noneを併せて指定する必要がある）。"""
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")

        result = ak.get_asks(ids=[r1["id"]])

        assert result["total_count"] == 0

    def test_empty_ids_list_is_treated_as_no_filter(self, temp_db):
        act = _make_activity()
        ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        result = ak.get_asks(ids=[])

        assert result["total_count"] == 1

    def test_triage_pending_only(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")
        ak.add_ask("q2", tags=["domain:test"], blocks=[act])

        result = ak.get_asks(triage_pending_only=True)

        assert result["total_count"] == 1
        assert result["asks"][0]["question"] == "q1"

    def test_invalid_status_rejected(self, temp_db):
        result = ak.get_asks(status="not_a_status")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_invalid_kind_rejected(self, temp_db):
        result = ak.get_asks(kind="not_a_kind")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    @pytest.mark.parametrize("value", ["null", "NULL", "Null"])
    def test_kind_string_null_treated_as_none(self, temp_db, value):
        act = _make_activity()
        ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.add_ask("q2", tags=["domain:test", "meta-ask"], blocks=[act], kind="meta")

        result = ak.get_asks(status="null", kind=value)

        assert result["total_count"] == 2

    def test_kind_filter(self, temp_db):
        act = _make_activity()
        ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.add_ask("q2", tags=["domain:test", "meta-ask"], blocks=[act], kind="meta")

        result = ak.get_asks(status=None, kind="meta")

        assert result["total_count"] == 1
        assert result["asks"][0]["question"] == "q2"

    def test_tags_filter_and_combination(self, temp_db):
        """複数タグ指定時はAND結合で絞り込む。"""
        act = _make_activity()
        ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.add_ask("q2", tags=["domain:test", "urgent"], blocks=[act])
        ak.add_ask("q3", tags=["domain:other", "urgent"], blocks=[act])

        result = ak.get_asks(status=None, tags=["domain:test", "urgent"])

        assert result["total_count"] == 1
        assert result["asks"][0]["question"] == "q2"

    def test_tags_filter_alias_and_its_canonical_together_still_match(self, temp_db):
        """別名のタグとその正規のタグを両方渡しても、同じタグを2回言っただけなので当たる。"""
        act = _make_activity()
        ask_id = ak.add_ask("q1", tags=["domain:test", "cache"], blocks=[act])["id"]
        conn = get_connection()
        try:
            canonical = conn.execute("SELECT id FROM tags WHERE namespace = '' AND name = 'cache'").fetchone()["id"]
            conn.execute("INSERT INTO tags (namespace, name, canonical_id) VALUES ('', 'caching', ?)", (canonical,))
            conn.commit()
        finally:
            conn.close()

        result = ak.get_asks(status=None, tags=["caching", "cache"])

        assert [a["id_raw"] for a in result["asks"]] == [ask_id]
        assert result["total_count"] == 1

    def test_tags_filter_alias_and_canonical_together(self, temp_db):
        """別名と正規名を両方渡しても、同じタグとして絞り込む（0件にならない）"""
        from src.services.tag_service import update_tag

        act = _make_activity()
        ak.add_ask("q1", tags=["domain:test", "urgent"], blocks=[act])
        ak.add_ask("q2", tags=["domain:test"], blocks=[act])
        ak.add_ask("q3", tags=["domain:test", "hurry"], blocks=[act])
        assert "error" not in update_tag("hurry", canonical="urgent")

        result = ak.get_asks(status=None, tags=["hurry", "urgent"])

        assert result["total_count"] == 2
        assert sorted(a["question"] for a in result["asks"]) == ["q1", "q3"]

    def test_tags_filter_no_match_returns_empty(self, temp_db):
        act = _make_activity()
        ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        result = ak.get_asks(status=None, tags=["domain:nonexistent"])

        assert result == {"asks": [], "total_count": 0}

    def test_tags_filter_nonexistent_tag_with_include_stats_still_returns_stats(self, temp_db):
        """存在しないタグでの絞り込み（resolve_tag_idsが空を返す経路）でも
        include_stats=Trueならstatsが付与される（通常の0件応答と一貫させる）。"""
        act = _make_activity()
        ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        result = ak.get_asks(status=None, tags=["domain:nonexistent"], include_stats=True)

        assert result["asks"] == []
        assert result["total_count"] == 0
        assert result["stats"]["by_status"]["open"] == 1

    def test_tags_filter_and_combination_no_ask_matches_with_include_stats_still_returns_stats(self, temp_db):
        """個々のタグは存在するが同一askがAND全条件を満たさない経路
        （matched_ask_idsが空になる経路）でもinclude_stats=Trueならstatsが付与される。"""
        act = _make_activity()
        ak.add_ask("q1", tags=["domain:test", "alpha"], blocks=[act])
        ak.add_ask("q2", tags=["domain:test", "beta"], blocks=[act])

        result = ak.get_asks(status=None, tags=["alpha", "beta"], include_stats=True)

        assert result["asks"] == []
        assert result["total_count"] == 0
        assert result["stats"]["by_status"]["open"] == 2

    def test_empty_tags_list_rejected(self, temp_db):
        """空配列を明示指定した場合はadd_askと同じくTAGS_REQUIREDエラーになる。"""
        result = ak.get_asks(tags=[])
        assert result["error"]["code"] == "TAGS_REQUIRED"

    def test_response_hides_fingerprint_and_uses_id_raw(self, temp_db):
        act = _make_activity()
        ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        result = ak.get_asks()
        ask = result["asks"][0]
        assert "fingerprint" not in ask
        assert "id" not in ask
        assert isinstance(ask["id_raw"], int)

    def test_notify_wanted_field_reflects_notify_and_unsubscribe(self, temp_db):
        """各askのnotify_wanted（0/1）がadd_askのnotify引数・unsubscribe_askの
        解除状態を反映してget_asksの応答に含まれる。"""
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])  # notify既定True
        r2 = ak.add_ask("q2", tags=["domain:test"], blocks=[act], notify=False)
        r3 = ak.add_ask("q3", tags=["domain:test"], blocks=[act])
        ak.unsubscribe_ask(r3["id"])

        result = ak.get_asks(status=None, ids=[r1["id"], r2["id"], r3["id"]])

        by_id = {a["id_raw"]: a["notify_wanted"] for a in result["asks"]}
        assert by_id[r1["id"]] == 1
        assert by_id[r2["id"]] == 0
        assert by_id[r3["id"]] == 0

    def test_promoted_decision_id_uses_id_raw(self, temp_db):
        act = _make_activity()
        topic_id = _make_topic()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")
        promoted = ak.triage_ask(r1["id"], action="promote", decision="d", reason="r", topic_id=topic_id)

        result = ak.get_asks(status="promoted")
        ask = result["asks"][0]
        assert "promoted_decision_id" not in ask
        assert ask["promoted_decision_id_raw"] == promoted["promoted_decision_id"]

    def test_include_stats(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")
        ak.add_ask("q2", tags=["domain:test"], blocks=[act])

        result = ak.get_asks(status=None, include_stats=True)

        assert result["stats"]["by_status"]["answered"] == 1
        assert result["stats"]["by_status"]["open"] == 1
        assert result["stats"]["last_30d"] == 2

    def test_limit_over_max_is_clamped_and_actually_restricts_rows(self, temp_db, disable_embedding):
        act = _make_activity()
        total_rows = ak._MAX_LIMIT + 5
        for i in range(total_rows):
            ak.add_ask(f"question {i}", tags=["domain:test"], blocks=[act])

        result = ak.get_asks(status=None, limit=ak._MAX_LIMIT + 1)

        assert result["total_count"] == total_rows
        assert len(result["asks"]) == ak._MAX_LIMIT

    def test_offset_returns_next_page_in_last_seen_desc_id_desc_order(self, temp_db):
        act = _make_activity()
        ids = [ak.add_ask(f"question {i}", tags=["domain:test"], blocks=[act])["id"] for i in range(5)]
        # デフォルトソートは last_seen_at DESC, id DESC のため、投稿順の逆順になる
        expected_order = list(reversed(ids))

        page1 = ak.get_asks(status=None, limit=2, offset=0)
        page2 = ak.get_asks(status=None, limit=2, offset=2)
        page3 = ak.get_asks(status=None, limit=2, offset=4)

        assert [a["id_raw"] for a in page1["asks"]] == expected_order[0:2]
        assert [a["id_raw"] for a in page2["asks"]] == expected_order[2:4]
        assert [a["id_raw"] for a in page3["asks"]] == expected_order[4:5]
        assert page1["total_count"] == page2["total_count"] == page3["total_count"] == 5


class TestGetAsksWithConn:
    """get_asks_with_conn（conn共有版）の契約テスト。業務ロジック自体は
    get_asks経由でTestGetAsksが既にカバーしているため、ここでは
    「呼び出し元のconnを共有し、自前でget_connection()を呼ばない」という
    リソース契約と、get_asks経由と同じ結果を返すことのみを検証する。"""

    def test_does_not_open_its_own_connection(self, temp_db, monkeypatch):
        act = _make_activity()
        ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        def _fail_get_connection(*args, **kwargs):
            raise AssertionError("get_asks_with_conn must not open its own connection")

        monkeypatch.setattr(ak, "get_connection", _fail_get_connection)

        conn = get_connection()
        try:
            result = ak.get_asks_with_conn(conn, status=None)
        finally:
            conn.close()

        assert result["total_count"] == 1

    def test_returns_same_result_shape_as_get_asks(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        via_wrapper = ak.get_asks(status=None, ids=[r1["id"]])
        conn = get_connection()
        try:
            via_conn = ak.get_asks_with_conn(conn, status=None, ids=[r1["id"]])
        finally:
            conn.close()

        assert via_conn == via_wrapper

    def test_blocks_and_requesters_are_read_once_for_the_whole_page(self, temp_db):
        """止めている作業と要求元は、askの件数によらず1本ずつの問い合わせで引き、askごとに正しく合流する。"""
        acts = [_make_activity(f"a{i}") for i in range(3)]
        ids = [
            ak.add_ask(f"q{i}", tags=["domain:test"], blocks=[acts[i], acts[(i + 1) % 3]],
                       session_id=f"sess-{i}", notify=False)["id"]
            for i in range(3)
        ]
        statements: list[str] = []
        conn = get_connection()
        try:
            conn.set_trace_callback(statements.append)
            result = ak.get_asks_with_conn(conn, status=None, limit=100)
        finally:
            conn.close()

        by_id = {a["id_raw"]: a for a in result["asks"]}
        for i, ask_id in enumerate(ids):
            assert sorted(b["id_raw"] for b in by_id[ask_id]["blocks"]) == sorted([acts[i], acts[(i + 1) % 3]])
            assert by_id[ask_id]["requesters"] == [f"sess-{i}"]
        assert sum("FROM ask_blocks" in s for s in statements) == 1
        assert sum("FROM ask_requesters" in s for s in statements) == 1


class TestAnswerAsk:
    def test_success_transitions_to_answered(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        result = ak.answer_ask(r1["id"], "my answer")

        assert result["status"] == "answered"
        assert result["triage_pending"] is True
        assert result["blocked_activities"] == [act]

    def test_empty_answer_body_rejected(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        result = ak.answer_ask(r1["id"], "   ")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_answer_body_over_max_len_rejected(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        result = ak.answer_ask(r1["id"], "x" * (ak.ANSWER_BODY_MAX_LEN + 1))
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_reanswer_rejected_toctou_safe(self, temp_db):
        """1段クエリUPDATEのrowcountチェックで、既にanswered状態への再answerを拒否する。"""
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "first answer")

        result = ak.answer_ask(r1["id"], "second answer")

        assert result["error"]["code"] == "VALIDATION_ERROR"
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT answer_body FROM asks WHERE id = ?", (r1["id"],)
            ).fetchone()
        finally:
            conn.close()
        assert row["answer_body"] == "first answer"

    def test_answer_nonexistent_ask_rejected(self, temp_db):
        result = ak.answer_ask(999999, "answer")
        assert result["error"]["code"] == "VALIDATION_ERROR"


class TestTriageAsk:
    def test_promote_strips_decision_and_reason_before_saving(self, temp_db):
        act = _make_activity()
        topic_id = _make_topic()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")

        result = ak.triage_ask(
            r1["id"], action="promote", decision="  do X  ", reason="  because Y  ",
            topic_id=topic_id,
        )

        conn = get_connection()
        try:
            dec_row = conn.execute(
                "SELECT decision, reason FROM decisions WHERE id = ?",
                (result["promoted_decision_id"],),
            ).fetchone()
        finally:
            conn.close()
        assert dec_row["decision"] == "do X"
        assert dec_row["reason"] == "because Y"

    def test_dismiss_strips_reason_before_saving(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")

        ak.triage_ask(r1["id"], action="dismiss", dismiss_reason="  not needed  ")

        listed = ak.get_asks(status="dismissed")
        assert listed["asks"][0]["triage_reason"] == "not needed"

    def test_promote_creates_decision_and_links_it(self, temp_db):
        act = _make_activity()
        topic_id = _make_topic()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")

        result = ak.triage_ask(
            r1["id"], action="promote", decision="do X", reason="because Y",
            title="t", tags=["domain:test"], topic_id=topic_id,
        )

        assert result["status"] == "promoted"
        assert isinstance(result["promoted_decision_id"], int)

        conn = get_connection()
        try:
            dec_row = conn.execute(
                "SELECT decision, reason FROM decisions WHERE id = ?",
                (result["promoted_decision_id"],),
            ).fetchone()
            blocks_count = conn.execute(
                "SELECT COUNT(*) FROM ask_blocks WHERE ask_id = ?", (r1["id"],)
            ).fetchone()[0]
            belongs_to_count = conn.execute(
                "SELECT COUNT(*) FROM relations WHERE source_type='decision' AND source_id=? "
                "AND target_type='topic' AND target_id=? AND relation_type='belongs_to'",
                (result["promoted_decision_id"], topic_id),
            ).fetchone()[0]
        finally:
            conn.close()
        assert dec_row["decision"] == "do X"
        assert blocks_count == 1  # triage後もblockは残る
        assert belongs_to_count == 1

    def test_promote_without_topic_id_rejected(self, temp_db):
        """topic_id省略時はadd_decisions側の必須バリデーションによりVALIDATION_ERRORになる
        （孤児decision化を防ぐ回帰テスト）。"""
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")

        result = ak.triage_ask(r1["id"], action="promote", decision="do X", reason="because Y")

        assert result["error"]["code"] == "VALIDATION_ERROR"
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT status, triage FROM asks WHERE id = ?", (r1["id"],)
            ).fetchone()
        finally:
            conn.close()
        assert row["status"] == "answered"
        assert row["triage"] is None

    def test_dismiss_retains_answer_body(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")

        result = ak.triage_ask(r1["id"], action="dismiss", dismiss_reason="not needed")

        assert result["status"] == "dismissed"
        listed = ak.get_asks(status="dismissed")
        assert listed["asks"][0]["answer_body"] == "a1"
        assert listed["asks"][0]["triage_reason"] == "not needed"

    def test_invalid_action_rejected(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")

        result = ak.triage_ask(r1["id"], action="not_an_action")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_promote_missing_decision_rejected(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")

        result = ak.triage_ask(r1["id"], action="promote", reason="r")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_dismiss_missing_reason_rejected(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")

        result = ak.triage_ask(r1["id"], action="dismiss")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_triage_on_open_ask_rejected(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        result = ak.triage_ask(r1["id"], action="dismiss", dismiss_reason="x")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_double_triage_rejected_toctou_safe(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")
        ak.triage_ask(r1["id"], action="dismiss", dismiss_reason="first")

        result = ak.triage_ask(r1["id"], action="dismiss", dismiss_reason="second")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_promote_rolls_back_ask_state_on_decision_failure(self, temp_db, monkeypatch):
        """decision_service例外時、SAVEPOINTロールバックでask側は'answered'に戻る。"""
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")

        def _boom(items):
            raise RuntimeError("decision service exploded")

        monkeypatch.setattr(ak, "add_decisions", _boom)

        result = ak.triage_ask(r1["id"], action="promote", decision="d", reason="r")

        assert result["error"]["code"] == "DATABASE_ERROR"
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT status, triage FROM asks WHERE id = ?", (r1["id"],)
            ).fetchone()
            blocks_count = conn.execute(
                "SELECT COUNT(*) FROM ask_blocks WHERE ask_id = ?", (r1["id"],)
            ).fetchone()[0]
        finally:
            conn.close()
        assert row["status"] == "answered"
        assert row["triage"] is None
        assert blocks_count == 1

    def test_triage_succeeds_even_if_blocked_activity_already_completed(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")
        update_activity(act, status="completed")

        result = ak.triage_ask(r1["id"], action="dismiss", dismiss_reason="x")
        assert result["status"] == "dismissed"

    def test_meta_ask_promote_includes_next_step(self, temp_db):
        act = _make_activity()
        topic_id = _make_topic()
        r1 = ak.add_ask("q1", tags=["domain:test", "meta-ask"], blocks=[act], kind="meta")
        ak.answer_ask(r1["id"], "a1")

        result = ak.triage_ask(r1["id"], action="promote", decision="d", reason="r", topic_id=topic_id)

        assert result["status"] == "promoted"
        assert "next_step" in result
        assert "rule-placement" in result["next_step"]

    def test_ask_promote_has_no_next_step(self, temp_db):
        act = _make_activity()
        topic_id = _make_topic()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")

        result = ak.triage_ask(r1["id"], action="promote", decision="d", reason="r", topic_id=topic_id)

        assert result["status"] == "promoted"
        assert "next_step" not in result

    def test_meta_ask_dismiss_has_no_next_step(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test", "meta-ask"], blocks=[act], kind="meta")
        ak.answer_ask(r1["id"], "a1")

        result = ak.triage_ask(r1["id"], action="dismiss", dismiss_reason="not needed")

        assert result["status"] == "dismissed"
        assert "next_step" not in result


class TestWithdrawAsk:
    def test_success_transitions_to_withdrawn(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        result = ak.withdraw_ask(r1["id"], "posted by mistake")

        assert result["status"] == "withdrawn"

    def test_withdraw_removes_ask_blocks_but_keeps_requesters(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act], session_id="sess-1")

        ak.withdraw_ask(r1["id"], "posted by mistake")

        conn = get_connection()
        try:
            blocks_count = conn.execute(
                "SELECT COUNT(*) FROM ask_blocks WHERE ask_id = ?", (r1["id"],)
            ).fetchone()[0]
            requesters_count = conn.execute(
                "SELECT COUNT(*) FROM ask_requesters WHERE ask_id = ?", (r1["id"],)
            ).fetchone()[0]
        finally:
            conn.close()
        assert blocks_count == 0
        assert requesters_count == 1

    def test_withdraw_non_open_rejected(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")

        result = ak.withdraw_ask(r1["id"], "posted by mistake")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_empty_reason_rejected(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        result = ak.withdraw_ask(r1["id"], "   ")
        assert result["error"]["code"] == "VALIDATION_ERROR"


class TestGetPendingAsksWithConn:
    def test_open_ask_is_awaiting_answer(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        conn = get_connection()
        try:
            pending = ak.get_pending_asks_with_conn(conn, act)
        finally:
            conn.close()

        assert pending["awaiting_answer"][0]["id_raw"] == r1["id"]
        assert pending["awaiting_triage"] == []

    def test_answered_ask_is_awaiting_triage_with_answer_body(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "my answer")

        conn = get_connection()
        try:
            pending = ak.get_pending_asks_with_conn(conn, act)
        finally:
            conn.close()

        assert pending["awaiting_answer"] == []
        assert pending["awaiting_triage"][0]["answer_body"] == "my answer"

    def test_promoted_ask_is_not_delivered(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "a1")
        ak.triage_ask(r1["id"], action="dismiss", dismiss_reason="x")

        conn = get_connection()
        try:
            pending = ak.get_pending_asks_with_conn(conn, act)
        finally:
            conn.close()

        assert pending["awaiting_answer"] == []
        assert pending["awaiting_triage"] == []

    def test_completed_activity_does_not_deliver_pending_asks(self, temp_db):
        act = _make_activity()
        ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        update_activity(act, status="completed")

        conn = get_connection()
        try:
            pending = ak.get_pending_asks_with_conn(conn, act)
        finally:
            conn.close()

        assert pending["awaiting_answer"] == []


class TestSimilarSuggestions:
    """add_askのsimilar_precedents/similar_asksはembeddingサーバー未起動時に
    空配列を返すfail-safe設計であることを検証する（実サーバー接続はmockで代替）。"""

    def test_empty_when_embedding_server_unavailable(self, temp_db, disable_embedding):
        act = _make_activity()
        result = ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        assert result["similar_precedents"] == []
        assert result["similar_asks"] == []

    def test_similar_asks_populated_when_embedding_available(self, temp_db, monkeypatch):
        import src.services.embedding_service as emb

        def mock_encode_batch(texts, prefix):
            return [[0.001] * 384 for _ in texts]

        monkeypatch.setattr(emb, "_encode_batch", mock_encode_batch)
        monkeypatch.setattr(emb, "_server_initialized", True)
        monkeypatch.setattr(emb, "_backfill_done", True)

        act = _make_activity()
        r1 = ak.add_ask("first question", tags=["domain:test"], blocks=[act])
        assert r1["similar_asks"] == []

        r2 = ak.add_ask("second question", tags=["domain:test"], blocks=[act])
        assert any(item["id"] == r1["id"] for item in r2["similar_asks"])


    def test_embedding_failure_after_commit_still_returns_the_created_ask(self, temp_db, monkeypatch):
        """askを確定した後のembedding書き込みが失敗しても、作ったaskのidを成功として返す。

        sqlite-vecが読めずask_vecが無い環境を、表を消して再現する。エラーを返すと呼び出し側は
        何も作られていないと受け取り、取り下げも辿りもできないaskが残る。
        """
        import src.services.embedding_service as emb

        monkeypatch.setattr(emb, "_encode_batch", lambda texts, prefix: [[0.001] * 384 for _ in texts])
        monkeypatch.setattr(emb, "_server_initialized", True)
        monkeypatch.setattr(emb, "_backfill_done", True)
        conn = get_connection()
        try:
            conn.execute("DROP TABLE ask_vec")
            conn.commit()
        finally:
            conn.close()

        act = _make_activity()
        result = ak.add_ask("どっち?", tags=["domain:test"], blocks=[act], notify=False)

        assert "error" not in result, result
        assert result["similar_precedents"] == []
        assert result["similar_asks"] == []
        conn = get_connection()
        try:
            row = conn.execute("SELECT id, status FROM asks").fetchone()
            tags = [r["name"] for r in conn.execute(
                "SELECT t.name FROM ask_tags at JOIN tags t ON t.id = at.tag_id WHERE at.ask_id = ?",
                (result["id"],),
            )]
        finally:
            conn.close()
        assert (row["id"], row["status"]) == (result["id"], "open")
        assert tags == ["test"]


@pytest.fixture
def ask_notify_dir(tmp_path, monkeypatch):
    """CALM_ASK_NOTIFY_DIRをtmp_path配下に切り替える（notify_path書き込みの
    実ファイルシステム検証用）。"""
    d = tmp_path / "ask-notify"
    monkeypatch.setenv("CALM_ASK_NOTIFY_DIR", str(d))
    return d


def _notify_lines(ask_notify_dir, ask_id: int) -> list[dict]:
    path = ask_notify_dir / f"{ask_id}.notify"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


class TestNotifySubscription:
    """notify_wanted / notify_path / unsubscribe_ask の一連の振る舞いを検証する。"""

    def test_add_ask_defaults_to_notify_wanted_true(self, temp_db):
        act = _make_activity()
        result = ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT notify_wanted FROM asks WHERE id = ?", (result["id"],)
            ).fetchone()
        finally:
            conn.close()
        assert row["notify_wanted"] == 1

    def test_add_ask_notify_false_stores_notify_wanted_0(self, temp_db):
        act = _make_activity()
        result = ak.add_ask("q1", tags=["domain:test"], blocks=[act], notify=False)

        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT notify_wanted FROM asks WHERE id = ?", (result["id"],)
            ).fetchone()
        finally:
            conn.close()
        assert row["notify_wanted"] == 0

    def test_add_ask_returns_notify_path_matching_ask_id(self, temp_db):
        act = _make_activity()
        result = ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        assert result["notify_path"] == str(ask_notify.notify_path(result["id"]))

    def test_dedup_repost_does_not_restore_notify_wanted(self, temp_db):
        """初回notify=Falseで作ったopen askを、notify=Trueで再postしても
        notify_wantedは初回の値（False）のまま変わらない（choices/kindと
        同じdedup方針）。"""
        act = _make_activity()
        r1 = ak.add_ask("same question", tags=["domain:test"], blocks=[act], notify=False)
        r2 = ak.add_ask("same question", tags=["domain:test"], blocks=[act], notify=True)
        assert r2["id"] == r1["id"]
        assert r2["deduped"] is True

        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT notify_wanted FROM asks WHERE id = ?", (r1["id"],)
            ).fetchone()
        finally:
            conn.close()
        assert row["notify_wanted"] == 0

    def test_answer_ask_writes_notification_when_notify_wanted(self, temp_db, ask_notify_dir):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        ak.answer_ask(r1["id"], "the answer")

        lines = _notify_lines(ask_notify_dir, r1["id"])
        assert len(lines) == 1
        assert lines[0]["ask_id"] == r1["id"]
        assert lines[0]["status"] == "answered"

    def test_answer_ask_skips_notification_when_notify_false(self, temp_db, ask_notify_dir):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act], notify=False)

        ak.answer_ask(r1["id"], "the answer")

        assert _notify_lines(ask_notify_dir, r1["id"]) == []

    def test_triage_dismiss_writes_notification_when_notify_wanted(self, temp_db, ask_notify_dir):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "the answer")
        assert len(_notify_lines(ask_notify_dir, r1["id"])) == 1  # answer_ask分

        ak.triage_ask(r1["id"], "dismiss", dismiss_reason="not needed")

        lines = _notify_lines(ask_notify_dir, r1["id"])
        assert len(lines) == 2
        assert lines[-1]["status"] == "dismissed"

    def test_triage_promote_does_not_write_a_second_notification(self, temp_db, ask_notify_dir):
        """promoteはanswer_ask時点で既に一度通知済みのため、追加の通知は書かない。"""
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.answer_ask(r1["id"], "the answer")
        assert len(_notify_lines(ask_notify_dir, r1["id"])) == 1

        ak.triage_ask(
            r1["id"], "promote", decision="do X", reason="because", title="t1"
        )

        # answer_ask時点の1件のみ。promoteによる追加行は無い
        assert len(_notify_lines(ask_notify_dir, r1["id"])) == 1

    def test_unsubscribe_ask_sets_notify_wanted_false(self, temp_db):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        result = ak.unsubscribe_ask(r1["id"])

        assert result == {"id": r1["id"], "notify_wanted": False}
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT notify_wanted FROM asks WHERE id = ?", (r1["id"],)
            ).fetchone()
        finally:
            conn.close()
        assert row["notify_wanted"] == 0

    def test_unsubscribe_ask_with_single_requester_still_allowed(self, temp_db):
        """要求元セッションが1件のみのaskは、これまで通りunsubscribe_askが動作する。"""
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act], session_id="sess-1")

        result = ak.unsubscribe_ask(r1["id"])

        assert result == {"id": r1["id"], "notify_wanted": False}

    def test_unsubscribe_ask_with_multiple_requesters_rejected_and_state_unchanged(self, temp_db):
        """同一fingerprintのaskが複数セッションからadd_askされ要求元が2件以上に
        なっている場合、unsubscribe_askはVALIDATION_ERRORで拒否し、notify_wantedを
        変更しない（他のrequesterセッションの通知希望を巻き添えにしないため）。"""
        act = _make_activity()
        r1 = ak.add_ask("same question", tags=["domain:test"], blocks=[act], session_id="sess-1")
        ak.add_ask("same question", tags=["domain:test"], blocks=[act], session_id="sess-2")

        result = ak.unsubscribe_ask(r1["id"])

        assert result["error"]["code"] == "VALIDATION_ERROR"
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT notify_wanted FROM asks WHERE id = ?", (r1["id"],)
            ).fetchone()
        finally:
            conn.close()
        assert row["notify_wanted"] == 1

    def test_unsubscribe_then_answer_skips_notification(self, temp_db, ask_notify_dir):
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.unsubscribe_ask(r1["id"])

        ak.answer_ask(r1["id"], "the answer")

        assert _notify_lines(ask_notify_dir, r1["id"]) == []

    def test_unsubscribe_then_answer_still_visible_via_pull(self, temp_db):
        """サブスクを外しても、pull（get_asks）では通常通り見える。"""
        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])
        ak.unsubscribe_ask(r1["id"])
        ak.answer_ask(r1["id"], "the answer")

        result = ak.get_asks(status=None, ids=[r1["id"]])

        assert result["asks"][0]["answer_body"] == "the answer"

    def test_unsubscribe_nonexistent_ask_rejected(self, temp_db):
        result = ak.unsubscribe_ask(999999)
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_answer_ask_notify_write_failure_does_not_block_db_update(self, temp_db, tmp_path, monkeypatch):
        """notify_path書き込み失敗（ディスク側の実障害を模した状況）が、
        answer_ask本体のDB更新の成功をブロックしないことを確認する。

        CALM_ASK_NOTIFY_DIRが指すパスに、あらかじめ同名の通常ファイルを
        置いておくことで、write_notification内のdir_path.mkdir(...)を
        実際に失敗させる（mockではなく実ファイルシステムでの障害再現）。
        """
        blocked_path = tmp_path / "not-a-dir"
        blocked_path.write_text("this is a file, not a directory")
        monkeypatch.setenv("CALM_ASK_NOTIFY_DIR", str(blocked_path))

        act = _make_activity()
        r1 = ak.add_ask("q1", tags=["domain:test"], blocks=[act])

        result = ak.answer_ask(r1["id"], "the answer")

        assert result["status"] == "answered"
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT status FROM asks WHERE id = ?", (r1["id"],)
            ).fetchone()
        finally:
            conn.close()
        assert row["status"] == "answered"


def _set_goal(activity_id: int, handle: str, conditions: list[dict] | None = None) -> int:
    from src.services import goal_service as gs

    result = gs.set_goal(
        activity_id,
        {"new": {"handle": handle, "statement": "s", "conditions": conditions or [{"statement": "c", "actor": "claude"}]}},
    )
    return result["goal"]["goal_id_raw"]


def _conditions(goal_id: int) -> list[dict]:
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT id, statement, actor, state, bound_type, bound_id FROM goal_conditions "
            "WHERE goal_id = ? ORDER BY id",
            (goal_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


class TestAddAskLinksGoalHumanCondition:
    """askは答え待ちの正本であるgoalの人の条件に結ばれる。"""

    def test_adds_human_condition_bound_to_the_ask(self, temp_db):
        act = _make_activity()
        goal_id = _set_goal(act, "ask-link")

        result = ak.add_ask("キャッシュはLRUでよい？", tags=["domain:test"], blocks=[act], notify=False)

        added = [c for c in _conditions(goal_id) if c["bound_type"] == "ask"]
        assert added == [
            {
                "id": added[0]["id"],
                "statement": "キャッシュはLRUでよい？",
                "actor": "human",
                "state": "open",
                "bound_type": "ask",
                "bound_id": result["id"],
            }
        ]
        assert result["goal_conditions"] == [
            {"condition_id_raw": added[0]["id"], "goal_handle": "ask-link", "created": True}
        ]
        assert "goal_unlinked" not in result

    def test_get_asks_returns_bound_conditions(self, temp_db):
        act = _make_activity()
        _set_goal(act, "ask-get")
        result = ak.add_ask("ログの保持は30日でよい？", tags=["domain:test"], blocks=[act], notify=False)

        got = ak.get_asks(ids=[result["id"]], status=None)["asks"][0]

        assert got["goal_conditions"] == [
            {
                "condition_id_raw": result["goal_conditions"][0]["condition_id_raw"],
                "goal_handle": "ask-get",
                "state": "open",
            }
        ]

    def test_repost_does_not_add_a_second_condition(self, temp_db):
        act = _make_activity()
        goal_id = _set_goal(act, "ask-repost")
        ak.add_ask("同じ問い", tags=["domain:test"], blocks=[act], notify=False)

        again = ak.add_ask("同じ問い", tags=["domain:test"], blocks=[act], notify=False)

        assert again["deduped"] is True
        assert [c["created"] for c in again["goal_conditions"]] == [False]
        assert len([c for c in _conditions(goal_id) if c["bound_type"] == "ask"]) == 1

    def test_condition_ids_bind_existing_condition_without_adding(self, temp_db):
        act = _make_activity()
        goal_id = _set_goal(act, "ask-existing", [{"statement": "ユーザーが方針を決める", "actor": "human"}])
        (existing,) = _conditions(goal_id)

        result = ak.add_ask(
            "方針はAとBのどちら？", tags=["domain:test"], blocks=[act], notify=False,
            condition_ids=[existing["id"]],
        )

        assert _conditions(goal_id) == [{**existing, "bound_type": "ask", "bound_id": result["id"]}]
        assert result["goal_conditions"] == [
            {"condition_id_raw": existing["id"], "goal_handle": "ask-existing", "created": False}
        ]

    def test_condition_ids_with_claude_condition_rejects_and_creates_no_ask(self, temp_db):
        act = _make_activity()
        goal_id = _set_goal(act, "ask-bad-cond")
        (claude_cond,) = _conditions(goal_id)

        result = ak.add_ask(
            "問い", tags=["domain:test"], blocks=[act], notify=False, condition_ids=[claude_cond["id"]]
        )

        assert result["error"]["code"] == "VALIDATION_ERROR"
        conn = get_connection()
        try:
            assert conn.execute("SELECT COUNT(*) FROM asks").fetchone()[0] == 0
        finally:
            conn.close()

    def test_meta_ask_adds_no_condition(self, temp_db):
        act = _make_activity()
        goal_id = _set_goal(act, "ask-meta")

        result = ak.add_ask("この方針をruleに格上げしてよい？", tags=["domain:test"], blocks=[act], kind="meta", notify=False)

        assert result["goal_conditions"] == []
        assert [c for c in _conditions(goal_id) if c["bound_type"] == "ask"] == []

    def test_activity_under_judged_goal_is_reported_unlinked(self, temp_db):
        from src.services import goal_service as gs

        act = _make_activity()
        goal_id = _set_goal(act, "ask-judged")
        gs.judge_goal(goal_id, "failed", note="やめた")
        update_activity(act, status="in_progress")

        result = ak.add_ask("判定後の問い", tags=["domain:test"], blocks=[act], notify=False)

        assert result["goal_conditions"] == []
        assert result["goal_unlinked"] == [act]

    def test_activity_without_goal_is_reported_unlinked(self, temp_db):
        act = _make_activity()

        result = ak.add_ask("問い", tags=["domain:test"], blocks=[act], notify=False)

        assert result["goal_conditions"] == []
        assert result["goal_unlinked"] == [act]


def _condition_row(cond_id: int) -> dict:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT state, bound_type, bound_id, checked_by FROM goal_conditions WHERE id = ?", (cond_id,)
        ).fetchone()
        return dict(row)
    finally:
        conn.close()


def _auto_condition(goal_id: int) -> int:
    (cond,) = [c for c in _conditions(goal_id) if c["bound_type"] == "ask"]
    return cond["id"]


class TestClosingAskClosesBoundConditions:
    """askを閉じるどの経路でも、そのaskに結んだgoalの人の条件が開いたまま残らない。"""

    def _ask_on_goal(self, handle: str, question: str = "AとBどっち？") -> tuple[int, int, int]:
        act = _make_activity()
        goal_id = _set_goal(act, handle)
        ask_id = ak.add_ask(question, tags=["domain:test"], blocks=[act], notify=False)["id"]
        return act, goal_id, ask_id

    def test_triage_promote_satisfies_condition_and_binds_the_decision(self, temp_db):
        _, goal_id, ask_id = self._ask_on_goal("close-promote")
        cond_id = _auto_condition(goal_id)
        ak.answer_ask(ask_id, "Aで")

        result = ak.triage_ask(ask_id, "promote", decision="Aで行く", reason="回答", topic_id=_make_topic())

        assert _condition_row(cond_id) == {
            "state": "satisfied", "bound_type": "decision",
            "bound_id": result["promoted_decision_id"], "checked_by": "claude",
        }
        assert result["goal_conditions_closed"] == [
            {"condition_id_raw": cond_id, "goal_handle": "close-promote", "state": "satisfied"}
        ]

    def test_triage_dismiss_satisfies_condition(self, temp_db):
        _, goal_id, ask_id = self._ask_on_goal("close-dismiss")
        cond_id = _auto_condition(goal_id)
        ak.answer_ask(ask_id, "どちらでもよい")

        ak.triage_ask(ask_id, "dismiss", dismiss_reason="決定にするほどではない")

        row = _condition_row(cond_id)
        assert (row["state"], row["bound_type"], row["bound_id"]) == ("satisfied", "ask", ask_id)

    def test_withdraw_waives_condition_added_by_add_ask(self, temp_db):
        _, goal_id, ask_id = self._ask_on_goal("close-withdraw")
        cond_id = _auto_condition(goal_id)

        ak.withdraw_ask(ask_id, "記録に答えがあった")

        assert _condition_row(cond_id)["state"] == "waived"

    def test_withdraw_keeps_existing_condition_open_and_unbinds_it(self, temp_db):
        act = _make_activity()
        goal_id = _set_goal(act, "close-existing", [{"statement": "ユーザーが方針を決める", "actor": "human"}])
        (existing,) = _conditions(goal_id)
        ask_id = ak.add_ask(
            "方針はAとBのどちら？", tags=["domain:test"], blocks=[act], notify=False,
            condition_ids=[existing["id"]],
        )["id"]

        ak.withdraw_ask(ask_id, "聞き方を変える")

        row = _condition_row(existing["id"])
        assert (row["state"], row["bound_type"], row["bound_id"], row["checked_by"]) == ("open", None, None, "claude")
        conn = get_connection()
        try:
            note = conn.execute("SELECT note FROM goal_conditions WHERE id = ?", (existing["id"],)).fetchone()["note"]
        finally:
            conn.close()
        # 誰がなぜ束縛を外したかが残る
        assert note.startswith("askの取り下げで束縛を外した")
        assert "聞き方を変える" in note

    def test_resolves_closes_the_other_goals_condition_bound_to_the_same_ask(self, temp_db):
        from src.services.decision_service import add_decisions

        act1, act2 = _make_activity("a1"), _make_activity("a2")
        goal1, goal2 = _set_goal(act1, "close-g1"), _set_goal(act2, "close-g2")
        ak.add_ask("両方を止める問い", tags=["domain:test"], blocks=[act1, act2], notify=False)
        cond1, cond2 = _auto_condition(goal1), _auto_condition(goal2)

        result = add_decisions(
            [{"topic_id": _make_topic(), "decision": "Aで行く", "reason": "合意", "resolves": [cond1]}]
        )

        assert result["errors"] == []
        decision_id = result["created"][0]["decision_id"]
        for cond_id in (cond1, cond2):
            row = _condition_row(cond_id)
            assert (row["state"], row["bound_type"], row["bound_id"]) == ("satisfied", "decision", decision_id)

    def test_resolves_accepts_both_goals_conditions_of_one_ask_in_one_item(self, temp_db):
        from src.services.decision_service import add_decisions

        act1, act2 = _make_activity("b1"), _make_activity("b2")
        goal1, goal2 = _set_goal(act1, "both-g1"), _set_goal(act2, "both-g2")
        ask_id = ak.add_ask("両方を止める問い", tags=["domain:test"], blocks=[act1, act2], notify=False)["id"]
        cond1, cond2 = _auto_condition(goal1), _auto_condition(goal2)

        result = add_decisions(
            [{"topic_id": _make_topic(), "decision": "Aで行く", "reason": "合意", "resolves": [cond1, cond2]}]
        )

        assert result["errors"] == []
        decision_id = result["created"][0]["decision_id"]
        for cond_id in (cond1, cond2):
            row = _condition_row(cond_id)
            assert (row["state"], row["bound_type"], row["bound_id"]) == ("satisfied", "decision", decision_id)
        conn = get_connection()
        try:
            status = conn.execute("SELECT status FROM asks WHERE id = ?", (ask_id,)).fetchone()["status"]
        finally:
            conn.close()
        assert status == "promoted"

    def test_resolves_in_a_later_item_reports_condition_closed_with_the_ask(self, temp_db):
        from src.services.decision_service import add_decisions

        act1, act2 = _make_activity("c1"), _make_activity("c2")
        goal1, goal2 = _set_goal(act1, "split-g1"), _set_goal(act2, "split-g2")
        ak.add_ask("両方を止める問い", tags=["domain:test"], blocks=[act1, act2], notify=False)
        cond1, cond2 = _auto_condition(goal1), _auto_condition(goal2)
        topic_id = _make_topic()

        result = add_decisions([
            {"topic_id": topic_id, "decision": "Aで行く", "reason": "合意", "resolves": [cond1]},
            {"topic_id": topic_id, "decision": "Bも直す", "reason": "合意", "resolves": [cond2]},
        ])

        assert result["errors"] == []
        assert len(result["created"]) == 2
        first_decision = result["created"][0]["decision_id"]
        row = _condition_row(cond2)
        assert (row["state"], row["bound_type"], row["bound_id"]) == ("satisfied", "decision", first_decision)

    def test_resolves_still_rejects_condition_closed_by_hand(self, temp_db):
        from src.services.decision_service import add_decisions
        from src.services.goal_service import update_goal

        _, goal_id, _ = self._ask_on_goal("hand-closed")
        cond_id = _auto_condition(goal_id)
        update_goal(goal_id, changes=[{"op": "set", "id": cond_id, "state": "waived", "note": "不要になった"}])

        result = add_decisions(
            [{"topic_id": _make_topic(), "decision": "Aで行く", "reason": "合意", "resolves": [cond_id]}]
        )

        assert result["created"] == []
        assert "waived, not open" in result["errors"][0]["error"]["message"]

    def test_closed_ask_no_longer_counts_as_human_waiting(self, temp_db):
        from src.services.overview_service import get_overview

        _, _, ask_id = self._ask_on_goal("close-overview")
        ak.withdraw_ask(ask_id, "不要になった")

        waiting = get_overview()["awaiting_human"]["goal_human_waiting"]
        assert waiting["total_count"] == 0
