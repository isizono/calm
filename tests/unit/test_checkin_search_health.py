"""check_inのenv.noticesの検索健全性節のテスト

tests/unit/test_search_health_service.py が check_search_health() 自体の閾値判定を
検証するのに対し、本ファイルは節側（1行注意の文言・signal_events書込・
繰り返し組んでも重複しないdedup）を検証する。
"""
import json
from datetime import UTC, datetime, timedelta

from src.db import get_connection
from src.services import checkin_notices_service


def _seed_many(conn, count: int, *, degraded: bool, qe_expansions: list, start_days_ago: float = 0.1,
               step_seconds: float = 1.0) -> None:
    for i in range(count):
        days_ago = start_days_ago - (i * step_seconds) / 86400
        ts = (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S.%f")
        diagnostics = {"degraded": degraded, "qe_expansions": qe_expansions}
        conn.execute(
            "INSERT INTO search_telemetry (query, parameters, result_count, diagnostics_json, timestamp) "
            "VALUES (?, ?, ?, ?, ?)",
            (json.dumps("q"), json.dumps({}), 0, json.dumps(diagnostics), ts),
        )


def _signal_rows(conn, source: str) -> list[dict]:
    rows = conn.execute(
        "SELECT kind, summary, status, occurrence_count FROM signal_events WHERE source = ?",
        (source,),
    ).fetchall()
    return [dict(r) for r in rows]


def test_healthy_state_yields_no_warning_and_no_signal(temp_db):
    conn = get_connection()
    try:
        _seed_many(conn, 20, degraded=False, qe_expansions=["x"])
        conn.commit()

        text = checkin_notices_service._build_search_health_section(conn)
        assert text == ""
        assert _signal_rows(conn, "hook:search_health") == []
    finally:
        conn.close()


def test_degraded_over_threshold_yields_one_line_warning_and_signal(temp_db):
    conn = get_connection()
    try:
        _seed_many(conn, 5, degraded=True, qe_expansions=["x"], start_days_ago=0.1)
        _seed_many(conn, 15, degraded=False, qe_expansions=["x"], start_days_ago=0.2)
        conn.commit()

        text = checkin_notices_service._build_search_health_section(conn)

        assert text.count("\n") == 1  # 1行の注意（末尾改行のみ）

        rows = _signal_rows(conn, "hook:search_health")
        assert len(rows) == 1
        assert rows[0]["kind"] == "machine_error"
        assert rows[0]["status"] == "new"
        assert rows[0]["occurrence_count"] == 1
    finally:
        conn.close()


def test_qe_dead_yields_warning_and_signal(temp_db):
    conn = get_connection()
    try:
        _seed_many(conn, 25, degraded=False, qe_expansions=[])
        conn.commit()

        text = checkin_notices_service._build_search_health_section(conn)

        assert text.count("\n") == 1  # 1行の注意（末尾改行のみ）
        rows = _signal_rows(conn, "hook:search_health")
        assert len(rows) == 1
    finally:
        conn.close()


def test_both_degraded_and_qe_unhealthy_yields_two_signals(temp_db):
    """縮退とクエリ拡張停止が同時に閾値超過したとき、signal_eventsに2行（summaryが別）記録される。
    注意文自体は1行のまま（両方の警告が同じ行に結合される）。
    """
    conn = get_connection()
    try:
        _seed_many(conn, 10, degraded=True, qe_expansions=[], start_days_ago=0.1)
        _seed_many(conn, 20, degraded=False, qe_expansions=[], start_days_ago=0.2)
        conn.commit()

        text = checkin_notices_service._build_search_health_section(conn)

        assert text.count("\n") == 1  # 2つの異常でも注意は1行に集約される

        rows = _signal_rows(conn, "hook:search_health")
        assert len(rows) == 2
        assert len({r["summary"] for r in rows}) == 2
    finally:
        conn.close()


def test_insufficient_sample_count_yields_no_warning(temp_db):
    conn = get_connection()
    try:
        _seed_many(conn, 10, degraded=True, qe_expansions=[])
        conn.commit()

        text = checkin_notices_service._build_search_health_section(conn)
        assert text == ""
        assert _signal_rows(conn, "hook:search_health") == []
    finally:
        conn.close()


def test_repeated_builds_in_same_degraded_state_do_not_duplicate_signal(temp_db):
    """同じ劣化状態が続く間に何度組んでも、signal_eventsの行は増えずoccurrence_countが伸びる"""
    conn = get_connection()
    try:
        _seed_many(conn, 5, degraded=True, qe_expansions=["x"], start_days_ago=0.1)
        _seed_many(conn, 15, degraded=False, qe_expansions=["x"], start_days_ago=0.2)
        conn.commit()

        checkin_notices_service._build_search_health_section(conn)
        checkin_notices_service._build_search_health_section(conn)
        checkin_notices_service._build_search_health_section(conn)

        rows = _signal_rows(conn, "hook:search_health")
        assert len(rows) == 1
        assert rows[0]["occurrence_count"] == 3
    finally:
        conn.close()


def test_degraded_warning_survives_full_compose_pipeline(temp_db):
    """env全体の組み立て（compose()経由の全節の合成）でも
    search_healthの1行注意とsignal_events書込が失われないことを確認する。
    """
    conn = get_connection()
    try:
        _seed_many(conn, 5, degraded=True, qe_expansions=["x"], start_days_ago=0.1)
        _seed_many(conn, 15, degraded=False, qe_expansions=["x"], start_days_ago=0.2)
        conn.commit()
    finally:
        conn.close()

    context = checkin_notices_service._build_overview()["notices"]

    assert "検索品質の劣化" in context

    conn = get_connection()
    try:
        rows = _signal_rows(conn, "hook:search_health")
    finally:
        conn.close()
    assert len(rows) == 1
