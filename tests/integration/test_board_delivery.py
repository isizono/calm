"""掲示板の返事・答えの頼み・期限の知らせが、相手の窓の次の応答の先頭に1回ずつ付く。"""
import asyncio
import contextlib
import json

import pytest
from fastmcp import Client
from sqlite_vec import serialize_float32

import src.main as main
from hooks import ask_wake
from src.db import get_connection
from src.infra import session_identity
from src.middleware import response_head
from src.services import board_delivery_service as delivery
from src.services import board_service
from src.services.activity_service import add_activity, update_activity
from src.services.discussion_log_service import add_logs
from src.services.relation_service import add_relation
from src.services.retract_service import retract
from src.services.topic_service import add_topic

KEY = delivery.NOTICE_KEY
TAGS = ["domain:shop", "intent:discuss"]


@pytest.fixture
def window(monkeypatch):
    """呼び出し元の窓。idは起動器の識別子で、Noneはヘッダの無い接続。"""
    state = {"id": "asker", "headers": {}}
    monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)
    monkeypatch.setattr(
        "fastmcp.server.dependencies.get_http_headers",
        lambda **_kw: {**({session_identity.BRIDGE_SESSION_HEADER: state["id"]} if state["id"] else {}), **state["headers"]},
    )
    return state


@pytest.fixture(autouse=True)
def _env(temp_db, disable_embedding, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "_remote_servers", [])
    monkeypatch.setattr(ask_wake.HookState, "BASE_DIR", tmp_path / "hook-state")
    monkeypatch.setenv("CALM_SESSION_REGISTRY_PATH", str(tmp_path / "aliases.json"))


def sql(statement: str, *params):
    with contextlib.closing(get_connection()) as conn:
        rows = conn.execute(statement, params).fetchall()
        conn.commit()
        return rows


def work(title: str, **kwargs) -> int:
    return add_activity(title=title, description="説明", tags=TAGS, check_in=False, **kwargs)["activity_id"]


def entered(session_id: str, activity_id: int | None, *, talk: str | None = None, harness="claude_code", mode="interactive"):
    sql(
        "INSERT INTO sessions (session_id, id_kind, harness, mode, cli_session_id, last_checkin_activity_id, last_checkin_at) "
        "VALUES (?, 'bridge', ?, ?, ?, ?, CURRENT_TIMESTAMP)",
        session_id, harness, mode, talk, activity_id,
    )


def ended(session_id: str):
    sql("UPDATE sessions SET ended_at = CURRENT_TIMESTAMP, ended_reason = 'unregister' WHERE session_id = ?", session_id)


def post(topic: int, session_id: str | None, title: str, content: str = "本文", **marks) -> int:
    result = add_logs([{"topic_id": topic, "title": title, "content": content, **marks}], caller_session_id=session_id)
    assert not result["errors"], result["errors"]
    return result["created"][0]["log_id"]


def aged(question: int, minutes: int):
    """問いを、minutes分前に置いたことにする。"""
    sql("UPDATE discussion_logs SET created_at = datetime('now', ?) WHERE id = ?", f"-{minutes} minutes", question)
    sql(
        "UPDATE board_questions SET reply_by = datetime('now', ?, ?) WHERE log_id = ?",
        f"-{minutes} minutes", f"+{board_service.REPLY_WITHIN_HOURS} hours", question,
    )


def call(window, session_id: str | None, tool: str = "get_topics", args: dict | None = None) -> str | None:
    """その窓からツールを1回呼び、応答の先頭に付いた掲示板の知らせを返す。"""
    window["id"] = session_id

    async def _go():
        async with Client(main.mcp) as client:
            return await client.call_tool(tool, args or {})

    result = asyncio.run(_go())
    notice = (result.structured_content or {}).get(KEY)
    if notice is not None:
        assert any(notice == getattr(c, "text", None) for c in result.content)
    return notice


@pytest.fixture
def scene():
    """問いを出した窓askerが作業homeにいて、窓otherは別の作業にいる。"""
    origin = add_topic("方針", "d", ["domain:shop"])["topic_id"]
    board = add_topic("掲示板", "運用は特に無し", ["domain:shop", "board"])["topic_id"]
    add_relation("topic", board, [{"type": "topic", "ids": [origin]}])
    home, elsewhere = work("方針を決める"), work("別の作業")
    entered("asker", home, talk="talk-asker")
    entered("other", elsewhere, talk="talk-other")
    return {"origin": origin, "board": board, "home": home, "elsewhere": elsewhere}


# ---- 返事 ----


def test_reply_arrives_with_its_text_on_the_askers_next_call_and_only_once(window, scene):
    q = post(scene["board"], "asker", "どっち？", question_to="なし")
    r = post(scene["board"], "other", "返事の題", content="右がよい。理由は軽いから", reply_to=q)

    assert call(window, "other") is None
    notice = call(window, "asker")

    assert "どっち？" in notice and "右がよい。理由は軽いから" in notice
    assert f"closes_questions=[{q}]" in notice and f'"id": {r}' in notice
    assert call(window, "asker") is None


def test_asker_gets_the_reply_after_moving_to_other_work_and_reconnecting(window, scene):
    q = post(scene["board"], "asker", "どっち？", question_to="なし")
    entered("asker-again", work("次の作業"), talk=None)
    ended("asker")
    sql("UPDATE sessions SET cli_session_id = 'talk-asker' WHERE session_id = 'asker-again'")
    post(scene["board"], "other", "右", reply_to=q)

    assert "右" in call(window, "asker-again")


def test_own_retracted_and_other_peoples_replies_do_not_arrive(window, scene):
    mine = post(scene["board"], "asker", "自分の問い", question_to="なし")
    post(scene["board"], "asker", "自分で補足", reply_to=mine)
    retract("log", [post(scene["board"], "other", "取り消した返事", reply_to=mine)])
    theirs = post(scene["board"], "other", "よその問い", question_to="なし")
    post(scene["board"], None, "よその返事", reply_to=theirs)

    assert call(window, "asker") is None


def test_reply_to_a_question_someone_else_closed_still_reaches_the_asker(window, scene):
    q = post(scene["board"], "asker", "どっち？", question_to="なし")
    post(scene["board"], "other", "右", reply_to=q)
    post(scene["origin"], "recorder", "右に決めた", closes_questions=[q])

    notice = call(window, "asker")

    assert "もう閉じている" in notice and "closes_questions" not in notice


def test_same_work_window_receives_only_when_the_asker_is_gone(window, scene):
    q = post(scene["board"], "asker", "どっち？", question_to="なし")
    post(scene["board"], "other", "右", reply_to=q)
    entered("successor", scene["home"], harness="codex")

    assert call(window, "successor") is None
    ended("asker")

    assert "同じ作業のこの窓が受け取る" in call(window, "successor")
    assert call(window, "asker") is None


def test_many_replies_are_split_over_calls(window, scene):
    q = post(scene["board"], "asker", "どっち？", question_to="なし")
    for i in range(delivery.REPLIES_MAX + 1):
        post(scene["board"], "other", f"返事{i}", reply_to=q)

    assert call(window, "asker").count("への返事(log") == delivery.REPLIES_MAX
    assert call(window, "asker").count("への返事(log") == 1


def test_reply_the_window_was_already_woken_for_is_not_repeated(window, scene):
    q = post(scene["board"], "asker", "どっち？", question_to="なし")
    ask_wake.claim(post(scene["board"], "other", "右", reply_to=q), "talk-asker", "board")

    assert call(window, "asker") is None


def test_reply_waits_when_the_response_has_no_room(window, scene, monkeypatch):
    q = post(scene["board"], "asker", "どっち？", question_to="なし")
    post(scene["board"], "other", "右", reply_to=q)

    with monkeypatch.context() as m:
        m.setattr(response_head, "CHECKIN_HARD_MAX_CHARS", 100)
        assert call(window, "asker") is None

    assert "右" in call(window, "asker")


def test_subagent_and_record_only_calls_do_not_take_the_reply(window, scene):
    q = post(scene["board"], "asker", "どっち？", question_to="なし")
    post(scene["board"], "other", "右", reply_to=q)

    assert call(window, "asker", args={session_identity.AGENT_ID_ARG: "agent-1"}) is None
    window["headers"] = {session_identity.RECORD_ONLY_HEADER: "1"}
    assert call(window, "asker") is None
    window["headers"] = {}

    assert "右" in call(window, "asker")


def test_connection_without_identity_receives_when_it_opens_the_work(window, scene):
    add_relation("topic", scene["origin"], [{"type": "activity", "ids": [scene["home"]]}])
    ended("asker")
    assert call(window, None, "check_in", {"activity_id": scene["home"]}) is None
    q = post(scene["board"], None, "どっち？", question_to="なし")
    post(scene["board"], "other", "右", reply_to=q)

    assert call(window, None) is None
    assert "右" in call(window, None, "check_in", {"activity_id": scene["home"]})
    # 見分けられない接続に届いた分も、届いた数に入る
    assert sql("SELECT delivered_session_id FROM board_replies")[0][0] == ""
    assert call(window, None, "check_in", {"activity_id": scene["home"]}) is None


# ---- 掲示板でしか呼べない窓 ----


def _codex_in(activity_id: int, session_id: str = "codex") -> str:
    """Codexの窓を入れ、名簿に出る別名を返す。"""
    entered(session_id, activity_id, harness="codex")
    sql("UPDATE sessions SET last_heartbeat_at = CURRENT_TIMESTAMP")
    row = next(s for s in main.get_sessions()["sessions"] if s["harness"] == "codex")
    assert row["name"] is None
    return row["alias"]


@pytest.mark.parametrize("place", ["home", "elsewhere"])
def test_codex_window_called_by_its_roster_alias_is_asked_without_waiting(window, scene, place):
    alias = _codex_in(scene[place])
    entered("same-work", scene[place], talk="talk-same")
    q = post(scene["board"], "asker", "どっち？", content="AとBのどちらにするか", question_to=alias)

    assert call(window, "asker") is None
    # 同じ作業の別の窓が、呼ばれた窓より先に受け取らない
    assert call(window, "same-work") is None
    notice = call(window, "codex")

    assert "AとBのどちらにするか" in notice and delivery.MATCH_REASONS["called"] in notice
    assert "分返事が無い" not in notice
    assert call(window, "codex") is None
    post(scene["board"], "codex", "A", reply_to=q)
    assert "「A」" in call(window, "asker")


def test_question_for_a_silent_codex_window_goes_to_the_same_work_after_a_while(window, scene):
    q = post(scene["board"], "asker", "どっち？", question_to=_codex_in(scene["elsewhere"]))
    assert call(window, "other") is None
    aged(q, board_service.ROUTE_AFTER_MINUTES + 1)

    assert "どっち？" in call(window, "other")


# ---- 答えの頼み ----


def test_unanswered_question_is_asked_once_to_the_nearest_open_window(window, scene):
    near = work("同じ話題の作業", related=[{"type": "topic", "ids": [scene["origin"]]}])
    entered("near", near)
    q = post(scene["board"], "asker", "どっち？", content="AとBのどちらにするか", question_to="なし")

    assert call(window, "near") is None
    aged(q, board_service.ROUTE_AFTER_MINUTES + 1)

    assert call(window, "other") is None
    notice = call(window, "near")
    assert "答えてほしい問い" in notice and "AとBのどちらにするか" in notice
    assert delivery.MATCH_REASONS["topic"] in notice and f'"reply_to": {q}' in notice
    assert call(window, "near") is None
    assert call(window, "asker") is None


def test_answered_or_closed_question_is_not_asked(window, scene):
    near = work("同じ話題の作業", related=[{"type": "topic", "ids": [scene["origin"]]}])
    entered("near", near)
    answered = post(scene["board"], "asker", "答えの付いた問い", question_to="なし")
    closed = post(scene["board"], "asker", "閉じた問い", question_to="なし")
    post(scene["board"], "other", "右", reply_to=answered)
    post(scene["board"], "asker", "決めた", closes_questions=[closed])
    aged(answered, 60)
    aged(closed, 60)

    assert call(window, "near") is None


def test_open_window_is_chosen_before_a_closer_work_without_one(window, scene):
    work("窓の無い同じ話題の作業", related=[{"type": "topic", "ids": [scene["board"]]}])
    entered("same-work", scene["home"])
    q = post(scene["board"], "asker", "どっち？", question_to="なし")
    aged(q, 60)

    assert delivery.MATCH_REASONS["same"] in call(window, "same-work")


def test_question_is_routed_again_when_the_chosen_work_closes(window, scene):
    first = work("先の作業", related=[{"type": "topic", "ids": [scene["origin"]]}])
    q = post(scene["board"], "asker", "どっち？", question_to="なし")
    aged(q, 90)
    assert call(window, "other") is None
    assert sql("SELECT routed_activity_id FROM board_questions")[0][0] == first

    update_activity(first, status="completed")
    second = work("次の作業", related=[{"type": "topic", "ids": [scene["origin"]]}])
    entered("second", second)
    assert call(window, "second") is None  # 間をおくまでは選び直さない
    sql("UPDATE board_questions SET routed_at = datetime('now', '-1 hours')")

    assert "答えてほしい問い" in call(window, "second")


def test_headless_window_is_not_asked(window, scene):
    near = work("同じ話題の作業", related=[{"type": "topic", "ids": [scene["origin"]]}])
    entered("job", near, mode="headless")
    q = post(scene["board"], "asker", "どっち？", question_to="なし")
    aged(q, 60)

    assert call(window, "job") is None


def _vector(kind: str, record_id: int, *head: float):
    """記録の埋め込みを、先頭の数次元だけ値を持つベクトルに置き換える。"""
    rowid = sql("SELECT id FROM search_index WHERE source_type = ? AND source_id = ?", kind, record_id)[0][0]
    sql("DELETE FROM vec_index WHERE rowid = ?", rowid)
    sql(
        "INSERT INTO vec_index (rowid, embedding) VALUES (?, ?)",
        rowid, serialize_float32([*head, *[0.0] * (384 - len(head))]),
    )


def test_question_close_in_content_is_asked_when_nothing_is_linked(window, scene):
    far = work("内容の遠い作業")
    entered("far", far)
    q = post(scene["board"], "asker", "どっち？", question_to="なし")
    _vector("log", q, 1.0)
    _vector("activity", scene["elsewhere"], 0.9, 0.1)
    _vector("activity", far, 0.0, 1.0)
    aged(q, 60)

    assert call(window, "far") is None
    assert delivery.MATCH_REASONS["near"] in call(window, "other")


def test_question_text_is_not_pushed_to_another_project_by_content_alone(window, scene):
    other_project = add_activity(
        title="別のプロジェクト", description="説明", tags=["domain:bakery", "intent:discuss"], check_in=False
    )["activity_id"]
    entered("outsider", other_project)
    q = post(scene["board"], "asker", "どっち？", question_to="なし")
    _vector("log", q, 1.0)
    _vector("activity", other_project, 1.0)
    aged(q, 60)

    assert call(window, "outsider") is None
    assert sql("SELECT routed_at IS NOT NULL, routed_activity_id FROM board_questions")[0][:] == (1, None)


@pytest.mark.parametrize("asker", ["asker", None])
def test_window_that_took_over_the_question_is_not_asked_to_answer_it(window, scene, asker):
    add_relation("topic", scene["origin"], [{"type": "activity", "ids": [scene["home"]]}])
    entered("successor", scene["home"])
    call(window, None, "check_in", {"activity_id": scene["home"]})
    q = post(scene["board"], asker, "どっち？", question_to="なし")
    ended("asker")
    aged(q, 60)

    assert call(window, "successor") is None
    assert call(window, None, "check_in", {"activity_id": scene["home"]}) is None


def test_called_window_is_asked_first(window, scene, tmp_path):
    near = work("同じ話題の作業", related=[{"type": "topic", "ids": [scene["origin"]]}])
    entered("near", near)
    (tmp_path / "aliases.json").write_text(
        json.dumps({"version": 1, "sessions": {"talk-other": {"alias": "相談役"}}}), encoding="utf-8"
    )
    q = post(scene["board"], "asker", "どっち？", question_to="相談役")
    aged(q, 60)

    assert call(window, "near") is None
    assert delivery.MATCH_REASONS["called"] in call(window, "other")


# ---- 期限 ----


def test_overdue_question_tells_the_asker_once_to_decide_with_what_came(window, scene):
    q = post(scene["board"], "asker", "どっち？", question_to="なし")
    r = post(scene["board"], "other", "右", reply_to=q)
    assert "期限" not in call(window, "asker")
    aged(q, board_service.REPLY_WITHIN_HOURS * 60 + 1)

    notice = call(window, "asker")

    assert "期限を過ぎた" in notice and f"返事は log {r}" in notice and "add_ask" in notice
    assert call(window, "asker") is None


def test_overdue_question_without_replies_goes_to_the_asker_not_to_the_nearest_work(window, scene):
    near = work("同じ話題の作業", related=[{"type": "topic", "ids": [scene["origin"]]}])
    entered("near", near)
    q = post(scene["board"], "asker", "どっち？", question_to="なし")
    aged(q, board_service.REPLY_WITHIN_HOURS * 60 + 1)

    assert call(window, "near") is None
    assert "返事は無い" in call(window, "asker")
