"""人の言葉が、記録に引用で結ばれるまで控えに残り、結ばれていない分が次の応答と次の窓に出る。"""
import contextlib
import json

import pytest
from fastmcp import Client

import src.main as main
from hooks import human_words_hook, session_start_hook, user_prompt_submit_hook
from hooks.hook_state import HookState
from src.db import get_connection
from src.harness import ClaudeCodeHarness, CodexHarness
from src.infra import session_identity
from src.middleware import human_words_middleware
from src.services import checkin_notices_service
from src.services import human_words_service as words
from src.services.activity_service import add_activity
from src.services.ask_service import DASHBOARD_SESSION_ID, add_ask, answer_ask
from src.services.topic_service import add_topic

KEY = words.NOTICE_KEY


@pytest.fixture(autouse=True)
def _env(temp_db, disable_embedding, monkeypatch, tmp_path):
    monkeypatch.setenv("CALM_DB_PATH", temp_db)
    monkeypatch.setenv("CALM_BETA", "human-words")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ATTENDED", "1")
    for name in ("CALM_URL", "CLAUDECODE", "CLAUDE_JOB_DIR", "CLAUDE_CODE_ENTRYPOINT", human_words_hook.ORDERED_WINDOW_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(main, "_remote_servers", [])
    monkeypatch.setattr(HookState, "BASE_DIR", tmp_path / "hook-state")
    checkin_notices_service._shown_callers.clear()


@pytest.fixture
def window(monkeypatch):
    """呼び出し元の窓。talkは会話の識別子（Noneなら会話の分からない接続）。"""
    state = {"id": "window-A", "talk": "talk-A", "cwd": "/work/shop", "headers": {}, "local": True}
    monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)
    monkeypatch.setattr(
        "fastmcp.server.dependencies.get_http_headers",
        lambda **_kw: {**({session_identity.BRIDGE_SESSION_HEADER: state["id"]} if state["id"] else {}), **state["headers"]},
    )

    def resolve(_id):
        return {"cli_session_id": state["talk"], "cwd": state["cwd"]} if state["talk"] else None

    monkeypatch.setattr(words, "resolve_cli_session", resolve)
    monkeypatch.setattr(human_words_middleware, "resolve_cli_session", resolve)
    monkeypatch.setattr(words, "find_launcher_registration", lambda _id: {} if state["local"] else None)
    return state


def sql(statement: str, *params):
    with contextlib.closing(get_connection()) as conn:
        rows = conn.execute(statement, params).fetchall()
        conn.commit()
        return rows


def say(text: str, talk: str = "talk-A", *, asked: str | None = None, tmp_path=None, show=True, **extra) -> str | None:
    data = {"session_id": talk, "prompt": text, "cwd": "/work/shop", **extra}
    if asked:
        path = tmp_path / f"{talk}.jsonl"
        path.write_text(json.dumps(
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": asked}]}}
        ) + "\n", encoding="utf-8")
        data["transcript_path"] = str(path)
    return human_words_hook.on_prompt(data, ClaudeCodeHarness(), show=show)


def close(talk: str, activity_id: int | None = None) -> None:
    sql(
        "INSERT INTO sessions (session_id, id_kind, cli_session_id, last_checkin_activity_id, last_checkin_at, ended_at, ended_reason) "
        "VALUES (?, 'bridge', ?, ?, datetime('now'), datetime('now'), 'unregister')",
        f"bridge-{talk}", talk, activity_id,
    )


def work(title: str = "公開の準備") -> int:
    return add_activity(title=title, description="説明", tags=["domain:shop", "intent:discuss"], check_in=False)["activity_id"]


def topic() -> int:
    return add_topic("公開", "d", tags=["domain:shop"])["topic_id"]


def item(topic_id: int, decision: str, quote: str | None = None, **ask) -> dict:
    ask = {"decided_by": "human", "scope": "all", "question": f"{decision}？", "chosen": decision, **ask}
    return {"topic_id": topic_id, "title": decision, "decision": decision, "reason": "人が答えた",
            "ask": {**ask, "answer": quote} if quote else ask}


async def call(tool: str, **args) -> dict:
    async with Client(main.mcp) as client:
        return (await client.call_tool(tool, args)).structured_content


async def decide(*items) -> dict:
    return await call("add_decisions", items=list(items))


def bodies() -> list[tuple]:
    return [tuple(r) for r in sql("SELECT body, settled_at IS NOT NULL FROM human_words ORDER BY id")]


# ---- 溜める ----


def test_every_utterance_stays_until_it_is_bound(tmp_path):
    say("公開はしない", asked="直しました。公開しますか？", tmp_path=tmp_path)
    say("区切りはセミコロンだよ")
    rows = sql("SELECT body, asked, has_fact, settled_at FROM human_words ORDER BY id")
    assert [tuple(r) for r in rows] == [
        ("公開はしない", "直しました。公開しますか？", 1, None), ("区切りはセミコロンだよ", None, 1, None),
    ]


@pytest.mark.parametrize("extra", [
    {"agent_type": "Explore"}, {"prompt": "/clear"}, {"prompt": "<command-name>/x</command-name>"}, {"prompt": "  "},
])
def test_what_is_not_a_persons_utterance_is_not_kept(extra):
    say("公開はしない", **{k: v for k, v in extra.items() if k != "prompt"}) if "prompt" not in extra else say(extra["prompt"])
    assert bodies() == []


def test_nothing_is_kept_unless_turned_on_or_when_remote(monkeypatch):
    monkeypatch.setenv("CALM_URL", "https://example.test/mcp")
    say("公開はしない")
    monkeypatch.delenv("CALM_URL")
    monkeypatch.delenv("CALM_BETA")
    say("公開はしない")
    assert bodies() == []


@pytest.mark.parametrize("env", [
    {"CLAUDE_CODE_SESSION_ATTENDED": "0"},
    {"CLAUDE_CODE_SESSION_ATTENDED": None, "CLAUDE_CODE_ENTRYPOINT": "sdk-cli"},
    {"CLAUDE_CODE_SESSION_ATTENDED": None, "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_JOB_DIR": "/jobs/1"},
    {"CALM_ORDERED_WINDOW": "1"},
])
def test_orders_written_by_claude_are_not_kept_as_a_persons_words(monkeypatch, env):
    for name, value in env.items():
        monkeypatch.delenv(name) if value is None else monkeypatch.setenv(name, value)
    say("公開はしない")
    human_words_hook.on_choice({"session_id": "talk-A", "tool_response": {"answers": {"公開しますか？": "しない"}}})
    assert bodies() == []


def test_codex_started_by_claude_is_not_kept_but_a_persons_codex_is(monkeypatch):
    data = {"session_id": "talk-A", "prompt": "公開はしない", "cwd": "/work/shop"}
    monkeypatch.setenv("CLAUDECODE", "1")
    human_words_hook.on_prompt(data, CodexHarness(), show=True)
    assert bodies() == []
    monkeypatch.delenv("CLAUDECODE")
    human_words_hook.on_prompt(data, CodexHarness(), show=True)
    assert len(bodies()) == 1


def test_no_database_file_is_created_by_the_hook(monkeypatch, tmp_path):
    missing = tmp_path / "none" / "calm.db"
    monkeypatch.setenv("CALM_DB_PATH", str(missing))
    assert say("公開はしない") is None
    assert not missing.exists()


def test_before_the_tables_exist_the_hook_stays_silent():
    sql("DROP TABLE human_word_links")
    sql("DROP TABLE human_words")
    assert say("公開はしない") is None
    assert human_words_hook.after_compact_lines("talk-A") == []


def test_choices_picked_on_the_question_screen_are_kept_with_the_question():
    human_words_hook.on_choice({
        "session_id": "talk-A", "cwd": "/work/shop", "tool_name": "AskUserQuestion",
        "tool_response": {"questions": [], "answers": {"公開しますか？": "しない", "通知は？": ["メール", "画面"]}},
    })
    assert [tuple(r) for r in sql("SELECT asked, body FROM human_words ORDER BY id")] == [
        ("公開しますか？", "しない"), ("通知は？", "メール、画面"),
    ]


def test_old_words_go_and_bound_words_lose_only_their_body():
    for text in ("古い言葉は消える", "結ばれた言葉", "まだの言葉"):
        say(text)
    sql("UPDATE human_words SET said_at = datetime('now', '-31 days') WHERE id = 1")
    sql("UPDATE human_words SET settled_at = datetime('now', '-2 days') WHERE id = 2")
    with contextlib.closing(get_connection()) as conn:
        words.prune(conn)
        conn.commit()
    assert bodies() == [("", 1), ("まだの言葉", 0)]


# ---- 結ぶ・照らす ----


@pytest.mark.asyncio
async def test_a_quote_binds_the_words_and_shows_with_the_answer(window):
    say("うーん、公開は しない。まだ早い")
    result = await decide(item(topic(), "公開しない", "公開はしない"))
    assert result["created"][0]["quote_check"] == {"state": "verified"}
    assert KEY not in result
    assert bodies()[0][1] == 1
    found = await call("find_answers", question="公開しますか")
    assert "元の言葉「公開はしない」" in found["records"][0]["human_answer"]
    assert "unrecorded_words" not in found


@pytest.mark.asyncio
async def test_human_mark_without_a_quote_is_refused_while_the_words_are_kept(window):
    say("公開はしない")
    t = topic()
    result = await decide(item(t, "公開しない"), item(t, "名前は倉庫", decided_by="claude"))
    assert len(result["created"]) == 1 and [e["index"] for e in result["errors"]] == [0]
    assert "ask.answer" in result["errors"][0]["error"]["message"]
    assert "公開はしない" in result["errors"][0]["error"]["message"]


@pytest.mark.asyncio
async def test_answering_an_ask_needs_no_quote(window):
    say("公開はしない")
    ask_id = add_ask(question="公開しますか", tags=["domain:shop"], blocks=[work()])["id"]
    result = await decide({
        "topic_id": topic(), "decision": "公開しない", "reason": "人が答えた",
        "ask": {"decided_by": "human", "scope": "all", "chosen": "しない"}, "answers_asks": [ask_id],
    })
    assert result["errors"] == []


@pytest.mark.asyncio
async def test_connections_without_kept_words_are_not_asked_and_are_marked_unchecked(window):
    window.update(id=None, talk=None)
    say("別の窓の発言", talk="other")
    t = topic()
    result = await decide(item(t, "公開しない"), item(t, "名前は倉庫", "倉庫と呼ぶことにした"))
    assert result["errors"] == []
    assert "quote_check" not in result["created"][0]
    assert result["created"][1]["quote_check"] == {"state": "unverified"}
    found = await call("find_answers", question="名前は倉庫か")
    assert "控えが無く確かめていない" in found["records"][0]["human_answer"]


@pytest.mark.asyncio
async def test_a_quote_nobody_said_is_kept_but_marked(window):
    say("公開はしない")
    result = await decide(item(topic(), "公開する", "公開してよい、任せる"))
    check = result["created"][0]["quote_check"]
    assert check["state"] == "not_found" and "控えに無い" in check["note"]
    assert bodies() == [("公開はしない", 0)]
    found = await call("find_answers", question="公開しますか")
    assert "控えに無い言葉" in found["records"][0]["human_answer"]


@pytest.mark.asyncio
async def test_a_cut_long_utterance_does_not_accuse_the_quote(window):
    say("あ" * words.BODY_MAX + "公開はしないでおく")
    result = await decide(item(topic(), "公開しない", "公開はしないでおく"))
    assert result["created"][0]["quote_check"]["state"] == "unverified"


@pytest.mark.asyncio
async def test_short_quotes_are_not_matched_with_other_windows(window):
    say("はい", talk="other")
    say("公開はしない")
    result = await decide(item(topic(), "進める", "はい"))
    assert result["created"][0]["quote_check"]["state"] == "not_found"


@pytest.mark.asyncio
async def test_one_word_for_several_questions_is_marked_as_a_blanket_yes(window):
    say("全部おすすめでいいよ")
    t = topic()
    result = await decide(
        item(t, "ボタンの配色は青", "全部おすすめでいいよ"), item(t, "サイドバーは広め", "おすすめでいい"), item(t, "名前は倉庫", decided_by="claude"),
    )
    assert result["created"][1]["quote_check"] == {"state": "verified", "bulk": True}
    assert [r[0] for r in sql("SELECT bulk FROM human_word_links ORDER BY id")] == [1, 1]
    found = await call("find_answers", question="ボタンの配色は何色か")
    assert "まとめて了承" in found["records"][0]["human_answer"]


@pytest.mark.asyncio
async def test_separate_parts_of_one_utterance_are_separate_answers(window):
    say("色は青で。幅は広めにする")
    t = topic()
    await decide(item(t, "色は青", "色は青で"), item(t, "幅は広め", "幅は広めにする"))
    assert [r[0] for r in sql("SELECT bulk FROM human_word_links")] == [0, 0]


@pytest.mark.asyncio
async def test_a_fact_about_a_subject_can_bind_the_words(window):
    say("母艦のメモリは64GBだよ")
    result = await call("set_subject", handle="mothership", kind="machine",
                        facts=[{"key": "memory", "value": "64GB", "quote": "メモリは64GB"}])
    assert result["facts"][0]["quote_check"] == {"state": "verified"}
    assert bodies()[0][1] == 1
    bad = await call("set_subject", handle="mothership", facts=[{"key": "memory", "value": "32GB", "quote": 3}])
    assert "quote" in bad["error"]


@pytest.mark.asyncio
async def test_nothing_changes_or_is_stored_when_the_feature_is_off(window, monkeypatch):
    monkeypatch.delenv("CALM_BETA")
    say("公開はしない")
    t = topic()
    result = await decide(item(t, "公開しない"), item(t, "名前は倉庫", "倉庫と呼ぶことにした"))
    fact = await call("set_subject", handle="mothership", kind="machine",
                      facts=[{"key": "memory", "value": "64GB", "quote": "メモリは64GB"}])
    assert result["errors"] == [] and KEY not in result
    assert all("quote_check" not in c for c in [*result["created"], *fact["facts"]])
    assert not sql("SELECT 1 FROM human_words") and not sql("SELECT 1 FROM human_word_links")
    found = await call("find_answers", question="名前は倉庫か")
    assert "元の言葉" not in found["records"][0]["human_answer"] and "unrecorded_words" not in found


@pytest.mark.asyncio
async def test_an_answer_copied_by_claude_is_no_proof_but_one_typed_on_the_board_is(window):
    say("次に進んで")
    t, activity_id = topic(), work()
    copied = add_ask(question="公開しますか", tags=["domain:shop"], blocks=[activity_id])["id"]
    result = await decide({
        "topic_id": t, "decision": "公開しない", "reason": "人が答えた", "answers_asks": [copied],
        "ask": {"decided_by": "human", "scope": "all", "answer": "公開はしないと言われた"},
    })
    assert result["created"][0]["quote_check"]["state"] == "not_found"
    typed = add_ask(question="通知はどうしますか", tags=["domain:shop"], blocks=[activity_id])["id"]
    answer_ask(typed, "通知はメールだけで送る", session_id=DASHBOARD_SESSION_ID, decided_by="human")
    result = await decide(item(t, "通知はメール", "通知はメールだけ"))
    assert result["created"][0]["quote_check"] == {"state": "verified"}


@pytest.mark.asyncio
async def test_words_whose_body_is_gone_do_not_accuse_a_later_quote(window):
    say("公開はしない")
    t = topic()
    await decide(item(t, "公開しない", "公開はしない"))
    sql("UPDATE human_words SET body = '', settled_at = datetime('now', '-2 days')")
    result = await decide(item(t, "公開は見送る", "公開はしない"))
    assert result["created"][0]["quote_check"] == {"state": "unverified"}


# ---- 1行の確かめ ----


def test_next_utterance_asks_once_about_the_words_before_it():
    assert say("区切りはセミコロンだよ") is None
    line = say("次に進んで")
    assert "「区切りはセミコロンだよ」" in line and "ask.answer" in line and "\n" not in line
    assert say("次に進んで") is None


def test_when_not_shown_it_waits_for_the_next_chance():
    say("区切りはセミコロンだよ")
    assert say("次に進んで", show=False) is None
    assert "セミコロン" in say("次に進んで")


@pytest.mark.asyncio
async def test_next_tool_result_asks_once_at_the_head(window):
    say("区切りはセミコロンだよ")
    first = await call("get_habits")
    assert next(iter(first)) == KEY and "セミコロン" in first[KEY]
    assert KEY not in await call("get_habits")
    assert say("次に進んで") is None


@pytest.mark.asyncio
async def test_plain_requests_and_other_callers_get_no_line(window, monkeypatch):
    say("README を直して")
    assert KEY not in await call("get_habits")
    say("区切りはセミコロンだよ")
    monkeypatch.setattr(human_words_middleware, "current_agent_id", lambda: "agent-1")
    assert KEY not in await call("get_habits")
    monkeypatch.setattr(human_words_middleware, "current_agent_id", lambda: None)
    window["headers"] = {session_identity.RECORD_ONLY_HEADER: "1"}
    assert KEY not in await call("get_habits")
    window["headers"] = {}
    window["talk"] = "talk-B"
    assert KEY not in await call("get_habits")


# ---- 次の窓・圧縮の後・聞く前 ----


@pytest.mark.asyncio
async def test_words_left_by_a_closed_window_reach_the_next_window_on_the_same_work(window, tmp_path):
    activity_id = work()
    say("公開はしない", talk="talk-old", asked="公開しますか？", tmp_path=tmp_path)
    window["talk"] = "talk-new"
    assert KEY not in await call("check_in", activity_id=activity_id), "まだ開いている窓の言葉は渡さない"
    close("talk-old", activity_id)
    text = (await call("check_in", activity_id=activity_id))[KEY]
    assert "「公開はしない」" in text and "聞かれていたこと: 公開しますか？" in text and "聞き直さない" in text
    assert KEY not in await call("check_in", activity_id=work("別の作業"))
    result = await decide(item(topic(), "公開しない", "公開はしない"))
    assert result["created"][0]["quote_check"]["state"] == "verified"
    assert KEY not in await call("check_in", activity_id=activity_id)


@pytest.mark.asyncio
async def test_the_next_window_sees_the_same_words_a_few_times_only(window):
    activity_id = work()
    say("公開はしない", talk="talk-old")
    close("talk-old", activity_id)
    seen = [KEY in await call("check_in", activity_id=activity_id) for _ in range(words.SHOWN_MAX + 1)]
    assert seen == [True] * words.SHOWN_MAX + [False]


@pytest.mark.asyncio
async def test_words_with_no_known_work_go_by_place_once_a_day_has_passed(window):
    say("公開はしない", talk="unlisted")
    activity_id = work()
    assert KEY not in await call("check_in", activity_id=activity_id)
    sql("UPDATE human_words SET said_at = datetime('now', '-25 hours')")
    window["cwd"] = "/work/other"
    assert KEY not in await call("check_in", activity_id=activity_id)
    window["cwd"] = "/work/shop"
    assert "公開はしない" in (await call("check_in", activity_id=activity_id))[KEY]


@pytest.mark.asyncio
async def test_an_answer_already_given_to_an_ask_is_not_shown_again(window):
    activity_id = work()
    ask_id = add_ask(question="公開しますか", tags=["domain:shop"], blocks=[activity_id])["id"]
    say("公開はしない", talk="talk-old")
    answer_ask(ask_id, "公開はしない")
    close("talk-old", activity_id)
    assert KEY not in await call("check_in", activity_id=activity_id)


def test_after_compaction_the_unbound_words_come_back():
    say("区切りはセミコロンだよ")
    say("README を直して")
    text = session_start_hook.build_context("talk-A", "compact", None)
    assert "圧縮の前に人が言って" in text and "セミコロン" in text and "README" not in text
    assert "セミコロン" not in session_start_hook.build_context("talk-A", "startup", None)
    assert "セミコロン" not in session_start_hook.build_context("talk-B", "compact", None)


@pytest.mark.asyncio
async def test_looking_for_an_answer_finds_unbound_words(window, tmp_path):
    say("それはしない", talk="talk-old", asked="店の棚卸しの結果をサイトで公開しますか？", tmp_path=tmp_path)
    found = await call("find_answers", question="棚卸しの結果は公開するか")
    assert found["unrecorded_words"][0]["words"] == "それはしない"
    assert "棚卸し" in found["unrecorded_words"][0]["asked"]
    assert "unrecorded_words_hint" in found
    assert "unrecorded_words" not in await call("find_answers", question="配送の締め切りはいつか")


@pytest.mark.asyncio
async def test_words_do_not_leave_this_machine(window):
    activity_id = work()
    say("棚卸しの結果はサイトで公開しない", talk="talk-old")
    close("talk-old", activity_id)
    window.update(local=False, talk=None)
    assert KEY not in await call("check_in", activity_id=activity_id)
    assert "unrecorded_words" not in await call("find_answers", question="棚卸しの結果は公開するか")
    window["id"] = None
    assert "unrecorded_words" not in await call("find_answers", question="棚卸しの結果は公開するか")
    window.update(id="window-A", local=True)
    assert "unrecorded_words" in await call("find_answers", question="棚卸しの結果は公開するか")
    assert KEY in await call("check_in", activity_id=activity_id)


@pytest.mark.asyncio
async def test_expired_words_go_when_work_is_opened_even_after_turning_it_off(window):
    say("公開はしない", talk="talk-old")
    sql("UPDATE human_words SET said_at = datetime('now', '-31 days')")
    assert KEY not in await call("check_in", activity_id=work())
    assert bodies() == []


# ---- hookの入口 ----


def _run_prompt_hook(monkeypatch, capsys, data, harness=ClaudeCodeHarness):
    monkeypatch.setattr(user_prompt_submit_hook, "select_harness", lambda **_kw: h)
    h = harness()
    monkeypatch.setattr(h, "read_hook_input", lambda: data)
    out = []
    monkeypatch.setattr(h, "emit_additional_context", out.append)
    monkeypatch.setattr(h, "emit_empty", lambda: out.append(""))
    user_prompt_submit_hook.main()
    return out[0]


@pytest.mark.parametrize("harness", [ClaudeCodeHarness, CodexHarness])
def test_prompt_hook_keeps_words_and_holds_the_line_before_check_in(monkeypatch, capsys, harness):
    data = {"session_id": "talk-A", "cwd": "/work/shop"}
    _run_prompt_hook(monkeypatch, capsys, {**data, "prompt": "区切りはセミコロンだよ"}, harness)
    early = _run_prompt_hook(monkeypatch, capsys, {**data, "prompt": "次に進んで"}, harness)
    assert "まだ記録に結ばれていない" not in early
    monkeypatch.setattr(HookState, "get_checked_in_activity", lambda self: work())
    assert "「区切りはセミコロンだよ」" in _run_prompt_hook(monkeypatch, capsys, {**data, "prompt": "次に進んで"}, harness)
    assert len(bodies()) == 3
    _run_prompt_hook(monkeypatch, capsys, {**data, "prompt": "<task-notification>x</task-notification>"}, harness)
    assert len(bodies()) == 3
