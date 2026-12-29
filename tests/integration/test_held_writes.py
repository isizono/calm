"""番号の付いた書き込みは1回だけ入り、送り直しの受け口は入っていたかを答える。"""
import asyncio
import contextlib
import json
import time
import uuid
from urllib.parse import quote

import pytest
from fastmcp import Client
from starlette.testclient import TestClient

import src.main as main
from src.db import get_connection
from src.infra import session_identity
from src.infra.held_writes import (
    HOLDABLE_TOOLS,
    NOTICE_HEADER,
    NOTICE_KEY,
    WRITE_ID_HEADER,
)
from src.infra.session_manager import SessionManager
from src.services import feedback_service, material_service, write_receipt_service
from src.services.activity_service import add_activity
from src.services.topic_service import add_topic

TAGS = ["domain:shop", "intent:discuss"]
TABLES = {
    "add_topic": "discussion_topics", "add_logs": "discussion_logs", "add_decisions": "decisions",
    "add_material": "materials", "add_activity": "activities", "add_ask": "asks", "add_habit": "habits",
    "add_feedback_note": "feedback_notes",
}


@pytest.fixture
def headers(monkeypatch):
    state = {session_identity.BRIDGE_SESSION_HEADER: "window"}
    monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)
    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers", lambda **_kw: dict(state))
    return state


@pytest.fixture(autouse=True)
def _env(temp_db, disable_embedding, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "_remote_servers", [])
    monkeypatch.setenv("CALM_SESSION_REGISTRY_PATH", str(tmp_path / "aliases.json"))


@pytest.fixture
def http(temp_db):
    return TestClient(main.mcp.http_app(stateless_http=True), base_url="http://localhost")


@pytest.fixture
def arguments(temp_db, lessons_without_examples):
    """道具ごとの、そのまま通る引数。"""
    topic = add_topic("店の方針", "d", ["domain:shop"])["topic_id"]
    activity = add_activity(title="棚を直す", description="d", tags=TAGS, check_in=False)["activity_id"]
    made = feedback_service.write_feedback_entry(
        name="entry-a", action="create", body="本文", strength="block", timing="pre_tool",
        condition={"tool": "Bash", "all": []},
    )
    assert made["ok"], made
    return {
        "add_topic": {"title": "新しい話題", "description": "d", "tags": ["domain:shop"]},
        "add_logs": {"items": [{"topic_id": topic, "content": "一つめ"}, {"topic_id": topic, "content": "二つめ"}]},
        "add_decisions": {"items": [{"topic_id": topic, "decision": "赤にする", "reason": "目立つから"}]},
        "add_material": {"title": "調べた物", "content": "本文", "tags": ["domain:shop"], "source": "調査"},
        "add_activity": {"title": "看板を作る", "description": "d", "tags": TAGS},
        "add_ask": {
            "question": "棚の塗り直しを頼む前に決めたい", "tags": ["domain:shop"], "blocks": [activity],
            "ask_type": "design_core", "to": "human", "decide": "棚の色をどれにするか", "choices": ["赤", "青"],
            "effects": ["目立つ", "落ち着く"], "recommended": "赤", "reason": "遠くから見えるから",
        },
        "add_habit": {"content": "合言葉を守る"},
        "add_feedback_note": {"name": "entry-a", "kind": "stumble", "body": "また躓いた"},
    }


def call(tool: str, args: dict):
    async def _go():
        async with Client(main.mcp) as client:
            return await client.call_tool(tool, args)

    return asyncio.run(_go()).structured_content


def count(tool: str) -> int:
    with contextlib.closing(get_connection()) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {TABLES[tool]}").fetchone()[0]


def resend(http, tool, args, write_id, **extra_headers):
    return http.post(
        "/session/resend-write", json={"tool": tool, "arguments": args},
        headers={WRITE_ID_HEADER: write_id, session_identity.BRIDGE_SESSION_HEADER: "window", **extra_headers},
    )


def test_every_holdable_tool_is_covered():
    assert set(TABLES) == HOLDABLE_TOOLS


@pytest.mark.parametrize("tool", sorted(HOLDABLE_TOOLS))
def test_same_write_id_is_written_once(headers, arguments, tool):
    before = count(tool)
    headers[WRITE_ID_HEADER] = str(uuid.uuid4())
    call(tool, arguments[tool])
    written = count(tool)
    assert written > before

    again = call(tool, arguments[tool])
    assert count(tool) == written
    assert len(again["already_recorded"]) == written - before


@pytest.mark.parametrize("tool", sorted(HOLDABLE_TOOLS))
def test_resend_writes_what_is_missing_and_only_once(http, arguments, tool):
    write_id = str(uuid.uuid4())
    before = count(tool)
    first = resend(http, tool, arguments[tool], write_id).json()
    assert first["status"] == "recorded", first
    written = count(tool)
    assert written - before == len(first["records"]) > 0

    second = resend(http, tool, arguments[tool], write_id).json()
    assert second == {"status": "already", "records": first["records"], "message": ""}
    assert count(tool) == written


def test_resend_after_the_original_went_in_does_not_write(headers, http, arguments):
    headers[WRITE_ID_HEADER] = write_id = str(uuid.uuid4())
    call("add_material", arguments["add_material"])
    assert resend(http, "add_material", arguments["add_material"], write_id).json()["status"] == "already"
    assert count("add_material") == 1


def test_different_write_ids_with_the_same_content_are_separate_records(headers, arguments):
    for _ in range(2):
        headers[WRITE_ID_HEADER] = str(uuid.uuid4())
        call("add_material", arguments["add_material"])
    assert count("add_material") == 2


def test_receipt_and_record_are_rolled_back_together(headers, http, arguments, monkeypatch):
    """控えを残した直後に失敗したら、控えも記録も残らず、送り直しで入る。"""
    write_id = str(uuid.uuid4())
    real = write_receipt_service.mark_with_conn

    def _mark_then_fail(conn, records):
        real(conn, records)
        raise RuntimeError("boom")

    with monkeypatch.context() as m:
        m.setattr(material_service.write_receipt_service, "mark_with_conn", _mark_then_fail)
        resend(http, "add_material", arguments["add_material"], write_id)
    assert count("add_material") == 0
    assert write_receipt_service.find(write_id) == []
    assert resend(http, "add_material", arguments["add_material"], write_id).json()["status"] == "recorded"
    assert count("add_material") == 1


def test_a_running_write_with_the_same_id_is_waited_for(temp_db):
    """接続が切れた後もサーバーの中で続いている書き込みと、送り直しが重ならない。"""
    calls = []

    async def _write():
        calls.append("start")
        await asyncio.sleep(0.2)
        with contextlib.closing(get_connection()) as conn:
            write_receipt_service.mark_with_conn(conn, [("material", 7)])
            conn.commit()
        return "done"

    async def _both():
        return await asyncio.gather(*(write_receipt_service.run_once("same", _write) for _ in range(2)))

    first, second = asyncio.run(_both())
    assert first == ([], "done")
    assert second == ([{"type": "material", "id": 7}], None)
    assert calls == ["start"]


def test_resend_reports_what_cannot_be_written(http, arguments):
    bad = {**arguments["add_material"], "tags": ["領域の無いタグ"]}
    answer = resend(http, "add_material", bad, str(uuid.uuid4())).json()
    assert answer["status"] == "rejected"
    assert answer["message"]

    missing = {"title": "本文が無い"}
    assert resend(http, "add_material", missing, str(uuid.uuid4())).json()["status"] == "rejected"

    partly = {"items": [*arguments["add_logs"]["items"], {"topic_id": 99999, "content": "行き先が無い"}]}
    answer = resend(http, "add_logs", partly, str(uuid.uuid4())).json()
    assert (answer["status"], len(answer["records"])) == ("recorded", 2)
    assert "2番目" in answer["message"]


@pytest.mark.parametrize(
    ("tool", "write_id"), [("update_activity", "a"), ("retract", "a"), ("add_material", ""), (None, "a")],
)
def test_resend_accepts_only_holdable_tools_with_an_id(http, arguments, tool, write_id):
    assert resend(http, tool, arguments["add_material"], write_id).status_code == 400
    assert count("add_material") == 0


def test_resend_refuses_other_origins(http, arguments):
    answer = resend(http, "add_material", arguments["add_material"], str(uuid.uuid4()), origin="https://evil.example")
    assert answer.status_code == 403
    assert count("add_material") == 0


def test_resent_activity_is_not_checked_in(http, arguments):
    resend(http, "add_activity", arguments["add_activity"], str(uuid.uuid4()))
    with contextlib.closing(get_connection()) as conn:
        row = conn.execute("SELECT status FROM activities ORDER BY id DESC LIMIT 1").fetchone()
    assert row["status"] == "pending"


def test_register_tells_the_launcher_that_receipts_are_kept(http, monkeypatch):
    monkeypatch.setattr(main, "_session_manager", SessionManager())
    assert http.post("/session/register", json={"session_id": "s1"}).json()["write_receipts"] is True


def test_notice_header_becomes_the_first_field(headers):
    headers[NOTICE_HEADER] = quote("接続が切れて返事の無かった記録: 1件を送り直した", safe="")
    result = call("get_habits", {})
    assert next(iter(result)) == NOTICE_KEY
    assert result[NOTICE_KEY].endswith("1件を送り直した")
    del headers[NOTICE_HEADER]
    assert NOTICE_KEY not in call("get_habits", {})


def test_nothing_changes_without_the_headers(headers, arguments):
    call("add_material", arguments["add_material"])
    result = json.dumps(call("add_material", arguments["add_material"]), ensure_ascii=False)
    assert "already_recorded" not in result
    assert count("add_material") == 2
    with contextlib.closing(get_connection()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM write_receipts").fetchone()[0] == 0


def test_warnings_stay_above_the_notice():
    """外側で足した行ほど上に来る。人の決定と食い違う警告を、送り直しの知らせより上に残す。"""
    order = [type(m).__name__ for m in main.mcp.middleware]
    assert order.index("WarningDeliveryMiddleware") < order.index("HeldWritesMiddleware")


def test_a_batch_that_went_in_partly_says_so(headers, http, arguments):
    """入らなかった分の理由は切れた応答にしか無い。「入っていた」だけでは残りが黙って抜ける。"""
    partly = {"items": [*arguments["add_logs"]["items"], {"topic_id": 99999, "content": "行き先が無い"}]}
    headers[WRITE_ID_HEADER] = write_id = str(uuid.uuid4())
    call("add_logs", partly)
    answer = resend(http, "add_logs", partly, write_id).json()
    assert answer["status"] == "already"
    assert "3件のうち2件" in answer["message"]
    assert "3件のうち2件" in call("add_logs", partly)["message"]


@pytest.mark.parametrize("tool", ["add_logs", "add_decisions", "add_material", "add_ask"])
def test_a_locked_database_is_retried_not_given_up(http, arguments, tool, monkeypatch):
    import src.db as db

    real = db.get_connection

    def _impatient(*args, **kwargs):
        conn = real(*args, **kwargs)
        conn.execute("PRAGMA busy_timeout=20")
        return conn

    for module in ("discussion_log_service", "decision_service", "material_service", "ask_service"):
        monkeypatch.setattr(f"src.services.{module}.get_connection", _impatient)
    write_id = str(uuid.uuid4())
    with contextlib.closing(real()) as blocker:
        blocker.execute("BEGIN IMMEDIATE")
        assert resend(http, tool, arguments[tool], write_id).json()["status"] == "retry"
        blocker.rollback()
    assert resend(http, tool, arguments[tool], write_id).json()["status"] == "recorded"


def test_an_exception_inside_the_tool_is_retried(http, arguments, monkeypatch):
    def _boom(*_a, **_kw):
        raise OSError("disk")

    monkeypatch.setattr(material_service, "add_material", _boom)
    assert resend(http, "add_material", arguments["add_material"], str(uuid.uuid4())).json()["status"] == "retry"


def test_a_number_written_by_another_server_meanwhile_counts_as_already_in(http, arguments, monkeypatch):
    """サーバーの入れ替わりで2つが重なり、控えを見た後に相手が先に書いた場合。"""
    write_id = str(uuid.uuid4())
    assert resend(http, "add_material", arguments["add_material"], write_id).json()["status"] == "recorded"
    real, seen = write_receipt_service.find, []

    def _late(wid):
        seen.append(wid)
        return [] if len(seen) == 1 else real(wid)

    monkeypatch.setattr(write_receipt_service, "find", _late)
    answer = resend(http, "add_material", arguments["add_material"], write_id).json()
    assert (answer["status"], answer["message"]) == ("already", "")
    assert count("add_material") == 1


def test_the_remote_server_does_not_expose_the_resend_route(arguments):
    import src.remote as remote

    server = remote._RemoteFastMCP("calm-remote")
    server.mount(main.mcp)
    client = TestClient(server.http_app(stateless_http=True))
    assert resend(client, "add_material", arguments["add_material"], str(uuid.uuid4())).status_code == 404
    assert count("add_material") == 0


def test_a_resent_record_belongs_to_the_window_that_wrote_it(http, arguments, monkeypatch):
    seen = []
    real = main.decision_service.add_decisions
    monkeypatch.setattr(main.decision_service, "add_decisions",
                        lambda *a, **kw: seen.append(kw["caller_session_id"]) or real(*a, **kw))
    resend(http, "add_decisions", arguments["add_decisions"], str(uuid.uuid4()))
    assert seen == ["window"]


# ---- 後から増えた検査・窓の状態との兼ね合い ----


def _human(arguments, **ask):
    item = arguments["add_decisions"]["items"][0]
    return {"items": [{**item, "ask": {"decided_by": "human", "question": "色はどれにするか", **ask}}]}


def _open_activity(activity_id: int, entered_at: str, *, cli: str | None = None) -> None:
    with contextlib.closing(get_connection()) as conn:
        conn.execute(
            "INSERT INTO sessions (session_id, id_kind, harness, cli_session_id, last_checkin_activity_id, "
            "last_checkin_at, activity_entered_at) VALUES ('window', 'bridge', 'claude_code', ?, ?, ?, ?)",
            (cli, activity_id, entered_at, entered_at),
        )
        conn.commit()


def _resend_at(http, tool, args, sent_at, write_id=None):
    return http.post(
        "/session/resend-write", json={"tool": tool, "arguments": args, "sent_at": sent_at},
        headers={WRITE_ID_HEADER: write_id or str(uuid.uuid4()), session_identity.BRIDGE_SESSION_HEADER: "window"},
    ).json()


def _rows(sql, *params):
    with contextlib.closing(get_connection()) as conn:
        return [tuple(r) for r in conn.execute(sql, params)]


def test_a_human_decision_without_a_scope_is_refused_at_once(http, arguments):
    """範囲が必須になる前の形で預かった決定は、何度送っても入らない。混雑と取り違えて送り続けない。"""
    answer = resend(http, "add_decisions", _human(arguments), str(uuid.uuid4())).json()
    assert answer["status"] == "rejected"
    assert "ask.scope" in answer["message"]
    assert count("add_decisions") == 0


@pytest.mark.parametrize("subagent", [False, True])
def test_the_human_words_check_applies_as_in_the_first_call(http, arguments, monkeypatch, subagent):
    monkeypatch.setattr("src.services.human_words_service.missing_quote", lambda *_a: "ask.answer is required")
    args = _human(arguments, scope="all")
    if subagent:
        args[session_identity.AGENT_ID_ARG] = "helper"
    answer = resend(http, "add_decisions", args, str(uuid.uuid4())).json()
    assert answer["status"] == ("recorded" if subagent else "rejected"), answer


@pytest.mark.parametrize("extra", [{"ask": "scope"}, {"reflect": True}])
@pytest.mark.parametrize(("entered", "status"), [("2026-01-01 00:00:10.000", "rejected"), ("2025-12-31 23:00:00.000", "recorded")])
def test_this_activity_is_not_taken_from_a_later_one(http, arguments, extra, entered, status):
    """書いた後で別の作業へ移っていたら、「この作業」を移った先に付けない。"""
    activity = arguments["add_ask"]["blocks"][0]
    _open_activity(activity, entered)
    if "ask" in extra:
        args = _human(arguments, scope="activity")
    else:
        args = {"items": [{**arguments["add_decisions"]["items"][0], "reflect": {"target": "店", "done": "赤い"}}]}
    answer = _resend_at(http, "add_decisions", args, 1767225600.0)  # 2026-01-01 00:00:00 UTC
    assert answer["status"] == status, answer
    if status == "rejected":
        assert "activity:<id>" in answer["message"]
        assert count("add_decisions") == 0
    elif "ask" in extra:
        assert _rows("SELECT activity_id FROM decision_scopes") == [(activity,)]


def test_the_launcher_sends_when_the_record_was_written(monkeypatch):
    from src import launcher
    from src.infra.held_writes import HeldWrite

    sent = []
    monkeypatch.setattr(launcher, "_open_bridge_request", lambda req, timeout: sent.append(json.loads(req.data)))
    launcher._resend_write(HeldWrite(
        write_id="a", tool="add_logs", arguments={"items": []}, session_id="window", target="t",
        record_only=False, sent_at=12.5,
    ))
    assert sent == [{"tool": "add_logs", "arguments": {"items": []}, "sent_at": 12.5}]


def test_a_record_already_in_is_not_refused_for_a_later_activity(headers, http, arguments):
    args = _human(arguments, scope="activity")
    headers[WRITE_ID_HEADER] = write_id = str(uuid.uuid4())
    call("add_decisions", args)
    _open_activity(arguments["add_ask"]["blocks"][0], "2026-01-01 00:00:10.000")
    assert _resend_at(http, "add_decisions", args, 1767225600.0, write_id)["status"] == "already"


def test_a_refused_question_is_told_only_once(http, arguments):
    """断られた問いは起動器の知らせで返るので、受け箱に入らなかった問いの控えには重ねない。"""
    args = {k: v for k, v in arguments["add_ask"].items() if k != "effects"}
    assert resend(http, "add_ask", args, str(uuid.uuid4())).json()["status"] == "rejected"
    assert _rows("SELECT COUNT(*) FROM lost_asks") == [(0,)]
    assert count("add_ask") == 0


def test_a_question_merged_into_an_open_one_counts_as_written(http, arguments):
    first = resend(http, "add_ask", arguments["add_ask"], str(uuid.uuid4())).json()
    write_id = str(uuid.uuid4())
    merged = resend(http, "add_ask", arguments["add_ask"], write_id).json()
    assert (merged["status"], merged["records"]) == ("recorded", first["records"])
    assert resend(http, "add_ask", arguments["add_ask"], write_id).json()["status"] == "already"
    assert _rows("SELECT occurrence_count FROM asks") == [(2,)]


@pytest.mark.parametrize(("last_write_ago", "closed"), [(600, True), (60, False)])
def test_a_resent_record_settles_what_the_window_did_before_it(http, arguments, last_write_ago, closed):
    now = time.time()
    activity = arguments["add_ask"]["blocks"][0]
    _open_activity(activity, "2025-12-31 23:00:00.000", cli="talk")
    with contextlib.closing(get_connection()) as conn:
        conn.execute(
            "INSERT INTO unrecorded_writes (cli_session_id, activity_id, write_count, last_write_at) VALUES ('talk', ?, 1, datetime(?, 'unixepoch'))",
            (activity, now - last_write_ago),
        )
        conn.execute("INSERT INTO research_runs (cli_session_id, calls) VALUES ('talk', 9)")
        conn.commit()
    assert _resend_at(http, "add_logs", arguments["add_logs"], now - 300)["status"] == "recorded"
    assert _rows("SELECT closed_at IS NOT NULL FROM unrecorded_writes") == [(int(closed),)]
    assert _rows("SELECT saved_at IS NOT NULL FROM research_runs") == [(1,)]
