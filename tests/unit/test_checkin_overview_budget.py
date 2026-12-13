"""check_inのenv.dashboard / env.noticesの予算に対する回帰テスト

1. ゼロサムテスト: 節の宣言予算の合計がTOTAL_INJECTION_BUDGET_CHARSを超えないこと
2. 膨張fixtureテスト: 節の内部に件数上限の無い箇所（heartbeat中の他セッション
   activityの全件列挙・signalsのkind内訳）をデータで膨張させても、compose()の
   切り詰めで予算内に収まること
"""
from datetime import UTC, datetime

from src import config
from src.db import get_connection
from src.services import checkin_notices_service
from src.services.injection_compositor import total_declared_budget


def test_declared_budgets_do_not_exceed_total():
    """Σ budget_chars <= TOTAL_INJECTION_BUDGET_CHARSであること。

    節を追加・予算調整する際は必ずこのテストと整合させること
    （超えるとcompose()がValueErrorを出し、その枠が丸ごと出なくなる）。
    """
    for sections in (checkin_notices_service._notice_sections(None), checkin_notices_service._DASHBOARD_SECTIONS):
        assert total_declared_budget(sections) <= config.TOTAL_INJECTION_BUDGET_CHARS


def test_all_sections_are_actually_processed_by_compose(temp_db, monkeypatch):
    """登録された節が、compose()経由で実際にbuilderを呼ばれ出力に反映されることを
    確認する（builderの引数不一致等で例外になり、節単位のtry/exceptで握られて
    いても検知できるように）。
    """
    # heartbeat中の他セッションが階層1に出るには打刻主の生存確認が要る
    monkeypatch.setattr(
        checkin_notices_service.dashboard_service.session_registry_service, "is_session_alive", lambda sid: True
    )
    conn = get_connection()
    try:
        domain_tag_id = _seed_domain_tag(conn, "wiring-check")
        _seed_many_heartbeat_activities(conn, 1, domain_tag_id)
        _seed_many_signal_kinds(conn, 1)
        _seed_open_ask(conn, "wiring確認用ask")
        conn.commit()
    finally:
        conn.close()

    result = checkin_notices_service._build_overview(None)

    assert "heartbeat膨張タスク0" in result["dashboard"]
    assert "未トリアージのシグナル" in result["notices"]
    assert "wiring確認用ask" in result["notices"]


def _seed_open_ask(conn, question: str) -> int:
    """open askを1件作成する（blocks先の未完了activityを1件用意して紐付ける）。

    ask_service.add_askではなくadd_ask_with_connを直接使うことで、embedding
    生成（外部のembeddingサーバー起動を伴う）を避け、connを共有したまま
    同一トランザクションでcommitする。
    """
    from src.services import ask_service

    cursor = conn.execute(
        "INSERT INTO activities (title, description, status) VALUES (?, ?, 'pending')",
        (f"[作業] {question}のblocks先", "desc"),
    )
    activity_id = cursor.lastrowid
    result = ask_service.add_ask_with_conn(
        conn, question, [activity_id], ["domain:wiring-check"]
    )
    assert "error" not in result, result
    return result["id"]


def _seed_domain_tag(conn, name: str) -> int:
    row = conn.execute(
        "SELECT id FROM tags WHERE namespace = 'domain' AND name = ?", (name,)
    ).fetchone()
    if row:
        return row["id"]
    cursor = conn.execute("INSERT INTO tags (namespace, name) VALUES ('domain', ?)", (name,))
    return cursor.lastrowid


def _seed_many_heartbeat_activities(conn, count: int, domain_tag_id: int) -> None:
    """別セッションでheartbeat中のactivityをcount件作成する（階層1は件数上限が無い）。"""
    now_iso = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    for i in range(count):
        cursor = conn.execute(
            "INSERT INTO activities "
            "(title, description, status, last_heartbeat_at, last_heartbeat_session_id) "
            "VALUES (?, ?, 'in_progress', ?, ?)",
            (f"[作業] heartbeat膨張タスク{i}", "desc", now_iso, f"sess-other-{i}"),
        )
        activity_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO activity_tags (activity_id, tag_id) VALUES (?, ?)",
            (activity_id, domain_tag_id),
        )


def _seed_many_signal_kinds(conn, count: int) -> None:
    now_iso = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    for i in range(count):
        conn.execute(
            "INSERT INTO signal_events "
            "(kind, source, summary, fingerprint, first_seen_at, last_seen_at, status) "
            "VALUES (?, 'tool:test', ?, ?, ?, ?, 'new')",
            (f"kind_{i}", f"summary {i}", f"fp-{i}", now_iso, now_iso),
        )


class TestInflationFixturesStayWithinBudget:
    """節の内部の無制限箇所を実際に膨張させても、宣言予算内に収まることを検証する"""

    def test_many_heartbeat_active_activities_stays_within_budget(self, temp_db):
        conn = get_connection()
        try:
            domain_tag_id = _seed_domain_tag(conn, "inflation-test")
            _seed_many_heartbeat_activities(conn, 1000, domain_tag_id)
            conn.commit()
        finally:
            conn.close()

        result = checkin_notices_service._build_overview(None)["dashboard"]

        assert len(result) <= config.INJECTION_BUDGET_ACTIVITIES_CHARS, (
            f"1000件のheartbeat activityでdashboardが予算超過（実測{len(result)}字）"
        )

    def test_many_signal_kinds_stays_within_budget(self, temp_db, monkeypatch):
        monkeypatch.delenv("CALM_BETA", raising=False)  # noticesをシグナル節だけにする
        conn = get_connection()
        try:
            _seed_many_signal_kinds(conn, 1000)
            conn.commit()
        finally:
            conn.close()

        result = checkin_notices_service._build_overview(None)["notices"]

        assert len(result) <= config.INJECTION_BUDGET_SIGNALS_CHARS, (
            f"1000種のsignal kindでnoticesが予算超過（実測{len(result)}字）"
        )
