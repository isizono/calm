"""検索・一覧・答え探しの応答の先頭に付く1行（coverage_line）のテスト。

クライアントが受け取る構造化された値で、行が最初のキーに来ること、使えた引き方・切れた件数・
続きの取り方・0件の理由が実際の応答と合っていることを見る。
"""
import asyncio
import contextlib
import re

import pytest
from fastmcp import Client

import src.services.embedding_service as emb
from src.db import get_connection
from src.main import mcp
from src.middleware import warning_middleware
from src.services import warning_service
from src.services.activity_service import add_activity, update_activity
from src.services.ask_service import add_ask
from src.services.decision_service import add_decisions
from src.services.discussion_log_service import add_logs
from src.services.goal_service import set_goal
from src.services.topic_service import add_topic
from tests.helpers import add_decision

TAGS = ["domain:test"]


@pytest.fixture(autouse=True)
def _db(temp_db, disable_embedding):
    """既定は意味の検索が停止中。使える状態はsemantic fixtureで作る。"""


@pytest.fixture
def semantic(monkeypatch):
    """embeddingサーバーが動いている状態。HTTPの境界だけを置き換える。"""
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: True)
    monkeypatch.setattr(emb, "_encode_batch", lambda texts, prefix: [[1.0] + [0.0] * 383 for _ in texts])


def _call(tool: str, **arguments) -> dict:
    async def run():
        async with Client(mcp) as client:
            return (await client.call_tool(tool, arguments, raise_on_error=False)).structured_content

    return asyncio.run(run())


def _line(result: dict) -> str:
    assert next(iter(result)) == "coverage_line", list(result)
    line = result["coverage_line"]
    assert "\n" not in line
    assert re.fullmatch(r"引き方: .+ ／ 件数: .+?( ／ 次: .+)?", line), line
    return line


def _topic(title: str = "話題", tags: list[str] | None = None) -> int:
    return add_topic(title=title, description="d", tags=tags or TAGS)["topic_id"]


def _logs(topic_id: int, n: int, content: str = "スリープ復帰の記録") -> None:
    for i in range(0, n, 10):
        added = add_logs([
            {"topic_id": topic_id, "title": f"記録{j}", "content": f"{content}{j}"} for j in range(i, min(i + 10, n))
        ])
        assert not added["errors"]


def _activities(n: int, tags: list[str] | None = None) -> list[int]:
    return [
        add_activity(title=f"作業{i}", description="d", tags=tags or TAGS, check_in=False)["activity_id"]
        for i in range(n)
    ]


# ---- 検索 ----


def test_degraded_search_with_hits_says_semantic_is_down_and_how_to_retry():
    _logs(_topic(), 2)

    result = _call("search", keyword="スリープ復帰")

    assert len(result["results"]) == 2
    assert _line(result) == (
        "引き方: 語の一致のみ（意味の検索は停止中） ／ 件数: 候補2件すべて"
        " ／ 次: 「記録に無い」とは言わず、少し待って引き直すか別の語で引く"
    )


def test_degraded_search_with_no_hits_does_not_read_as_absent():
    line = _line(_call("search", keyword="存在しない語"))

    assert "語の一致のみ（意味の検索は停止中）" in line
    assert "0件（該当なし）" in line
    assert "「記録に無い」とは言わず" in line


def test_short_keyword_error_while_semantic_is_down_carries_the_line():
    result = _call("search", keyword="復帰")

    assert result["error"]["code"] == "KEYWORD_TOO_SHORT"
    assert "3文字以上の語で引く" in _line(result)


def test_validation_error_has_no_line():
    assert "coverage_line" not in _call("search", keyword="復")
    assert "coverage_line" not in _call("get_activities", limit=0)


def test_degraded_and_truncated_search_gives_both_next_steps():
    _logs(_topic(), 12)

    line = _line(_call("search", keyword="スリープ復帰", limit=5))

    assert "候補12件のうち関連度の上から5件（この後に残り7件）" in line
    assert "少し待って引き直す" in line
    assert "続きはoffset=5" in line


def test_following_the_offset_reaches_every_candidate():
    _logs(_topic(), 12)
    seen, offset = set(), 0
    while True:
        result = _call("search", keyword="スリープ復帰", limit=5, offset=offset)
        seen |= {r["id_raw"] for r in result["results"]}
        more = re.search(r"続きはoffset=(\d+)", _line(result))
        if not more:
            break
        offset = int(more[1])
    assert len(seen) == 12


def test_search_total_is_a_lower_bound_when_candidate_collection_is_full():
    _logs(_topic(), 30)

    line = _line(_call("search", keyword="スリープ復帰", limit=2))

    assert "候補10件以上のうち関連度の上から2件（この後に残り8件以上）" in line


def test_offset_past_the_end_is_not_reported_as_no_hits():
    _logs(_topic(), 3)

    line = _line(_call("search", keyword="スリープ復帰", offset=20))

    assert "候補3件のうち0件（offsetが末尾を超えている）" in line


def test_search_with_semantic_running(semantic):
    _logs(_topic(), 2)

    line = _line(_call("search", keyword="スリープ復帰", entity_type="log"))

    assert "停止中" not in line and "候補2件すべて" in line
    assert "次:" not in line


def test_zero_hits_with_semantic_running_names_the_filters(semantic):
    _topic()

    line = _line(_call("search", keyword="スリープ復帰", entity_type="log", tags=TAGS))

    assert "停止中" not in line
    assert "0件（tags・entity_typeで絞った範囲に該当なし）" in line
    assert "絞り込みを外す" in line


def test_unregistered_tag_is_reported_as_not_searched():
    _logs(_topic(), 1)

    line = _line(_call("search", keyword="スリープ復帰", tags=["domain:nosuch"]))

    assert "探していない（指定したタグに未登録のものがある）" in line
    assert "search_tags" in line


def test_search_tags_degraded_and_cut():
    for i in range(4):
        _topic(tags=[*TAGS, f"calm-{i}"])

    line = _line(_call("search_tags", query="calm", limit=3))

    assert "タグ名の一致のみ（意味の検索は使えていない）" in line
    assert "候補4件のうち関連度の上から3件（この後に残り1件）" in line
    assert "続きはlimitを増やす（最大100）" in line


def test_search_tags_zero_hits():
    line = _line(_call("search_tags", query="nosuchtag"))

    assert "0件（該当なし）" in line
    assert "「タグが無い」とは言わず" in line


# ---- 答え探し ----


def test_find_answers_zero_hits_says_only_words_were_matched():
    _logs(_topic(), 1)

    line = _line(_call("find_answers", question="Linux機のGPUのVRAMは？"))

    assert line == (
        "引き方: 語の一致のみ（意味の検索は使わない） ／ 件数: 0件（語の重なる記録なし）"
        " ／ 次: 「記録に無い」とは言わず、searchで言い換えて引き直す"
    )


def test_find_answers_says_when_the_question_could_not_be_matched():
    _logs(_topic(), 60, content="ユーザーに確認して実行した")

    result = _call("find_answers", question="ユーザーに確認して実行する？")

    assert result["records"] == []
    assert "照合できていない" in _line(result)


def test_find_answers_reports_records_beyond_the_five_shown():
    _logs(_topic(), 8, content="Linux機のGPUはVRAM 12GB ")

    result = _call("find_answers", question="Linux機のGPUのVRAMは？")

    assert len(result["records"]) == 5
    assert "全8件のうち5件（この後に残り3件）" in _line(result)
    assert "total_count" not in result


def test_find_answers_points_at_past_judgments_when_no_record_matches():
    question = "GPUはどちらを買う？"
    ids = _activities(1)
    ask = add_ask(question=question, blocks=ids, tags=TAGS)
    with contextlib.closing(get_connection()) as conn:
        conn.execute(
            "UPDATE asks SET status='answered', answer_body='A', answered_at=CURRENT_TIMESTAMP WHERE id=?",
            (ask["id"],),
        )
        conn.commit()

    result = _call("find_answers", question=question)

    assert result["records"] == []
    assert "0件（語の重なる記録なし）、過去の判断1件" in _line(result)


# ---- 一覧 ----


def test_default_activity_list_says_it_is_only_part_of_all():
    _activities(7)

    result = _call("get_activities")

    assert len(result["activities"]) == 5
    assert _line(result) == (
        "引き方: 一覧（status=active） ／ 件数: 全7件のうち5件（この後に残り2件）"
        " ／ 次: 続きはlimitを増やすか、tags・since・untilで絞る"
    )


def test_complete_activity_list_says_all_and_gives_no_next_step():
    _activities(3)

    line = _line(_call("get_activities"))

    assert "3件すべて" in line
    assert "次:" not in line


def test_activity_list_cut_by_characters_does_not_suggest_a_larger_limit():
    for i in range(60):
        add_activity(title=f"作業{i}", description="長" * 300, tags=TAGS, check_in=False)

    result = _call("get_activities", limit=60)

    shown = len(result["activities"])
    assert shown < 60
    line = _line(result)
    assert f"全60件のうち{shown}件（この後に残り{60 - shown}件）" in line
    assert "limitを増やす" not in line


def test_empty_activity_list_names_the_filters_that_emptied_it():
    update_activity(_activities(1)[0], status="completed")

    line = _line(_call("get_activities", tags=TAGS))

    assert "一覧（status=active・tags）" in line
    assert "0件（該当なし）" in line
    assert "statusやほかの絞り込みを変えて引き直す" in line


@pytest.mark.parametrize("entity_type", ["topic", "activity"])
@pytest.mark.parametrize(("tool", "key"), [("get_decisions", "decisions"), ("get_logs", "logs")])
def test_paging_by_the_next_step_reaches_every_record(tool, key, entity_type):
    """行の「次」に従ってめくると、残りの数が減っていき、全件を1度ずつ見て終わる。"""
    topic_id = _topic()
    activity_id = add_activity(
        title="作業", description="d", tags=TAGS, check_in=False, related=[{"type": "topic", "ids": [topic_id]}]
    )["activity_id"]
    for i in range(7):
        add_decision(topic_id=topic_id, decision=f"決定{i}", reason="r")
    _logs(topic_id, 7)
    entity_id = topic_id if entity_type == "topic" else activity_id

    seen, remaining, start = [], [], {}
    while True:
        result = _call(tool, entity_type=entity_type, entity_id=entity_id, limit=3, **start)
        line = _line(result)
        assert "remaining_count" not in result and "topics_capped" not in result
        seen += [r["id_raw"] for r in result[key]]
        step = re.search(r"続きはstart_id=末尾のid_raw([+-]\d)", line)
        if not step:
            assert "この後に続きなし" in line
            break
        remaining.append(int(re.search(r"残り(\d+)件", line)[1]))
        start = {"start_id": seen[-1] + int(step[1])}

    assert remaining == [4, 1]
    assert len(seen) == len(set(seen)) == 7


@pytest.mark.parametrize("tool", ["get_decisions", "get_logs"])
def test_topics_beyond_ten_are_reported_as_uncounted(tool):
    topic_ids = [_topic(f"話題{i}") for i in range(11)]
    activity_id = add_activity(
        title="作業", description="d", tags=TAGS, check_in=False, related=[{"type": "topic", "ids": topic_ids}]
    )["activity_id"]

    line = _line(_call(tool, entity_type="activity", entity_id=activity_id))
    assert "つながる話題が10を超え、古い話題の分は数えていない" in line


def test_decisions_by_tag_zero_hits():
    line = _line(_call("get_decisions", tags=["domain:nosuch"]))

    assert "0件（該当なし。取り消し済みは数えていない）" in line
    assert "searchで探す" in line


def test_topic_list_next_offset():
    for i in range(4):
        _topic(f"話題{i}")

    first = _call("get_topics", limit=3, tags=TAGS)
    assert "全4件のうち3件（この後に残り1件） ／ 次: 続きはoffset=3" in _line(first)
    assert "全4件のうち1件（この後に続きなし）" in _line(_call("get_topics", limit=3, offset=3, tags=TAGS))


def test_timeline_counts_what_is_left_before_the_cursor():
    topic_id = _topic()
    _logs(topic_id, 5)
    with contextlib.closing(get_connection()) as conn:
        for i, row in enumerate(conn.execute("SELECT id FROM discussion_logs ORDER BY id").fetchall()):
            conn.execute("UPDATE discussion_logs SET created_at=? WHERE id=?", (f"2026-01-0{i + 1} 00:00:00", row[0]))
        conn.commit()

    first = _call("get_timeline", topic_id=topic_id, limit=2)
    assert "全5件のうち2件（この後に残り3件）" in _line(first)
    second = _call("get_timeline", topic_id=topic_id, limit=2, before=first["items"][-1]["created_at"])
    assert "全5件のうち2件（この後に残り1件）" in _line(second)
    assert "remaining_count" not in second


def test_ask_list_cut_and_empty():
    activity = _activities(1)
    for word in ("冷蔵庫", "自転車", "望遠鏡"):
        assert "error" not in add_ask(question=f"{word}を買いますか", blocks=activity, tags=TAGS)

    assert "一覧（status=open） ／ 件数: 全3件のうち2件（この後に残り1件） ／ 次: 続きはoffset=2" in _line(
        _call("get_asks", limit=2)
    )
    assert "一覧（status=answered） ／ 件数: 0件（該当なし）" in _line(_call("get_asks", status="answered"))


def test_signal_list_empty_names_the_default_status():
    assert "一覧（status=new） ／ 件数: 0件（該当なし）" in _line(_call("get_signals"))


def test_work_board_cut():
    _activities(3)

    line = _line(_call("get_work_board", include_all=True, limit=2))

    assert "開いている作業" in line
    assert "全3件のうち2件（この後に残り1件）" in line


def test_overview_names_only_the_sections_that_were_cut():
    for activity_id in _activities(3):
        update_activity(activity_id, status="in_progress")

    assert "進行中は全3件のうち2件（残り1件）。ほかの節は全件" in _line(_call("get_overview", limit=2))
    assert "どの節も全件（計3件）" in _line(_call("get_overview"))


# ---- 置き場 ----


def test_reply_waiting_warning_still_comes_first(monkeypatch):
    monkeypatch.setattr(warning_middleware, "get_caller_session_id", lambda: "win-b")
    topic_id = _topic()
    a, b = _activities(2)
    root = _activities(1)[0]
    set_goal(root, {"new": {"handle": "line-w", "statement": "s", "conditions": [
        {"statement": "a", "actor": "claude", "bound": {"type": "activity", "id": a}},
        {"statement": "b", "actor": "claude", "bound": {"type": "activity", "id": b}},
    ]}})
    with contextlib.closing(get_connection()) as conn:
        for sid, act in (("win-a", a), ("win-b", b)):
            conn.execute(
                "INSERT INTO sessions (session_id, id_kind, last_checkin_activity_id) VALUES (?, 'bridge', ?)",
                (sid, act),
            )
        conn.commit()
    added = add_decisions([{
        "topic_id": topic_id, "decision": "形式を変える", "reason": "r",
        "ask": {"decided_by": "human", "question": "どうする？", "chosen": "形式を変える"},
    }], caller_session_id="win-a")
    assert not added["errors"]
    with contextlib.closing(get_connection()) as conn:
        assert warning_service.pending_for_session(conn, "win-b")

    assert list(_call("get_activities"))[:2] == ["warnings_text", "coverage_line"]


def test_line_does_not_carry_record_ids():
    """行に書く数は件数とoffsetだけで、記録の番号は出ない。"""
    topic_id = _topic()
    with contextlib.closing(get_connection()) as conn:
        conn.execute("UPDATE sqlite_sequence SET seq = 98760 WHERE name IN ('discussion_logs', 'activities')")
        conn.commit()
    _logs(topic_id, 4)
    _activities(6)

    for line in (
        _line(_call("get_logs", entity_type="topic", entity_id=topic_id, limit=2)),
        _line(_call("get_activities")),
        _line(_call("search", keyword="スリープ復帰", limit=2)),
    ):
        assert "9876" not in line
