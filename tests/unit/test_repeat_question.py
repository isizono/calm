"""二度聞きを、原因と前の答えを付けて積み、直すまで作業を開いた応答に出し、再発で開き直すテスト"""
import contextlib
import json

import pytest

import src.main as main_module
import src.services.embedding_service as emb
from src.db import get_connection
from src.main import add_topic, report_signal, update_signal
from src.services import signal_service as ss
from src.services import warning_service
from src.services.activity_service import add_activity
from src.services.checkin_tier_service import collect_and_assemble
from src.services.decision_service import add_decisions
from src.services.repeat_question_service import CAUSES

MISS = "precedent_miss"
CONFLICT = "custom:human_found_conflict"


@pytest.fixture(autouse=True)
def disable_embedding(monkeypatch):
    monkeypatch.setattr(emb, "_server_initialized", False)
    monkeypatch.setattr(emb, "_backfill_done", True)
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: False)


@pytest.fixture
def window(temp_db, monkeypatch):
    """呼び出し元の窓を切り替える。"""

    def switch(session_id: str | None) -> None:
        monkeypatch.setattr(main_module, "get_caller_session_id", lambda: session_id)

    switch("s-a")
    return switch


def _sql(query: str, *params):
    with contextlib.closing(get_connection()) as conn:
        rows = conn.execute(query, params).fetchall()
        conn.commit()
    return rows


def _session(session_id: str, cwd, activity_id: int | None = None) -> None:
    _sql(
        "INSERT INTO sessions (session_id, id_kind, cwd, last_checkin_activity_id) VALUES (?, 'bridge', ?, ?)",
        session_id, str(cwd), activity_id,
    )


def _activity(title: str = "CSVの書き出し", domain: str = "todo") -> int:
    return add_activity(title, "d", [f"domain:{domain}", "intent:discuss"], check_in=False)["activity_id"]


def _human_answer(question: str = "CSVの区切り文字は何にする", chosen: str = "セミコロン", domain: str = "todo") -> int:
    topic = add_topic(f"{question}の話", "d", [f"domain:{domain}"])["topic_id"]
    result = add_decisions(
        [{
            "topic_id": topic, "title": chosen, "decision": chosen, "reason": "経理の取り込みに合わせる",
            "ask": {"decided_by": "human", "question": question, "chosen": chosen},
        }]
    )
    return result["created"][0]["decision_id"]


def _ref(decision_id: int) -> list[dict]:
    return [{"type": "decision", "id": decision_id}]


def _row(signal_id: int) -> tuple:
    return _sql("SELECT status, occurrence_count, context, refs FROM signal_events WHERE id = ?", signal_id)[0]


def _shown(activity_id: int, session_id: str = "s-b") -> list[dict]:
    block = collect_and_assemble(activity_id, session_id=session_id)["control"].get("repeat_questions")
    return block["items"] if block else []


# ---- 積むときに求めるもの ----


@pytest.mark.parametrize(
    "kwargs, words",
    [
        ({}, "原因が要る"),
        ({"context": {"route": "X"}}, "原因が要る"),
        ({"context": {"route": "B"}}, "前の答えの記録"),
        ({"context": {"route": "C"}}, "前の答えの記録"),
        ({"context": {"route": "A"}}, "detail"),
        ({"context": {"route": "B"}, "refs": [{"type": "decision", "id": 99999}]}, "見つからない"),
    ],
)
@pytest.mark.parametrize("kind", [MISS, CONFLICT])
def test_report_without_cause_or_earlier_record_is_refused(window, kind, kwargs, words):
    result = report_signal(kind, "二度聞き: CSVの区切り", **kwargs)
    assert result["error"]["code"] == "VALIDATION_ERROR"
    assert words in result["error"]["message"]
    assert _sql("SELECT COUNT(*) FROM signal_events")[0][0] == 0


def test_silent_decision_needs_no_cause(window):
    assert "id" in report_signal("custom:silent_decision", "黙って決めた: 列の名前")


def test_similar_open_repeat_is_merged_across_windows(window):
    decision = _human_answer()
    act = _activity()
    _session("s-a", "/nowhere", act)
    first = report_signal(MISS, "二度聞き: CSVの区切り文字", refs=_ref(decision), context={"route": "B"})
    window("s-b")
    _session("s-b", "/nowhere", act)
    second = report_signal(MISS, "二度聞き: 経理向けCSVの区切り文字", detail="セミコロン", context={"route": "A"})
    assert second == {"id": first["id"], "deduped": True, "occurrence_count": 2}
    # 前の答えの記録は、あとの報告に無くても残る
    assert json.loads(_row(first["id"])["refs"]) == _ref(decision)


def test_correcting_cause_keeps_count_and_earlier_record(window):
    decision = _human_answer()
    first = report_signal(MISS, "二度聞き: CSVの区切り文字", refs=_ref(decision), context={"route": "B"})
    fixed = report_signal(MISS, "二度聞き: CSVの区切り文字", context={"route": "C", "signal_id": first["id"]})
    assert fixed["occurrence_count"] == 1
    assert json.loads(_row(first["id"])["context"])["route"] == "C"


# ---- 作業を開いた応答 ----


def test_unfixed_repeat_is_shown_with_fix_for_its_cause(window):
    decision, act = _human_answer(), _activity()
    _session("s-a", "/nowhere", act)
    sid = report_signal(MISS, "二度聞き: CSVの区切り文字", detail="セミコロン", refs=_ref(decision), context={"route": "B"})["id"]

    item = _shown(act)[0]
    assert item["cause"] == "記録はあったが届いていなかった"
    assert item["earlier"] == [{"type": "decision", "id_raw": decision, "title": "セミコロン"}]
    assert "aliases" in item["how_to_fix"]
    assert item["close"].startswith(f'update_signal({sid}, "triaged", fix=')

    assert update_signal(sid, "triaged", fix="経理の呼び方を別名に足した")["signal"]["status"] == "triaged"
    assert _shown(act) == []


@pytest.mark.parametrize("route, words", [("A", "add_decisions"), ("C", "write_feedback_entry")])
def test_fix_differs_by_cause(window, route, words):
    decision, act = _human_answer(), _activity()
    _session("s-a", "/nowhere", act)
    report_signal(MISS, "二度聞き: CSVの区切り文字", detail="セミコロン", refs=_ref(decision), context={"route": route})
    assert words in _shown(act)[0]["how_to_fix"]


def test_window_without_known_place_gets_repeat_of_same_domain(window):
    window(None)
    decision = _human_answer()
    report_signal(MISS, "二度聞き: CSVの区切り文字", refs=_ref(decision), context={"route": "B"})
    assert len(_shown(_activity("同じ分野の作業"), "s-b")) == 1
    assert _shown(_activity("別の分野の作業", domain="garden"), "s-b") == []


def test_headless_window_is_not_asked_to_fix(window):
    act = _activity()
    _session("s-a", "/nowhere", act)
    report_signal(MISS, "二度聞き: CSVの区切り文字", detail="セミコロン", context={"route": "A"})
    _session("s-h", "/nowhere", act)
    _sql("UPDATE sessions SET mode = 'headless' WHERE session_id = 's-h'")
    assert _shown(act, "s-h") == []


def test_at_most_three_are_shown_and_rest_is_counted(window):
    act = _activity()
    _session("s-a", "/nowhere", act)
    for name in ("保存期間", "公開範囲", "通知時刻", "命名規則"):
        report_signal(MISS, f"二度聞き: {name}", detail="x", context={"route": "A"})
    block = collect_and_assemble(act, session_id="s-b")["control"]["repeat_questions"]
    assert len(block["items"]) == 3
    assert block["more"] == "ほかに1件"


# ---- 直して閉じる・再発 ----


def test_close_needs_what_was_fixed(window):
    decision = _human_answer()
    sid = report_signal(MISS, "二度聞き: CSVの区切り文字", refs=_ref(decision), context={"route": "C"})["id"]
    assert "fix" in update_signal(sid, "triaged")["error"]["message"]
    assert _row(sid)["status"] == "new"
    # 二度聞きでなかったときは、そのまま見送れる
    assert update_signal(sid, "dismissed")["signal"]["status"] == "dismissed"


def test_unrecorded_answer_closes_only_with_human_decision(window):
    sid = report_signal(MISS, "二度聞き: CSVの区切り文字", detail="セミコロン", context={"route": "A"})["id"]
    assert "add_decisions" in update_signal(sid, "triaged", fix="覚えた")["error"]["message"]
    topic = add_topic("書き出し", "d", ["domain:todo"])["topic_id"]
    own = add_decisions([{"topic_id": topic, "decision": "セミコロン", "reason": "r"}])["created"][0]["decision_id"]
    assert "error" in update_signal(sid, "promoted", promoted_type="decision", promoted_id=own)
    closed = update_signal(sid, "promoted", promoted_type="decision", promoted_id=_human_answer())
    assert closed["signal"]["status"] == "promoted"


def test_changing_status_of_closed_row_keeps_when_it_was_fixed(window):
    sid = report_signal(MISS, "二度聞き: CSVの区切り文字", refs=_ref(_human_answer()), context={"route": "C"})["id"]

    def closed_at() -> str:
        return json.loads(_row(sid)["context"])["closed_at"]

    update_signal(sid, "triaged", fix="聞く前の確かめを足した")
    past = "2020-01-01 00:00:00"
    _sql("UPDATE signal_events SET context = json_set(context, '$.closed_at', ?) WHERE id = ?", past, sid)
    update_signal(sid, "promoted", fix="聞く前の確かめを足した")
    assert closed_at() == past
    # 直し方を改めたときと、開き直して閉じたときは、新しい時刻になる
    update_signal(sid, "triaged", fix="別名も足した")
    assert closed_at() != past
    _sql("UPDATE signal_events SET context = json_set(context, '$.closed_at', ?) WHERE id = ?", past, sid)
    update_signal(sid, "new")
    update_signal(sid, "triaged", fix="別名も足した")
    assert closed_at() != past


def test_rows_without_cause_close_as_before(temp_db):
    sid = ss.record_signal(MISS, "missed: decision#1")["id"]
    assert ss.update_signal(sid, "triaged")["signal"]["status"] == "triaged"


def test_repeat_after_fix_reopens_with_earlier_fix(window):
    decision, act = _human_answer(), _activity()
    _session("s-a", "/nowhere", act)
    sid = report_signal(MISS, "二度聞き: CSVの区切り文字", refs=_ref(decision), context={"route": "B"})["id"]
    update_signal(sid, "triaged", fix="経理の呼び方を別名に足した")

    again = report_signal(MISS, "二度聞き: 経理に渡すファイルの形", refs=_ref(decision), context={"route": "C"})
    assert again["id"] == sid and again["reopened"] and again["occurrence_count"] == 2
    assert again["previous_fixes"][0]["how"] == "経理の呼び方を別名に足した"
    assert again["previous_fixes"][0]["cause"] == "記録はあったが届いていなかった"

    item = _shown(act)[0]
    assert item["previous_fixes"] == again["previous_fixes"]
    assert "同じ直し方を繰り返さない" in item["how_to_fix"]

    # もう一度直して、また積まれれば、直し方は両方残る
    update_signal(sid, "triaged", fix="聞く前の確かめを足した")
    third = report_signal(MISS, "二度聞き: CSVの区切り文字", refs=_ref(decision), context={"route": "C"})
    assert [f["how"] for f in third["previous_fixes"]] == ["経理の呼び方を別名に足した", "聞く前の確かめを足した"]


def test_repeat_of_answer_saved_as_fix_reopens_through_that_decision(window):
    sid = report_signal(MISS, "二度聞き: 区切り", detail="セミコロン", context={"route": "A"})["id"]
    decision = _human_answer()
    update_signal(sid, "promoted", promoted_type="decision", promoted_id=decision)
    again = report_signal(MISS, "二度聞き: 経理に渡す形", refs=_ref(decision), context={"route": "B"})
    assert again["id"] == sid
    assert again["previous_fixes"][0]["record"] == {"type": "decision", "id": decision}
    assert _row(sid)["status"] == "new"


def test_dismissed_report_is_not_reopened(window):
    decision = _human_answer()
    sid = report_signal(MISS, "二度聞き: CSVの区切り文字", refs=_ref(decision), context={"route": "B"})["id"]
    update_signal(sid, "dismissed")
    assert report_signal(MISS, "二度聞き: CSVの区切り文字", refs=_ref(decision), context={"route": "B"})["id"] != sid


# ---- 人が先に見つけた食い違い ----


def test_near_decision_reply_is_kept_as_mistake_only_for_that_pair(window):
    old, other, new = _human_answer(), _human_answer("改行をどうする", "LF"), _human_answer("CSVの区切り文字をどうする", "タブ")
    for near in (old, other):
        _sql(
            "INSERT INTO warnings (decision_id, near_decision_id, role, session_id, verdict, reason, replied_at) "
            "VALUES (?, ?, 'writer', 's-x', 'compatible', ?, CURRENT_TIMESTAMP)",
            new, near, f"{near}の理由",
        )
    sid = report_signal(CONFLICT, "人が先に見つけた食い違い: 区切り文字", refs=_ref(old) + _ref(new), context={"route": "C"})["id"]
    assert [w["reason"] for w in json.loads(_row(sid)["context"])["wrong_replies"]] == [f"{old}の理由"]


def test_compatible_reply_to_missed_conflict_is_kept_as_mistake(window):
    act = _activity()
    _session("s-a", "/nowhere", act)
    old, new = _human_answer(), _human_answer("CSVの区切り文字をどうする", "タブ")
    for role, activity in (("writer", None), ("partner", act)):
        _sql(
            "INSERT INTO warnings (decision_id, role, activity_id, session_id, human_voice, verdict, reason, replied_at) "
            "VALUES (?, ?, ?, 's-x', 1, 'compatible', ?, CURRENT_TIMESTAMP)",
            new, role, activity, f"{role}の理由",
        )
    sid = report_signal(CONFLICT, "人が先に見つけた食い違い: 区切り文字", refs=_ref(old) + _ref(new), context={"route": "C"})["id"]
    assert [w["reason"] for w in json.loads(_row(sid)["context"])["wrong_replies"]] == ["writerの理由", "partnerの理由"]
    item = next(i for i in _shown(act) if i["summary"].startswith("人が先に"))
    assert "両立する" in item["how_to_fix"]
    assert "supersedes" in item["how_to_fix"]
    assert "compatible" in warning_service.VERDICTS


# ---- 人の答えを決定に残したとき（hook 無しでも動く） ----


def _age_answers() -> None:
    _sql("UPDATE asks SET answered_at = datetime('now', '-3 days')")


def _answer_again(question: str, chosen: str = "セミコロン", session_id: str | None = "s-b", domain: str = "todo", **item) -> dict:
    topic = add_topic(f"{question}のまた別の話", "d", [f"domain:{domain}"])["topic_id"]
    return add_decisions(
        [{
            "topic_id": topic, "title": chosen, "decision": chosen, "reason": "人が答えた",
            "ask": {"decided_by": "human", "question": question, "chosen": chosen}, **item,
        }],
        caller_session_id=session_id,
    )["created"][0]


def test_second_answer_to_same_question_is_queued_as_candidate(window):
    earlier = _human_answer()
    _age_answers()
    block = _answer_again("経理向けCSVの区切り文字は何にする")["repeat_question"]
    assert block["earlier"][0]["title"] == "セミコロン"
    assert block["earlier_answer"] == "セミコロン"
    assert block["cause"].startswith(CAUSES["B"])
    row = _row(block["signal_id"])
    assert json.loads(row["refs"]) == _ref(earlier)
    assert json.loads(row["context"])["candidate"] is True


def test_cause_is_not_looked_at_when_earlier_answer_was_in_search_results(window):
    earlier = _human_answer()
    _age_answers()
    _sql(
        "INSERT INTO search_telemetry (query, parameters, result_count, results_json, caller_session_id) "
        "VALUES ('\"CSV\"', '{}', 1, ?, 's-b')",
        json.dumps([{"type": "decision", "id": earlier}]),
    )
    assert _answer_again("CSVの区切り文字は何にする")["repeat_question"]["cause"].startswith(CAUSES["C"])


@pytest.mark.parametrize(
    "question, extra",
    [
        ("CSVの保存期間は何日にする", {}),
        ("通知時刻は何時にする", {}),
        ("CSVの区切り文字は何にする", {"domain": "garden"}),
        ("CSVの区切り文字は何にする", {"session_id": None, "age": False}),
    ],
)
def test_other_question_or_rewrite_is_not_queued(window, question, extra):
    _human_answer()
    if extra.pop("age", True):
        _age_answers()
    assert "repeat_question" not in _answer_again(question, **extra)
    assert _sql("SELECT COUNT(*) FROM signal_events")[0][0] == 0


@pytest.mark.parametrize(
    "first, second",
    [
        ("CSVの変更をマージしてよいか", "CSVの変更をマージしてよいか"),
        ("版2のCSVの区切り文字は何にする", "版3のCSVの区切り文字は何にする"),
    ],
)
def test_one_time_permission_and_other_number_are_not_queued(window, first, second):
    _human_answer(first)
    _age_answers()
    assert "repeat_question" not in _answer_again(second)


def test_changed_answer_that_supersedes_is_not_a_repeat(window):
    earlier = _human_answer()
    _age_answers()
    assert "repeat_question" not in _answer_again("CSVの区切り文字は何にする", "タブ", supersedes=[earlier])


def test_answer_by_claude_is_not_a_repeat(window):
    _human_answer()
    _age_answers()
    created = _answer_again("CSVの区切り文字は何にする", ask={"decided_by": "claude", "question": "CSVの区切り文字は何にする", "chosen": "タブ"})
    assert "repeat_question" not in created


def test_window_report_and_candidate_of_same_event_count_once(window):
    earlier = _human_answer()
    _age_answers()
    window("s-b")
    sid = _answer_again("CSVの区切り文字は何にする")["repeat_question"]["signal_id"]
    reported = report_signal(MISS, "二度聞き: CSVの区切り文字", refs=_ref(earlier), context={"route": "C"})
    assert reported == {"id": sid, "deduped": True, "occurrence_count": 1}
    context = json.loads(_row(sid)["context"])
    assert context["route"] == "C"
    assert "candidate" not in context and "route_inferred" not in context


def test_candidate_does_not_overwrite_cause_confirmed_by_window(window):
    earlier = _human_answer()
    _age_answers()
    window("s-b")
    sid = report_signal(MISS, "二度聞き: CSVの区切り文字", refs=_ref(earlier), context={"route": "C"})["id"]
    block = _answer_again("CSVの区切り文字は何にする")["repeat_question"]
    assert block["signal_id"] == sid
    row = _row(sid)
    assert row["occurrence_count"] == 1
    context = json.loads(row["context"])
    assert context["route"] == "C" and "candidate" not in context and "route_inferred" not in context


def test_dismissed_candidate_is_not_raised_again(window):
    _human_answer()
    _age_answers()
    sid = _answer_again("CSVの区切り文字は何にする")["repeat_question"]["signal_id"]
    update_signal(sid, "dismissed")
    _age_answers()
    assert "repeat_question" not in _answer_again("CSVの区切り文字は何にする", session_id="s-c")


def test_repeat_after_fix_is_reopened_by_answer_alone(window):
    _human_answer()
    _age_answers()
    sid = _answer_again("CSVの区切り文字は何にする")["repeat_question"]["signal_id"]
    update_signal(sid, "triaged", fix="別名を足した")
    _age_answers()
    block = _answer_again("CSVの区切り文字は何にする", session_id="s-c")["repeat_question"]
    assert block["signal_id"] == sid
    assert block["previous_fixes"][0]["how"] == "別名を足した"


def test_answered_inbox_ask_settled_by_decision_is_checked(window):
    from src.services import ask_service

    _human_answer()
    _age_answers()
    act = _activity()
    ask_id = ask_service.add_ask("CSVの区切り文字は何にする", tags=["domain:todo"], blocks=[act])["id"]
    topic = add_topic("また別の話", "d", ["domain:todo"])["topic_id"]
    decision = add_decisions([{"topic_id": topic, "decision": "区切りはセミコロン", "reason": "r"}])["created"][0]["decision_id"]
    result = ask_service.settle_with_decision(ask_id, decision, decided_by="human", session_id="s-b")
    assert result["status"] == "promoted"
    assert result["repeat_question"]["earlier_answer"] == "セミコロン"


def test_failure_in_matching_keeps_decision(window, monkeypatch):
    from src.services import repeat_question_service

    monkeypatch.setattr(repeat_question_service, "queue_from_answer", lambda *a: 1 / 0)
    created = _answer_again("CSVの区切り文字は何にする")
    assert "decision_id" in created and "repeat_question" not in created


def test_failure_for_one_decision_keeps_the_rest_of_the_batch(window, monkeypatch):
    from src.services import repeat_question_service

    _human_answer()
    _human_answer("通知時刻は何時にする", "9時")
    _age_answers()
    real, calls = repeat_question_service.queue_from_answer, []

    def fail_first(conn, decision_id, session_id):
        calls.append(decision_id)
        block = real(conn, decision_id, session_id)
        return 1 / 0 if len(calls) == 1 else block

    monkeypatch.setattr(repeat_question_service, "queue_from_answer", fail_first)
    topic = add_topic("また別の話", "d", ["domain:todo"])["topic_id"]
    created = add_decisions(
        [
            {
                "topic_id": topic, "title": chosen, "decision": chosen, "reason": "人が答えた",
                "ask": {"decided_by": "human", "question": question, "chosen": chosen},
            }
            for question, chosen in (("CSVの区切り文字は何にする", "セミコロン"), ("通知時刻は何時にする", "9時"))
        ],
        caller_session_id="s-b",
    )["created"]
    assert ["repeat_question" in c for c in created] == [False, True]
    assert _sql("SELECT COUNT(*) FROM decisions WHERE id IN (?, ?)", *(c["decision_id"] for c in created))[0][0] == 2
    assert _sql("SELECT COUNT(*) FROM asks WHERE promoted_decision_id IN (?, ?)", *(c["decision_id"] for c in created))[0][0] == 2
    # 失敗した方の書きかけは残らない
    assert _sql("SELECT COUNT(*) FROM signal_events")[0][0] == 1


def test_dismissed_question_does_not_hide_another_question_of_same_decision(window):
    from src.services import ask_service

    _human_answer()
    _human_answer("通知時刻は何時にする", "9時")
    _age_answers()
    update_signal(_answer_again("CSVの区切り文字は何にする")["repeat_question"]["signal_id"], "dismissed")
    _age_answers()
    act = _activity()
    asks = [
        ask_service.add_ask(q, tags=["domain:todo"], blocks=[act])["id"]
        for q in ("CSVの区切り文字は何にする", "通知時刻は何時にする")
    ]
    topic = add_topic("まとめて答えた話", "d", ["domain:todo"])["topic_id"]
    decision = add_decisions([{"topic_id": topic, "decision": "セミコロンと9時", "reason": "r"}])["created"][0]["decision_id"]
    first = ask_service.settle_with_decision(asks[0], decision, decided_by="human", session_id="s-c")
    assert "repeat_question" not in first
    second = ask_service.settle_with_decision(asks[1], decision, decided_by="human", session_id="s-c")
    assert second["repeat_question"]["earlier_answer"] == "9時"


@pytest.mark.parametrize("decided_by, queued", [("human", True), (None, False)])
def test_triaged_inbox_answer_is_checked_when_marked_as_human(window, decided_by, queued):
    from src.services import ask_service

    _human_answer()
    _age_answers()
    ask_id = ask_service.add_ask("CSVの区切り文字は何にする", tags=["domain:todo"], blocks=[_activity()])["id"]
    ask_service.answer_ask(ask_id, "セミコロン", decided_by=decided_by)
    topic = add_topic("また別の話", "d", ["domain:todo"])["topic_id"]
    result = ask_service.triage_ask(
        ask_id, "promote", decision="区切りはセミコロン", reason="人が答えた", topic_id=topic, session_id="s-b"
    )
    assert result["status"] == "promoted"
    assert ("repeat_question" in result) is queued


def test_retracted_answer_is_not_compared(window):
    earlier = _human_answer()
    _age_answers()
    _sql("UPDATE decisions SET retracted_at = CURRENT_TIMESTAMP WHERE id = ?", earlier)
    assert "repeat_question" not in _answer_again("CSVの区切り文字は何にする")
