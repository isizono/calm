"""askを人に見せる側の設定（受け手・一度に見せる件数）と、get_asksの重要な順の並び。"""
import pytest

from src import config
from src.db import get_connection
from src.services import ask_service


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("auto", "auto"), ("orchestrator", "orchestrator"), (" Inbox ", "inbox"), ("board", "auto"), ("", "auto")],
)
def test_parse_ask_receiver_falls_back_to_auto(raw, expected):
    assert config._parse_ask_receiver(raw) == expected


@pytest.mark.parametrize(("raw", "expected"), [("3", 3), ("0", 0), ("-1", 0), ("25", 10), ("x", 3)])
def test_parse_ask_show_limit_clamps(raw, expected):
    assert config._parse_ask_show_limit(raw) == expected


def test_get_config_returns_ask_presentation(temp_db, monkeypatch):
    from src.main import get_config

    monkeypatch.setattr(config, "ASK_RECEIVER", "inbox")
    monkeypatch.setattr(config, "ASK_SHOW_LIMIT", 5)
    assert get_config()["ask_presentation"] == {"receiver": "inbox", "show_limit": 5}


def _activity(conn, title, status="pending"):
    return conn.execute(
        "INSERT INTO activities (title, description, status) VALUES (?, 'desc', ?)", (title, status)
    ).lastrowid


def _ask(conn, question, blocks, kind="ask"):
    result = ask_service.add_ask_with_conn(conn, question, blocks, ["domain:order-test"], kind=kind)
    assert "error" not in result, result
    conn.commit()
    return result["id"]


def test_importance_order_puts_blocking_and_repeated_asks_first(temp_db):
    conn = get_connection()
    try:
        live = _activity(conn, "[作業] 動いている")
        done = _activity(conn, "[作業] 終わった")
        conn.commit()
        blocking = _ask(conn, "動いている作業を止める問い", [live])
        repeated = _ask(conn, "繰り返し積まれた問い", [done])
        _ask(conn, "繰り返し積まれた問い", [done])
        meta = _ask(conn, "meta: 配置の判断", None, kind="meta")
        newest = _ask(conn, "一番新しい問い", [done])
        conn.execute("UPDATE activities SET status = 'completed' WHERE id = ?", (done,))
        conn.commit()

        recent = ask_service.get_asks_with_conn(conn)
        important = ask_service.get_asks_with_conn(conn, order="importance")
    finally:
        conn.close()

    assert [a["id_raw"] for a in recent["asks"]][0] == newest
    ids = [a["id_raw"] for a in important["asks"]]
    assert ids[0] == blocking
    assert ids[1] == repeated
    assert ids[2:] == [newest, meta]
    assert important["total_count"] == recent["total_count"] == 4


def test_unknown_order_is_validation_error(temp_db):
    result = ask_service.get_asks(order="oldest")
    assert result["error"]["code"] == "VALIDATION_ERROR"


def test_get_asks_tool_passes_order_through(temp_db):
    from src.main import get_asks

    conn = get_connection()
    try:
        live = _activity(conn, "[作業] 動いている")
        done = _activity(conn, "[作業] 終わった")
        conn.commit()
        blocking = _ask(conn, "動いている作業を止める問い", [live])
        newer = _ask(conn, "新しい問い", [done])
        conn.execute("UPDATE activities SET status = 'completed' WHERE id = ?", (done,))
        conn.commit()
    finally:
        conn.close()

    assert get_asks()["asks"][0]["id_raw"] == newer
    assert get_asks(order="importance")["asks"][0]["id_raw"] == blocking
