"""決定を書いた直後に、近い生きた決定との関係を選ばせる欄のテスト

候補の絞り方（同じ話題か同じ領域・有効なものだけ）、返事で置き換えの印が張られること、返事を待つ道と
返さなかった分の数え方、窓の識別が無い呼び出しでも1回で返せることを見る。
"""
import asyncio
import contextlib
import json

import pytest
from fastmcp import Client
from fastmcp.tools import ToolResult

import src.services.embedding_service as emb
from src.db import get_connection
from src.main import mcp
from src.middleware import warning_middleware
from src.services import (
    mechanism_status_service,
    near_decision_service,
    session_ledger_service,
    warning_service,
)
from src.services.decision_service import add_decisions
from src.services.relation_service import add_relation, remove_relation
from src.services.retract_service import retract
from src.services.topic_service import add_topic


@pytest.fixture(autouse=True)
def _db(temp_db, monkeypatch):
    """「天気」を含む記録だけが遠く、ほかの記録は互いに近い。"""
    monkeypatch.setattr(warning_middleware, "HOOKS_CARRY_STOPS", True)
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: True)
    monkeypatch.setattr(emb, "_backfill_done", True)
    monkeypatch.setattr(
        emb, "_encode_batch",
        lambda texts, prefix: [([0.0, 1.0] if "天気" in t else [1.0, 0.0]) + [0.0] * 382 for t in texts],
    )


def _sql(query: str, *params):
    with contextlib.closing(get_connection()) as conn:
        rows = conn.execute(query, params).fetchall()
        conn.commit()
        return rows


def _topic(tag: str = "domain:test") -> int:
    return add_topic(title=f"話題{tag}", description="d", tags=[tag])["topic_id"]


def _write(topic: int, *texts: str, session: str | None = "win", offer: bool = True, **extra) -> list[dict]:
    result = add_decisions(
        [{"topic_id": topic, "decision": t, "title": t, "reason": "r", **extra} for t in texts],
        caller_session_id=session, ask_relations=offer,
    )
    assert not result["errors"], result["errors"]
    return result["created"]


def _old(topic: int, text: str, **extra) -> int:
    return _write(topic, text, offer=False, **extra)[0]["decision_id"]


CLAUDE = {"decided_by": "claude", "question": "どうする？", "chosen": "この形"}


def _reply(warning_id: int, verdict: str, session: str | None = "win") -> dict:
    with contextlib.closing(get_connection()) as conn:
        out = warning_service.reply(conn, warning_id, verdict, "理由", session)
        conn.commit()
    return out


def _head(session: str = "win") -> str:
    result = ToolResult(structured_content={"ok": True})
    warning_middleware.deliver(session, result)
    return result.structured_content.get("warnings_text", "")


def _replaced(new: int, old: int) -> bool:
    return bool(_sql(
        "SELECT 1 FROM decision_supersedes WHERE source_id = ? AND target_id = ? AND kind = 'replaces'", new, old
    ))


def _candidates(created: dict) -> list[int]:
    return [c["decision_id"] for c in created.get("near_decisions", {}).get("candidates", [])]


def test_near_living_decision_is_asked_even_without_any_partner_activity():
    topic = _topic()
    old = _old(topic, "区切りはタブ")

    (created,) = _write(topic, "区切りはカンマに変える")

    assert created["conflict_check"] == {"result": "いなかった"}
    (candidate,) = created["near_decisions"]["candidates"]
    assert candidate["decision_id"] == old and candidate["title"] == "区切りはタブ"
    head = _head()
    assert head.startswith("⚠️ [近い決定との関係]")
    assert f'warning_id={candidate["warning_id"]}, verdict="supersede | compatible | off_target"' in head


def test_candidates_are_living_near_decisions_of_the_same_topic_or_domain():
    topic, same_domain, other_domain = _topic(), _topic(), _topic("domain:other")
    in_topic, in_domain = _old(topic, "同じ話題"), _old(same_domain, "同じ領域の別の話題")
    _old(other_domain, "別の領域")
    _old(topic, "天気の話")
    retracted, replaced = _old(topic, "取り下げた"), _old(topic, "置き換えられた")
    retract("decision", [retracted])
    replacer = _old(topic, "置き換えた", supersedes=[replaced])

    (created,) = _write(topic, "新しい決定")

    assert set(_candidates(created)) == {in_topic, in_domain, replacer}


def test_decisions_written_together_and_declared_replacements_are_not_asked():
    topic = _topic()
    old = _old(topic, "前の形")

    created = _write(topic, "今の形その1", "今の形その2", supersedes=[old])

    assert all("near_decisions" not in c for c in created)


def test_replying_supersede_marks_only_that_decision_and_stops_asking():
    topic = _topic()
    a, b = _old(topic, "やり方A", ask=CLAUDE), _old(topic, "やり方B", ask=CLAUDE)
    (created,) = _write(topic, "やり方C")
    slot = {c["decision_id"]: c["warning_id"] for c in created["near_decisions"]["candidates"]}

    assert _reply(slot[a], "supersede")["supersedes"] == [a]
    assert _replaced(created["decision_id"], a) and not _replaced(created["decision_id"], b)
    assert "やり方A" not in _head() and "やり方B" in _head()

    assert "supersedes" not in _reply(slot[b], "off_target")
    assert not _replaced(created["decision_id"], b)
    assert _head() == ""


def test_rewriting_the_reply_removes_the_mark():
    topic = _topic()
    old = _old(topic, "前", ask=CLAUDE)
    (created,) = _write(topic, "後")
    wid = created["near_decisions"]["candidates"][0]["warning_id"]
    _reply(wid, "supersede")

    assert _reply(wid, "compatible")["supersedes_removed"] == [old]
    assert not _replaced(created["decision_id"], old)


@pytest.mark.parametrize("verdict", ["conflict", "unverifiable", "in_conversation"])
def test_only_the_three_relations_are_accepted(verdict):
    topic = _topic()
    _old(topic, "前")
    (created,) = _write(topic, "後")
    _head()

    with pytest.raises(ValueError, match="supersede, compatible, off_target"):
        _reply(created["near_decisions"]["candidates"][0]["warning_id"], verdict)


def test_mark_put_by_add_relation_settles_the_slot_and_removing_it_reopens():
    topic = _topic()
    old = _old(topic, "前")
    (created,) = _write(topic, "後")
    pair = ("decision", created["decision_id"], [{"type": "decision", "ids": [old]}])

    add_relation(*pair, relation_type="supersedes")
    assert _head() == ""
    remove_relation(*pair, relation_type="supersedes")
    assert "「前」" in _head()
    retract("decision", [created["decision_id"]])
    assert _head() == ""


def test_window_closing_without_a_reply_is_counted_once_per_slot():
    _sql("INSERT INTO sessions (session_id, id_kind, harness) VALUES ('win', 'bridge', 'claude_code')")
    topic = _topic()
    old = _old(topic, "前")
    (created,) = _write(topic, "後")
    _head()
    _sql("UPDATE warnings SET read_at = CURRENT_TIMESTAMP")

    with contextlib.closing(get_connection()) as conn:
        for _ in range(2):
            session_ledger_service.count_on_close(conn, "win", expired=False)
        conn.commit()
        stats = warning_service.outcome_stats(conn)

    ((summary, refs),) = _sql("SELECT summary, refs FROM signal_events WHERE kind = 'custom:unanswered_warning'")
    assert "「後」" in summary and "「前」" in summary
    assert {r["id"] for r in json.loads(refs)} == {created["decision_id"], old}
    assert stats["near_decisions"] == {"opened": 1, "outcomes": {"missed": 1}, "limit": 3}
    assert stats["by_window"] == {}


def test_human_decision_is_labelled_so_the_writer_does_not_override_it():
    topic = _topic()
    _old(topic, "人の決めた形", ask={"decided_by": "human", "question": "どうする？", "chosen": "この形"})

    _write(topic, "Claudeの決めた形")

    assert "「人の決めた形」（人が決めた・" in _head()


def test_many_unrelated_replies_narrow_the_candidates_to_the_nearest():
    topic = _topic()
    for i in range(4):
        _old(topic, f"前{i}")
    for i in range(4):
        (created,) = _write(topic, f"後{i}")
        for c in created["near_decisions"]["candidates"]:
            _reply(c["warning_id"], "off_target")

    (created,) = _write(topic, "最後")

    assert len(_candidates(created)) == 1


def test_warning_partners_do_not_see_the_relation_replies_as_the_writers_answer():
    topic = _topic()
    _old(topic, "前")
    (created,) = _write(topic, "後")
    _reply(created["near_decisions"]["candidates"][0]["warning_id"], "compatible")

    with contextlib.closing(get_connection()) as conn:
        assert warning_service._replies(conn, created["decision_id"]) == []


def test_slots_are_counted_apart_from_the_conflict_warnings():
    topic = _topic()
    _old(topic, "前")
    _write(topic, "後")
    _head()

    def total(name: str) -> int:
        (item,) = mechanism_status_service.get_status(name)["mechanisms"]
        return item["delivered"]["total"]

    assert total("decision-relations") == 1
    assert total("warnings") == 0


def test_nothing_is_asked_while_the_embedding_server_is_down(monkeypatch):
    topic = _topic()
    _old(topic, "前")
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: False)
    monkeypatch.setattr(emb, "_server_initialized", False)

    assert "near_decisions" not in _write(topic, "後")[0]


def _call(tool: str, args: dict) -> dict:
    async def run():
        async with Client(mcp) as client:
            return (await client.call_tool(tool, args)).structured_content

    return asyncio.run(run())


def test_unidentified_window_gets_everything_in_the_write_response_and_can_reply(monkeypatch):
    monkeypatch.setattr("src.main.get_caller_session_id", lambda: None)
    monkeypatch.setattr(warning_middleware, "get_caller_session_id", lambda: None)
    topic = _topic()
    old = _old(topic, "前", ask=CLAUDE)

    created = _call("add_decisions", {"items": [{"topic_id": topic, "decision": "後", "reason": "r"}]})["created"][0]
    near = created["near_decisions"]
    wid = near["candidates"][0]["warning_id"]

    assert near["note"].startswith("⚠️ [近い決定との関係]") and f"warning_id={wid}" in near["note"]
    assert _sql("SELECT missed_cause FROM warnings WHERE id = ?", wid)[0][0] == "unknown_no_identity"
    assert _call("reply_warning", {"warning_id": wid, "verdict": "supersede", "reason": "やめた"})["supersedes"] == [old]
    assert _replaced(created["decision_id"], old)
    with contextlib.closing(get_connection()) as conn:
        assert near_decision_service.stats(conn)["outcomes"] == {"supersede": 1}


def test_the_write_response_itself_starts_with_the_question():
    topic = _topic()
    _old(topic, "前")

    result = _call("add_decisions", {"items": [{"topic_id": topic, "decision": "後", "reason": "r"}]})

    assert next(iter(result)) == "warnings_text"
    assert result["pending_warnings"] == [c["warning_id"] for c in result["created"][0]["near_decisions"]["candidates"]]


def test_record_only_caller_is_not_asked(monkeypatch):
    topic = _topic()
    _old(topic, "前")
    monkeypatch.setattr("src.main.is_record_only_caller", lambda: True)

    result = _call("add_decisions", {"items": [{"topic_id": topic, "decision": "後", "reason": "r"}]})

    assert "near_decisions" not in result["created"][0]


HUMAN = {"decided_by": "human", "question": "どうする？", "chosen": "この形"}


def test_human_decision_is_replaced_only_by_a_human_decision():
    topic = _topic()
    old = _old(topic, "人の決めた形", ask=HUMAN)

    (by_claude,) = _write(topic, "Claudeの決めた形")
    wid = by_claude["near_decisions"]["candidates"][0]["warning_id"]
    with pytest.raises(ValueError, match=rf"supersedes=\[{by_claude['decision_id']}, {old}\]"):
        _reply(wid, "supersede")
    assert not _replaced(by_claude["decision_id"], old)
    _reply(wid, "compatible")

    (by_human,) = _write(topic, "人が変えた形", ask=HUMAN)
    slot = {c["decision_id"]: c["warning_id"] for c in by_human["near_decisions"]["candidates"]}
    assert _reply(slot[old], "supersede")["supersedes"] == [old]


def test_unidentified_caller_cannot_reply_to_another_windows_slot():
    topic = _topic()
    old = _old(topic, "前")
    (created,) = _write(topic, "後")

    with pytest.raises(ValueError, match="決定を書いた窓だけ"):
        _reply(created["near_decisions"]["candidates"][0]["warning_id"], "supersede", session=None)
    assert not _replaced(created["decision_id"], old)


def test_asking_stops_after_one_more_time_once_the_turn_ended():
    topic = _topic()
    _old(topic, "前")
    (created,) = _write(topic, "後")
    _head()
    _sql("UPDATE warnings SET delivered_at = datetime('now', '-300 seconds'), "
         "last_shown_at = datetime('now', '-300 seconds')")
    with contextlib.closing(get_connection()) as conn:
        warning_service.count_unanswered(conn, ["win"], None)
        conn.commit()
    _sql("UPDATE warnings SET missed_at = datetime('now', '-200 seconds')")

    assert "「前」" in _head()
    assert _head() == ""
    wid = created["near_decisions"]["candidates"][0]["warning_id"]
    assert _reply(wid, "compatible")["verdict"] == "compatible"


def test_asking_stops_by_time_when_the_end_of_the_turn_is_unknown():
    topic = _topic()
    _old(topic, "前")
    _write(topic, "後")
    assert _head() != ""
    _sql("UPDATE warnings SET delivered_at = datetime('now', '-61 minutes')")

    assert _head() == ""


def test_repeated_question_is_short_and_bounded():
    topic = _topic()
    for i in range(3):
        _old(topic, f"前{i}")
    created = []
    for i in range(5):
        created += add_decisions(
            [{"topic_id": topic, "decision": f"後{i}" + "長い本文" * 500, "reason": "r"}],
            caller_session_id="win", ask_relations=True,
        )["created"]

    first, again = _head(), _head()

    limit = near_decision_service.SHOWN_LIMIT
    newest = [c["warning_id"] for c in created[-1]["near_decisions"]["candidates"]]
    assert all(f"警告{w}:" in first for w in newest)
    assert first.count("  警告") == again.count("  警告") == limit
    assert len(first) < 3000 and len(again) < 1500


def test_unidentified_batch_explains_how_to_reply_once():
    topic = _topic()
    _old(topic, "前")

    notes = [c["near_decisions"]["note"] for c in _write(topic, "後1", "後2", session=None)]

    assert ["返し方:" in n for n in notes] == [True, False]
    assert all("reply_warning(warning_id=" in n for n in notes)


def test_decision_with_no_mark_is_not_replaced_by_a_reply_alone():
    topic = _topic()
    old = _old(topic, "印の無い形")

    (created,) = _write(topic, "Claudeの決めた形")
    wid = created["near_decisions"]["candidates"][0]["warning_id"]
    assert "「印の無い形」（だれが決めたか印なし・" in _head()
    with pytest.raises(ValueError, match=r"印が無く.*add_relation"):
        _reply(wid, "supersede")
    assert not _replaced(created["decision_id"], old)

    add_relation("decision", created["decision_id"], [{"type": "decision", "ids": [old]}], relation_type="supersedes")
    assert _replaced(created["decision_id"], old)


def test_decision_with_no_mark_is_replaced_by_a_human_decision():
    topic = _topic()
    old = _old(topic, "印の無い形")

    (by_human,) = _write(topic, "人が変えた形", ask=HUMAN)

    assert _reply(by_human["near_decisions"]["candidates"][0]["warning_id"], "supersede")["supersedes"] == [old]
