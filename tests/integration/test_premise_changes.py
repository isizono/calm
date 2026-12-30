"""窓が読んだ決定が、読んだ後にほかの窓に置き換え・取り下げ・移し替えられたら、読んだ窓の次の呼び出しの
応答の先頭に1回出ること。サーバーの起動し直しで控えが消えた窓、書き換えの道具の前、問いの答え、
人の決定の警告の相手にも効くこと。
"""
import asyncio
import contextlib
import io
import json
import threading
from http.client import BadStatusLine
from urllib.error import URLError

import httpx2 as httpx
import pytest
from fastmcp import Client

import src.main as main
from hooks import stop_notice_hook
from src.db import get_connection
from src.infra import session_identity
from src.infra.held_writes import WRITE_ID_HEADER
from src.middleware import premise_middleware
from src.services import (
    ask_service,
    conflict_recheck_service,
    premise_service,
    retract_service,
    warning_service,
)
from src.services import embedding_service as emb
from src.services.activity_service import add_activity
from src.services.decision_service import add_decisions
from src.services.relation_service import add_relation, remove_relation
from src.services.topic_service import add_topic

KEY = premise_service.NOTICE_KEY


@pytest.fixture(autouse=True)
def _env(temp_db, disable_embedding, monkeypatch, tmp_path):
    monkeypatch.setattr(premise_service, "_reads", {})
    monkeypatch.setattr(premise_service, "_gaps", {})
    monkeypatch.setenv("HOOK_STATE_DIR", str(tmp_path / "hook-state"))
    connect_as(monkeypatch, "win-a")


def connect_as(monkeypatch, bridge_id: str | None):
    """以後の呼び出しの起動器ヘッダを差し替える。None はヘッダの無い接続。"""
    headers = {session_identity.BRIDGE_SESSION_HEADER: bridge_id} if bridge_id else {}
    monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)
    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers", lambda **_kw: headers)


def restart_server():
    premise_service._reads.clear()
    premise_service._gaps.clear()


def sql(query: str, *params):
    with contextlib.closing(get_connection()) as conn:
        rows = conn.execute(query, params).fetchall()
        conn.commit()
        return rows


def topic(title="保存") -> int:
    return add_topic(title=title, description="d", tags=["domain:test"])["topic_id"]


def decide(topic_id: int, title: str, decided_by: str | None = None, supersedes=None, session="win-b") -> int:
    item = {"topic_id": topic_id, "title": title, "decision": f"{title}にする", "reason": "r"}
    if decided_by:
        item["ask"] = {"decided_by": decided_by, "question": "どうする？", "chosen": title}
    if supersedes:
        item["supersedes"] = supersedes
    result = add_decisions([item], caller_session_id=session)
    assert not result["errors"], result["errors"]
    return result["created"][0]["decision_id"]


def call(tool: str = "get_habits", **args):
    async def run():
        async with Client(main.mcp) as client:
            return await client.call_tool(tool, args)
    return asyncio.run(run())


def notice(result) -> str | None:
    text = (result.structured_content or {}).get(KEY)
    # 値だけを見せるクライアントにも、文だけを見せるクライアントにも、先頭で同じ文が届く
    if text is not None:
        assert list(result.structured_content)[0] == KEY
        assert result.content[0].text == text
    return text


def read(*ids: int):
    return call("get_by_ids", items=[{"type": "decision", "id": i} for i in ids])


def session_row(session_id: str, activity: int | None = None, cli: str | None = None, last_call: str | None = None):
    sql(
        "INSERT INTO sessions (session_id, id_kind, cli_session_id, last_checkin_activity_id, last_tool_call_at) "
        "VALUES (?, 'bridge', ?, ?, ?)",
        session_id, cli, activity, last_call,
    )


def test_replaced_decision_reaches_the_reader_once_with_who_decided_both():
    t = topic()
    old = decide(t, "保存先はSQLite", "claude")
    assert notice(read(old)) is None

    new = decide(t, "保存先はPostgres", "human", supersedes=[old])
    text = notice(call())

    assert "「保存先はSQLite」（Claudeが決めた） → 「保存先はPostgres」（人が決めた）" in text
    assert f'"id": {new}' in text
    assert notice(call()) is None


def test_retracted_decision_without_a_decider_mark_reaches_the_reader():
    d = decide(topic(), "保存先はSQLite")
    read(d)

    retract_service.retract("decision", [d])

    assert "取り下げ: 「保存先はSQLite」（誰が決めたかの印なし）" in notice(call())
    retract_service.retract("decision", [d], undo=True)
    assert "また有効: 「保存先はSQLite」" in notice(call())


def test_decision_moved_to_another_topic_is_reported_only_when_it_leaves():
    here, there = topic("保存"), topic("画面")
    d = decide(here, "一覧は10件", "human")
    read(d)

    add_relation("decision", d, [{"type": "topic", "ids": [there]}])
    assert notice(call()) is None
    remove_relation("decision", d, [{"type": "topic", "ids": [here]}])

    assert "移し替え: 「一覧は10件」（人が決めた） は話題「保存」から「画面」へ移りました" in notice(call())


@pytest.mark.parametrize("tool,args", [
    ("search", {"keyword": "SQLite"}),
    ("get_decisions", {"entity_type": "topic", "entity_id": "TOPIC"}),
    ("get_timeline", {"topic_id": "TOPIC"}),
    ("pull_precedents", {"context": "保存先を決める", "topic_ids": ["TOPIC"]}),
    ("check_in", {"activity_id": "ACTIVITY"}),
])
def test_every_reading_tool_counts_as_reading(tool, args):
    t = topic()
    d = decide(t, "保存先はSQLite", "claude")
    a = add_activity("作業", "d", ["domain:test"], related=[{"type": "topic", "ids": [t]}], check_in=False)["activity_id"]
    fill = {"TOPIC": t, "ACTIVITY": a}
    call(tool, **{k: [fill[x] for x in v] if isinstance(v, list) else fill.get(v, v) for k, v in args.items()})

    retract_service.retract("decision", [d])

    assert "取り下げ: 「保存先はSQLite」" in notice(call())


def test_a_window_is_not_told_about_what_it_did_not_read_or_changed_itself(monkeypatch):
    t = topic()
    old, unread, mine = decide(t, "A案"), decide(t, "B案"), decide(t, "C案")
    read(old, mine)

    retract_service.retract("decision", [unread])
    assert notice(call("retract", entity_type="decision", ids=[mine])) is None
    replaced = call("add_decisions", items=[
        {"topic_id": t, "title": "D案", "decision": "D案にする", "reason": "r", "supersedes": [old]}
    ])
    assert notice(replaced) is None
    assert notice(call()) is None

    # 自分が書いた決定も前提なので、ほかの窓が取り下げれば届く
    retract_service.retract("decision", [replaced.structured_content["created"][0]["decision_id"]])
    assert "取り下げ: 「D案」" in notice(call())


def test_replacing_a_decision_does_not_report_the_older_one_it_had_replaced():
    t = topic()
    a = decide(t, "A案")
    b = decide(t, "B案", supersedes=[a])
    read(a, b)

    replaced = call("add_decisions", items=[
        {"topic_id": t, "title": "C案", "decision": "C案にする", "reason": "r", "supersedes": [b]}
    ])

    assert notice(replaced) is None
    assert notice(call()) is None


def test_change_by_another_window_is_kept_when_the_reader_names_the_decision():
    d = decide(topic(), "A案")
    read(d)
    retract_service.retract("decision", [d])

    assert "取り下げ: 「A案」" in notice(read(d))


def test_reading_the_already_replaced_decision_is_not_a_change():
    t = topic()
    old = decide(t, "A案")
    decide(t, "B案", supersedes=[old])

    read(old)

    assert notice(call()) is None


def test_chain_is_reported_as_one_line_to_the_current_decision():
    t = topic()
    a = decide(t, "A案")
    read(a)
    b = decide(t, "B案", supersedes=[a])
    assert "→ 「B案」" in notice(call())
    read(b)
    decide(t, "C案", supersedes=[b])

    text = notice(call())

    assert "「B案」（誰が決めたかの印なし） → 「C案」" in text
    assert text.count("- 置き換え") == 1


def test_many_changes_are_folded_with_the_ids_of_the_rest():
    t = topic()
    ids = [decide(t, f"案{i}") for i in range(7)]
    read(*ids)
    retract_service.retract("decision", ids)

    text = notice(call())

    assert text.count("- 取り下げ") == 5
    assert "ほか2件" in text and f'"id": {ids[6]}' in text


def test_subagent_reads_are_kept_apart_from_the_parent(monkeypatch):
    d = decide(topic(), "A案")
    sub = {session_identity.AGENT_ID_ARG: "agent-1"}
    call("get_by_ids", items=[{"type": "decision", "id": d}], **sub)
    retract_service.retract("decision", [d])

    assert notice(call()) is None
    assert "取り下げ: 「A案」" in notice(call("get_habits", **sub))


def test_connection_that_cannot_be_told_apart_gets_nothing(monkeypatch):
    connect_as(monkeypatch, None)
    d = decide(topic(), "A案")
    read(d)
    retract_service.retract("decision", [d])

    assert notice(call()) is None
    assert premise_service._reads == {}


def test_after_restart_the_next_call_lists_what_changed_since_the_last_one():
    mine, other = topic("自分の話題"), topic("よその話題")
    a = add_activity("作業", "d", ["domain:test"], related=[{"type": "topic", "ids": [mine]}], check_in=False)["activity_id"]
    session_row("win-a", activity=a, last_call="2026-01-10 00:00:00")
    before, near, far = decide(mine, "前に消えた案"), decide(mine, "自分の案"), decide(other, "よその案")
    sql("UPDATE decisions SET created_at = '2026-01-01 00:00:00'")
    sql("UPDATE decisions SET retracted_at = '2026-01-05 00:00:00' WHERE id = ?", before)
    sql("UPDATE decisions SET retracted_at = '2026-01-11 00:00:00' WHERE id = ?", near)
    sql("UPDATE decisions SET retracted_at = '2026-01-12 00:00:00' WHERE id = ?", far)
    restart_server()

    text = notice(call())

    assert "控えが消えました" in text
    assert "前に消えた案" not in text
    # check_in 先の話題のものを先に出す
    assert text.index("自分の案") < text.index("よその案")
    assert notice(call()) is None


def test_after_restart_calls_running_together_report_only_once():
    session_row("win-a", last_call="2026-01-10 00:00:00")
    d = decide(topic(), "A案")
    sql("UPDATE decisions SET created_at = '2026-01-01 00:00:00'")
    retract_service.retract("decision", [d])
    restart_server()

    async def run():
        async with Client(main.mcp) as client:
            return await asyncio.gather(*(client.call_tool("get_habits", {}) for _ in range(3)))

    assert [notice(r) is not None for r in asyncio.run(run())].count(True) == 1


def test_new_window_is_not_told_about_old_changes():
    session_row("win-a")
    retract_service.retract("decision", [decide(topic(), "A案")])

    assert notice(call()) is None


def add_warning(decision: int, role: str, near: int | None = None, session: str = "win-a", activity: int | None = None) -> int:
    sql(
        "INSERT INTO warnings (decision_id, role, activity_id, session_id, near_decision_id, human_voice, delivered_at) "
        "VALUES (?, ?, ?, ?, ?, 0, CURRENT_TIMESTAMP)",
        decision, role, activity, session, near,
    )
    return sql("SELECT MAX(id) FROM warnings")[0][0]


def test_replacing_by_a_reply_to_a_near_decision_is_the_windows_own_change():
    """返事の引数には警告の番号しか無くても、置き換えたのは返した窓自身。"""
    t = topic()
    old, new = decide(t, "A案", "claude"), decide(t, "B案", "claude", session="win-a")
    read(old)
    # 決定の番号と重ならない警告の番号にする
    sql("INSERT INTO sqlite_sequence (name, seq) VALUES ('warnings', 900)")
    warning = add_warning(new, "writer", near=old)

    replied = call("reply_warning", warning_id=warning, verdict="supersede", reason="考え直した")

    assert replied.structured_content["supersedes"] == [old]
    assert notice(replied) is None
    assert notice(call()) is None


def test_a_replacement_already_told_is_not_repeated_as_a_conflict_result():
    t = topic()
    a = add_activity("先の作業", "d", ["domain:test"], check_in=False)["activity_id"]
    session_row("win-a", activity=a)
    old, new = decide(t, "A案", "claude"), decide(t, "B案", "claude", session="win-b")
    read(old)
    warning = add_warning(new, "writer", session="win-b")
    sql(
        "INSERT INTO conflict_pairs (earlier_decision_id, later_decision_id, earlier_activity_id) VALUES (?, ?, ?)",
        old, new, a,
    )
    with contextlib.closing(get_connection()) as conn:
        warning_service.reply(conn, warning, "supersede", "形が変わる", "win-b", old)
        conn.commit()

    first = call()

    assert "「A案」（Claudeが決めた） → 「B案」（Claudeが決めた）" in notice(first)
    assert "conflict_text" not in first.structured_content
    assert "conflict_text" not in call().structured_content


def test_conflict_result_still_reaches_a_window_that_did_not_read_the_old_decision():
    t = topic()
    a = add_activity("先の作業", "d", ["domain:test"], check_in=False)["activity_id"]
    session_row("win-a", activity=a)
    old, new = decide(t, "A案", "claude"), decide(t, "B案", "claude", session="win-b")
    warning = add_warning(new, "writer", session="win-b")
    sql(
        "INSERT INTO conflict_pairs (earlier_decision_id, later_decision_id, earlier_activity_id) VALUES (?, ?, ?)",
        old, new, a,
    )
    with contextlib.closing(get_connection()) as conn:
        warning_service.reply(conn, warning, "supersede", "形が変わる", "win-b", old)
        conn.commit()

    assert "形が変わる" in call().structured_content["conflict_text"]


@pytest.mark.parametrize("restarted", [False, True])
def test_notice_waits_for_a_response_it_fits_in(monkeypatch, restarted):
    session_row("win-a", last_call="2026-01-10 00:00:00")
    d = decide(topic(), "A案")
    sql("UPDATE decisions SET created_at = '2026-01-01 00:00:00'")
    read(d)
    retract_service.retract("decision", [d])
    if restarted:
        restart_server()
        sql("UPDATE sessions SET last_tool_call_at = '2026-01-10 00:00:00'")
    with monkeypatch.context() as m:
        m.setattr(premise_middleware, "fits", lambda _result, _text: False)
        assert notice(call()) is None

    assert "取り下げ: 「A案」" in notice(call())
    assert notice(call()) is None


def test_record_only_window_gets_nothing(monkeypatch):
    d = decide(topic(), "A案")
    monkeypatch.setattr(premise_middleware, "is_record_only_caller", lambda: True)
    read(d)
    retract_service.retract("decision", [d])

    assert notice(call()) is None


@pytest.mark.parametrize("restarted", [False, True])
def test_a_resent_write_counts_as_the_windows_own_change(restarted):
    session_row("win-a", last_call="2026-01-10 00:00:00")
    t = topic()
    old = decide(t, "A案")
    sql("UPDATE decisions SET created_at = '2026-01-01 00:00:00'")
    read(old)
    if restarted:
        restart_server()
        sql("UPDATE sessions SET last_tool_call_at = '2026-01-10 00:00:00'")
    item = {"topic_id": t, "title": "B案", "decision": "B案にする", "reason": "r", "supersedes": [old]}

    async def resend():
        transport = httpx.ASGITransport(app=main.mcp.http_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            return await c.post(
                "/session/resend-write", json={"tool": "add_decisions", "arguments": {"items": [item]}},
                headers={WRITE_ID_HEADER: "w-1", session_identity.BRIDGE_SESSION_HEADER: "win-a"},
            )

    assert asyncio.run(resend()).json()["status"] == "recorded"
    assert notice(call()) is None


# --- 道具の前 ---


@pytest.fixture
def server(monkeypatch):
    """hook からサーバーへの接続を、同じアプリの経路へつなぐ。"""
    transport = httpx.ASGITransport(app=main.mcp.http_app())

    class Opener:
        def open(self, request, timeout):
            async def post():
                async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
                    return await c.post(request.selector, content=request.data, headers=dict(request.header_items()))
            box = []
            worker = threading.Thread(target=lambda: box.append(asyncio.run(post())))
            worker.start()
            worker.join()
            return contextlib.closing(io.BytesIO(box[0].content))

    monkeypatch.setattr("src.infra.loopback_http.NO_PROXY_OPENER", Opener())


def run_hook(monkeypatch, cli: str, **extra) -> dict:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": cli, "tool_name": "Edit", **extra})))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    stop_notice_hook.main()
    return json.loads(out.getvalue() or "{}").get("hookSpecificOutput", {})


def test_change_is_shown_before_the_next_edit_without_blocking_it(server, monkeypatch):
    session_row("win-a", cli="cli-a")
    d = decide(topic(), "保存先はSQLite", "human")
    read(d)
    retract_service.retract("decision", [d])

    assert run_hook(monkeypatch, "cli-a", agent_type="helper") == {}
    shown = run_hook(monkeypatch, "cli-a")

    assert "取り下げ: 「保存先はSQLite」（人が決めた）" in shown["additionalContext"]
    assert "permissionDecision" not in shown
    # 見せたものは、次の書き換えの前にも次の呼び出しにも出さない
    assert run_hook(monkeypatch, "cli-a") == {}
    assert notice(call()) is None


def test_codex_shows_the_change_before_its_next_command(server, monkeypatch):
    monkeypatch.setenv("CALM_HARNESS", "codex")
    session_row("win-a", cli="cli-a")
    d = decide(topic(), "A案")
    read(d)
    retract_service.retract("decision", [d])

    assert "取り下げ: 「A案」" in run_hook(monkeypatch, "cli-a", tool_name="Bash")["additionalContext"]


def test_reading_tools_ask_only_once_in_a_while(server, monkeypatch):
    session_row("win-a", cli="cli-a")
    d = decide(topic(), "A案")
    read(d)
    assert run_hook(monkeypatch, "cli-a", tool_name="Read") == {}
    retract_service.retract("decision", [d])

    assert run_hook(monkeypatch, "cli-a", tool_name="Read") == {}
    assert "取り下げ: 「A案」" in run_hook(monkeypatch, "cli-a", tool_name="Edit")["additionalContext"]


def test_a_denied_call_leaves_the_change_for_the_next_one(server, monkeypatch):
    session_row("win-a", cli="cli-a")
    d = decide(topic(), "A案")
    read(d)
    retract_service.retract("decision", [d])
    monkeypatch.setenv("CALM_STOP_NOTICE_MODE", "deny")
    with monkeypatch.context() as m:
        m.setattr(stop_notice_hook, "take_items", lambda _cli: ([{"role": "partner"}], None, True))
        m.setattr("src.services.warning_service.render", lambda _items: "人の言葉")
        denied = run_hook(m, "cli-a")

    assert denied["permissionDecision"] == "deny" and "前提の変化" not in json.dumps(denied, ensure_ascii=False)
    assert "取り下げ: 「A案」" in run_hook(monkeypatch, "cli-a")["additionalContext"]


def test_edit_goes_on_silently_when_the_server_is_not_there(monkeypatch):
    class Refused:
        def open(self, request, timeout):
            raise ConnectionRefusedError

    monkeypatch.setattr("src.infra.loopback_http.NO_PROXY_OPENER", Refused())

    assert run_hook(monkeypatch, "cli-a") == {}


@pytest.mark.parametrize("failure", [TimeoutError(), URLError(TimeoutError())])
def test_edits_after_a_timeout_do_not_wait_for_the_server_again(monkeypatch, failure):
    asked = []

    class Hung:
        def open(self, request, timeout):
            asked.append(timeout)
            raise failure

    monkeypatch.setattr("src.infra.loopback_http.NO_PROXY_OPENER", Hung())

    assert run_hook(monkeypatch, "cli-a") == {}
    assert run_hook(monkeypatch, "cli-a") == {}
    assert len(asked) == 1


def test_change_stays_unread_when_the_hook_has_stopped_waiting(server, monkeypatch):
    session_row("win-a", cli="cli-a")
    d = decide(topic(), "A案")
    read(d)
    retract_service.retract("decision", [d])
    monkeypatch.setattr(stop_notice_hook, "_PREMISE_TIMEOUT_SEC", -1)

    assert run_hook(monkeypatch, "cli-a") == {}
    assert "取り下げ: 「A案」" in notice(call())


def test_warning_is_still_shown_when_the_server_answers_garbage(monkeypatch):
    class Garbage:
        def open(self, request, timeout):
            raise BadStatusLine("x")

    monkeypatch.setattr("src.infra.loopback_http.NO_PROXY_OPENER", Garbage())
    monkeypatch.setattr(stop_notice_hook, "take_items", lambda _cli: ([{"role": "partner"}], None, False))
    monkeypatch.setattr("src.services.warning_service.render", lambda _items: "警告の文")

    assert run_hook(monkeypatch, "cli-a")["additionalContext"] == "警告の文"


def test_remote_connection_does_not_ask_the_local_server(server, monkeypatch):
    session_row("win-a", cli="cli-a")
    d = decide(topic(), "A案")
    read(d)
    retract_service.retract("decision", [d])
    monkeypatch.setenv("CALM_URL", "https://example.com/mcp")

    assert run_hook(monkeypatch, "cli-a") == {}


# --- 問いの答え・警告の相手 ---


def test_answer_carries_the_related_decisions_changed_after_the_question():
    mine, other = topic("保存"), topic("よそ")
    a = add_activity("作業", "d", ["domain:test"], related=[{"type": "topic", "ids": [mine]}], check_in=False)["activity_id"]
    near, far = decide(mine, "保存先はSQLite", "claude"), decide(other, "よその案")
    sql("UPDATE decisions SET created_at = '2026-01-01 00:00:00'")
    ask = ask_service.add_ask("保存先を分ける？", [a], ["domain:test"], session_id="win-a")["id"]
    decide(mine, "保存先はPostgres", "human", supersedes=[near])
    retract_service.retract("decision", [far])
    assert "error" not in ask_service.answer_ask(ask, "分ける")

    [from_list] = call("get_asks", ids=[ask], status=None).structured_content["asks"]
    [from_checkin] = call("check_in", activity_id=a).structured_content["control"]["asks"]["awaiting_triage"]

    for item in (from_list, from_checkin):
        lines = "\n".join(item[premise_service.ASK_KEY])
        assert "「保存先はSQLite」（Claudeが決めた） → 「保存先はPostgres」（人が決めた）" in lines
        assert "よその案" not in lines


def test_answer_lists_two_changes_and_only_those_after_its_own_question():
    t = topic()
    a = add_activity("作業", "d", ["domain:test"], related=[{"type": "topic", "ids": [t]}], check_in=False)["activity_id"]
    ids = [decide(t, f"案{i}") for i in range(9)]
    sql("UPDATE decisions SET created_at = '2026-01-01 00:00:00'")
    early, late = (ask_service.add_ask(q, [a], ["domain:test"], session_id="win-a")["id"] for q in ("色は？", "保存先は？"))
    for ask, at in ((early, "2026-01-02 00:00:00"), (late, "2026-01-04 00:00:00")):
        ask_service.answer_ask(ask, "進める")
        sql("UPDATE asks SET first_seen_at = ? WHERE id = ?", at, ask)
    retract_service.retract("decision", ids)
    sql("UPDATE decisions SET retracted_at = '2026-01-03 00:00:00'")

    asks = {x["id_raw"]: x for x in call("get_asks", ids=[early, late], status=None).structured_content["asks"]}

    lines = asks[early][premise_service.ASK_KEY]
    assert sum(line.startswith("- 取り下げ") for line in lines) == 2
    assert "ほか7件" in lines[-1] and lines[-1].count('"id"') == 5
    assert premise_service.ASK_KEY not in asks[late]


def test_answer_has_no_extra_key_when_nothing_changed():
    a = add_activity("作業", "d", ["domain:test"], check_in=False)["activity_id"]
    ask = ask_service.add_ask("どうする？", [a], ["domain:test"], session_id="win-a")["id"]
    ask_service.answer_ask(ask, "進める")

    [item] = call("get_asks", ids=[ask], status=None).structured_content["asks"]

    assert premise_service.ASK_KEY not in item


@pytest.mark.parametrize("decided_by,reaches", [("human", True), (None, False)])
def test_human_decision_warns_the_window_that_read_a_near_decision(monkeypatch, decided_by, reaches):
    """読んだ窓の作業は、近い決定の話題にも同じ線にもつながっていない。"""
    monkeypatch.setattr(emb, "_server_initialized", True)
    monkeypatch.setattr(emb, "_backfill_done", True)
    # 「保存先」の入る文だけを同じ向きの単位ベクトルにする
    monkeypatch.setattr(
        emb, "_encode_batch",
        lambda texts, prefix: [[float(i == (0 if "保存先" in t else 1)) for i in range(384)] for t in texts],
    )
    a = add_activity("離れた作業", "d", ["domain:test"], check_in=False)["activity_id"]
    session_row("win-a", activity=a)
    near = decide(topic("保存"), "保存先はSQLite")
    read(near)

    x = decide(topic("別"), "保存先はPostgres", decided_by)

    rows = sql("SELECT activity_id FROM warnings WHERE decision_id = ? AND role = 'partner'", x)
    assert ([r[0] for r in rows] == [a]) is reaches


def test_reader_is_found_when_a_human_decision_is_rechecked(monkeypatch):
    """書いた時に近さで探せなかった人の決定も、照らし直しで読んだ窓の作業に届く。"""
    a = add_activity("離れた作業", "d", ["domain:test"], check_in=False)["activity_id"]
    session_row("win-a", activity=a)
    near = decide(topic("保存"), "保存先はSQLite")
    read(near)
    x = decide(topic("別"), "保存先はPostgres", "human")
    assert sql("SELECT 1 FROM warnings WHERE decision_id = ? AND role = 'partner'", x) == []
    monkeypatch.setattr(conflict_recheck_service, "_embedding", lambda _d: [0.0])
    monkeypatch.setattr(
        "src.services.search_service.find_related_records",
        lambda *_a, **_k: [{"type": "decision", "id": near, "distance": 0.0}],
    )

    with contextlib.closing(get_connection()) as conn:
        conflict_recheck_service.run(conn, exclude=[], caller_session_id="win-b")

    rows = sql("SELECT activity_id FROM warnings WHERE decision_id = ? AND role = 'partner'", x)
    assert [r[0] for r in rows] == [a]
