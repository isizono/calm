"""対象（subject）への自動リンクと、check_in での対象の事実の出し方のテスト

- 本文に自動リンク対象の別名があれば about でつながる。英数字の別名は単語の途中では一致しない
- auto_link=0 の別名と handle では自動リンクしない
- 書き込みツールのレスポンスから作られた記録を読み、middleware 経由でつながる
- check_in の env.subjects に、activity とつながった対象・タグが一致する対象の事実が出る
"""
import contextlib
from unittest.mock import MagicMock

import pytest
from fastmcp.tools.tool import ToolResult

from src.db import get_connection
from src.middleware.subject_link_middleware import (
    SubjectLinkMiddleware,
    created_records,
)
from src.services.activity_service import add_activity
from src.services.checkin_tier_service import collect_and_assemble
from src.services.decision_service import add_decisions
from src.services.discussion_log_service import add_logs
from src.services.subject_service import _mentions, autolink, get_subject, set_subject
from src.services.topic_service import add_topic

TAGS = ["domain:test"]


@pytest.fixture
def topic_id(temp_db):
    return add_topic(title="t", description="d", tags=TAGS)["topic_id"]


@pytest.fixture
def subjects(temp_db):
    set_subject("linux-pc", kind="machine", name="Linux機", aliases=["Linux機", "ラボ"])
    set_subject("oops", kind="repo", aliases=["oops repo"])


def _links(handle):
    return {(link["type"], link["id"]) for link in get_subject(handle)["recent_links"]}


@pytest.mark.parametrize(
    ("text", "alias", "expected"),
    [
        ("Linux機でビルドした", "Linux機", True),
        ("linux機で", "Linux機", True),
        ("calmのテスト", "calm", True),
        ("calmly done", "calm", False),
        ("mycalm", "calm", False),
        ("(calm)", "calm", True),
    ],
)
def test_mentions_word_edges(text, alias, expected):
    assert _mentions(text, alias) is expected


def test_autolink_uses_auto_aliases_only(subjects, topic_id):
    logs = add_logs([
        {"topic_id": topic_id, "content": "Linux機にRuby 3.3を入れた"},
        {"topic_id": topic_id, "content": "ラボで作業した。oopsの件"},  # 2文字の別名と handle では拾わない
    ])
    first, second = (c["log_id"] for c in logs["created"])
    linked = autolink([("log", first), ("log", second)])
    assert linked == [{"type": "log", "id": first, "subject": "linux-pc"}]
    assert autolink([("log", first)]) == []  # 既にあれば張り直さない
    assert _links("linux-pc") == {("log", first)}
    assert _links("oops") == set()


def test_created_records_reads_each_tool_shape():
    assert created_records("add_decisions", {"created": [{"decision_id": 3}, {"decision_id": 4}]}) == [
        ("decision", 3),
        ("decision", 4),
    ]
    assert created_records("add_material", {"material_id": 7}) == [("material", 7)]
    assert created_records("add_activity", {"activity_id": 9, "check_in_result": {}}) == [("activity", 9)]
    assert created_records("add_logs", {"error": "x"}) == []
    assert created_records("search", {"results": []}) == []


@pytest.mark.asyncio
async def test_middleware_links_after_write(subjects, topic_id):
    res = add_decisions([{"topic_id": topic_id, "decision": "oops repoのCIはLinux機で回す", "reason": "r"}])
    did = res["created"][0]["decision_id"]
    context = MagicMock()
    context.message.name = "add_decisions"

    async def call_next(_ctx):
        return ToolResult(structured_content=res)

    out = await SubjectLinkMiddleware().on_call_tool(context, call_next)
    assert out.structured_content == res  # レスポンスは変えない
    assert _links("linux-pc") == {("decision", did)}
    assert _links("oops") == {("decision", did)}


def test_checkin_shows_subject_facts(subjects, topic_id):
    set_subject("calm", kind="repo", tag="domain:calm", facts=[{"key": "default_branch", "value": "main"}])
    set_subject("linux-pc", facts=[{"key": "ip", "value": "192.168.0.6", "verified": True}, {"key": "ruby", "value": "3.3"}])
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        # ruby は確認から時間が経った事実として扱う
        conn.execute("UPDATE subject_facts SET observed_at = datetime('now', '-40 days') WHERE key = 'ruby'")
        conn.commit()
    act = add_activity(
        title="Linux機でoopsのテストを回す", description="d", tags=["domain:calm"], check_in=False
    )["activity_id"]
    autolink([("activity", act)])
    env = collect_and_assemble(act)["env"]
    assert env["subjects"] == [
        {"handle": "linux-pc", "kind": "machine", "name": "Linux機", "facts": [
            {"key": "ip", "value": "192.168.0.6", "age_days": 0},
            {"key": "ruby", "value": "3.3", "age_days": 40, "check": "古い。使う前に確かめる"},
        ]},
        # タグ domain:calm が一致する repo も出る
        {"handle": "calm", "kind": "repo", "name": "calm", "facts": [
            {"key": "default_branch", "value": "main", "age_days": 0},
        ]},
    ]


def test_checkin_without_subjects_has_no_section(topic_id):
    act = add_activity(title="無関係", description="d", tags=TAGS, check_in=False)["activity_id"]
    assert "subjects" not in collect_and_assemble(act)["env"]
