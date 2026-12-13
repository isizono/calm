"""利用の記録（telemetry）は CALM_TELEMETRY を有効にしたときだけ書く。"""
import pytest

from src.db import get_connection
from src.middleware import destination_middleware
from src.services import precedent_pull_service, search_service
from src.services.search_health_service import check_search_health

_TABLES = (
    "search_telemetry",
    "fetch_telemetry",
    "injection_telemetry",
    "precedent_telemetry",
    "destination_telemetry",
)


def _write_all() -> None:
    """全ての書き込み口を1回ずつ呼び、書込の完了を待つ。"""
    threads = [
        search_service._record_telemetry_async(
            "search_telemetry", {"query": "q", "parameters": "{}", "result_count": 0}
        ),
        search_service._record_telemetry_async("fetch_telemetry", {"tool": "t", "items_json": "[]"}),
        *search_service._record_injection_telemetry_async(
            "add_logs", "log", 1, [{"type": "decision", "id": 1, "rank": 1, "similarity": 0.9}], "s"
        ),
        precedent_pull_service._record_precedent_telemetry_async("c", {}, "enumerated", {}, 0, 0),
    ]
    destination_middleware._record_outcomes("check_in", [("goal", ("no_candidates", 0))])
    for thread in threads:
        if thread is not None:
            thread.join(timeout=5.0)


def _counts() -> dict[str, int]:
    conn = get_connection()
    try:
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in _TABLES}
    finally:
        conn.close()


@pytest.mark.parametrize("value", [None, "0", "false"])
def test_off_writes_nothing(temp_db, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("CALM_TELEMETRY")
    else:
        monkeypatch.setenv("CALM_TELEMETRY", value)

    _write_all()

    assert _counts() == dict.fromkeys(_TABLES, 0)


@pytest.mark.parametrize("value", ["1", "true"])
def test_on_writes_every_table(temp_db, monkeypatch, value):
    monkeypatch.setenv("CALM_TELEMETRY", value)

    _write_all()

    assert _counts() == dict.fromkeys(_TABLES, 1)


def test_index_inconsistency_is_detected_when_off(temp_db, monkeypatch):
    monkeypatch.delenv("CALM_TELEMETRY")
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO search_index_fts (rowid, title, body) VALUES (?, ?, ?)",
            (987654, "orphan title", "orphan body"),
        )
        result = check_search_health(conn)
    finally:
        conn.close()

    assert result.index_unhealthy is True
