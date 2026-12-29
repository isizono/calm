"""食い違う決定の組を決着まで追う: 人への問いを1件にまとめる・相手に結果を1行届ける・直していない窓に促す・照らし直す。"""
import contextlib
import importlib

import pytest
from fastmcp.tools import ToolResult

from src.db import get_connection
from src.middleware import warning_middleware
from src.services import (
    ask_service,
    conflict_service,
    session_handover_service,
    warning_service,
)
from src.services.activity_service import add_activity
from src.services.decision_service import add_decisions
from src.services.goal_service import set_goal
from src.services.relation_service import add_relation
from src.services.retract_service import retract
from src.services.topic_service import add_topic


@pytest.fixture(autouse=True)
def _auto(disable_embedding, monkeypatch, tmp_path):
    from hooks.hook_state import HookState

    monkeypatch.setattr(warning_middleware, "HOOKS_CARRY_STOPS", True)
    monkeypatch.setattr(HookState, "BASE_DIR", tmp_path)
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)


def _sql(query: str, *params):
    with contextlib.closing(get_connection()) as conn:
        rows = conn.execute(query, params).fetchall()
        conn.commit()
        return rows


def _activity(title: str) -> int:
    return add_activity(title, "d", ["domain:test"], check_in=False)["activity_id"]


def _session(session_id: str, activity: int | None) -> None:
    _sql(
        "INSERT INTO sessions (session_id, id_kind, cli_session_id, last_checkin_activity_id) VALUES (?, 'bridge', ?, ?)",
        session_id, f"cli-{session_id}", activity,
    )


@pytest.fixture
def line(temp_db):
    """同じ線に作業が3つあり、それぞれに窓がある。"""
    root = _activity("統合")
    acts = {k: _activity(t) for k, t in {"a": "priorityを足す", "b": "summaryを作る", "c": "exportを作る"}.items()}
    set_goal(root, {"new": {"handle": "line-c", "statement": "s", "conditions": [
        {"statement": k, "actor": "claude", "bound": {"type": "activity", "id": i}} for k, i in acts.items()
    ]}})
    for k, i in acts.items():
        _session(f"win-{k}", i)
    return {**acts, "topic": add_topic(title="todo", description="d", tags=["domain:test"])["topic_id"]}


def _decide(line, text: str, session: str, by: str | None = "human", **extra) -> dict:
    """by=None は、誰が決めたかの印の無い決定。"""
    item = {
        "topic_id": line["topic"], "title": text, "decision": text, "reason": f"{text}の理由",
        "ask": {"decided_by": by, "question": f"{text}？", "chosen": text}, **extra,
    }
    if by is None:
        del item["ask"]
    result = add_decisions([item], caller_session_id=session)
    assert not result.get("errors", result), result
    return result["created"][0]


def _pair(line, old_by: str | None = "human", new_by: str | None = "human") -> tuple[int, int]:
    """窓Bが先に「3項目だけ読む」を、窓Aが後に「priorityを足す」を決めた。"""
    old = _decide(line, "3項目だけ読む", "win-b", old_by)["decision_id"]
    return old, _decide(line, "priorityを足す", "win-a", new_by)["decision_id"]


def _warning(did: int, activity: int | None = None) -> int:
    where = "role = 'writer' AND near_decision_id IS NULL" if activity is None else f"role = 'partner' AND activity_id = {activity}"
    return _sql(f"SELECT id FROM warnings WHERE decision_id = ? AND {where} ORDER BY id DESC", did)[0][0]


def _reply(wid: int, verdict: str, session: str, against: int | None = None, reason: str = "理由") -> dict:
    with contextlib.closing(get_connection()) as conn:
        out = warning_service.reply(conn, wid, verdict, reason, session, against)
        conn.commit()
        return out


def _lines(session: str) -> str:
    result = ToolResult(structured_content={"ok": True})
    warning_middleware.deliver_conflicts(session, result)
    return result.structured_content.get("conflict_text", "")


def _end_turn(session: str) -> None:
    warning_service.count_unanswered_for_cli(f"cli-{session}", None)


def _asks(status: str = "open") -> list[dict]:
    return ask_service.get_asks(status=status, origin="inbox")["asks"]


# ---- 人への問い ----


def test_partner_conflict_after_writer_said_compatible_puts_one_question_in_the_inbox(line):
    old, new = _pair(line)
    _reply(_warning(new), "compatible", "win-a", reason="列を足すだけ")

    out = _reply(_warning(new, line["b"]), "conflict", "win-b", old, "3項目で数を決め打ちしている")

    assert out["conflict"]["ask"]["state"] == "filed"
    [ask] = _asks()
    assert "「3項目だけ読む」" in ask["question"] and "「priorityを足す」" in ask["question"]
    assert "列を足すだけ" in ask["context"] and "3項目で数を決め打ちしている" in ask["context"]
    assert {b["title"] for b in ask["blocks"]} == {"priorityを足す", "summaryを作る"}
    # 受け箱に置くだけで、会話の途中の窓には何も差し込まない
    assert _lines("win-a") == "" and _lines("win-b") == ""


def test_inbox_question_is_not_listed_in_a_new_window(line):
    old, new = _pair(line)
    _reply(_warning(new), "conflict", "win-a", old)

    with contextlib.closing(get_connection()) as conn:
        assert session_handover_service._open_ask_lines(conn) == []
        assert ask_service.get_asks_with_conn(conn, skip_conflicts=True)["total_count"] == 0
    assert len(_asks()) == 1


def test_later_reply_adds_its_story_to_the_same_question(line):
    old, new = _pair(line)
    _reply(_warning(new), "conflict", "win-a", old, "列が要る")

    out = _reply(_warning(new, line["c"]), "conflict", "win-c", old, "exportも3項目で読む")

    assert out["conflict"]["ask"]["state"] == "added"
    assert out["conflict"]["earlier_replies"] == [{"from": "作業「priorityを足す」の窓", "verdict": "食い違う", "reason": "列が要る"}]
    [ask] = _asks()
    assert "列が要る" in ask["context"] and "exportも3項目で読む" in ask["context"]
    assert "exportを作る" in {b["title"] for b in ask["blocks"]}


def test_reply_after_the_human_answered_returns_the_answer(line):
    old, new = _pair(line)
    ask_id = _reply(_warning(new), "conflict", "win-a", old)["conflict"]["ask"]["ask_id"]
    ask_service.answer_ask(ask_id, "後で決めた方に合わせる")

    out = _reply(_warning(new, line["b"]), "conflict", "win-b", old)

    assert out["conflict"]["ask"] == {"ask_id": ask_id, "state": "answered", "answer": "後で決めた方に合わせる"}
    assert _asks() == []
    row = _sql("SELECT first_seen_at, answered_at FROM asks WHERE id = ?", ask_id)[0]
    assert row[0] and row[1]


def test_pending_warning_shows_the_question_already_filed(line):
    old, new = _pair(line)
    _reply(_warning(new), "conflict", "win-a", old)

    with contextlib.closing(get_connection()) as conn:
        text = warning_service.render(warning_service.pending_for_session(conn, "win-b"))

    assert "もう人の受け箱に1件ある" in text
    assert "against=" in text


def test_human_decision_that_replaces_one_side_settles_the_question(line):
    old, new = _pair(line)
    ask_id = _reply(_warning(new), "conflict", "win-a", old)["conflict"]["ask"]["ask_id"]

    final = _decide(line, "priorityは別の表に持つ", "win-c", supersedes=[old])["decision_id"]

    row = _sql("SELECT status, promoted_decision_id FROM asks WHERE id = ?", ask_id)[0]
    assert tuple(row) == ("promoted", final)


def test_claude_decision_that_replaces_one_side_leaves_the_question_to_the_human(line):
    old, new = _pair(line)
    ask_id = _reply(_warning(new), "conflict", "win-a", old)["conflict"]["ask"]["ask_id"]

    other = _decide(line, "読む側を直す", "win-c", "claude")["decision_id"]
    add_relation("decision", other, [{"type": "decision", "ids": [old]}], relation_type="supersedes")

    assert _sql("SELECT status FROM asks WHERE id = ?", ask_id)[0][0] == "open"


def test_retracting_one_side_withdraws_the_question(line):
    old, new = _pair(line)
    ask_id = _reply(_warning(new), "conflict", "win-a", old)["conflict"]["ask"]["ask_id"]

    retract("decision", [new])

    assert _sql("SELECT status FROM asks WHERE id = ?", ask_id)[0][0] == "withdrawn"


def test_changing_the_only_conflict_reply_withdraws_and_changing_back_reopens(line):
    old, new = _pair(line)
    wid = _warning(new)
    ask_id = _reply(wid, "conflict", "win-a", old)["conflict"]["ask"]["ask_id"]

    _reply(wid, "compatible", "win-a", reason="読み直したら両立する")
    assert _sql("SELECT status FROM asks WHERE id = ?", ask_id)[0][0] == "withdrawn"

    again = _reply(wid, "conflict", "win-a", old)
    assert again["conflict"]["ask"]["ask_id"] == ask_id
    assert len(_asks()) == 1


def test_answer_recorded_without_replacing_asks_for_the_link(line):
    old, new = _pair(line)
    ask_id = _reply(_warning(new), "conflict", "win-a", old)["conflict"]["ask"]["ask_id"]

    created = _decide(line, "後の方に合わせる", "win-c", answers_asks=[ask_id], ask={"decided_by": "human"})

    assert "3項目だけ読む" in created["conflict_leftover"]
    assert "supersedes" in created["conflict_leftover"]


def test_failed_filing_keeps_the_reply_and_says_so(line, monkeypatch):
    old, new = _pair(line)
    monkeypatch.setattr(ask_service, "add_ask_with_conn", lambda *a, **k: {"error": {"code": "X", "message": "だめ"}})

    out = _reply(_warning(new), "conflict", "win-a", old)

    assert out["conflict"]["ask"] == {"state": "not_filed", "why": "だめ"}
    assert _sql("SELECT verdict FROM warnings WHERE id = ?", _warning(new))[0][0] == "conflict"
    _end_turn("win-a")
    assert "人への問いが受け箱にありません" in _lines("win-a")


# ---- 直す側と促し ----


def test_claude_side_fixes_itself_and_nothing_goes_to_the_human(line):
    old, new = _pair(line, old_by="claude")

    out = _reply(_warning(new, line["b"]), "conflict", "win-b", old)

    assert "3項目だけ読む" in out["conflict"]["next"] and f"supersedes=[{old}]" in out["conflict"]["next"]
    assert _asks() == []


def test_window_that_ends_without_fixing_is_nudged_once_per_turn_until_settled(line):
    old, new = _pair(line, old_by="claude")
    _reply(_warning(new, line["b"]), "conflict", "win-b", old)
    assert _lines("win-b") == ""  # 返事をしたターンの中では急かさない

    _end_turn("win-b")
    first = _lines("win-b")
    assert first.startswith("↪️ [食い違いの決着待ち]") and f"against={old}" in first
    assert _lines("win-b") == ""
    assert _lines("win-a") == ""  # 直す側ではない窓には出さない
    _end_turn("win-b")
    assert _lines("win-b") != ""

    _end_turn("win-b")
    _decide(line, "4項目読む", "win-b", "claude", supersedes=[old])
    assert _lines("win-b") == ""


def test_window_without_turn_end_is_nudged_after_a_while(line):
    old, new = _pair(line, old_by="claude")
    _reply(_warning(new, line["b"]), "conflict", "win-b", old)
    _sql("UPDATE conflict_pairs SET created_at = datetime('now', '-31 minutes')")

    assert _lines("win-b") != ""
    assert _lines("win-b") == ""


def test_both_claude_makes_the_later_writer_settle(line):
    old, new = _pair(line, "claude", "claude")

    out = _reply(_warning(new), "conflict", "win-a", old)

    assert f"supersedes=[{new}]" in out["conflict"]["next"] and "add_ask" in out["conflict"]["next"]
    assert _asks() == []
    # 進む方向の話として人に聞いた窓は、答えを待つ間は促さない
    ask_service.add_ask("どちらの形で進めるか？", [line["a"]], ["domain:test"], session_id="win-a")
    _end_turn("win-a")
    assert _lines("win-a") == ""
    _sql("UPDATE asks SET status = 'answered', answer_body = '後の方', answered_at = CURRENT_TIMESTAMP WHERE origin = 'inbox'")
    _end_turn("win-a")
    assert _lines("win-a") != ""


def test_fixing_side_saying_compatible_settles_the_pair(line):
    old, new = _pair(line, "claude", "claude")
    wid = _warning(new)
    _reply(wid, "conflict", "win-a", old)
    _end_turn("win-a")

    _reply(wid, "compatible", "win-a", old, "読み違えていた")

    assert _lines("win-a") == ""


# ---- 先に書いた作業への1行 ----


@pytest.mark.parametrize("verdict", ["conflict", "supersede"])
def test_later_writer_verdict_reaches_the_earlier_work_once(line, verdict):
    old, new = _pair(line)
    _reply(_warning(new), verdict, "win-a", old, "形が変わる")

    text = _lines("win-b")

    assert text.startswith("📌 [食い違いの確かめの結果]")
    assert "形が変わる" in text and "返事は要りません" in text
    assert _lines("win-b") == "" and _lines("win-a") == ""
    row = _sql("SELECT notice_session_id, notice_delivered_at FROM conflict_pairs")[0]
    assert row[0] == "win-b" and row[1]


def test_conflict_line_comes_after_pending_warnings(line):
    old, new = _pair(line)
    _reply(_warning(new), "conflict", "win-a", old)

    result = ToolResult(structured_content={"ok": True})
    warning_middleware.deliver_conflicts("win-b", result)
    warning_middleware.deliver("win-b", result)

    assert list(result.structured_content)[:2] == ["warnings_text", "conflict_text"]


# ---- 相手の決定を添える ----


def test_conflict_needs_the_other_decision(line):
    old, new = _pair(line)
    wid = _warning(new)
    with pytest.raises(ValueError, match="against"):
        _reply(wid, "conflict", "win-a")
    with pytest.raises(ValueError):
        _reply(wid, "conflict", "win-a", new)
    with pytest.raises(ValueError):
        _reply(wid, "conflict", "win-a", 9999)
    assert _sql("SELECT replied_at FROM warnings WHERE id = ?", wid)[0][0] is None

    out = _reply(wid, "conflict", "win-a", 0)
    assert "決定に残っていない" in out["conflict"]["next"]
    assert _asks() == []


def test_replaced_decision_is_refused_with_the_current_one(line):
    old, new = _pair(line)
    _decide(line, "4項目読む", "win-c", supersedes=[old])
    with pytest.raises(ValueError, match="4項目読む"):
        _reply(_warning(new), "conflict", "win-a", old)


def test_supersede_links_the_decisions_and_changing_the_reply_removes_the_link(line):
    old, new = _pair(line)
    edges = "SELECT source_id, target_id FROM decision_supersedes WHERE kind = 'replaces'"
    wid = _warning(new)

    _reply(wid, "supersede", "win-a", old)
    assert [tuple(r) for r in _sql(edges)] == [(new, old)]

    _reply(wid, "conflict", "win-a", old)
    assert _sql(edges) == []


def test_claude_decision_cannot_replace_a_human_one(line):
    old, new = _pair(line, new_by="claude")
    with pytest.raises(ValueError, match="人が決めた"):
        _reply(_warning(new), "supersede", "win-a", old)


# ---- 誰が決めたかの印が無い決定 ----


REPLACED = "SELECT source_id, target_id FROM decision_supersedes WHERE kind = 'replaces'"


@pytest.mark.parametrize("new_by", ["claude", None])
@pytest.mark.parametrize("old_by", ["human", None])
def test_reply_alone_never_retires_a_decision_the_human_may_have_made(line, old_by, new_by):
    old, new = _pair(line, old_by, new_by)
    wid = _warning(new)

    with pytest.raises(ValueError, match="人が決めた"):
        _reply(wid, "supersede", "win-a", old)

    assert _sql(REPLACED) == []
    assert _sql("SELECT replied_at FROM warnings WHERE id = ?", wid)[0][0] is None


def test_human_decision_can_replace_an_unmarked_one(line):
    old, new = _pair(line, None, "human")
    _reply(_warning(new), "supersede", "win-a", old)
    assert [tuple(r) for r in _sql(REPLACED)] == [(new, old)]


def test_unmarked_side_is_checked_before_it_is_retired_and_not_called_claudes(line):
    old, new = _pair(line, None, "human")

    text = _reply(_warning(new, line["b"]), "conflict", "win-b", old)["conflict"]["next"]

    assert "だれが決めたかの印が無く" in text and "add_ask" in text and "無効にせず" in text
    assert _asks() == [] and _sql(REPLACED) == []
    _end_turn("win-b")
    assert "だれが決めたかの印が無く" in _lines("win-b")


def test_result_line_does_not_call_an_unmarked_decision_claudes(line):
    old, new = _pair(line, None, "human")
    _reply(_warning(new), "conflict", "win-a", old)

    text = _lines("win-b")

    assert "だれが決めたかの印が無い" in text and "Claudeの判断" not in text


@pytest.mark.parametrize("old_by, new_by, fixing", [
    ("claude", None, "old"), (None, "claude", "new"), (None, None, "new"), ("human", None, "new"), (None, "human", "old"),
])
def test_claude_yields_to_unmarked_and_unmarked_yields_to_human(line, old_by, new_by, fixing):
    old, new = _pair(line, old_by, new_by)

    text = _reply(_warning(new), "conflict", "win-a", old)["conflict"]["next"]

    assert f"決定 {old if fixing == 'old' else new}「" in text
    assert "どちらもClaudeの判断" not in text


# ---- 近い決定との関係の欄と混ぜない ----


def _near_slot(new: int, old: int, session: str) -> int:
    _sql("INSERT INTO warnings (decision_id, near_decision_id, role, session_id, human_voice) VALUES (?, ?, 'writer', ?, 1)", new, old, session)
    return _sql("SELECT MAX(id) FROM warnings")[0][0]


def test_near_slot_needs_no_against_and_opens_no_pair(line):
    old, new = _pair(line)
    slot = _near_slot(new, old, "win-a")

    assert _reply(slot, "compatible", "win-a") == {"warning_id": slot, "verdict": "compatible"}

    assert _sql("SELECT COUNT(*) FROM conflict_pairs")[0][0] == 0


def test_nudge_points_at_the_conflict_warning_not_the_near_slot(line):
    old, new = _pair(line, "claude", "claude")
    wid = _warning(new)
    slot = _near_slot(new, old, "win-a")
    _reply(wid, "conflict", "win-a", old)
    _end_turn("win-a")

    text = _lines("win-a")

    assert f"warning_id={wid}," in text and f"warning_id={slot}," not in text


def test_near_slot_does_not_hide_the_writers_activity(line):
    """作業の分からない近い決定の欄が先にあっても、書いた窓の作業は食い違いの欄から取る。"""
    old, new = _pair(line, "claude", "claude")
    _sql(
        "INSERT INTO warnings (id, decision_id, near_decision_id, role, session_id, human_voice) VALUES (-1, ?, ?, 'writer', 'win-a', 0)",
        new, old,
    )
    with contextlib.closing(get_connection()) as conn:
        assert conflict_service._writer_activity(conn, new) == line["a"]


def test_near_slot_reply_is_not_counted_as_the_writers_answer(line):
    old, new = _pair(line)
    _sql("UPDATE warnings SET match_kind = 'near' WHERE role = 'partner' AND decision_id = ?", new)
    _reply(_warning(new), "off_target", "win-a")
    _reply(_near_slot(new, old, "win-a"), "compatible", "win-a")

    with contextlib.closing(get_connection()) as conn:
        off, judged = warning_service._off_target_counts(conn)["near"]
    assert off == judged > 0


def test_near_slot_supersede_settles_the_open_question(line):
    old, new = _pair(line)
    ask_id = _reply(_warning(new), "conflict", "win-a", old)["conflict"]["ask"]["ask_id"]

    out = _reply(_near_slot(new, old, "win-a"), "supersede", "win-a")

    assert out["supersedes"] == [old] and out["_notify"] == [ask_id]
    assert tuple(_sql("SELECT status, promoted_decision_id FROM asks WHERE id = ?", ask_id)[0]) == ("promoted", new)


@pytest.mark.parametrize("by_near_slot", [True, False])
def test_taking_back_the_replacement_lets_the_human_be_asked_again(line, by_near_slot):
    old, new = _pair(line)
    wid = _warning(new)
    first = _reply(wid, "conflict", "win-a", old)["conflict"]["ask"]["ask_id"]
    slot = _near_slot(new, old, "win-a") if by_near_slot else wid
    _reply(slot, "supersede", "win-a", None if by_near_slot else old)
    assert _asks() == []
    if by_near_slot:
        _reply(slot, "compatible", "win-a")

    again = _reply(wid, "conflict", "win-a", old)["conflict"]["ask"]

    assert again["state"] == "filed" and again["ask_id"] != first
    assert len(_asks()) == 1


# ---- 相手探しの3通りと照らし直し ----


def _found(ids_of):
    """find_related_records の替え玉。作業を探す呼び出しにだけ返す。"""
    def fake(*args, **kwargs):
        types = args[1] if len(args) > 1 else next(v for v in kwargs.values() if isinstance(v, list) and v and isinstance(v[0], str))
        return [{"type": "activity", "id": i, "distance": 0.0} for i in ids_of()] if "activity" in types else []
    return fake


@pytest.fixture
def near(monkeypatch):
    """埋め込みの有無と、近い記録の並びを操る。"""
    state = {"embedding": [0.0] * 384, "ids": []}
    recheck = importlib.import_module("src.services.conflict_recheck_service")
    monkeypatch.setattr("src.services.decision_service.generate_and_store_embedding", lambda *a: state["embedding"])
    monkeypatch.setattr(recheck, "_embedding", lambda _id: state["embedding"])
    monkeypatch.setattr("src.services.search_service.find_related_records", _found(lambda: state["ids"]))
    return state


def _solo(near) -> dict:
    a = _activity("ひとりの作業")
    _session("solo", a)
    return {"a": a, "topic": add_topic(title="t", description="d", tags=["domain:test"])["topic_id"]}


def test_check_tells_none_from_could_not_search(temp_db, near):
    solo = _solo(near)
    assert _decide(solo, "x", "solo")["conflict_check"] == {"result": "いなかった"}

    near["embedding"] = None
    missed = _decide(solo, "y", "solo")["conflict_check"]
    assert missed["result"] == "照らせなかった" and "照らし直す" in missed["later"]


def test_failed_search_is_reported_and_queued(temp_db, near, monkeypatch):
    solo = _solo(near)

    def boom(*a, **k):
        raise RuntimeError

    monkeypatch.setattr(warning_service, "find_partners", boom)
    did = _decide(solo, "x", "solo")
    assert did["conflict_check"]["result"] == "照らせなかった"
    assert [r[0] for r in _sql("SELECT decision_id FROM conflict_rechecks")] == [did["decision_id"]]


def test_unsearched_decision_is_checked_when_the_next_one_is_written(temp_db, near):
    solo = _solo(near)
    other = _activity("近い作業")
    _session("near", other)
    near["embedding"] = None
    missed = _decide(solo, "x", "solo")["decision_id"]
    near.update(embedding=[0.0] * 384, ids=[other])

    result = add_decisions(
        [{"topic_id": solo["topic"], "title": "y", "decision": "y", "reason": "r"}], caller_session_id="solo"
    )

    assert result["rechecked_conflicts"] == [{"decision": "x", "result": "いた", "partners": ["近い作業"]}]
    with contextlib.closing(get_connection()) as conn:
        assert missed in {i["decision_id"] for i in warning_service.pending_for_session(conn, "solo")}
        assert missed in {i["decision_id"] for i in warning_service.pending_for_session(conn, "near")}
        assert "前に書かれた決定「x」" in warning_service.render(warning_service.pending_for_session(conn, "solo"))
    assert _sql("SELECT rechecked FROM warnings WHERE decision_id = ? AND role = 'writer'", missed)[0][0] == 1
    assert _sql("SELECT COUNT(*) FROM conflict_rechecks")[0][0] == 0


def test_partners_beyond_the_limit_are_checked_next_time(temp_db, near, monkeypatch):
    solo = _solo(near)
    near["ids"] = [_activity(f"近い作業{i}") for i in range(5)]
    first = _decide(solo, "x", "solo")
    assert len(first["conflict_check"]["partners"]) == warning_service.OUTSIDE_LINE_LIMIT
    assert "上限" in first["conflict_check"]["later"]

    # 次の決定の相手探しは空、照らし直しでは残りが見つかる
    calls = iter([[], near["ids"]])
    monkeypatch.setattr("src.services.search_service.find_related_records", _found(lambda: next(calls)))
    result = add_decisions(
        [{"topic_id": solo["topic"], "title": "y", "decision": "y", "reason": "r"}], caller_session_id="solo"
    )

    assert sorted(result["rechecked_conflicts"][0]["partners"]) == ["近い作業3", "近い作業4"]
    assert _sql("SELECT COUNT(*) FROM warnings WHERE decision_id = ? AND role = 'writer'", first["decision_id"])[0][0] == 1
    assert _sql("SELECT COUNT(*) FROM conflict_rechecks")[0][0] == 0


def test_close_questions_failure_does_not_break_the_decision(line, monkeypatch):
    old, new = _pair(line)
    _reply(_warning(new), "conflict", "win-a", old)

    def boom(*a, **k):
        raise RuntimeError

    monkeypatch.setattr(ask_service, "settle_by_record_with_conn", boom)
    final = _decide(line, "別の表に持つ", "win-c", supersedes=[old])

    assert final["decision_id"]
    with contextlib.closing(get_connection()) as conn:
        assert conflict_service.close_questions(conn, [old]) == []
