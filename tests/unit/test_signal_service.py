"""signal_service の単体テスト

signal_events テーブルへの record/dedup/get/update と、捕捉専用の
capture_signal_safe が例外を外に漏らさないことを検証する。
"""
import sqlite3

import pytest

from src.db import get_connection
from src.services import signal_service as ss


def test_record_signal_creates_row(temp_db):
    result = ss.record_signal("machine_error", "boom", source="tool:foo", detail="tb")
    assert result["deduped"] is False
    assert result["occurrence_count"] == 1

    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM signal_events WHERE id = ?", (result["id"],)
        ).fetchone()
    finally:
        conn.close()
    assert row["kind"] == "machine_error"
    assert row["source"] == "tool:foo"
    assert row["summary"] == "boom"
    assert row["status"] == "new"
    assert row["occurrence_count"] == 1


def test_record_signal_rejects_unknown_kind(temp_db):
    with pytest.raises(ValueError):
        ss.record_signal("not_a_real_kind", "boom")


def test_record_signal_rejects_empty_summary(temp_db):
    with pytest.raises(ValueError):
        ss.record_signal("friction", "   ")


def test_record_signal_rejects_unserializable_refs(temp_db):
    class Unserializable:
        pass

    with pytest.raises(ValueError):
        ss.record_signal(
            "contradiction", "x", refs=[{"type": "decision", "id": Unserializable()}]
        )


def test_record_signal_dedups_same_fingerprint(temp_db):
    r1 = ss.record_signal("machine_error", "Something broke", source="tool:foo")
    r2 = ss.record_signal("machine_error", "  something   BROKE  ", source="tool:foo", detail="second")

    assert r2["id"] == r1["id"]
    assert r2["deduped"] is True
    assert r2["occurrence_count"] == 2

    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM signal_events").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    assert rows[0]["occurrence_count"] == 2
    assert rows[0]["detail"] == "second"


def test_record_signal_dedup_updates_refs_context_session_id(temp_db):
    """dedup 時に refs / context / session_id が最新 occurrence の値で上書きされる。"""
    r1 = ss.record_signal(
        "contradiction",
        "X contradicts Y",
        source="agent",
        refs=[{"type": "decision", "id": 1}, {"type": "decision", "id": 2}],
        context={"resolution": "old_correct"},
        session_id="sess-1",
    )
    r2 = ss.record_signal(
        "contradiction",
        "X contradicts Y",
        source="agent",
        refs=[{"type": "decision", "id": 1}, {"type": "decision", "id": 3}],
        context={"resolution": "new_correct"},
        session_id="sess-2",
    )

    assert r2["id"] == r1["id"]
    assert r2["deduped"] is True

    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM signal_events WHERE id = ?", (r1["id"],)
        ).fetchone()
    finally:
        conn.close()
    signal = ss._signal_row_to_dict(row)
    assert signal["refs"] == [{"type": "decision", "id": 1}, {"type": "decision", "id": 3}]
    assert signal["context"] == {"resolution": "new_correct"}
    assert signal["session_id"] == "sess-2"


def test_record_signal_does_not_dedup_after_triage(temp_db):
    r1 = ss.record_signal("machine_error", "Something broke", source="tool:foo")
    ss.update_signal(r1["id"], "triaged")

    r2 = ss.record_signal("machine_error", "Something broke", source="tool:foo")

    assert r2["id"] != r1["id"]
    assert r2["deduped"] is False
    assert r2["occurrence_count"] == 1

    conn = get_connection()
    try:
        total = conn.execute("SELECT COUNT(*) FROM signal_events").fetchone()[0]
    finally:
        conn.close()
    assert total == 2


def test_record_signal_different_kind_or_source_not_deduped(temp_db):
    r1 = ss.record_signal("machine_error", "same text", source="tool:foo")
    r2 = ss.record_signal("friction", "same text", source="tool:foo")
    r3 = ss.record_signal("machine_error", "same text", source="tool:bar")

    assert len({r1["id"], r2["id"], r3["id"]}) == 3


class TestCustomKind:
    """custom:<名前> 形式のkindの検証とdedupの挙動。"""

    def test_records_custom_kind_as_is(self, temp_db):
        result = ss.record_signal("custom:rule_conflict", "外部ルール衝突")

        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT * FROM signal_events WHERE id = ?", (result["id"],)
            ).fetchone()
        finally:
            conn.close()
        assert row["kind"] == "custom:rule_conflict"

    @pytest.mark.parametrize(
        "kind",
        [
            "custom:",  # 名前が空
            "custom:Rule Conflict",  # 大文字・空白
            "custom:" + "a" * 41,  # 41字
            "custom:-x",  # 先頭がハイフン
        ],
    )
    def test_rejects_malformed_custom_kind(self, temp_db, kind):
        with pytest.raises(ValueError):
            ss.record_signal(kind, "boom")

    def test_rejects_unprefixed_unknown_word(self, temp_db):
        """custom: プレフィックスの無い未知語は拒否される。"""
        with pytest.raises(ValueError):
            ss.record_signal("rule_conflict", "boom")

    def test_rejects_misspelled_reserved_kind(self, temp_db):
        """予約語の綴り違いは custom: が無ければ拒否される(検証が緩んでいないこと)。"""
        with pytest.raises(ValueError):
            ss.record_signal("precedent-miss", "boom")

    def test_different_custom_names_are_not_deduped(self, temp_db):
        r1 = ss.record_signal("custom:a", "same text", source="tool:foo")
        r2 = ss.record_signal("custom:b", "same text", source="tool:foo")

        assert r1["id"] != r2["id"]

    def test_same_custom_name_dedups(self, temp_db):
        r1 = ss.record_signal("custom:a", "same text", source="tool:foo")
        r2 = ss.record_signal("custom:a", "same text", source="tool:foo")

        assert r2["id"] == r1["id"]
        assert r2["occurrence_count"] == 2

    def test_include_stats_lists_custom_kind_individually(self, temp_db):
        """get_signals の案内どおり、custom の個別名は include_stats の集計で見える。"""
        ss.record_signal("custom:rule_conflict", "外部ルール衝突")
        ss.record_signal("custom:other_thing", "別のカスタム観測")

        result = ss.get_signals(status=None, include_stats=True)

        assert result["stats"]["by_kind_status"]["custom:rule_conflict"]["new"] == 1
        assert result["stats"]["by_kind_status"]["custom:other_thing"]["new"] == 1


def test_capture_signal_safe_never_raises_on_invalid_kind(temp_db):
    ss.capture_signal_safe("not_a_real_kind", "boom")  # 例外を投げないことのみ検証

    conn = get_connection()
    try:
        total = conn.execute("SELECT COUNT(*) FROM signal_events").fetchone()[0]
    finally:
        conn.close()
    assert total == 0


def test_capture_signal_safe_writes_valid_signal(temp_db):
    ss.capture_signal_safe("machine_error", "boom", source="hook:session_start")

    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM signal_events").fetchone()
    finally:
        conn.close()
    assert row["kind"] == "machine_error"
    assert row["source"] == "hook:session_start"


def test_capture_signal_safe_survives_db_failure(temp_db, monkeypatch):
    def _boom(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(ss, "record_signal", _boom)
    ss.capture_signal_safe("machine_error", "boom")  # 例外を投げないことのみ検証


class TestGetSignals:
    def test_default_filters_to_new_status(self, temp_db):
        r1 = ss.record_signal("machine_error", "a", source="s1")
        ss.update_signal(r1["id"], "dismissed")
        ss.record_signal("friction", "b", source="s2")

        result = ss.get_signals()

        assert result["total_count"] == 1
        assert result["signals"][0]["kind"] == "friction"

    def test_status_none_returns_all(self, temp_db):
        r1 = ss.record_signal("machine_error", "a", source="s1")
        ss.update_signal(r1["id"], "dismissed")
        ss.record_signal("friction", "b", source="s2")

        result = ss.get_signals(status=None)

        assert result["total_count"] == 2

    def test_kind_filter(self, temp_db):
        ss.record_signal("machine_error", "a", source="s1")
        ss.record_signal("friction", "b", source="s2")

        result = ss.get_signals(status=None, kind="friction")

        assert result["total_count"] == 1
        assert result["signals"][0]["kind"] == "friction"

    def test_status_and_kind_filter_combined(self, temp_db):
        r1 = ss.record_signal("machine_error", "a", source="s1")
        ss.update_signal(r1["id"], "dismissed")  # machine_error / dismissed
        ss.record_signal("machine_error", "b", source="s2")  # machine_error / new
        ss.record_signal("friction", "c", source="s3")  # friction / new

        result = ss.get_signals(status="new", kind="machine_error")

        assert result["total_count"] == 1
        assert result["signals"][0]["summary"] == "b"
        assert result["signals"][0]["kind"] == "machine_error"
        assert result["signals"][0]["status"] == "new"

    @pytest.mark.parametrize("value", ["null", "NULL", "Null"])
    def test_status_string_null_treated_as_none(self, temp_db, value):
        r1 = ss.record_signal("machine_error", "a", source="s1")
        ss.update_signal(r1["id"], "dismissed")
        ss.record_signal("friction", "b", source="s2")

        result = ss.get_signals(status=value)

        assert result["total_count"] == 2

    @pytest.mark.parametrize("value", ["null", "NULL", "Null"])
    def test_kind_string_null_treated_as_none(self, temp_db, value):
        ss.record_signal("machine_error", "a", source="s1")
        ss.record_signal("friction", "b", source="s2")

        result = ss.get_signals(status=None, kind=value)

        assert result["total_count"] == 2

    def test_near_miss_status_string_returns_validation_error(self, temp_db):
        result = ss.get_signals(status="nul")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_invalid_status_returns_validation_error(self, temp_db):
        result = ss.get_signals(status="not_a_status")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_invalid_kind_returns_validation_error(self, temp_db):
        result = ss.get_signals(kind="not_a_kind")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_custom_kind_filter_returns_only_that_kind(self, temp_db):
        ss.record_signal("custom:rule_conflict", "a", source="s1")
        ss.record_signal("machine_error", "b", source="s2")

        result = ss.get_signals(status=None, kind="custom:rule_conflict")

        assert result["total_count"] == 1
        assert result["signals"][0]["kind"] == "custom:rule_conflict"

    def test_malformed_custom_kind_filter_returns_validation_error(self, temp_db):
        result = ss.get_signals(kind="custom:Bad")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_refs_and_context_are_deserialized(self, temp_db):
        ss.record_signal(
            "contradiction",
            "x vs y",
            refs=[{"type": "decision", "id": 1}],
            context={"resolution": "new_correct"},
        )

        result = ss.get_signals(status=None)

        signal = result["signals"][0]
        # refs内の各要素もid_rawへ退避される（他エンティティへの内部ID参照のため）
        assert signal["refs"] == [{"type": "decision", "id_raw": 1}]
        # context.resolutionは参照形状({"type":..,"id":..})ではないためそのまま
        assert signal["context"] == {"resolution": "new_correct"}

    def test_context_nested_refs_are_converted_to_id_raw(self, temp_db):
        """precedent_miss/precedent_misappliedのmissed_ids/cited_id等、contextに
        ネストした{"type":..,"id":..}形状の参照もid_raw化される。"""
        ss.record_signal(
            "precedent_miss",
            "missed decision 9",
            source="agent",
            context={"missed_ids": [{"type": "decision", "id": 9}]},
        )
        ss.record_signal(
            "precedent_misapplied",
            "decision 1 out of scope",
            source="agent",
            context={"cited_id": {"type": "decision", "id": 1}},
        )

        result = ss.get_signals(status=None)

        by_kind = {s["kind"]: s for s in result["signals"]}
        assert by_kind["precedent_miss"]["context"] == {
            "missed_ids": [{"type": "decision", "id_raw": 9}]
        }
        assert by_kind["precedent_misapplied"]["context"] == {
            "cited_id": {"type": "decision", "id_raw": 1}
        }

    def test_response_hides_raw_session_id_and_fingerprint(self, temp_db):
        """session_id/fingerprintは記録側の内部専用フィールドで、レスポンスに現れない。"""
        ss.record_signal("machine_error", "boom", source="tool:foo", session_id="sess-1")

        result = ss.get_signals(status=None)

        signal = result["signals"][0]
        assert "session_id" not in signal
        assert "fingerprint" not in signal

    def test_response_uses_id_raw_not_bare_id(self, temp_db):
        """idは他のget系ツールと同じreadable_id変換でid_rawに退避され、idキーは残らない。"""
        r1 = ss.record_signal("machine_error", "boom", source="tool:foo")

        result = ss.get_signals(status=None)

        signal = result["signals"][0]
        assert "id" not in signal
        assert signal["id_raw"] == r1["id"]

    def test_include_stats_cross_tabulates_kind_and_status(self, temp_db):
        r1 = ss.record_signal("machine_error", "a", source="s1")
        ss.update_signal(r1["id"], "promoted", promoted_type=None, promoted_id=None)
        ss.record_signal("friction", "b", source="s2")
        ss.record_signal("friction", "c", source="s3")

        result = ss.get_signals(status=None, include_stats=True)

        assert result["stats"]["by_kind_status"]["friction"]["new"] == 2
        assert result["stats"]["by_kind_status"]["machine_error"]["promoted"] == 1
        assert result["stats"]["last_30d"]["friction"] == 2

    def test_limit_is_clamped_to_max(self, temp_db):
        for i in range(3):
            ss.record_signal("friction", f"item {i}", source=f"s{i}")

        result = ss.get_signals(status=None, limit=99999)

        assert result["total_count"] == 3
        assert len(result["signals"]) == 3

    def test_ids_filter_restricts_to_given_ids(self, temp_db):
        r1 = ss.record_signal("friction", "a", source="s1")
        r2 = ss.record_signal("friction", "b", source="s2")
        ss.record_signal("friction", "c", source="s3")

        result = ss.get_signals(status=None, ids=[r1["id"], r2["id"]])

        assert result["total_count"] == 2
        assert {s["id_raw"] for s in result["signals"]} == {r1["id"], r2["id"]}

    def test_empty_ids_list_is_treated_as_no_filter(self, temp_db):
        for i in range(3):
            ss.record_signal("friction", f"item {i}", source=f"s{i}")

        result = ss.get_signals(status=None, ids=[])

        assert result["total_count"] == 3

    def test_detail_over_budget_is_truncated_with_marker(self, temp_db):
        long_detail = "x" * (ss.DETAIL_MAX_CHARS + 50)
        r1 = ss.record_signal("friction", "a", source="s1", detail=long_detail)

        result = ss.get_signals(status=None)

        signal = result["signals"][0]
        assert len(signal["detail"]) == ss.DETAIL_MAX_CHARS
        assert signal["detail_truncated"] is True
        assert result["next"] == [
            {"tool": "get_signals", "args": {"ids": [r1["id"]], "status": None, "limit": 1}}
        ]

    def test_detail_within_budget_is_not_truncated(self, temp_db):
        ss.record_signal("friction", "a", source="s1", detail="short")

        result = ss.get_signals(status=None)

        signal = result["signals"][0]
        assert signal["detail"] == "short"
        assert "detail_truncated" not in signal
        assert "next" not in result

    def test_next_args_fetch_every_truncated_row(self, temp_db):
        """切り詰め行数が既定limit(20)を超えても、nextの指示どおりに呼べば全件が返る。"""
        long_detail = "x" * (ss.DETAIL_MAX_CHARS + 50)
        ids = [
            ss.record_signal("friction", f"item {i}", source=f"s{i}", detail=long_detail)["id"]
            for i in range(25)
        ]

        listing = ss.get_signals(status=None, limit=100)
        followup = ss.get_signals(**listing["next"][0]["args"])

        assert {s["id_raw"] for s in followup["signals"]} == set(ids)
        assert followup["total_count"] == 25

    def test_ids_over_max_limit_is_rejected(self, temp_db):
        result = ss.get_signals(status=None, ids=list(range(1, ss._MAX_LIMIT + 2)))

        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_ids_lookup_skips_truncation(self, temp_db):
        """idsで明示的に絞った取得は、listingと違いdetailを切り詰めない。"""
        long_detail = "x" * (ss.DETAIL_MAX_CHARS + 50)
        r1 = ss.record_signal("friction", "a", source="s1", detail=long_detail)

        result = ss.get_signals(status=None, ids=[r1["id"]])

        signal = result["signals"][0]
        assert signal["detail"] == long_detail
        assert "detail_truncated" not in signal
        assert "next" not in result

    def test_empty_table_does_not_error(self, temp_db):
        result = ss.get_signals(status=None)
        assert result == {"signals": [], "total_count": 0}


class TestUpdateSignal:
    def test_status_transition_without_promotion(self, temp_db):
        r1 = ss.record_signal("friction", "a")

        result = ss.update_signal(r1["id"], "triaged")

        assert result["signal"]["status"] == "triaged"
        assert result["signal"]["promoted_type"] is None

    def test_response_hides_raw_session_id_fingerprint_and_bare_id(self, temp_db):
        """get_signalsと同様、内部識別子はレスポンスに現れずidはid_rawで返る。"""
        r1 = ss.record_signal("friction", "a", session_id="sess-1")

        result = ss.update_signal(r1["id"], "triaged")

        signal = result["signal"]
        assert "session_id" not in signal
        assert "fingerprint" not in signal
        assert "id" not in signal
        assert signal["id_raw"] == r1["id"]

    def test_promote_links_existing_entity(self, temp_db):
        from src.services.topic_service import add_topic

        topic = add_topic(title="t", description="d", tags=["domain:test"])
        r1 = ss.record_signal("precedent_miss", "missed something")

        result = ss.update_signal(
            r1["id"], "promoted", promoted_type="topic", promoted_id=topic["topic_id"]
        )

        assert result["signal"]["status"] == "promoted"
        assert result["signal"]["promoted_type"] == "topic"
        # promoted_idも他エンティティへの内部ID参照のためid_rawへ退避される
        assert "promoted_id" not in result["signal"]
        assert result["signal"]["promoted_id_raw"] == topic["topic_id"]

    def test_promote_rejects_nonexistent_entity(self, temp_db):
        r1 = ss.record_signal("precedent_miss", "missed something")

        result = ss.update_signal(
            r1["id"], "promoted", promoted_type="topic", promoted_id=999999
        )

        assert result["error"]["code"] == "NOT_FOUND"

    def test_partial_promoted_args_rejected(self, temp_db):
        r1 = ss.record_signal("friction", "a")

        result = ss.update_signal(r1["id"], "triaged", promoted_type="topic")

        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_invalid_promoted_type_rejected(self, temp_db):
        r1 = ss.record_signal("friction", "a")

        result = ss.update_signal(
            r1["id"], "triaged", promoted_type="tag", promoted_id=1
        )

        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_invalid_status_rejected(self, temp_db):
        r1 = ss.record_signal("friction", "a")

        result = ss.update_signal(r1["id"], "not_a_status")

        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_nonexistent_signal_returns_not_found(self, temp_db):
        result = ss.update_signal(999999, "triaged")
        assert result["error"]["code"] == "NOT_FOUND"

    def test_reopen_conflicts_with_newer_open_row_of_same_fingerprint(self, temp_db):
        """dismissed後に同じ現象が再発して新しいnew行ができていると、古い行をnewへ戻せない

        同じ内容の未トリアージ行は1つに限るため、衝突は入力の問題としてCONFLICTで返し、
        どちらの行も変えない（DB障害を示すDATABASE_ERRORで返さない）。
        """
        first = ss.record_signal("friction", "boom", source="tool:x")
        ss.update_signal(first["id"], "dismissed")
        second = ss.record_signal("friction", "boom", source="tool:x")
        assert second["id"] != first["id"]

        result = ss.update_signal(first["id"], "new")

        assert result["error"]["code"] == "CONFLICT"
        assert f"id={second['id']}" in result["error"]["message"]
        conn = get_connection()
        try:
            statuses = dict(conn.execute(
                "SELECT id, status FROM signal_events WHERE id IN (?, ?)",
                (first["id"], second["id"]),
            ).fetchall())
        finally:
            conn.close()
        assert statuses == {first["id"]: "dismissed", second["id"]: "new"}

    def test_reopen_without_open_duplicate_succeeds(self, temp_db):
        """同じ内容の未トリアージ行が無ければ、dismissedの行をnewへ戻せる"""
        first = ss.record_signal("friction", "boom", source="tool:x")
        ss.update_signal(first["id"], "dismissed")

        result = ss.update_signal(first["id"], "new")

        assert result["signal"]["status"] == "new"

    def _set_last_seen_at(self, signal_id, value):
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE signal_events SET last_seen_at = ? WHERE id = ?",
                (value, signal_id),
            )
            conn.commit()
        finally:
            conn.close()

    def _read_last_seen_at(self, signal_id):
        conn = get_connection()
        try:
            return conn.execute(
                "SELECT last_seen_at FROM signal_events WHERE id = ?", (signal_id,)
            ).fetchone()[0]
        finally:
            conn.close()

    def test_status_transition_does_not_touch_last_seen_at(self, temp_db):
        r1 = ss.record_signal("friction", "a")
        self._set_last_seen_at(r1["id"], "2020-01-01 00:00:00")

        ss.update_signal(r1["id"], "dismissed")

        assert self._read_last_seen_at(r1["id"]) == "2020-01-01 00:00:00"

    def test_promote_does_not_touch_last_seen_at(self, temp_db):
        from src.services.topic_service import add_topic

        topic = add_topic(title="t", description="d", tags=["domain:test"])
        r1 = ss.record_signal("precedent_miss", "missed something")
        self._set_last_seen_at(r1["id"], "2020-01-01 00:00:00")

        ss.update_signal(
            r1["id"], "promoted", promoted_type="topic", promoted_id=topic["topic_id"]
        )

        assert self._read_last_seen_at(r1["id"]) == "2020-01-01 00:00:00"

    def test_preserves_existing_promotion_when_omitted(self, temp_db):
        from src.services.topic_service import add_topic

        topic = add_topic(title="t", description="d", tags=["domain:test"])
        r1 = ss.record_signal("precedent_miss", "missed something")
        ss.update_signal(r1["id"], "promoted", promoted_type="topic", promoted_id=topic["topic_id"])

        result = ss.update_signal(r1["id"], "dismissed")

        assert result["signal"]["status"] == "dismissed"
        assert result["signal"]["promoted_type"] == "topic"
        assert result["signal"]["promoted_id_raw"] == topic["topic_id"]
