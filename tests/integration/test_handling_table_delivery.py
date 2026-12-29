"""条件の表を返す道具・表が変わったときの知らせ・つなぎ方で動かない働きの1行を、道具の呼び出しで見る。"""
import contextlib
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastmcp import Client

import src.main as main
from src import handling_table
from src.db import get_connection
from src.infra import session_identity
from src.middleware import warning_middleware
from src.middleware.connection_limits_middleware import NOTICE_KEY as LIMITS_KEY
from src.services import (
    handling_table_service,
    rule_update_service,
    session_ledger_service,
)
from src.services.activity_service import add_activity

RULES_KEY = rule_update_service.NOTICE_KEY
WINDOW = "window-A"


@pytest.fixture(autouse=True)
def _env(temp_db, disable_embedding, monkeypatch):
    monkeypatch.setattr(main, "_remote_servers", [])
    monkeypatch.setattr(handling_table_service, "resolve_cli_session", lambda _id: None)
    connect(monkeypatch, WINDOW)


def connect(monkeypatch, bridge_id: str | None, **headers: str):
    sent = {session_identity.BRIDGE_SESSION_HEADER: bridge_id} if bridge_id else {}
    sent.update({k.replace("_", "-"): v for k, v in headers.items()})
    monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)
    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers", lambda **_kw: sent)


def run(sql: str, *params):
    with contextlib.closing(get_connection()) as conn:
        rows = conn.execute(sql, params).fetchall()
        conn.commit()
        return rows


def window(harness: str | None = "claude_code", *, cli: str | None = "cli-A", spoke: bool = False,
           mode: str = "interactive", session_id: str = WINDOW):
    run(
        "INSERT OR REPLACE INTO sessions (session_id, id_kind, harness, cli_session_id, mode, last_human_prompt_at) "
        "VALUES (?, 'bridge', ?, ?, ?, CASE WHEN ? THEN CURRENT_TIMESTAMP END)",
        session_id, harness, cli, mode, spoke,
    )


async def call(tool: str = "get_habits", **args) -> dict:
    async with Client(main.mcp) as client:
        return (await client.call_tool(tool, args, raise_on_error=False)).structured_content


def change_table(monkeypatch, old: str, new: str):
    before = handling_table.body()
    assert old in before
    monkeypatch.setattr(handling_table, "body", lambda: before.replace(old, new))


# ---- 表を返す道具 ----


@pytest.mark.asyncio
async def test_table_is_the_same_from_every_connection(monkeypatch):
    window(spoke=True)
    local = await call("get_handling_table")
    assert local["connection"]["kind"] == "claude_code"
    assert [r["name"] for r in local["rows"]] == [r.name for r in handling_table.ROWS]
    assert all(r["works_here"] == r["works_on"]["claude_code"] for r in local["rows"])

    connect(monkeypatch, None)
    hookless = await call("get_handling_table")
    assert hookless["connection"]["kind"] == "hookless"
    assert hookless["version"] == local["version"]

    def shared(rows):
        return [{k: v for k, v in r.items() if k != "works_here"} for r in rows]
    assert shared(hookless["rows"]) == shared(local["rows"])


@pytest.mark.asyncio
async def test_phase_narrows_and_rejects_unknown():
    result = await call("get_handling_table", phase="end")
    assert {r["phase"] for r in result["rows"]} == {"終える"}
    assert (await call("get_handling_table", phase="sleep"))["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.asyncio
async def test_values_show_what_this_server_uses(monkeypatch):
    monkeypatch.setattr("src.config.ONEOFF_AUTOCLOSE_DAYS", 5)
    values = {v["name"]: v for v in (await call("get_handling_table"))["values"]}
    assert (values["oneoff_close_days"]["amount"], values["oneoff_close_days"]["amount_here"]) == (14, 5)
    assert "amount_here" not in values["goal_recheck_hours"]
    # 設定の違うサーバーが同じDBを使っても、表の版は上がらない
    monkeypatch.setattr("src.config.ONEOFF_AUTOCLOSE_DAYS", 14)
    assert (await call("get_handling_table"))["version"] == 1


@pytest.mark.asyncio
async def test_silent_window_is_told_that_hook_rows_do_not_work_here():
    window(spoke=False)
    result = await call("get_handling_table")
    here = {r["name"]: r["works_here"] for r in result["rows"]}
    assert result["connection"]["hooks"]
    assert here["answer-wakes-worker"] == "no" and here["close-activity"] == "yes"


def test_windows_reading_at_the_same_time_all_get_the_table():
    """新しい版を最初に書くのを取り合っても、道具がエラーを返さず、版も重ならない。"""
    for round_ in range(5):
        run("DELETE FROM session_rules")
        run("DELETE FROM rule_versions")
        start = threading.Barrier(8)

        def read(_, start=start):
            start.wait()
            return handling_table_service.get_table("end")

        with ThreadPoolExecutor(8) as pool:
            assert [r.get("version") for r in pool.map(read, range(8))] == [1] * 8, round_


# ---- 版が変わったときの知らせ ----


@pytest.mark.asyncio
async def test_changed_rows_reach_a_window_that_read_the_table_once(monkeypatch):
    window(spoke=True)
    assert (await call("get_handling_table"))["version"] == 1
    assert RULES_KEY not in await call()

    change_table(monkeypatch, "1つの答えで起こす窓は1つ、1回だけ", "1つの答えで起こす窓は2つまで")
    # 知らせはつなぎ直した後の呼び出しでも届く
    text = (await call())[RULES_KEY]
    assert "■ 起こす・渡す・終える条件の表" in text
    assert "＋ 人の答えで、その作業の窓を起こす｜禁止: 1つの答えで起こす窓は2つまで" in text
    assert "掲示板の問いを閉じる" not in text
    assert RULES_KEY not in await call()
    assert (await call("get_handling_table"))["version"] == 2


@pytest.mark.asyncio
async def test_window_that_never_read_the_table_hears_nothing(monkeypatch):
    window(spoke=True)
    await call()
    change_table(monkeypatch, "1回だけ", "2回まで")
    assert RULES_KEY not in await call()


@pytest.mark.asyncio
async def test_reading_the_new_table_is_not_followed_by_a_notice(monkeypatch):
    window(spoke=True)
    await call("get_handling_table")
    change_table(monkeypatch, "1回だけ", "2回まで")
    assert RULES_KEY not in await call("get_handling_table")
    assert RULES_KEY not in await call()


@pytest.mark.asyncio
async def test_subagent_reading_is_not_the_parents_reading():
    window(spoke=True)
    await call("get_handling_table", **{session_identity.AGENT_ID_ARG: "agent-1"})
    assert run("SELECT 1 FROM session_rules WHERE kind = 'handling'") == []


@pytest.mark.asyncio
async def test_unidentified_connection_sees_the_version_on_check_in(monkeypatch):
    activity = add_activity(title="作業", description="説明", tags=["domain:test", "intent:investigate"])
    connect(monkeypatch, None)
    result = await call("check_in", activity_id=activity["activity_id"])
    assert "起こす・渡す・終える条件の表 第1版" in result[rule_update_service.VERSION_LINE_KEY]


# ---- つなぎ方で動かない働きの1行 ----


@pytest.mark.asyncio
async def test_window_with_running_hooks_gets_no_line():
    window(spoke=True)
    assert LIMITS_KEY not in await call()
    assert LIMITS_KEY not in await call()


@pytest.mark.asyncio
async def test_codex_window_is_told_once_that_answers_do_not_wake_it():
    window("codex", cli=None, spoke=True)
    line = (await call())[LIMITS_KEY]
    assert "手元のCodex" in line and "止まった窓は起きない" in line and "\n" not in line
    assert "跡がありません" not in line
    assert LIMITS_KEY not in await call()


@pytest.mark.parametrize("harness,cli", [("claude_code", "cli-A"), ("codex", None)])
@pytest.mark.asyncio
async def test_window_whose_hooks_never_ran_is_treated_like_one_without_hooks(harness, cli):
    window(harness, cli=cli, spoke=False)
    line = (await call())[LIMITS_KEY]
    assert "hookが動いた跡がありません" in line
    assert "止まった窓は起きない" in line and "終わり際に記録の漏れは確かめられない" in line
    assert LIMITS_KEY not in await call()


@pytest.mark.parametrize("trace", ["cursor", "earlier_row"])
@pytest.mark.asyncio
async def test_other_traces_of_the_same_conversation_count(trace):
    """台帳に行ができる前に人が話した窓・つなぎ直した窓を、hookの無い窓と取り違えない。"""
    if trace == "cursor":
        run("INSERT INTO feedback_output_cursor (session_id) VALUES ('cli-A')")
    else:
        window(spoke=True, session_id="window-before")
        run("UPDATE sessions SET ended_at = CURRENT_TIMESTAMP, ended_reason = 'unregister'")
    window(spoke=False)
    assert LIMITS_KEY not in await call()


@pytest.mark.asyncio
async def test_no_trace_proves_nothing_while_lessons_are_switched_off():
    """教訓を切るとhookは人の発話の時刻しか残さない。機械の発話で始まった窓を、hookの無い窓と決めつけない。"""
    run("UPDATE feedback_switch SET mode = 'off'")
    window(spoke=False)
    assert LIMITS_KEY not in await call()
    assert "connection" not in await call("get_handling_table")


@pytest.mark.asyncio
async def test_window_not_known_yet_is_judged_later():
    assert LIMITS_KEY not in await call()
    window("claude_code", cli=None)
    assert LIMITS_KEY not in await call()
    window("codex", cli=None, spoke=True)
    assert LIMITS_KEY in await call()


@pytest.mark.asyncio
async def test_remote_window_through_the_launcher(monkeypatch):
    monkeypatch.setattr(warning_middleware, "HOOKS_CARRY_STOPS", False)
    line = (await call())[LIMITS_KEY]
    assert "遠隔接続" in line and "止める指示は、作業の途中で届くとは限らない" in line
    assert LIMITS_KEY not in await call()


@pytest.mark.asyncio
async def test_connector_with_a_connection_id_is_told_once(monkeypatch):
    connect(monkeypatch, None, mcp_session_id="connection-1")
    line = (await call())[LIMITS_KEY]
    assert "コネクタ" in line and "前の会話の要点は自動で出ない" in line
    assert LIMITS_KEY not in await call()


@pytest.mark.asyncio
async def test_connection_without_any_id_is_told_when_it_opens_work_or_asks(monkeypatch):
    connect(monkeypatch, None)
    assert LIMITS_KEY not in await call()
    opened = await call(
        "add_activity", title="作業", description="説明", tags=["domain:test", "intent:investigate"],
    )
    assert LIMITS_KEY in opened, opened
    assert LIMITS_KEY in await call("check_in", activity_id=opened["activity_id"])
    assert run("SELECT 1 FROM session_rules") == []


@pytest.mark.asyncio
async def test_subagent_and_headless_windows_get_no_line():
    window("codex", cli=None, spoke=True)
    assert LIMITS_KEY not in await call(**{session_identity.AGENT_ID_ARG: "agent-1"})
    window(mode="headless", spoke=False)
    assert LIMITS_KEY not in await call()


@pytest.mark.asyncio
async def test_line_waits_when_the_response_is_full(monkeypatch):
    window("codex", cli=None, spoke=True)
    monkeypatch.setattr("src.middleware.connection_limits_middleware.fits", lambda *_: False)
    assert LIMITS_KEY not in await call()
    monkeypatch.setattr("src.middleware.connection_limits_middleware.fits", lambda *_: True)
    assert LIMITS_KEY in await call()


@pytest.mark.asyncio
async def test_line_survives_reconnect_and_table_changes(monkeypatch):
    window("codex", cli=None, spoke=True)
    assert LIMITS_KEY in await call()
    change_table(monkeypatch, "1回だけ", "2回まで")
    result = await call()
    assert LIMITS_KEY not in result and RULES_KEY not in result


def test_codex_prompt_hook_leaves_the_trace_by_window_id():
    window("codex", cli=None)
    session_ledger_service.record_human_turn_of_window(WINDOW)
    session_ledger_service.record_human_turn_of_window(None)
    ((at, words),) = [tuple(r) for r in run("SELECT last_human_prompt_at, last_human_prompt FROM sessions")]
    assert at is not None and words is None
