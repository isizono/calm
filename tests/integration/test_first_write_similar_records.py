"""検索の前に書いたセッションに、近い既存の記録が応答の先頭で返ることのテスト。

実際の道具の呼び出しで、最初の1回だけ付くこと・検索の後には付かないこと・上限件数を見る。
"""
import asyncio

import pytest
from fastmcp import Client

import src.services.embedding_service as emb
from src.infra import session_identity
from src.main import mcp
from src.services import first_write_service, response_budget
from src.services.activity_service import add_activity
from src.services.topic_service import add_topic
from tests.helpers import add_decision

TAGS = ["domain:test", "intent:discuss"]


@pytest.fixture(autouse=True)
def _db(temp_db, monkeypatch):
    """意味の検索が動いている状態。どの記録も同じ向きの埋め込みになり、互いに近い。"""
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: True)
    monkeypatch.setattr(emb, "_backfill_done", True)
    monkeypatch.setattr(emb, "_encode_batch", lambda texts, prefix: [[1.0] + [0.0] * 383 for _ in texts])
    monkeypatch.setattr(first_write_service, "_settled", {})


@pytest.fixture
def topic_id():
    """既存の決定を5件持つ話題。"""
    topic = add_topic(title="区切り文字", description="書き出しの形式", tags=["domain:test"])["topic_id"]
    for i in range(5):
        add_decision(topic_id=topic, decision=f"区切り文字はタブにする{i}", reason="読み込む側の都合")
    return topic


def _session(*calls: tuple[str, dict]) -> list[dict]:
    """1つの接続で続けて呼ぶ。接続ごとに別のセッションになる（呼び出しごとに識別子が変わらない従来の初期化で張る）。"""
    async def run():
        async with Client(mcp, mode="legacy") as client:
            return [
                (await client.call_tool(tool, args, raise_on_error=False)).structured_content for tool, args in calls
            ]

    return asyncio.run(run())


def _activity(title: str = "書き出しを直す") -> tuple[str, dict]:
    return "add_activity", {"title": title, "description": "区切り文字を直す", "tags": TAGS}


def test_first_write_returns_up_to_three_similar_records_as_the_first_key(topic_id):
    (result,) = _session(_activity())

    assert next(iter(result)) == "similar_records"
    records = result["similar_records"]["records"]
    assert len(records) == 3
    assert all({"type", "id", "title", "snippet"} <= set(r) for r in records)
    assert "activity_id" in result and "check_in_result" in result


def test_the_record_just_written_is_not_returned_as_similar():
    (result,) = _session(_activity())

    assert "similar_records" not in result


def test_only_the_first_write_gets_them(topic_id):
    first, second = _session(_activity("一つ目"), _activity("二つ目"))

    assert "similar_records" in first
    assert "similar_records" not in second


@pytest.mark.parametrize(
    "lookup",
    [
        ("search", {"keyword": "区切り文字"}),
        ("find_answers", {"question": "区切り文字は何にしますか"}),
        ("pull_precedents", {"context": "区切り文字の選び方"}),
    ],
)
def test_nothing_is_attached_after_the_session_looked_up_records(topic_id, lookup):
    looked, written = _session(lookup, _activity())

    assert "error" not in looked
    assert "similar_records" not in written


def test_a_decision_written_first_also_gets_records_of_other_topics():
    add_activity(title="書き出しの調査", description="形式を調べる", tags=TAGS, check_in=False)
    topic = add_topic(title="新しい話題", description="説明", tags=["domain:test"])["topic_id"]
    item = {"topic_id": topic, "decision": "改行はLFにする", "reason": "揃えるため"}

    (result,) = _session(("add_decisions", {"items": [item]}))

    # 食い違いの返事待ちは、いつも応答のいちばん上に来る
    assert list(result)[:2] == ["warnings_text", "similar_records"]
    assert [r["type"] for r in result["similar_records"]["records"]] == ["activity"]


def test_a_topic_written_first_gets_similar_records(topic_id):
    (result,) = _session(("add_topic", {"title": "改行", "description": "改行の形式", "tags": ["domain:test"]}))

    assert next(iter(result)) == "similar_records"


def test_a_log_written_first_uses_its_own_related_records_and_counts_as_the_first_write(topic_id):
    log, activity = _session(
        ("add_logs", {"items": [{"topic_id": topic_id, "content": "区切り文字を確かめた"}]}), _activity()
    )

    assert len(log["related_records"]) == 3
    assert "similar_records" not in log
    assert "similar_records" not in activity


def test_a_caller_that_cannot_be_identified_gets_them_on_every_new_activity(topic_id, monkeypatch):
    monkeypatch.setattr(session_identity, "_ephemeral_session_id", lambda: None)
    item = {"topic_id": topic_id, "decision": "改行はLFにする", "reason": "揃えるため"}

    searched, first, second, decision = _session(
        ("search", {"keyword": "区切り文字"}), _activity("一つ目"), _activity("二つ目"),
        ("add_decisions", {"items": [item]}),
    )

    assert "error" not in searched
    assert "similar_records" in first
    assert "similar_records" in second
    assert "similar_records" not in decision


def test_nothing_is_attached_while_the_embedding_server_is_down(topic_id, monkeypatch):
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: False)
    monkeypatch.setattr(emb, "_server_initialized", False)

    (result,) = _session(_activity())

    assert "activity_id" in result
    assert "similar_records" not in result


def test_the_whole_check_in_budget_leaves_room_for_them(topic_id):
    (result,) = _session(_activity())

    assert response_budget.measure_chars(result["similar_records"]) <= first_write_service.RESERVE_CHARS
