"""受け箱に入らなかった問い（断られたadd_ask・問いの無い人待ち）が控えられ、後の応答で返る。"""
import asyncio
import contextlib
import json

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

import src.main as main
from src.db import get_connection
from src.infra import session_identity
from src.middleware import response_head
from src.services import checkin_notices_service, lost_ask_service
from src.services.activity_service import add_activity
from src.services.ask_service import withdraw_ask

KEY = lost_ask_service.NOTICE_KEY
TAGS = ["domain:shop", "intent:discuss"]
LONG = "送料を無料にする金額の線をいくらに置くかを決めてほしい。" * 25
SHAPE = {
    "ask_type": "design_core", "to": "human", "decide": "どちらの案で進めるか",
    "choices": ["甲の案", "乙の案"], "effects": ["甲の形になる", "乙の形になる"],
    "recommended": "甲の案", "reason": "戻しやすいから",
}


@pytest.fixture
def window(monkeypatch):
    """呼び出し元の窓。idがNoneなら、窓を見分けられない接続（コネクタなど）。"""
    state = {"id": "window-A", "headers": {}}
    monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)
    monkeypatch.setattr(
        "fastmcp.server.dependencies.get_http_headers",
        lambda **_kw: {**({session_identity.BRIDGE_SESSION_HEADER: state["id"]} if state["id"] else {}), **state["headers"]},
    )
    return state


@pytest.fixture(autouse=True)
def _env(temp_db, disable_embedding, monkeypatch, window):
    monkeypatch.setattr(main, "_remote_servers", [])
    checkin_notices_service._shown_callers.clear()


def sql(statement: str, *params):
    with contextlib.closing(get_connection()) as conn:
        rows = conn.execute(statement, params).fetchall()
        conn.commit()
        return rows


def work(title: str = "送料の線を決める", **kwargs) -> int:
    return add_activity(title=title, description="説明", tags=TAGS, check_in=False, **kwargs)["activity_id"]


def call(tool: str, **args) -> dict:
    if tool == "add_ask":
        args = {**SHAPE, **args}
        args = {k: v for k, v in args.items() if v is not None}

    async def run():
        async with Client(main.mcp) as client:
            return await client.call_tool(tool, args, raise_on_error=False)

    result = asyncio.run(run())
    if result.is_error:
        raise ToolError(result.content[0].text)
    if KEY in (result.structured_content or {}):
        assert next(iter(result.structured_content)) in (KEY, "handover")
    return result.structured_content or {}


def other_call() -> dict:
    return call("get_config")


def rows() -> list[dict]:
    return [dict(r) for r in sql("SELECT * FROM lost_asks ORDER BY id")]


# ---- 断られた問い ----


def test_refused_question_is_kept_and_returned_until_it_is_posted():
    a = work()
    refused = call("add_ask", question=LONG, tags=["domain:shop"], blocks=[a], context="経緯")
    assert refused["error"]["code"] == "VALIDATION_ERROR"
    assert f"{len(LONG) - 500}字長い" in refused[KEY]

    assert "まだ受け箱に入っていません" in other_call()[KEY]
    assert KEY not in other_call()  # 同じ窓には一度だけ

    assert "id" in call("add_ask", question=LONG[:300], tags=["domain:shop"], blocks=[a])
    other_call()
    kept, = rows()
    assert (kept["settled_how"], kept["payload"]) == ("recorded", None)


def test_the_next_window_that_opens_the_work_gets_the_whole_text(window):
    a, unrelated = work(), work("別の作業")
    call("add_ask", question=LONG, tags=["domain:shop"], blocks=[a], context="経緯の全文")
    window["id"] = "window-B"
    assert KEY not in call("check_in", activity_id=unrelated)
    text = call("check_in", activity_id=a)[KEY]
    assert LONG in text and "経緯の全文" in text and '"choices": ["甲の案", "乙の案"]' in text
    assert '"to": "human"' in text and '"decide": "どちらの案で進めるか"' in text and '"reason": "戻しやすいから"' in text
    assert KEY not in call("check_in", activity_id=a)  # 同じ窓が開き直しただけでは重ねない
    window["id"] = "window-C"
    assert KEY in call("check_in", activity_id=a)


def test_cooldown_refusal_offers_reopen_and_remaining_minutes_then_reminds_when_it_is_over():
    a = work()
    ask = call("add_ask", question="色は青でよいか", tags=["domain:shop"], blocks=[a])["id"]
    withdraw_ask(ask, "間違えた")
    text = call("add_ask", question="色は青でよいか", tags=["domain:shop"], blocks=[a])[KEY]
    assert f'resolve_ask(ask_id={ask}, action="reopen")' in text and "あと約5分" in text
    assert KEY in other_call() and KEY not in other_call()

    sql("UPDATE asks SET withdrawn_at = datetime(withdrawn_at, '-6 minutes')")
    sql("UPDATE lost_asks SET retry_at = datetime(retry_at, '-6 minutes'), shown_at = datetime(shown_at, '-6 minutes')")
    assert "同じ内容で積める" in other_call()[KEY]
    assert KEY not in other_call()

    call("resolve_ask", ask_id=ask, action="reopen")
    assert rows()[0]["settled_how"] == "recorded"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"tags": ["domain:shop"]}, "この窓が開いている作業は{a}"),
        ({"tags": ["domain:shop"], "blocks": [99999]}, "[99999]は作業のidではない"),
        ({"tags": ["naming"], "blocks": ["{a}"]}, "作業のタグはdomain:shop"),
        ({"tags": ["domain:shop"], "blocks": ["{a}"], "choices": ["1", "2", "3", "4", "5"],
          "effects": ["甲", "乙", "丙", "丁", "戊"], "recommended": "1"}, "choices: 4件までに絞る"),
        ({"tags": ["domain:shop"], "blocks": ["{a}"], "recommended": "丙の案"}, "choicesのどれか"),
        ({"tags": ["domain:shop"], "blocks": ["{a}"], "decide": None}, "decide: 決めてほしいこと"),
        ({"tags": ["domain:shop"], "blocks": ["{a}"], "condition_ids": [7]}, "condition_idsが合わなければ省く"),
        ({"tags": ["domain:shop"], "blocks": ["{a}"], "context": "あ" * 8001}, "contextが1字長い"),
        ({"tags": ["domain:shop"], "blocks": ["{a}"], "ask_type": None}, "naming=命名・言い回し"),
        ({"tags": ["domain:shop"], "blocks": ["{a}"], "kind": "meta"}, "ask_typeを外す"),
    ],
)
def test_refusal_names_a_fix_that_passes(args, expected):
    a = work()
    sql(
        "INSERT INTO sessions (session_id, id_kind, mode, last_checkin_activity_id, last_checkin_at) "
        "VALUES ('window-A', 'bridge', 'interactive', ?, datetime('now'))", a,
    )
    if args.get("blocks") == ["{a}"]:
        args = {**args, "blocks": [a]}
    text = call("add_ask", question="名前はこれでよいか", **args)[KEY]
    assert expected.format(a=a) in text
    assert text.count("- 直し方") == 1
    assert json.loads(rows()[0]["activity_ids"]) == [a]


@pytest.mark.parametrize("args", [{}, {"tags": "domain:shop", "blocks": "なし"}])
def test_question_refused_before_reaching_the_tool_is_kept_too(args):
    with pytest.raises(ToolError, match="中身は控えました"):
        call("add_ask", question="名前はこれでよいか", **args)
    assert rows()[0]["question"] == "名前はこれでよいか"
    captured, = sql("SELECT summary FROM signal_events WHERE source = 'tool:add_ask'")
    assert "控え" not in captured["summary"]


def test_nothing_is_kept_without_a_question_for_claude_or_for_a_record_only_window(window):
    a = work()
    call("add_ask", question=" ", tags=["domain:shop"], blocks=[a])
    call("add_ask", question="名前はこれでよいか", tags=["domain:shop"], blocks=[a], to="claude")
    window["headers"] = {session_identity.RECORD_ONLY_HEADER: "1"}
    call("add_ask", question=LONG, tags=["domain:shop"], blocks=[a])
    assert rows() == []


def test_window_that_cannot_be_told_apart_still_gets_it_back(window):
    window["id"] = None
    a = work()
    call("add_ask", question=LONG, tags=["domain:shop"], blocks=[a])
    assert KEY in other_call() and KEY not in other_call()
    assert LONG in call("check_in", activity_id=a)[KEY]


def test_question_without_a_known_work_goes_to_the_next_window_that_opens_any_work(window):
    window["id"] = None
    call("add_ask", question="名前はこれでよいか", tags=["domain:shop"])
    window["id"] = "window-B"
    assert "名前はこれでよいか" in call("check_in", activity_id=work())[KEY]


@pytest.mark.parametrize(("question", "same"), [
    ("色は青でよいか", True),
    ("ロゴは丸と四角のどちらがよいか", False),
])
def test_a_kept_question_is_matched_against_what_the_caller_wrote_in_the_posted_one(question, same):
    """受け箱の行は作業名や選択肢を足した文なので、呼び出し元が書いた所だけと比べる。"""
    a = work("色は青でよいかを決める")
    call("add_ask", question="色は青でよいか", tags=["domain:shop"], blocks=[a], decide=None)
    assert "id" in call("add_ask", question=question, tags=["domain:shop"], blocks=[a])
    other_call()
    assert (rows()[0]["settled_how"] == "recorded") is same


def test_a_different_question_on_the_same_work_does_not_close_the_kept_one():
    a = work()
    call("add_ask", question=LONG, tags=["domain:shop"], blocks=[a])
    call("add_ask", question="ロゴは丸と四角のどちらがよいか", tags=["domain:shop"], blocks=[a])
    assert rows()[0]["settled_at"] is None


@pytest.mark.parametrize(("kept", "posted", "same"), [
    ("ロゴの色を決めてほしい", "名前の色を決めてほしい", False),
    ("PR 12 をマージしてよいか", "PR 13 をマージしてよいか", False),
    (LONG, LONG[:300], True),
    ("送料を無料にする線を3000円と5000円のどちらにするか", "送料を無料にする線は5000円でよいか", True),
    ("色は青でよいか", "色は青でよいか、今週中に知りたい", True),
])
def test_only_a_question_about_the_same_thing_counts_as_the_rewritten_one(kept, posted, same):
    assert lost_ask_service._rewritten(kept, posted) is same


def test_blocks_sent_as_text_still_tie_the_question_to_its_work():
    a = work()
    sent = {"tags": '["domain:shop"]', "blocks": f"[{a}]", "effects": json.dumps(SHAPE["effects"])}
    assert "error" in call("add_ask", question=LONG, **sent)
    assert json.loads(rows()[0]["activity_ids"]) == [a]
    asked = call("add_ask", question="名前はこれでよいか", **sent)["id"]
    assert sql("SELECT activity_id FROM ask_blocks WHERE ask_id = ?", asked)[0][0] == a


def test_a_question_refused_again_later_counts_as_just_refused(window):
    window["id"] = None
    a = work()
    call("add_ask", question=LONG, tags=["domain:shop"], blocks=[a])
    sql("UPDATE lost_asks SET created_at = datetime('now', '-13 days')")
    call("add_ask", question=LONG, tags=["domain:shop"], blocks=[a])
    assert KEY in other_call()


def test_a_failed_count_does_not_break_the_list_of_asks(monkeypatch):
    def locked():
        raise RuntimeError("database is locked")

    monkeypatch.setattr(lost_ask_service, "summary", locked)
    stats = call("get_asks", include_stats=True)["stats"]
    assert "by_status" in stats and "not_in_inbox" not in stats


def test_a_refusal_leaves_the_other_kept_questions_for_the_next_response():
    a = work()
    call("add_ask", question=LONG, tags=["domain:shop"], blocks=[a])
    second = "ロゴを丸にするか四角にするかを決めてほしい。" * 40
    call("add_ask", question=second, tags=["domain:shop"], blocks=[a])
    assert [r["shown_count"] for r in rows()] == [0, 0]
    text = other_call()[KEY]
    assert "送料を無料" in text and "ロゴを丸" in text


def test_discard_and_expiry_stop_the_notices():
    a = work()
    call("add_ask", question=LONG, tags=["domain:shop"], blocks=[a])
    dropped = call("resolve_ask", ask_id=rows()[0]["id"], action="discard")
    assert dropped["status"] == "discarded" and dropped["question"].startswith("送料を無料")
    assert "error" in call("resolve_ask", ask_id=rows()[0]["id"], action="discard")
    call("add_ask", question=LONG, tags=["domain:shop"], blocks=[a])
    sql("UPDATE lost_asks SET created_at = datetime('now', '-15 days') WHERE settled_at IS NULL")
    assert KEY not in other_call()
    assert [r["settled_how"] for r in rows()] == ["dropped", "expired"]


def test_text_that_does_not_fit_is_cut_or_left_for_the_next_call(window, monkeypatch):
    a = work()
    call("add_ask", question=LONG, tags=["domain:shop"], blocks=[a], context="経" * 6000)
    window["id"] = "window-B"
    with monkeypatch.context() as m:
        m.setattr(response_head, "CHECKIN_HARD_MAX_CHARS", 100)
        assert KEY not in call("check_in", activity_id=a)
    with monkeypatch.context() as m:
        m.setattr(response_head, "CHECKIN_HARD_MAX_CHARS", 6000)
        assert "全6000字のうち頭だけ" in call("check_in", activity_id=a)[KEY]


# ---- 問いの無い人待ち ----


@pytest.mark.parametrize("args", [
    {"stop_reason": "色の返事待ち", "stop_holder": "human"}, {"title": "[返事待ち] 色を決める"},
])
def test_putting_a_work_on_a_human_without_a_question_is_answered_at_once(args):
    a = work()
    asked = call("update_activity", activity_id=a, **args)[KEY]
    assert f"blocks=[{a}]" in asked and "ask_type=" in asked  # 書いてある形のまま呼べば通る
    assert "まだ受け箱にありません" in other_call()[KEY]
    assert KEY not in other_call()
    assert "unrecorded_wait" in call("check_in", activity_id=a)["control"]

    call("add_ask", question="色は青でよいか", tags=["domain:shop"], blocks=[a])
    other_call()
    assert rows()[0]["settled_how"] == "recorded"
    assert "unrecorded_wait" not in call("check_in", activity_id=a)["control"]


def test_no_notice_when_the_wait_is_recorded_or_not_on_a_human():
    asked, conditioned, outside = work("一つ目"), work("二つ目"), work("三つ目")
    call("add_ask", question="色は青でよいか", tags=["domain:shop"], blocks=[asked])
    call("set_goal", activity_id=conditioned, goal={"new": {
        "handle": "g", "statement": "済む", "conditions": [{"statement": "人が印を押す", "actor": "human"}],
    }})
    for activity_id, holder in ((asked, "human"), (conditioned, "human"), (outside, "external")):
        assert KEY not in call("update_activity", activity_id=activity_id, stop_reason="待ち", stop_holder=holder)
    assert rows() == []


def test_clearing_the_wait_closes_the_row():
    a = work()
    call("update_activity", activity_id=a, stop_reason="返事待ち", stop_holder="human")
    call("update_activity", activity_id=a, stop_reason="")
    assert rows()[0]["settled_how"] == "cleared"


def test_new_work_titled_as_waiting_is_answered_too():
    made = call("add_activity", title="[確認待ち] 色", description="説明", tags=TAGS)
    assert KEY in made


# ---- 数 ----


def test_counts_say_how_many_never_reached_the_inbox():
    a, b = work(), work("別の作業")
    call("add_ask", question=LONG, tags=["domain:shop"], blocks=[a])
    call("update_activity", activity_id=b, stop_reason="返事待ち", stop_holder="human")
    call("add_ask", question="色は青でよいか", tags=["domain:shop"], blocks=[b])
    counts = call("get_asks", include_stats=True)["stats"]["not_in_inbox"]
    assert counts == {"open": 1, "found_30d": 2, "recorded_later_30d": 1}
    status = call("get_mechanism_status", name="lost-asks")["mechanisms"][0]
    assert (status["delivered"]["total"], status["used"]["total"]) == (2, 1)
