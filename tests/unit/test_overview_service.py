"""overview_service の単体テスト。

5節（working / stalled / recently_done / awaiting_human / backlog）の分類境界、
COALESCE/MAX()の落とし穴回帰検出、副作用ゼロ、
引数バリデーション、limitの丸めと切り詰めを検証する。
"""
from datetime import UTC, datetime, timedelta

import pytest

from src.config import HEARTBEAT_TIMEOUT_MINUTES, SNOOZE_DURATION_DAYS
from src.db import get_connection
from src.services import ask_service
from src.services import overview_service as ov
from src.services.activity_service import add_activity, update_activity
from src.services.tag_service import update_tag


@pytest.fixture(autouse=True)
def _disable_embedding(monkeypatch):
    """embeddingサーバーを無効化する(test_active_context.pyと同じパターン)。"""
    import src.services.embedding_service as emb
    monkeypatch.setattr(emb, "_server_initialized", False)
    monkeypatch.setattr(emb, "_backfill_done", True)
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: False)


def _make_activity(
    title: str = "a",
    status: str = "pending",
    tags: list[str] | None = None,
) -> int:
    activity_id = add_activity(
        title=title, description="d", tags=tags or ["domain:test"],
        check_in=False,
    )["activity_id"]
    if status != "pending":
        update_activity(activity_id, status=status)
    return activity_id


def _utc_str(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _minutes_ago(minutes: int) -> str:
    return _utc_str(datetime.now(UTC) - timedelta(minutes=minutes))


def _hours_ago(hours: int) -> str:
    return _utc_str(datetime.now(UTC) - timedelta(hours=hours))


def _days_ago(days: int) -> str:
    return _utc_str(datetime.now(UTC) - timedelta(days=days))


def _set_updated_at(activity_id: int, value: str) -> None:
    conn = get_connection()
    try:
        conn.execute("UPDATE activities SET updated_at = ? WHERE id = ?", (value, activity_id))
        conn.commit()
    finally:
        conn.close()


def _set_heartbeat(activity_id: int, value: str) -> None:
    conn = get_connection()
    try:
        conn.execute("UPDATE activities SET last_heartbeat_at = ? WHERE id = ?", (value, activity_id))
        conn.commit()
    finally:
        conn.close()


def _get_status(activity_id: int) -> str:
    conn = get_connection()
    try:
        return conn.execute(
            "SELECT status FROM activities WHERE id = ?", (activity_id,)
        ).fetchone()["status"]
    finally:
        conn.close()


class TestValidation:
    def test_days_zero_is_rejected(self, temp_db):
        result = ov.get_overview(days=0)
        assert result["error"]["code"] == "INVALID_PARAMETER"

    def test_limit_zero_is_rejected(self, temp_db):
        result = ov.get_overview(limit=0)
        assert result["error"]["code"] == "INVALID_PARAMETER"

    def test_negative_days_is_rejected(self, temp_db):
        result = ov.get_overview(days=-1)
        assert result["error"]["code"] == "INVALID_PARAMETER"


class TestWorkingSection:
    def test_null_heartbeat_in_progress_splits_by_freshness_and_neither_row_disappears(self, temp_db):
        """COALESCEを外すとfresh/stale双方の行が両節から消えるregressionの検出点。"""
        fresh_act = _make_activity(title="fresh", status="in_progress")
        stale_act = _make_activity(title="stale", status="in_progress")
        _set_updated_at(stale_act, _days_ago(ov.DEFAULT_DAYS + 1))

        result = ov.get_overview()

        working_ids = {i["id_raw"] for i in result["working"]["items"]}
        assert working_ids == {fresh_act}
        assert result["working"]["total_count"] == 1
        assert result["backlog"]["stale_in_progress_count"] == 1
        assert result["backlog"]["by_status"]["in_progress"] == 1
        assert result["backlog"]["total_count"] == 1

    def test_max_of_updated_at_and_heartbeat_places_stale_updated_at_activity_in_working(self, temp_db):
        """updated_atは古いがheartbeatが新しい場合、max()判定によりworkingに載る。"""
        act = _make_activity(status="in_progress")
        _set_updated_at(act, _days_ago(30))
        # heartbeatはis_liveの閾値(既定20分)よりずっと古いが、止まったとみなす時間には収まる
        _set_heartbeat(act, _hours_ago(ov.STALLED_AFTER_HOURS - 2))

        result = ov.get_overview(days=7)

        working_ids = {i["id_raw"] for i in result["working"]["items"]}
        assert working_ids == {act}
        item = result["working"]["items"][0]
        assert item["is_live"] is False
        # updated_at（30日前）ではなくheartbeatの側で数えている
        assert item["hours_since_touch"] == ov.STALLED_AFTER_HOURS - 2

    def test_stale_in_progress_not_hot_lands_in_backlog(self, temp_db):
        act = _make_activity(status="in_progress")
        _set_updated_at(act, _days_ago(ov.DEFAULT_DAYS + 1))

        result = ov.get_overview()

        assert result["working"]["items"] == []
        assert result["backlog"]["stale_in_progress_count"] == 1

    def test_is_live_true_and_sorted_first_when_heartbeat_within_timeout(self, temp_db):
        not_live = _make_activity(title="not-live", status="in_progress")
        live = _make_activity(title="live", status="in_progress")
        _set_heartbeat(live, _minutes_ago(1))

        result = ov.get_overview()

        items = result["working"]["items"]
        assert items[0]["id_raw"] == live
        assert items[0]["is_live"] is True
        not_live_item = next(i for i in items if i["id_raw"] == not_live)
        assert not_live_item["is_live"] is False

    def test_open_ask_count_matches_number_of_blocking_open_asks(self, temp_db):
        act = _make_activity(status="in_progress")
        ask_service.add_ask("q1", tags=["domain:test"], blocks=[act])
        ask_service.add_ask("q2", tags=["domain:test"], blocks=[act])

        result = ov.get_overview()

        item = next(i for i in result["working"]["items"] if i["id_raw"] == act)
        assert item["open_ask_count"] == 2

    def test_pending_without_heartbeat_is_not_working(self, temp_db):
        """pendingは鮮度だけでは拾わない(_IS_LIVE側の分岐でしかworkingに入らない)。"""
        _make_activity(status="pending")

        result = ov.get_overview()

        assert result["working"]["items"] == []
        assert result["backlog"]["by_status"].get("pending") == 1


def _frozen_datetime_class(frozen_now: datetime) -> type:
    """datetime.now()だけfrozen_nowを返すサブクラスを作る(標準ライブラリのみでfreezeする)。

    overview_serviceはSQLの'now'リテラルではなく:nowバインドパラメータを使い、
    その値をPythonのdatetime.now(timezone.utc)から作る設計になっているため、
    このクラスでov.datetimeを差し替えるだけでSQL側の時刻計算も含めて固定できる。
    """
    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen_now if tz is not None else frozen_now.replace(tzinfo=None)

    return _Frozen


class TestRecentlyDoneSection:
    def test_completed_within_days_included_with_correct_days_ago(self, temp_db, monkeypatch):
        """基準時刻をfreezeし、実時刻との差分ではなく固定値に対してdays_agoを検証する。"""
        frozen_now = datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC)
        act = _make_activity(status="completed")
        _set_updated_at(act, _utc_str(frozen_now - timedelta(days=2)))

        monkeypatch.setattr(ov, "datetime", _frozen_datetime_class(frozen_now))

        result = ov.get_overview(days=7)

        assert result["generated_at"] == "2026-01-15 12:00:00"
        items = result["recently_done"]["items"]
        assert len(items) == 1
        assert items[0]["id_raw"] == act
        assert items[0]["status"] == "completed"
        assert items[0]["days_ago"] == 2

    def test_completed_outside_days_window_excluded(self, temp_db):
        act = _make_activity(status="completed")
        _set_updated_at(act, _days_ago(10))

        result = ov.get_overview(days=7)

        assert result["recently_done"]["items"] == []
        assert result["recently_done"]["total_count"] == 0

    def test_items_include_domains_field(self, temp_db):
        _make_activity(status="completed", tags=["domain:calm", "domain:infra"])

        result = ov.get_overview()

        item = result["recently_done"]["items"][0]
        assert sorted(item["domains"]) == ["calm", "infra"]


class TestAwaitingHumanSection:
    def test_open_ask_in_items_with_blocking_activity_title(self, temp_db):
        act = _make_activity(title="blocked act", status="in_progress")
        ask_id = ask_service.add_ask("need decision", tags=["domain:test"], blocks=[act])["id"]

        result = ov.get_overview()

        items = result["awaiting_human"]["items"]
        assert len(items) == 1
        assert items[0]["id_raw"] == ask_id
        assert items[0]["blocks"] == [{"id_raw": act, "title": "blocked act", "status": "in_progress"}]
        assert result["awaiting_human"]["triage_pending_count"] == 0

    def test_answered_untriaged_ask_excluded_from_items_but_counted_in_triage_pending(self, temp_db):
        act = _make_activity(status="in_progress")
        ask_id = ask_service.add_ask("q", tags=["domain:test"], blocks=[act])["id"]
        ask_service.answer_ask(ask_id, "answer body")

        result = ov.get_overview()

        assert result["awaiting_human"]["items"] == []
        assert result["awaiting_human"]["triage_pending_count"] == 1

    def test_days_open_uses_the_passed_reference_time(self, temp_db):
        """days_openは呼び出し元から渡されたnowを基準にする(内部で独自にdatetime.now()を読まない)。"""
        act = _make_activity(status="in_progress")
        ask_service.add_ask("q", tags=["domain:test"], blocks=[act])

        result = ov._collect_awaiting_human(
            limit=20, now=datetime.now(UTC) + timedelta(days=5)
        )

        assert result["items"][0]["days_open"] == 5


class TestAwaitingHumanGoalConditions:
    def _goal(self, act, handle, conditions):
        from src.services.goal_service import set_goal
        r = set_goal(act, {"new": {"handle": handle, "statement": "s", "conditions": conditions}})
        assert "error" not in r, r

    def _set_cond_updated_at(self, value):
        conn = get_connection()
        try:
            conn.execute("UPDATE goal_conditions SET created_at = ?, updated_at = ?", (value, value))
            conn.commit()
        finally:
            conn.close()

    def test_open_human_condition_of_unfinished_activity_is_waiting_with_days(self, temp_db):
        act = _make_activity(title="w", status="in_progress")
        self._goal(act, "g-wait", [
            {"statement": "人が見る", "actor": "human"},
            {"statement": "claudeがやる", "actor": "claude"},
        ])
        self._set_cond_updated_at(_days_ago(9))

        section = ov.get_overview()["awaiting_human"]

        waiting = section["goal_human_waiting"]
        assert waiting["total_count"] == 1
        item = waiting["items"][0]
        assert item["statement"] == "人が見る"
        assert item["goal_handle"] == "g-wait"
        assert item["days_open"] == 9
        assert item["activity"] == {"id_raw": act, "title": "w", "status": "in_progress"}
        assert section["goal_human_stale"]["items"] == []

    def test_ask_bound_to_a_human_condition_is_shown_once_as_the_condition(self, temp_db):
        act = _make_activity(status="in_progress")
        self._goal(act, "g-ask", [{"statement": "claudeがやる", "actor": "claude"}])
        ask_id = ask_service.add_ask("AとBどっち", tags=["domain:test"], blocks=[act], notify=False)["id"]

        section = ov.get_overview()["awaiting_human"]

        # 人待ちの正本は条件。askは条件の側に添えて、itemsには出さない
        assert (section["items"], section["total_count"]) == ([], 0)
        (item,) = section["goal_human_waiting"]["items"]
        assert (item["statement"], item["ask"]) == ("AとBどっち", {"id_raw": ask_id})

    def test_condition_bound_to_an_answered_ask_is_not_a_human_wait(self, temp_db):
        """人が答えた後、振り分けまでの間は人待ちに出さない（残りはAIの振り分け）。"""
        act = _make_activity(status="in_progress")
        self._goal(act, "g-answered", [{"statement": "claudeがやる", "actor": "claude"}])
        ask_id = ask_service.add_ask("AとBどっち", tags=["domain:test"], blocks=[act], notify=False)["id"]
        ask_service.answer_ask(ask_id, "A")

        section = ov.get_overview()["awaiting_human"]

        assert (section["items"], section["total_count"]) == ([], 0)
        assert section["goal_human_waiting"]["items"] == []
        assert section["goal_human_stale"]["items"] == []

    def test_ask_bound_to_no_condition_is_shown_as_an_ask(self, temp_db):
        act = _make_activity(status="in_progress")
        ask_id = ask_service.add_ask("goalの無い作業の問い", tags=["domain:test"], blocks=[act], notify=False)["id"]
        meta_id = ask_service.add_ask("この方針をruleにしてよい？", tags=["domain:test"], blocks=[act], kind="meta", notify=False)["id"]

        section = ov.get_overview()["awaiting_human"]

        assert sorted(i["id_raw"] for i in section["items"]) == sorted([ask_id, meta_id])
        assert section["total_count"] == 2

    @pytest.mark.parametrize("status", ["completed", "shelved"])
    def test_open_human_condition_left_on_finished_activity_is_stale(self, temp_db, status):
        act = _make_activity(status="in_progress")
        self._goal(act, "g-stale", [{"statement": "閉じ忘れ", "actor": "human"}])
        update_activity(act, status=status)

        section = ov.get_overview()["awaiting_human"]

        assert section["goal_human_waiting"]["items"] == []
        assert [i["statement"] for i in section["goal_human_stale"]["items"]] == ["閉じ忘れ"]

    def test_open_human_condition_of_goal_without_activities_is_stale(self, temp_db):
        """activityの削除（CASCADE）でgoal_activitiesが空になっても、人の条件は窓から消えない。"""
        act = _make_activity(status="in_progress")
        self._goal(act, "g-orphan", [{"statement": "作業の無いgoalの待ち", "actor": "human"}])
        conn = get_connection()
        try:
            conn.execute("DELETE FROM activities WHERE id = ?", (act,))
            conn.commit()
        finally:
            conn.close()

        section = ov.get_overview()["awaiting_human"]

        assert section["goal_human_waiting"]["items"] == []
        stale = section["goal_human_stale"]["items"]
        assert [(i["statement"], i["goal_handle"], i["activity"]) for i in stale] == [
            ("作業の無いgoalの待ち", "g-orphan", None)
        ]

    def test_satisfied_human_condition_is_not_listed(self, temp_db):
        act = _make_activity(status="in_progress")
        self._goal(act, "g-done", [{"statement": "済み", "actor": "human", "state": "satisfied"}])

        section = ov.get_overview()["awaiting_human"]

        assert section["goal_human_waiting"]["total_count"] == 0
        assert section["goal_human_stale"]["total_count"] == 0

    def test_waived_human_condition_is_not_listed(self, temp_db):
        act = _make_activity(status="in_progress")
        self._goal(act, "g-waived", [
            {"statement": "不要", "actor": "human", "state": "waived", "note": "不要になった"},
        ])

        section = ov.get_overview()["awaiting_human"]

        assert section["goal_human_waiting"]["total_count"] == 0
        assert section["goal_human_stale"]["total_count"] == 0

    def test_limit_truncates_items_but_not_total_count(self, temp_db):
        act = _make_activity(status="in_progress")
        self._goal(act, "g-many", [{"statement": f"c{i}", "actor": "human"} for i in range(3)])

        waiting = ov.get_overview(limit=2)["awaiting_human"]["goal_human_waiting"]

        assert waiting["count"] == 2
        assert waiting["total_count"] == 3

    def test_items_are_ordered_oldest_condition_first(self, temp_db):
        act = _make_activity(status="in_progress")
        self._goal(act, "g-order", [
            {"statement": "new", "actor": "human"},
            {"statement": "old", "actor": "human"},
        ])
        conn = get_connection()
        try:
            conn.execute("UPDATE goal_conditions SET created_at = ? WHERE statement = 'old'", (_days_ago(5),))
            conn.execute("UPDATE goal_conditions SET created_at = ? WHERE statement = 'new'", (_days_ago(1),))
            conn.commit()
        finally:
            conn.close()

        items = ov.get_overview()["awaiting_human"]["goal_human_waiting"]["items"]

        assert [i["statement"] for i in items] == ["old", "new"]

    def test_days_open_is_not_reset_by_binding_an_ask_to_the_condition(self, temp_db):
        """待ちが続いたまま条件にaskを結んでも（updated_atは動く）、経過日数は待ち始めから数える。"""
        act = _make_activity(status="in_progress")
        self._goal(act, "g-bound", [{"statement": "人が見る", "actor": "human"}])
        self._set_cond_updated_at(_days_ago(9))
        conn = get_connection()
        try:
            cond_id = conn.execute("SELECT id FROM goal_conditions").fetchone()["id"]
        finally:
            conn.close()

        ask_service.add_ask("見てもらえましたか", tags=["domain:test"], blocks=[act], condition_ids=[cond_id])

        items = ov.get_overview()["awaiting_human"]["goal_human_waiting"]["items"]
        assert [(i["statement"], i["days_open"]) for i in items] == [("人が見る", 9)]

    def test_goal_with_several_activities_lists_each_condition_once(self, temp_db):
        from src.services.goal_service import set_goal
        done = _make_activity(title="done one", status="in_progress")
        self._goal(done, "g-multi", [{"statement": "人が見る", "actor": "human"}])
        live = _make_activity(title="live one", status="in_progress")
        conn = get_connection()
        try:
            goal_id = conn.execute("SELECT id FROM goals WHERE handle='g-multi'").fetchone()["id"]
        finally:
            conn.close()
        assert "error" not in set_goal(live, {"goal_id": goal_id})
        update_activity(done, status="completed")

        section = ov.get_overview()["awaiting_human"]

        waiting = section["goal_human_waiting"]
        assert waiting["total_count"] == 1
        assert waiting["items"][0]["activity"]["title"] == "live one"
        assert section["goal_human_stale"]["total_count"] == 0

    @pytest.mark.parametrize("status", ["completed", "in_progress"])
    def test_open_human_condition_of_judged_goal_is_not_listed(self, temp_db, status):
        from src.services.goal_service import judge_goal
        act = _make_activity(status="in_progress")
        self._goal(act, "g-judged", [{"statement": "人が見る", "actor": "human"}])
        conn = get_connection()
        try:
            goal_id = conn.execute("SELECT id FROM goals WHERE handle='g-judged'").fetchone()["id"]
            assert "error" not in judge_goal(goal_id, "failed", note="やめる")
            # 判定時に条件が閉じられずopenのまま残ったDBを再現する
            conn.execute("UPDATE goal_conditions SET state = 'open', note = NULL")
            conn.commit()
        finally:
            conn.close()
        update_activity(act, status=status)
        assert _get_status(act) == status

        section = ov.get_overview()["awaiting_human"]

        assert section["goal_human_waiting"]["total_count"] == 0
        assert section["goal_human_stale"]["total_count"] == 0


class TestAwaitingHumanMetaVisibility:
    """kind="meta"のask常時表示・回答済み未捌きのtriage_pending_itemsを検証する。"""

    def test_meta_ask_always_included_beyond_limit_and_placed_first(self, temp_db):
        """表示上限を超える件数の非メタaskが存在しても、メタaskはitemsに
        必ず含まれ、先頭に配置される（open側）。
        """
        act = _make_activity(status="in_progress")
        meta_id = ask_service.add_ask(
            "meta q", tags=["domain:test"], blocks=[act], kind="meta"
        )["id"]
        for i in range(5):
            ask_service.add_ask(f"q{i}", tags=["domain:test"], blocks=[act])

        ground_truth_total = ask_service.get_asks(status="open", limit=1)["total_count"]
        assert ground_truth_total == 6

        result = ov.get_overview(limit=2)
        items = result["awaiting_human"]["items"]

        ids = [item["id_raw"] for item in items]
        assert ids.count(meta_id) == 1
        assert items[0]["id_raw"] == meta_id
        assert result["awaiting_human"]["total_count"] == ground_truth_total

    def test_meta_ask_always_included_in_triage_pending_items(self, temp_db):
        """open側と同じ、表示上限を超えても必ず含み先頭配置する保証が
        triage_pending_itemsにも適用される（pending側）。"""
        act = _make_activity(status="in_progress")
        meta_id = ask_service.add_ask(
            "meta q", tags=["domain:test"], blocks=[act], kind="meta"
        )["id"]
        ask_service.answer_ask(meta_id, "answer")
        for i in range(5):
            ask_id = ask_service.add_ask(f"q{i}", tags=["domain:test"], blocks=[act])["id"]
            ask_service.answer_ask(ask_id, "answer")

        result = ov.get_overview(limit=2)
        pending_items = result["awaiting_human"]["triage_pending_items"]

        pending_ids = [item["id_raw"] for item in pending_items]
        assert pending_ids.count(meta_id) == 1
        assert pending_items[0]["id_raw"] == meta_id

    def test_meta_ask_within_limit_window_is_not_duplicated(self, temp_db):
        """メタaskがページ取得(limit以内)にも含まれる場合でも、結果に
        重複して出現しない。"""
        act = _make_activity(status="in_progress")
        ask_service.add_ask("q0", tags=["domain:test"], blocks=[act])
        meta_id = ask_service.add_ask(
            "meta q", tags=["domain:test"], blocks=[act], kind="meta"
        )["id"]

        result = ov.get_overview(limit=20)
        items = result["awaiting_human"]["items"]

        ids = [item["id_raw"] for item in items]
        assert ids.count(meta_id) == 1
        assert len(items) == 2

    def test_triage_pending_items_includes_question_and_existing_keys_unchanged(self, temp_db):
        """回答済み未捌きのaskはtriage_pending_itemsにquestionを含む形で
        列挙される。件数のみだった従来のtriage_pending_countはそのまま残り、
        items(open側)には現れない。"""
        act = _make_activity(status="in_progress")
        ask_id = ask_service.add_ask("need review", tags=["domain:test"], blocks=[act])["id"]
        ask_service.answer_ask(ask_id, "answer body")

        result = ov.get_overview()
        awaiting = result["awaiting_human"]

        assert awaiting["items"] == []
        assert awaiting["triage_pending_count"] == 1
        assert len(awaiting["triage_pending_items"]) == 1
        item = awaiting["triage_pending_items"][0]
        assert item["id_raw"] == ask_id
        assert item["question"] == "need review"
        assert item["kind"] == "ask"

    def test_no_meta_asks_leaves_items_and_order_unchanged(self, temp_db):
        """メタaskが1件も無いとき、itemsの内容・順序はdedup前(従来実装)と
        変わらない。"""
        act = _make_activity(status="in_progress")
        ids = [
            ask_service.add_ask(f"q{i}", tags=["domain:test"], blocks=[act])["id"]
            for i in range(3)
        ]

        result = ov.get_overview(limit=20)
        items = result["awaiting_human"]["items"]

        assert [item["id_raw"] for item in items] == list(reversed(ids))
        assert result["awaiting_human"]["total_count"] == 3

    def test_triage_pending_count_stable_across_limits_with_meta_present(self, temp_db):
        """triage_pending_countはメタaskが混在していてもページの表示上限
        (limit)に依らず一定である。メタ取得側の件数をtotal_countへ加算する
        実装だと、メタがページ内に偶然入るかどうかでこの値がlimitごとに
        ブレる(回帰の検出点)。"""
        act = _make_activity(status="in_progress")
        meta_id = ask_service.add_ask(
            "meta q", tags=["domain:test"], blocks=[act], kind="meta"
        )["id"]
        ask_service.answer_ask(meta_id, "answer")
        for i in range(4):
            ask_id = ask_service.add_ask(f"q{i}", tags=["domain:test"], blocks=[act])["id"]
            ask_service.answer_ask(ask_id, "answer")

        ground_truth = ask_service.get_asks(triage_pending_only=True, limit=1)["total_count"]
        assert ground_truth == 5

        small = ov.get_overview(limit=1)["awaiting_human"]["triage_pending_count"]
        large = ov.get_overview(limit=20)["awaiting_human"]["triage_pending_count"]

        assert small == ground_truth
        assert large == ground_truth

    def test_meta_count_exceeding_max_limit_is_capped_not_crashed(self, temp_db, monkeypatch):
        """メタaskの絶対件数が_MAX_LIMITを超える場合、items内のメタaskは
        その件数までで打ち切られる(仕様上の残余制約であり、クラッシュしない
        ことを保証する)。"""
        monkeypatch.setattr(ov, "_MAX_LIMIT", 3)
        act = _make_activity(status="in_progress")
        for i in range(5):
            ask_service.add_ask(
                f"meta q{i}", tags=["domain:test"], blocks=[act], kind="meta"
            )
        ask_service.add_ask("normal q", tags=["domain:test"], blocks=[act])

        result = ov.get_overview(limit=3)

        items = result["awaiting_human"]["items"]
        meta_items = [item for item in items if item["kind"] == "meta"]
        assert len(meta_items) == 3


class TestBacklogSection:
    def test_multi_domain_activity_counted_in_each_domain(self, temp_db):
        _make_activity(status="pending", tags=["domain:calm", "domain:infra"])

        result = ov.get_overview()

        by_domain = {row["domain"]: row["count"] for row in result["backlog"]["by_domain"]}
        assert by_domain == {"calm": 1, "infra": 1}
        assert result["backlog"]["total_count"] == 1

    def test_activity_without_domain_tag_counted_separately(self, temp_db):
        _make_activity(status="pending", tags=["intent:design"])

        result = ov.get_overview()

        assert result["backlog"]["by_domain"] == []
        assert result["backlog"]["no_domain_count"] == 1
        assert result["backlog"]["total_count"] == 1

    def test_alias_domain_tag_rolls_up_to_canonical_name(self, temp_db):
        """tag-cleanup後もbacklogのby_domainはcanonical名に寄せて集計する。"""
        _make_activity(status="pending", tags=["domain:calm"])
        _make_activity(status="pending", tags=["domain:calm-legacy"])
        # activity_tagsが既にcalm-legacyのtag_idを保持した状態でエイリアス化する
        # (ensure_tag_idsはリンク時にcanonicalへ解決するため、先にリンクしてから
        # canonicalを設定しないとLEFT JOIN側の分岐を通らない)
        update_tag("domain:calm-legacy", canonical="domain:calm")

        result = ov.get_overview()

        by_domain = {row["domain"]: row["count"] for row in result["backlog"]["by_domain"]}
        assert by_domain == {"calm": 2}
        assert result["backlog"]["total_count"] == 2


class TestWorkingBacklogStatusSymmetry:
    """snoozed/shelvedはworking対象statusではないため、heartbeatの生死に
    関わらず常にbacklogに残る(working/backlogのstatus条件が非対称だと、
    heartbeatだけ生きているsnoozed/shelvedがどちらの節にも現れなくなるバグの
    境界値回帰テスト)。
    """

    @pytest.mark.parametrize("status", ["snoozed", "shelved"])
    def test_live_heartbeat_still_lands_in_backlog_not_lost(self, temp_db, status):
        act = _make_activity(status=status)
        _set_heartbeat(act, _minutes_ago(1))  # HEARTBEAT_TIMEOUT_MINUTES(既定20分)以内=生きている

        result = ov.get_overview()

        working_ids = {i["id_raw"] for i in result["working"]["items"]}
        assert act not in working_ids
        assert result["backlog"]["total_count"] == 1
        assert result["backlog"]["by_status"].get(status) == 1

    @pytest.mark.parametrize("status", ["snoozed", "shelved"])
    def test_just_expired_heartbeat_also_lands_in_backlog(self, temp_db, status):
        act = _make_activity(status=status)
        # HEARTBEAT_TIMEOUT_MINUTESを1分超過=切れた直後
        _set_heartbeat(act, _minutes_ago(HEARTBEAT_TIMEOUT_MINUTES + 1))

        result = ov.get_overview()

        working_ids = {i["id_raw"] for i in result["working"]["items"]}
        assert act not in working_ids
        assert result["backlog"]["total_count"] == 1
        assert result["backlog"]["by_status"].get(status) == 1


class TestSideEffectFree:
    def test_snoozed_not_auto_revived_after_get_overview_call(self, temp_db):
        act = _make_activity(status="snoozed")
        _set_updated_at(act, _days_ago(SNOOZE_DURATION_DAYS + 5))

        ov.get_overview()

        assert _get_status(act) == "snoozed"


class TestExpiredSnoozedDisplayedAsPendingInBacklog:
    """backlog.by_statusは期限切れsnoozedをpending相当として数える（表示時の
    評価のみ。get_activitiesのような自動復活はget_overviewでは行わない）。
    """

    def test_expired_snoozed_counted_under_pending(self, temp_db):
        act = _make_activity(status="snoozed")
        _set_updated_at(act, _days_ago(SNOOZE_DURATION_DAYS + 1))

        result = ov.get_overview()

        assert result["backlog"]["by_status"].get("pending") == 1
        assert "snoozed" not in result["backlog"]["by_status"]
        # DBのstatusは書き換えない
        assert _get_status(act) == "snoozed"

    def test_unexpired_snoozed_still_counted_under_snoozed(self, temp_db):
        _make_activity(status="snoozed")

        result = ov.get_overview()

        assert result["backlog"]["by_status"].get("snoozed") == 1
        assert "pending" not in result["backlog"]["by_status"]

    def test_genuine_in_progress_not_affected(self, temp_db):
        """期限切れsnoozedの折り込みがin_progressの集計に紛れ込まない
        （stale_in_progress_countはby_status['in_progress']から導出されるため）。
        in_progressはdays日（既定7日）超の未更新でworkingから外れbacklogに入る"""
        stale_in_progress = _make_activity(status="in_progress")
        _set_updated_at(stale_in_progress, _days_ago(8))
        expired_snoozed = _make_activity(status="snoozed")
        _set_updated_at(expired_snoozed, _days_ago(SNOOZE_DURATION_DAYS + 1))

        result = ov.get_overview()

        assert result["backlog"]["by_status"].get("in_progress") == 1
        assert result["backlog"]["by_status"].get("pending") == 1
        assert result["backlog"]["stale_in_progress_count"] == 1


class TestLimitBehavior:
    def test_limit_below_population_truncates_items_but_total_count_reflects_full_population(self, temp_db):
        for i in range(5):
            _make_activity(title=f"w{i}", status="in_progress")

        result = ov.get_overview(limit=3)

        assert len(result["working"]["items"]) == 3
        assert result["working"]["count"] == 3
        assert result["working"]["total_count"] == 5

    def test_limit_over_max_is_clamped_to_100_and_applies_uniformly_to_all_sections(self, temp_db):
        total_rows = ov._MAX_LIMIT + 1
        for i in range(total_rows):
            act = _make_activity(title=f"w{i}", status="in_progress")
            ask_service.add_ask(f"question {i}", tags=["domain:test"], blocks=[act])

        result = ov.get_overview(limit=500)

        assert result["params"]["limit"] == ov._MAX_LIMIT
        assert result["working"]["count"] == ov._MAX_LIMIT
        assert result["working"]["total_count"] == total_rows
        assert result["awaiting_human"]["count"] == ov._MAX_LIMIT
        assert result["awaiting_human"]["total_count"] == total_rows


class TestSessionDataBoundary:
    def test_response_contains_no_session_identifier_fields(self, temp_db):
        act = _make_activity(status="in_progress")
        ask_service.add_ask("q", tags=["domain:test"], blocks=[act])

        result = ov.get_overview()

        forbidden_substrings = ("session", "alias")

        def _walk(obj):
            if isinstance(obj, dict):
                for key, value in obj.items():
                    assert not any(f in key.lower() for f in forbidden_substrings), (
                        f"forbidden key found: {key}"
                    )
                    _walk(value)
            elif isinstance(obj, list):
                for value in obj:
                    _walk(value)

        _walk(result)


class TestExhaustiveClassification:
    def test_non_completed_and_recently_completed_activities_are_classified_exactly_once(self, temp_db):
        """working/recently_done/backlogのいずれか1つに必ず分類される。

        backlogの対象statusはpending/in_progress/snoozed/shelvedのみで
        completedを含まないため、completedかつdays日超過のactivityはこの
        網羅性の対象外(仕様。recently_doneにもbacklogにも現れなくてよい)。
        本テストの母集団はcompletedをdays日以内のもの1件に絞ることで、
        網羅性が保証される範囲だけを検証する。
        """
        fresh_in_progress = _make_activity(status="in_progress")
        stale_in_progress = _make_activity(status="in_progress")
        _set_updated_at(stale_in_progress, _days_ago(ov.DEFAULT_DAYS + 1))
        _make_activity(status="pending")
        snoozed_act = _make_activity(status="snoozed")
        # heartbeat生存中でもworking対象statusではないためbacklogに残ることを
        # この網羅性テストでも確認する(TestWorkingBacklogStatusSymmetryの単体
        # ケースと合わせて、母集団カウントの側でも回帰を検出できるようにする)
        _set_heartbeat(snoozed_act, _minutes_ago(1))
        _make_activity(status="shelved")
        recent_completed = _make_activity(status="completed")

        result = ov.get_overview(days=7, limit=100)

        working_ids = {i["id_raw"] for i in result["working"]["items"]}
        done_ids = {i["id_raw"] for i in result["recently_done"]["items"]}

        assert working_ids == {fresh_in_progress}
        assert done_ids == {recent_completed}
        assert working_ids.isdisjoint(done_ids)
        # backlogはitem単位を返さないため件数で検証する
        # (stale_in_progress, pending_act, snoozed_act, shelved_actの4件)
        assert result["backlog"]["total_count"] == 4


def _set_heartbeat_session(activity_id: int, session_id: str) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE activities SET last_heartbeat_session_id = ? WHERE id = ?", (session_id, activity_id)
        )
        conn.commit()
    finally:
        conn.close()


def _add_session(session_id: str, *, cli_session_id: str | None = None, ended: bool) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO sessions (session_id, id_kind, cli_session_id, ended_at, ended_reason) "
            "VALUES (?, 'bridge', ?, ?, ?)",
            (session_id, cli_session_id, _minutes_ago(5) if ended else None, "ttl" if ended else None),
        )
        conn.commit()
    finally:
        conn.close()


class TestStalledSection:
    """in_progressのまま止まった作業（D#4777）。日数の窓では数日止まった作業が
    「進行中」と出続けたため、STALLED_AFTER_HOURS時間で切ってstalled節に出す。"""

    def test_in_progress_untouched_for_hours_is_stalled_not_working(self, temp_db):
        act = _make_activity(status="in_progress")
        _set_updated_at(act, _hours_ago(ov.STALLED_AFTER_HOURS + 3))

        result = ov.get_overview()

        assert result["working"]["items"] == []
        assert [i["id_raw"] for i in result["stalled"]["items"]] == [act]
        item = result["stalled"]["items"][0]
        assert item["hours_idle"] == ov.STALLED_AFTER_HOURS + 3
        assert item["session_ended"] is None
        assert result["backlog"]["stale_in_progress_count"] == result["stalled"]["total_count"] == 1
        assert result["params"]["stalled_after_hours"] == ov.STALLED_AFTER_HOURS

    def test_recent_and_live_and_pending_are_not_stalled(self, temp_db):
        recent = _make_activity(title="recent", status="in_progress")
        _set_updated_at(recent, _hours_ago(1))
        live = _make_activity(title="live", status="in_progress")
        _set_updated_at(live, _days_ago(5))
        _set_heartbeat(live, _minutes_ago(1))
        pending = _make_activity(title="pending")
        _set_updated_at(pending, _days_ago(5))

        result = ov.get_overview()

        assert result["stalled"]["items"] == []
        assert {i["id_raw"] for i in result["working"]["items"]} == {recent, live}

    def test_newest_stalled_first_with_no_upper_bound(self, temp_db):
        old = _make_activity(title="old", status="in_progress")
        _set_updated_at(old, _days_ago(60))
        today = _make_activity(title="today", status="in_progress")
        _set_updated_at(today, _hours_ago(ov.STALLED_AFTER_HOURS + 1))

        result = ov.get_overview(days=7)

        assert [i["id_raw"] for i in result["stalled"]["items"]] == [today, old]

    @pytest.mark.parametrize("ended", [True, False])
    def test_session_ended_by_the_launcher_session_id(self, temp_db, ended):
        act = _make_activity(status="in_progress")
        _set_updated_at(act, _days_ago(2))
        _set_heartbeat_session(act, "bridge-9")
        _add_session("bridge-9", ended=ended)

        assert ov.get_overview()["stalled"]["items"][0]["session_ended"] is ended

    def test_resumed_conversation_is_ended_only_when_every_session_ended(self, temp_db):
        act = _make_activity(status="in_progress")
        _set_updated_at(act, _days_ago(2))
        _set_heartbeat_session(act, "cli-7")
        _add_session("bridge-a", cli_session_id="cli-7", ended=True)
        _add_session("bridge-b", cli_session_id="cli-7", ended=False)

        assert ov.get_overview()["stalled"]["items"][0]["session_ended"] is False

    @pytest.mark.parametrize("ended", [True, False])
    def test_session_ended_from_the_session_that_last_touched_it(self, temp_db, ended):
        act = _make_activity(status="in_progress")
        _set_updated_at(act, _days_ago(2))
        _set_heartbeat(act, _days_ago(2))
        _set_heartbeat_session(act, "cli-123")
        _add_session("bridge-1", cli_session_id="cli-123", ended=ended)

        item = ov.get_overview()["stalled"]["items"][0]

        assert item["session_ended"] is ended

    def test_limit_cuts_items_but_not_total_count(self, temp_db):
        for i in range(3):
            act = _make_activity(title=f"s{i}", status="in_progress")
            _set_updated_at(act, _days_ago(2))

        result = ov.get_overview(limit=2)

        assert result["stalled"]["count"] == 2
        assert result["stalled"]["total_count"] == 3
