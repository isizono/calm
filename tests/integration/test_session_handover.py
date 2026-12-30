"""会話で最初の呼び出しの応答に、引き継ぎ（直近の作業・開いた問い・拾い手の無い答え）が一度だけ付く。"""
import asyncio
import contextlib
import json
import subprocess

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

import src.main as main
from hooks import ask_wake
from src import config
from src.db import get_connection
from src.infra import session_identity
from src.middleware import handover_middleware, response_head
from src.services import checkin_notices_service
from src.services import session_handover_service as handover
from src.services.activity_service import add_activity
from src.services.ask_service import add_ask, answer_ask
from src.services.decision_service import add_decisions
from src.services.relation_service import add_relation
from src.services.topic_service import add_topic

KEY = handover.NOTICE_KEY
TAGS = ["domain:shop", "intent:discuss"]


@pytest.fixture
def window(monkeypatch):
    """呼び出し元の窓。idは起動器の識別子（Noneはヘッダの無い接続）、cliは会話の識別子と作業場所。"""
    state = {"id": "window-A", "cli": None, "headers": {}}
    monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)
    monkeypatch.setattr(
        "fastmcp.server.dependencies.get_http_headers",
        lambda **_kw: {**({session_identity.BRIDGE_SESSION_HEADER: state["id"]} if state["id"] else {}), **state["headers"]},
    )
    monkeypatch.setattr(handover_middleware, "resolve_cli_session", lambda _id: state["cli"])
    return state


@pytest.fixture(autouse=True)
def _env(temp_db, disable_embedding, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "_remote_servers", [])
    monkeypatch.setattr(ask_wake.HookState, "BASE_DIR", tmp_path / "hook-state")
    checkin_notices_service._shown_callers.clear()


def sql(statement: str, *params):
    with contextlib.closing(get_connection()) as conn:
        rows = conn.execute(statement, params).fetchall()
        conn.commit()
        return rows


def work(title: str, **kwargs) -> int:
    return add_activity(title=title, description="説明", tags=TAGS, check_in=False, **kwargs)["activity_id"]


def entered(session_id: str, activity_id: int | None, hours_ago: float = 1, *, cwd=None, live=False, mode="interactive"):
    sql(
        "INSERT INTO sessions (session_id, id_kind, cwd, mode, last_checkin_activity_id, last_checkin_at, ended_at, ended_reason) "
        "VALUES (?, 'bridge', ?, ?, ?, datetime('now', ?), CASE WHEN ? THEN NULL ELSE datetime('now') END, CASE WHEN ? THEN NULL ELSE 'unregister' END)",
        session_id, str(cwd) if cwd else None, mode, activity_id, f"-{int(hours_ago * 60)} minutes", live, live,
    )


def human_decision(topic_id: int, title: str, **kwargs) -> int:
    created = add_decisions([{
        "topic_id": topic_id, "title": title, "decision": title, "reason": "人が答えた",
        "ask": {"decided_by": "human", "question": f"{title}？", "chosen": "はい"}, **kwargs,
    }])["created"]
    return created[0]["decision_id"]


def ask(question: str, blocks: list[int]) -> int:
    return add_ask(question=question, tags=["domain:shop"], blocks=blocks)["id"]


def answered_ask(question: str, blocks: list[int], minutes_ago: int = 60) -> int:
    ask_id = ask(question, blocks)
    assert "error" not in answer_ask(ask_id, "はい")
    sql("UPDATE asks SET answered_at = datetime('now', ?) WHERE id = ?", f"-{minutes_ago} minutes", ask_id)
    return ask_id


async def call(tool="search", **args):
    if tool == "search":
        args = {"keyword": "在庫の数え方", **args}
    async with Client(main.mcp) as client:
        return await client.call_tool(tool, args)


async def first(tool="search", **args) -> str | None:
    return (await call(tool, **args)).structured_content.get(KEY)


# ---- 出す時 ----


@pytest.mark.asyncio
async def test_first_call_carries_it_once_at_the_head_even_for_search(window):
    entered("old", work("棚の並べ替え"))
    result = await call()
    text = result.structured_content[KEY]
    assert next(iter(result.structured_content)) == KEY and result.content[0].text == text
    assert "棚の並べ替え" in text and "1時間前" in text and "開いている窓なし" in text
    assert "results" in result.structured_content
    assert await first() is None
    assert await first("get_habits") is None


@pytest.mark.asyncio
async def test_opening_a_work_first_keeps_its_own_lists_and_does_not_count_itself(window):
    entered("window-A", None, live=True)
    entered("old", work("棚の並べ替え"), 2)
    activity_id = work("値札の印刷")
    result = await call("check_in", activity_id=activity_id)
    assert "棚の並べ替え" in result.structured_content[KEY]
    assert "値札の印刷" not in result.structured_content[KEY]
    assert result.structured_content["env"]["dashboard"]


@pytest.mark.asyncio
async def test_cleared_conversation_gets_it_again_but_a_late_resolution_does_not(window):
    entered("old", work("棚の並べ替え"))
    assert await first()
    window["cli"] = {"cli_session_id": "talk-1", "cwd": None}
    assert await first() is None
    window["id"] = "window-B"
    assert await first()
    assert await first() is None
    window["cli"] = {"cli_session_id": "talk-2", "cwd": None}
    assert await first()
    assert await first() is None


@pytest.mark.asyncio
async def test_an_identifier_that_flips_back_and_forth_does_not_repeat_it(window):
    entered("old", work("棚の並べ替え"))
    given = []
    for talk in ("inner", "outer", "inner", "outer", "inner"):
        window["cli"] = {"cli_session_id": talk, "cwd": None}
        given.append(await first() is not None)
    assert given == [True, True, False, False, False]


@pytest.mark.asyncio
async def test_reconnecting_within_a_conversation_does_not_repeat_it_but_resuming_later_does(window):
    entered("old", work("棚の並べ替え"))
    window["cli"] = {"cli_session_id": "talk", "cwd": None}
    assert await first()
    window["id"] = "window-B"
    assert await first() is None
    sql("UPDATE session_handovers SET given_at = datetime('now', '-7 hours')")
    assert await first() is None
    window["id"] = "window-C"
    assert await first()


@pytest.mark.asyncio
async def test_a_result_near_the_size_limit_is_left_alone_and_the_next_call_gets_it(window, monkeypatch):
    entered("old", work("棚の並べ替え"))
    with monkeypatch.context() as m:
        m.setattr(response_head, "CHECKIN_HARD_MAX_CHARS", 100)
        assert await first() is None
    assert await first()


@pytest.mark.asyncio
async def test_failed_first_call_leaves_it_for_the_next(window):
    entered("old", work("棚の並べ替え"))
    with pytest.raises(ToolError):
        await call("search", keyword=None)
    assert await first()


@pytest.mark.asyncio
async def test_parallel_first_calls_deliver_it_once(window):
    entered("old", work("棚の並べ替え"))
    async with Client(main.mcp) as client:
        results = await asyncio.gather(*(client.call_tool("get_habits", {}) for _ in range(4)))
    assert sum(KEY in r.structured_content for r in results) == 1


@pytest.mark.asyncio
async def test_not_given_to_unidentified_connections_subagents_and_the_recorder(window):
    entered("old", work("棚の並べ替え"))
    window["id"] = None
    assert await first() is None
    window["id"] = "window-A"
    assert await first(**{session_identity.AGENT_ID_ARG: "sub-1"}) is None
    window["headers"] = {session_identity.RECORD_ONLY_HEADER: "1"}
    assert await first() is None
    # どれも、窓の最初の1回を使ってしまわない
    window["headers"] = {}
    assert await first()


@pytest.mark.asyncio
async def test_nothing_to_hand_over_adds_nothing_and_is_not_looked_up_again(window):
    assert await first() is None
    entered("old", work("棚の並べ替え"))
    assert await first() is None


@pytest.mark.asyncio
async def test_a_failure_while_building_does_not_break_the_call(window, monkeypatch):
    entered("old", work("棚の並べ替え"))
    with monkeypatch.context() as m:
        m.setattr(handover, "build", lambda *_a: 1 / 0)
        assert "results" in (await call()).structured_content
    assert await first()


# ---- 直近の作業 ----


@pytest.mark.asyncio
async def test_latest_three_works_of_the_same_repository_including_removed_worktrees(window, tmp_path):
    repo, elsewhere = tmp_path / "shop", tmp_path / "other"
    for path in (repo, elsewhere):
        path.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    entered("s1", work("いちばん古い棚卸し"), 90, cwd=repo)
    entered("s2", work("値札の印刷"), 50, cwd=repo / ".trees" / "removed")
    entered("s3", work("倉庫の鍵"), 1, cwd=elsewhere)
    entered("s4", work("返品の受付"), 3, cwd=repo)
    twice = work("レジの入れ替え")
    entered("s5", twice, 5, cwd=repo)
    entered("s6", twice, 0.5, cwd=repo, live=True)
    window["cli"] = {"cli_session_id": "talk", "cwd": str(repo)}

    text = await first()
    assert "■ この場所の直近の作業\n" in text
    shown = [t for t in ("レジの入れ替え", "返品の受付", "値札の印刷") if t in text]
    assert len(shown) == 3 and [text.index(t) for t in shown] == sorted(text.index(t) for t in shown)
    assert text.count("レジの入れ替え") == 1
    assert "倉庫の鍵" not in text and "いちばん古い棚卸し" not in text
    line = {t: next(ln for ln in text.splitlines() if t in ln) for t in shown}
    assert "開いている窓あり" in line["レジの入れ替え"] and "30分前" in line["レジの入れ替え"]
    assert "開いている窓なし" in line["返品の受付"]
    assert "2日前" in line["値札の印刷"]


@pytest.mark.asyncio
async def test_works_of_other_places_are_shown_only_when_the_place_is_unknown(window, tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    entered("old", work("倉庫の鍵"), cwd=tmp_path / "a")
    window["cli"] = {"cli_session_id": "talk", "cwd": str(tmp_path / "b")}
    assert await first() is None
    window["id"], window["cli"] = "window-B", None
    text = await first()
    assert "倉庫の鍵" in text and "場所が分からない" in text


@pytest.mark.asyncio
async def test_a_linked_worktree_counts_as_its_repository(window, tmp_path):
    repo, tree = tmp_path / "shop", tmp_path / "elsewhere" / "tree"
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "--no-verify", "-m", "x"], check=True)
    subprocess.run([*git, "worktree", "add", "-q", str(tree)], check=True)
    entered("old", work("棚の並べ替え"), cwd=repo)
    window["cli"] = {"cli_session_id": "talk", "cwd": str(tree)}
    assert "■ この場所の直近の作業" in await first()


@pytest.mark.asyncio
async def test_human_decisions_of_the_work_up_to_three_without_replaced_ones(window):
    topic = add_topic("棚の話", "説明", ["domain:shop"])["topic_id"]
    activity_id = work("棚の並べ替え", related=[{"type": "topic", "ids": [topic]}])
    entered("old", activity_id)
    own = human_decision(topic, "棚は三段にする")
    add_relation("activity", activity_id, [{"type": "decision", "ids": [own]}])
    old = human_decision(topic, "棚は木で作る")
    human_decision(topic, "棚は鉄で作る", supersedes=[old])
    human_decision(topic, "棚は白く塗る")
    human_decision(topic, "棚は壁に寄せる")
    add_decisions([{"topic_id": topic, "title": "棚の寸法は図に書く", "decision": "図に書く", "reason": "Claudeの判断",
                    "ask": {"decided_by": "claude", "question": "寸法はどこに書く？", "chosen": "図"}}])
    decided = next(ln for ln in (await first()).splitlines() if "人が決めたこと" in ln)
    assert decided.strip().startswith(f"人が決めたこと: 棚は三段にする (#{own})")
    assert decided.count(" ／ ") == 2
    assert "棚は壁に寄せる" in decided and "棚は白く塗る" in decided
    assert "木で作る" not in decided and "寸法" not in decided


@pytest.mark.asyncio
@pytest.mark.parametrize("titles, asks", [
    (("[作業] 棚の並べ替えを直す", "[設計] 棚の並べ替えを足す"), True),
    (("[作業] 棚の並べ替えを直す", "[作業] 値札を印刷する"), False),
])
async def test_only_close_titles_bring_the_hint_to_ask_which(window, titles, asks):
    for i, title in enumerate(titles):
        entered(f"s{i}", work(title), i + 1)
    text = await first()
    assert ("題を並べて人に聞く" in text) is asks


# ---- 問い ----


@pytest.mark.asyncio
async def test_open_questions_blocking_live_work_come_first_up_to_three(window, monkeypatch):
    activity_id = work("棚の並べ替え")
    blocking = ask("棚は何段にする？", [activity_id])
    resting = work("寝かせた棚")
    sql("UPDATE activities SET status = 'shelved' WHERE id = ?", resting)
    for i in range(4):
        ask(f"あとで決めること{i}？", [resting])
    text = await first()
    lines = text.split("■ 人の答えを待っている問い")[1].splitlines()
    assert "ほか2件" in lines[0]
    assert lines[1] == f"- (#{blocking}) 棚は何段にする？［止めている作業: 棚の並べ替え］"
    assert sum(ln.startswith("- ") for ln in lines) == 3

    monkeypatch.setattr(config, "ASK_RECEIVER", "orchestrator")
    window["id"] = "window-B"
    assert "棚は何段にする" not in (await first() or "")


@pytest.mark.asyncio
async def test_answers_nobody_picks_up_come_with_the_steps_to_take_them_over(window):
    left, held = work("棚の並べ替え"), work("値札の印刷")
    entered("gone", left)
    entered("here", held, live=True)
    orphan = answered_ask("棚は何段にする？", [left])
    answered_ask("値札は何色にする？", [held])
    answered_ask("さっき答えた問い？", [left], minutes_ago=0)
    text = await first()
    section = text.split("■ 人が答えたのに、拾う窓が無い問い")[1]
    assert f"(#{orphan}) 棚は何段にする？［止めている作業: 棚の並べ替え］" in section
    assert "この窓で引き取る: get_asks(ids=[...], status=null)" in section and "任された窓は手を出さない" in section
    assert "値札は何色" not in text and "さっき答えた" not in text


@pytest.mark.asyncio
async def test_answers_being_handled_right_now_are_left_out(window):
    left = work("棚の並べ替え")
    entered("gone", left)
    orphan = answered_ask("棚は何段にする？", [left])
    assert ask_wake.claim(orphan, "someone")
    assert "棚は何段にする" not in await first()


@pytest.mark.asyncio
async def test_unattended_windows_get_works_but_no_questions(window):
    left = work("棚の並べ替え")
    entered("gone", left)
    answered_ask("棚は何段にする？", [left])
    ask("色はどうする？", [left])
    entered("window-A", None, live=True, mode="headless")
    text = await first()
    assert "棚の並べ替え" in text
    assert "何段" not in text and "色は" not in text


# ---- 印の掃除 ----


def test_old_marks_are_removed_only_for_windows_that_ended_long_ago():
    entered("live", None, live=True)
    for session_id in ("live", "gone", "new"):
        sql("INSERT INTO session_handovers (session_id, given_at) VALUES (?, datetime('now', ?))",
            session_id, "-1 days" if session_id == "new" else "-40 days")
    with contextlib.closing(get_connection()) as conn:
        handover.prune(conn)
        conn.commit()
    assert {r[0] for r in sql("SELECT session_id FROM session_handovers")} == {"live", "new"}


@pytest.mark.asyncio
async def test_it_stays_short(window):
    topic = add_topic("棚の話", "説明", ["domain:shop"])["topic_id"]
    long = "とても長い題のついた作業で棚と値札と倉庫と返品の受付をまとめて直すもの" * 3
    for i in range(3):
        human_decision(topic, f"{i}{long}"[:35])
    for i in range(5):
        activity_id = work(f"{i}{long}"[:35], related=[{"type": "topic", "ids": [topic]}])
        entered(f"s{i}", activity_id, i + 1)
        ask(f"{i}開いた{long}？", [activity_id])
        answered_ask(f"{i}答えた{long}？", [activity_id])
    text = await first()
    assert text.count("\n- ") == 9
    assert len(text) < 3000, json.dumps(text, ensure_ascii=False)
