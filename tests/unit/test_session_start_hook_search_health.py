"""hooks/session_start_hook.py の search_health セクションのテスト

tests/unit/test_search_health_service.py が check_search_health() 自体の閾値判定を
検証するのに対し、本ファイルはhook側の配線（1行注意の文言・signal_events書込・
再起動しても重複しないdedup）をin-process importで検証する。
"""
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hooks import session_start_hook
from src.db import get_connection

_REPO_ROOT = Path(__file__).resolve().parents[2]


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

        text = session_start_hook._build_search_health_section(conn)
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

        text = session_start_hook._build_search_health_section(conn)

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

        text = session_start_hook._build_search_health_section(conn)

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

        text = session_start_hook._build_search_health_section(conn)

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

        text = session_start_hook._build_search_health_section(conn)
        assert text == ""
        assert _signal_rows(conn, "hook:search_health") == []
    finally:
        conn.close()


def test_repeated_builds_in_same_degraded_state_do_not_duplicate_signal(temp_db):
    """同じ劣化状態が続く間に何度hookを起動しても、signal_eventsの行は増えずoccurrence_countが伸びる"""
    conn = get_connection()
    try:
        _seed_many(conn, 5, degraded=True, qe_expansions=["x"], start_days_ago=0.1)
        _seed_many(conn, 15, degraded=False, qe_expansions=["x"], start_days_ago=0.2)
        conn.commit()

        session_start_hook._build_search_health_section(conn)
        session_start_hook._build_search_health_section(conn)
        session_start_hook._build_search_health_section(conn)

        rows = _signal_rows(conn, "hook:search_health")
        assert len(rows) == 1
        assert rows[0]["occurrence_count"] == 3
    finally:
        conn.close()


def test_degraded_warning_survives_full_compose_pipeline(temp_db):
    """_build_session_context()（compose()経由の全セクション合成）でも
    search_healthの1行注意とsignal_events書込が失われないことを確認する。

    _build_search_health_section単体呼び出しのテストでは、他セクションの
    処理やcompose()のセクション単位try/exceptを経由しない。本テストは
    実際にSessionStartが注入する最終文字列にこの1行が含まれることを保証する。
    """
    conn = get_connection()
    try:
        _seed_many(conn, 5, degraded=True, qe_expansions=["x"], start_days_ago=0.1)
        _seed_many(conn, 15, degraded=False, qe_expansions=["x"], start_days_ago=0.2)
        conn.commit()
    finally:
        conn.close()

    context = session_start_hook._build_session_context()

    assert "検索品質の劣化" in context

    conn = get_connection()
    try:
        rows = _signal_rows(conn, "hook:search_health")
    finally:
        conn.close()
    assert len(rows) == 1


def test_index_inconsistency_yields_one_line_warning_and_signal(temp_db):
    """全文索引に孤立行があれば、telemetryのサンプルが無くても1行の注意とsignalが出る"""
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO search_index_fts (rowid, title, body) VALUES (?, ?, ?)",
            (987654, "orphan title", "orphan body"),
        )
        conn.commit()

        text = session_start_hook._build_search_health_section(conn)

        assert text.count("\n") == 1
        assert "全文索引の不整合" in text
        assert "diagnostics_json" not in text
        # 案内が名指す作り直しのスクリプトが実在する（案内と保守スクリプトの食い違いで落ちる）
        scripts = re.findall(r"scripts/[A-Za-z0-9_]+\.py", text)
        assert scripts == ["scripts/rebuild_search_index_fts.py"]
        assert all((_REPO_ROOT / s).is_file() for s in scripts)
        assert "retract" not in text
        rows = _signal_rows(conn, "hook:search_health")
        assert [r["summary"] for r in rows] == ["全文索引にsearch_indexと合わない行がある"]
    finally:
        conn.close()


def test_retracted_leftover_hint_names_records_and_the_rebuild_script(temp_db):
    """取り下げ済みで索引に残る記録があれば、一度に消せる保守スクリプトと対象の記録を出す"""
    from src.services.material_service import add_material

    m = add_material(title="m1", content="body", tags=["domain:test"], source="test")["material_id"]
    conn = get_connection()
    try:
        conn.execute("UPDATE materials SET retracted_at = '2026-01-01 00:00:00' WHERE id = ?", (m,))
        conn.commit()

        text = session_start_hook._build_search_health_section(conn)

        assert text.count("\n") == 1
        assert f"material {m}" in text
        scripts = re.findall(r"scripts/[A-Za-z0-9_]+\.py", text)
        assert scripts == ["scripts/rebuild_search_index_fts.py"]
    finally:
        conn.close()


def test_all_unhealthy_line_fits_section_budget(temp_db):
    """縮退・クエリ拡張停止・索引の2種の不整合が同時に出ても、注意は予算に収まり切り詰められない"""
    from src import config
    from src.services.material_service import add_material

    conn = get_connection()
    try:
        _seed_many(conn, 10, degraded=True, qe_expansions=[], start_days_ago=0.1)
        _seed_many(conn, 20, degraded=False, qe_expansions=[], start_days_ago=0.2)
        # 記録のidを5桁にして、対象の列挙が長い場合を作る
        conn.execute("DELETE FROM sqlite_sequence WHERE name = 'materials'")
        conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('materials', 99990)")
        conn.commit()
        ids = [
            add_material(title=f"m{i}", content="body", tags=["domain:test"], source="test")["material_id"]
            for i in range(5)
        ]
        conn.execute(
            "INSERT INTO search_index_fts (rowid, title, body) VALUES (?, ?, ?)",
            (987654, "orphan title", "orphan body"),
        )
        conn.execute(
            "UPDATE materials SET retracted_at = '2026-01-01 00:00:00' WHERE id IN ({})".format(
                ",".join("?" * len(ids))
            ),
            ids,
        )
        conn.commit()

        text = session_start_hook._build_search_health_section(conn)

        assert ids[0] > 99990
        assert f"material {ids[0]}" in text
        assert "diagnostics_json" in text
        assert len(text) <= config.INJECTION_BUDGET_SEARCH_HEALTH_CHARS
        assert "ほか" in text
    finally:
        conn.close()


def _plant_fts_orphan(conn) -> None:
    conn.execute(
        "INSERT INTO search_index_fts (rowid, title, body) VALUES (?, ?, ?)",
        (987654, "orphan title", "orphan body"),
    )
    conn.commit()


def test_index_scan_is_skipped_within_interval_after_clean_check(temp_db):
    """前回の照合が0件なら、間隔内の次の起動では索引を照合しない（全件走査を起動のたびにしない）"""
    from src.services.search_health_service import search_index_check_state_path

    conn = get_connection()
    try:
        assert session_start_hook._build_search_health_section(conn) == ""
        state_path = search_index_check_state_path(temp_db)
        assert json.loads(state_path.read_text(encoding="utf-8"))["fts_orphan"] == 0

        _plant_fts_orphan(conn)
        assert session_start_hook._build_search_health_section(conn) == ""

        # 前回の照合を間隔より前にずらすと、次の起動で照合して注意を出す
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["checked_at"] = (datetime.now(UTC) - timedelta(days=30)).isoformat()
        state_path.write_text(json.dumps(state), encoding="utf-8")
        text = session_start_hook._build_search_health_section(conn)
        assert "対応行の無い行1件" in text
    finally:
        conn.close()


def test_index_is_rechecked_every_start_while_unhealthy(temp_db):
    """不整合を見つけた後は毎回照合し、直せば次の起動で注意が消える"""
    from src.services.search_health_service import rebuild_search_index_fts_with_conn

    conn = get_connection()
    try:
        _plant_fts_orphan(conn)
        assert "対応行の無い行1件" in session_start_hook._build_search_health_section(conn)
        assert "対応行の無い行1件" in session_start_hook._build_search_health_section(conn)

        rebuild_search_index_fts_with_conn(conn)
        conn.commit()
        assert session_start_hook._build_search_health_section(conn) == ""
    finally:
        conn.close()
