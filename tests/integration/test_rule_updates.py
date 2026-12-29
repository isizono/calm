"""決まり（利用ガイド・常時の振る舞い・タグの注意書き）が書き換わると、開いたままの窓の次の呼び出しに
変わった行だけが一度届く。窓を見分けられない接続には、check_inの1行で版と最近の変更が見える。

サーバーの入れ替えは、メモリ内の接続を張り直さずに利用ガイドの文だけを差し替えて表す
（渡した版はDBにあり、サーバーのメモリには何も持たない）。
"""
import asyncio
import contextlib
import threading
import time

import pytest
from fastmcp import Client
from fastmcp.server.middleware import Middleware

import src.main as main
from src.db import get_connection
from src.infra import session_identity
from src.services import rule_update_service
from src.services.activity_service import add_activity
from src.services.decision_service import add_decisions
from src.services.habit_service import add_habit, update_habit
from src.services.tag_service import update_tag
from src.services.topic_service import add_topic

KEY = rule_update_service.NOTICE_KEY


@pytest.fixture(autouse=True)
def _env(temp_db, disable_embedding, monkeypatch):
    monkeypatch.setattr(main, "_remote_servers", [])
    connect_as(monkeypatch, "window-A")


def connect_as(monkeypatch, bridge_id: str | None):
    """以後の呼び出しの起動器ヘッダを差し替える。NoneはヘッダのないHTTPの接続。"""
    headers = {session_identity.BRIDGE_SESSION_HEADER: bridge_id} if bridge_id else {}
    monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)
    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers", lambda **_kw: headers)


def rewrite_guide(monkeypatch, old: str, new: str):
    assert old in main._RULES_HEAD
    head = main._RULES_HEAD.replace(old, new)
    monkeypatch.setattr(main, "_RULES_HEAD", head)
    monkeypatch.setattr(main, "RULES", head + main._RULES_TAIL)


def always_habit(content: str) -> int:
    habit_id = add_habit(content)["habit_id"]
    assert "error" not in update_habit(habit_id, trigger_mode="always")
    return habit_id


def one(sql: str, *params):
    with contextlib.closing(get_connection()) as conn:
        return conn.execute(sql, params).fetchone()[0]


async def call(client, tool="get_habits", **args):
    return await client.call_tool(tool, args)


def during_call(monkeypatch, tool: str, action):
    """toolの本体が終わり、応答が決まりと比べられる前に、一度だけactionを挟む。"""
    done = []

    class During(Middleware):
        async def on_call_tool(self, context, call_next):
            result = await call_next(context)
            if context.message.name == tool and not done:
                done.append(True)
                await action()
            return result

    monkeypatch.setattr(main.mcp, "middleware", [*main.mcp.middleware, During()])


def by_another_window(fn, *args, **kwargs):
    """ほかの窓の書き込み。いまの呼び出しの文脈を持たないスレッドで書く。"""
    async def action():
        results = []
        thread = threading.Thread(target=lambda: results.append(fn(*args, **kwargs)))
        thread.start()
        thread.join()
        assert "error" not in results[0], results[0]
    return action


OLD = "一言で答えて終わる質問では、アクティビティも記録も作りません。"
NEW = "一言で答えて終わる質問では、アクティビティも記録も作らず、すぐ答えます。"


@pytest.mark.asyncio
async def test_rewritten_guide_reaches_an_open_window_once_as_the_first_key(monkeypatch):
    async with Client(main.mcp) as client:
        assert KEY not in (await call(client)).structured_content
        rewrite_guide(monkeypatch, OLD, NEW)

        result = await call(client)
        text = result.structured_content[KEY]
        assert next(iter(result.structured_content)) == KEY
        assert result.content[0].text == text
        assert f"＋ {NEW}" in text
        assert "利用ガイド" in text and "つなぎ直すまで届きません" in text
        # 変わっていない行は運ばない
        assert "記録はトピックに付けます" not in text
        assert KEY not in (await call(client)).structured_content


@pytest.mark.asyncio
async def test_new_connection_reads_the_new_guide_and_gets_no_notice(monkeypatch):
    async with Client(main.mcp) as client:
        await call(client)
    rewrite_guide(monkeypatch, OLD, NEW)
    async with Client(main.mcp) as client:
        assert KEY not in (await call(client)).structured_content


@pytest.mark.asyncio
async def test_window_without_a_record_starts_from_the_current_rules(monkeypatch):
    async with Client(main.mcp) as client:
        with contextlib.closing(get_connection()) as conn:
            conn.execute("DELETE FROM session_rules")
            conn.commit()
        assert KEY not in (await call(client)).structured_content
        rewrite_guide(monkeypatch, OLD, NEW)
        assert KEY in (await call(client)).structured_content


@pytest.mark.asyncio
async def test_always_habit_change_reaches_other_windows_but_not_the_writer(monkeypatch):
    habit_id = always_habit("返事は短く書く")
    async with Client(main.mcp) as client:
        connect_as(monkeypatch, "window-B")
        async with Client(main.mcp) as other:
            written = await call(other, "update_habit", habit_id=habit_id, content="返事は三行までで書く")
            assert KEY not in written.structured_content
            assert KEY not in (await call(other)).structured_content
        connect_as(monkeypatch, "window-A")
        text = (await call(client)).structured_content[KEY]
        assert "＋ 返事は三行までで書く" in text and "常時の振る舞い" in text


@pytest.mark.asyncio
async def test_writer_still_gets_what_changed_before_its_own_write(monkeypatch):
    habit_id = always_habit("返事は短く書く")
    async with Client(main.mcp) as client:
        rewrite_guide(monkeypatch, OLD, NEW)
        written = await call(client, "update_habit", habit_id=habit_id, content="返事は三行までで書く")
        text = written.structured_content[KEY]
        assert NEW in text and "三行" not in text


@pytest.mark.asyncio
async def test_change_by_another_window_during_a_writing_call_reaches_the_writer(monkeypatch):
    own = always_habit("返事は短く書く")
    others = always_habit("図は小さく描く")
    always_habit("色は二つまで使う")
    async with Client(main.mcp) as client:
        during_call(monkeypatch, "update_habit", by_another_window(update_habit, others, content="図は大きく描く"))
        text = (await call(client, "update_habit", habit_id=own, content="返事は三行までで書く")).structured_content[KEY]
        assert "＋ 図は大きく描く" in text
        # 自分で書いた行と変わっていない行は載らない
        assert "返事は" not in text and "色は" not in text
        assert KEY not in (await call(client)).structured_content


@pytest.mark.asyncio
async def test_writer_is_told_when_its_own_line_is_rewritten_during_the_call(monkeypatch):
    habit_id = always_habit("返事は短く書く")
    async with Client(main.mcp) as client:
        during_call(monkeypatch, "update_habit", by_another_window(update_habit, habit_id, content="箇条書きを使わない"))
        text = (await call(client, "update_habit", habit_id=habit_id, content="返事は三行までで書く")).structured_content[KEY]
        assert "＋ 箇条書きを使わない" in text and "－ 返事は三行までで書く" in text


async def _read_fruit_notes(client, notes: str) -> int:
    """domain:fruitの注意書きの全文を窓に渡し、使ったトピックを返す。"""
    topic = add_topic("果物の仕入れ", "説明", ["domain:fruit"])["topic_id"]
    update_tag("domain:fruit", notes=notes)
    result = await call(client, "add_logs", items=[{"topic_id": topic, "content": "数えた", "tags": ["domain:fruit"]}])
    assert result.structured_content["tag_notes"] == [{"tag": "domain:fruit", "notes": notes}]
    return topic


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["update_tag", "add_decisions", "demote_tag_notes"])
async def test_own_tag_notes_write_hides_only_the_own_lines(monkeypatch, tool):
    """別の窓が呼び出しの間に足した行だけが届く。書き込みの入口ごとに確かめる。"""
    notes = "りんごは箱で数える\n\n## 古い話\n昔は手で数えた"
    async with Client(main.mcp) as client:
        topic = await _read_fruit_notes(client, notes)
        args = {
            "update_tag": {"tag": "domain:fruit", "notes": "りんごは箱で数える\nみかんは袋で数える"},
            "add_decisions": {"items": [{
                "topic_id": topic, "decision": "みかんは袋で数える", "reason": "崩れるため",
                "propagate_to": {"type": "tag_note", "tag": "domain:fruit", "content": "みかんは袋で数える"}}]},
            "demote_tag_notes": {"tag": "domain:fruit", "sections": ["古い話"]},
        }[tool]

        def append_line():
            return add_decisions([{
                "topic_id": topic, "decision": "ぶどうは房で数える", "reason": "粒は数えきれないため",
                "propagate_to": {"type": "tag_note", "tag": "domain:fruit", "content": "ぶどうは房で数える"}}])

        during_call(monkeypatch, tool, by_another_window(append_line))
        structured = (await call(client, tool, **args)).structured_content
        assert "error" not in structured, structured
        changed = [line for line in structured[KEY].splitlines() if line.startswith(("＋", "－"))]
        assert changed == ["＋ ぶどうは房で数える"]
        assert KEY not in (await call(client)).structured_content


@pytest.mark.asyncio
async def test_notes_rewritten_while_they_are_first_shown_are_followed_by_the_change(monkeypatch):
    topic = add_topic("果物の仕入れ", "説明", ["domain:fruit"])["topic_id"]
    update_tag("domain:fruit", notes="りんごは箱で数える")
    async with Client(main.mcp) as client:
        during_call(monkeypatch, "add_logs", by_another_window(update_tag, "domain:fruit", notes="りんごは重さで量る"))
        result = await call(client, "add_logs", items=[
            {"topic_id": topic, "content": "数えた", "tags": ["domain:fruit"]}])
        assert result.structured_content["tag_notes"][0]["notes"] == "りんごは箱で数える"
        assert "＋ りんごは重さで量る" in result.structured_content[KEY]


@pytest.mark.asyncio
async def test_change_is_delivered_once_when_another_call_overlaps_a_writing_call(monkeypatch):
    habit_id = always_habit("返事は短く書く")
    async with Client(main.mcp) as client:
        overlapping = []

        async def read_at_the_same_time():
            overlapping.append(await call(client))

        rewrite_guide(monkeypatch, OLD, NEW)
        during_call(monkeypatch, "update_habit", read_at_the_same_time)
        written = await call(client, "update_habit", habit_id=habit_id, content="返事は三行までで書く")
        results = [written, *overlapping, await call(client)]
        assert [NEW in r.structured_content.get(KEY, "") for r in results].count(True) == 1


@pytest.mark.asyncio
async def test_parallel_calls_deliver_a_change_once(monkeypatch):
    async with Client(main.mcp) as client:
        rewrite_guide(monkeypatch, OLD, NEW)
        results = await asyncio.gather(*(call(client) for _ in range(5)))
        assert [KEY in r.structured_content for r in results].count(True) == 1


@pytest.mark.asyncio
async def test_comparison_waits_for_the_one_already_delivering_the_change(monkeypatch):
    """別のサーバーのプロセスが同じ窓の変更を届けている最中でも、二重に取らない。"""
    async with Client(main.mcp):
        pass
    rewrite_guide(monkeypatch, OLD, NEW)
    second = []

    def take_second():
        with contextlib.closing(get_connection()) as conn:
            second.append(rule_update_service.take_changes(conn, "window-A", main.guide_for))
            conn.commit()

    with contextlib.closing(get_connection()) as conn:
        first = rule_update_service.take_changes(conn, "window-A", main.guide_for)
        thread = threading.Thread(target=take_second)
        thread.start()
        time.sleep(0.3)
        conn.commit()
        thread.join()
    assert [c.added for c in first] == [[NEW]]
    assert second == [[]]


@pytest.mark.asyncio
async def test_call_without_a_change_does_not_wait_for_the_write_lock():
    async with Client(main.mcp):
        pass
    with contextlib.closing(get_connection()) as writer, contextlib.closing(get_connection()) as conn:
        writer.execute("BEGIN IMMEDIATE")
        conn.execute("PRAGMA busy_timeout=0")
        assert rule_update_service.take_changes(conn, "window-A", main.guide_for) == []


@pytest.mark.asyncio
async def test_removed_habit_is_listed_as_gone():
    habit_id = always_habit("図は大きく描く")
    async with Client(main.mcp) as client:
        update_habit(habit_id, active=False)
        assert "－ 図は大きく描く" in (await call(client)).structured_content[KEY]


@pytest.mark.asyncio
async def test_tag_notes_change_reaches_only_windows_that_read_them(monkeypatch):
    topic = add_topic("果物の仕入れ", "説明", ["domain:fruit"])["topic_id"]
    update_tag("domain:fruit", notes="りんごは箱で数える\nみかんは袋で数える")
    async with Client(main.mcp) as client:
        first = await call(client, "add_logs", items=[
            {"topic_id": topic, "content": "数えた", "tags": ["domain:fruit"]}])
        assert first.structured_content["tag_notes"]
        connect_as(monkeypatch, "window-B")
        async with Client(main.mcp) as other:
            await call(other)
            update_tag("domain:fruit", notes="りんごは箱で数える\nみかんは重さで量る")
            assert KEY not in (await call(other)).structured_content
        connect_as(monkeypatch, "window-A")
        text = (await call(client)).structured_content[KEY]
        assert "タグ domain:fruit の注意書き" in text and "＋ みかんは重さで量る" in text
        assert "りんご" not in text


@pytest.mark.asyncio
async def test_check_in_that_carries_the_full_notes_does_not_repeat_them_as_changes():
    topic = add_topic("果物の仕入れ", "説明", ["domain:fruit"])["topic_id"]
    activity = add_activity(
        title="棚卸し", description="d", tags=["domain:fruit", "intent:investigate"],
        related=[{"type": "topic", "ids": [topic]}], check_in=False,
    )["activity_id"]
    update_tag("intent:investigate", notes="先に数を書き出す")
    async with Client(main.mcp) as client:
        await call(client, "check_in", activity_id=activity)
        update_tag("intent:investigate", notes="先に数を書き出してから動かす")
        again = (await call(client, "check_in", activity_id=activity)).structured_content
        assert any("書き出してから" in n["notes"] for n in again["env"]["tag_notes"])
        assert KEY not in again


@pytest.mark.asyncio
async def test_archived_tag_is_dropped_without_a_notice():
    topic = add_topic("果物の仕入れ", "説明", ["domain:fruit"])["topic_id"]
    update_tag("domain:fruit", notes="りんごは箱で数える")
    async with Client(main.mcp) as client:
        await call(client, "add_logs", items=[{"topic_id": topic, "content": "数えた", "tags": ["domain:fruit"]}])
        assert one("SELECT COUNT(*) FROM session_rules WHERE kind = 'tag_notes'") == 1
        with contextlib.closing(get_connection()) as conn:
            conn.execute("UPDATE tags SET archived_at = CURRENT_TIMESTAMP WHERE name = 'fruit'")
            conn.commit()
        assert KEY not in (await call(client)).structured_content
        assert one("SELECT COUNT(*) FROM session_rules WHERE kind = 'tag_notes'") == 0


@pytest.mark.asyncio
async def test_subagent_call_neither_gets_nor_consumes_the_notice(monkeypatch):
    async with Client(main.mcp) as client:
        rewrite_guide(monkeypatch, OLD, NEW)
        sub = await call(client, **{session_identity.AGENT_ID_ARG: "sub-1"})
        assert KEY not in sub.structured_content
        assert KEY in (await call(client)).structured_content


@pytest.mark.asyncio
async def test_failed_call_keeps_the_notice_for_the_next_one(monkeypatch):
    async with Client(main.mcp) as client:
        rewrite_guide(monkeypatch, OLD, NEW)
        for tool in ("get_habits", "update_habit"):
            with pytest.raises(Exception):  # noqa: B017
                await call(client, tool, no_such_argument=1)
        assert KEY in (await call(client)).structured_content


@pytest.mark.asyncio
async def test_warning_stays_above_the_rule_notice(monkeypatch):
    from src.middleware import warning_middleware

    monkeypatch.setattr(
        warning_middleware.warning_service, "pending_for_session", lambda conn, sid: [{"warning_id": 1}])
    monkeypatch.setattr(warning_middleware.warning_service, "mark_items_delivered", lambda *a: None)
    monkeypatch.setattr(warning_middleware.warning_service, "render", lambda items: "警告")
    async with Client(main.mcp) as client:
        rewrite_guide(monkeypatch, OLD, NEW)
        keys = list((await call(client)).structured_content)
        assert keys[:2] == ["warnings_text", KEY]


@pytest.mark.asyncio
async def test_broken_comparison_does_not_break_the_call(monkeypatch):
    async with Client(main.mcp) as client:
        def boom(*_a, **_k):
            raise RuntimeError("x")
        monkeypatch.setattr(rule_update_service, "take_changes", boom)
        assert "habits" in (await call(client)).structured_content


def _register(session_id: str, harness: str) -> None:
    with contextlib.closing(get_connection()) as conn:
        conn.execute(
            "INSERT INTO sessions (session_id, id_kind, harness) VALUES (?, 'bridge', ?)", (session_id, harness))
        conn.commit()


@pytest.mark.asyncio
async def test_codex_window_is_compared_with_the_short_guide(monkeypatch):
    from src import launcher

    _register("window-A", session_identity.HARNESS_CODEX)
    async with Client(main.mcp) as client:
        rewrite_guide(monkeypatch, OLD, NEW)
        assert KEY not in (await call(client)).structured_content
        monkeypatch.setattr(launcher, "CODEX_INSTRUCTIONS", launcher.CODEX_INSTRUCTIONS + "\n- 箱は三つまで積みます")
        assert "＋ - 箱は三つまで積みます" in (await call(client)).structured_content[KEY]


@pytest.mark.asyncio
async def test_codex_window_on_the_remote_server_is_compared_with_the_long_guide(monkeypatch):
    monkeypatch.setattr(main, "_remote_servers", [object()])
    _register("window-A", session_identity.HARNESS_CODEX)
    async with Client(main.mcp) as client:
        rewrite_guide(monkeypatch, OLD, NEW)
        assert f"＋ {NEW}" in (await call(client)).structured_content[KEY]


# ---- 窓を見分けられない接続 ----


def _activity() -> int:
    result = add_activity(
        title="棚卸し", description="d", tags=["domain:fruit", "intent:investigate"], check_in=False)
    assert "activity_id" in result, result
    return result["activity_id"]


@pytest.mark.asyncio
async def test_unidentified_connection_sees_version_and_recent_change_in_check_in(monkeypatch):
    activity = _activity()
    connect_as(monkeypatch, None)
    async with Client(main.mcp) as client:
        first = (await call(client, "check_in", activity_id=activity)).structured_content
        line = first[rule_update_service.VERSION_LINE_KEY]
        assert list(first)[:2] == ["connection_limits", rule_update_service.VERSION_LINE_KEY]
        assert "利用ガイド 第1版" in line and "最近の変更" not in line

        rewrite_guide(monkeypatch, OLD, NEW)
        for _ in range(2):
            again = (await call(client, "check_in", activity_id=activity)).structured_content
            line = again[rule_update_service.VERSION_LINE_KEY]
            assert "利用ガイド 第2版" in line and NEW in line and "\n" not in line
            assert KEY not in again
    assert one("SELECT COUNT(*) FROM session_rules") == 0


@pytest.mark.asyncio
async def test_old_change_is_no_longer_repeated_to_unidentified_connections(monkeypatch):
    activity = _activity()
    connect_as(monkeypatch, None)
    async with Client(main.mcp) as client:
        await call(client, "check_in", activity_id=activity)
        rewrite_guide(monkeypatch, OLD, NEW)
        await call(client, "check_in", activity_id=activity)
        with contextlib.closing(get_connection()) as conn:
            conn.execute("UPDATE rule_versions SET changed_at = datetime('now', '-15 days')")
            conn.commit()
        result = await call(client, "check_in", activity_id=activity)
        assert "最近の変更" not in result.structured_content[rule_update_service.VERSION_LINE_KEY]


@pytest.mark.asyncio
async def test_identified_window_has_no_version_line():
    async with Client(main.mcp) as client:
        result = (await call(client, "check_in", activity_id=_activity())).structured_content
    assert rule_update_service.VERSION_LINE_KEY not in result


# ---- 比べ方・文面・片づけ ----


def test_changed_lines_ignores_reordering_and_splits_long_paragraphs():
    assert rule_update_service.changed_lines("a\nb", "b\n\na") == ([], [])
    keep = "ここは変わらない文で、段落を長くするために置いてある。" * 10
    added, removed = rule_update_service.changed_lines(keep + "箱は三つまで積む。", keep + "箱は五つまで積む。")
    assert (added, removed) == (["箱は五つまで積む。"], [])


def test_long_change_is_cut_with_the_count_and_where_to_read_the_rest():
    change = rule_update_service.Change("tag_notes", "domain:fruit", [f"{i:03}" + "あ" * 97 for i in range(50)], [])
    text = rule_update_service.render([change])
    assert len(text) < rule_update_service.NOTICE_MAX_CHARS + 200
    assert "…ほか" in text and "search_tags(include_notes=True)" in text


def test_version_goes_up_even_when_the_text_returns_to_an_older_one():
    with contextlib.closing(get_connection()) as conn:
        versions = [rule_update_service.ensure_version(conn, "guide", "x", b) for b in ("a", "a", "b", "a")]
    assert versions == [1, 1, 2, 3]


def test_prune_keeps_live_windows_and_the_last_two_versions():
    with contextlib.closing(get_connection()) as conn:
        for body in "abcd":
            rule_update_service.ensure_version(conn, "guide", "x", body)
        conn.execute("INSERT INTO sessions (session_id, id_kind) VALUES ('live', 'bridge')")
        for sid, version in (("live", 1), ("gone", 2)):
            conn.execute(
                "INSERT INTO session_rules VALUES (?, 'guide', 'x', ?, datetime('now', '-40 days'))", (sid, version))
        rule_update_service.prune(conn)
        assert [r[0] for r in conn.execute("SELECT session_id FROM session_rules")] == ["live"]
        assert [r[0] for r in conn.execute("SELECT version FROM rule_versions ORDER BY version")] == [1, 3, 4]
