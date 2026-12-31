"""記録の書き込みが、途中で別の接続の書き込みと重なっても落ちないこと。"""
import sqlite3

import pytest

from src.db import get_connection, get_db_path
from src.services import (
    ask_service,
    decision_service,
    discussion_log_service,
    retract_service,
)
from src.services.topic_service import add_topic


@pytest.fixture
def topic_id(temp_db, monkeypatch):
    monkeypatch.setattr("src.services.embedding_service._ensure_initialized", lambda *a, **k: False)
    return add_topic(title="t", description="d", tags=["domain:test"])["topic_id"]


def _write_from_elsewhere_before(monkeypatch, module, statement: str) -> list[str]:
    """moduleの接続がstatementを打つ直前に、別の接続で1回だけ書き込む。結果（wrote/locked）を返す。"""
    outcome: list[str] = []
    db_path = get_db_path()

    def cut_in(sql: str) -> None:
        if outcome or not " ".join(sql.split()).startswith(statement):
            return
        other = sqlite3.connect(db_path, timeout=0)
        try:
            other.execute("UPDATE discussion_topics SET description = 'elsewhere'")
            other.commit()
            outcome.append("wrote")
        except sqlite3.OperationalError:
            outcome.append("locked")
        finally:
            other.close()

    def connect(*args, **kwargs):
        conn = get_connection(*args, **kwargs)
        conn.set_trace_callback(cut_in)
        return conn

    monkeypatch.setattr(module, "get_connection", connect)
    return outcome


def test_add_decisions_waits_its_turn(topic_id, monkeypatch):
    outcome = _write_from_elsewhere_before(monkeypatch, decision_service, "INSERT INTO decisions")
    result = decision_service.add_decisions([{"topic_id": topic_id, "decision": "決めた", "reason": "理由"}])
    assert result.get("errors") == [] and len(result["created"]) == 1
    assert outcome == ["locked"]


def test_add_logs_waits_its_turn(topic_id, monkeypatch):
    outcome = _write_from_elsewhere_before(monkeypatch, discussion_log_service, "INSERT INTO discussion_logs")
    result = discussion_log_service.add_logs([{"topic_id": topic_id, "content": "書いた"}])
    assert result.get("errors") == [] and len(result["created"]) == 1
    assert outcome == ["locked"]


def test_retract_waits_its_turn(topic_id, monkeypatch):
    log_id = discussion_log_service.add_logs([{"topic_id": topic_id, "content": "消す"}])["created"][0]["log_id"]
    outcome = _write_from_elsewhere_before(monkeypatch, retract_service, "UPDATE discussion_logs")
    result = retract_service.retract("log", [log_id])
    assert result.get("errors") == [] and result["success"]
    assert outcome == ["locked"]


def test_answer_ask_waits_its_turn(topic_id, monkeypatch):
    ask = ask_service.add_ask("どうするか", None, ["domain:test"], kind="meta")
    outcome = _write_from_elsewhere_before(monkeypatch, ask_service, "UPDATE asks")
    assert ask_service.answer_ask(ask["id"], "こうする").get("status") == "answered"
    assert outcome == ["locked"]


def test_withdraw_ask_waits_its_turn(topic_id, monkeypatch):
    ask = ask_service.add_ask("どうするか", None, ["domain:test"], kind="meta")
    outcome = _write_from_elsewhere_before(monkeypatch, ask_service, "UPDATE asks")
    assert ask_service.withdraw_ask(ask["id"], "要らなくなった").get("status") == "withdrawn"
    assert outcome == ["locked"]


def test_promote_reports_why_the_decision_was_not_written(topic_id, monkeypatch):
    """書き込みの順番が来なかったときは、わけを返して問いを振り分け待ちに残す。"""
    ask = ask_service.add_ask("どうするか", None, ["domain:test"], kind="meta")
    ask_service.answer_ask(ask["id"], "こうする")

    def connect_without_waiting():
        conn = get_connection()
        conn.execute("PRAGMA busy_timeout=0")
        return conn

    monkeypatch.setattr(decision_service, "get_connection", connect_without_waiting)
    other = sqlite3.connect(get_db_path())
    try:
        other.execute("BEGIN IMMEDIATE")
        result = ask_service.triage_ask(ask["id"], "promote", decision="こうする", reason="理由", topic_id=topic_id)
    finally:
        other.close()
    assert "database is locked" in result["error"]["message"]
    assert ask_service.get_asks(ids=[ask["id"]], status=None)["asks"][0]["status"] == "answered"
