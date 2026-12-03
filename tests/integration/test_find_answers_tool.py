"""find_answers MCPツールの配線テスト。照合の規則はtests/unit/test_wait_evidence_service.pyが持つ。"""
import asyncio

import pytest
from fastmcp import Client

from src.main import mcp
from src.services.discussion_log_service import add_logs
from src.services.topic_service import add_topic


@pytest.fixture(autouse=True)
def _disable_embedding(disable_embedding):
    """照合は埋め込みを使わない。"""


def _call(arguments: dict) -> dict:
    async def run():
        async with Client(mcp) as client:
            return (await client.call_tool("find_answers", arguments)).structured_content

    return asyncio.run(run())


def test_returns_records_for_a_question(temp_db):
    topic_id = add_topic(title="ローカルLLM", description="d", tags=["domain:test"])["topic_id"]
    log_id = add_logs([{"topic_id": topic_id, "content": "Linux機のGPUはVRAM 12GB"}])["created"][0]["log_id"]

    result = _call({"question": "Linux機のGPUのVRAMは？"})

    assert result["concepts"] == ["Linux", "GPU", "VRAM"]
    assert [r["id_raw"] for r in result["records"]] == [log_id]


def test_works_on_a_small_database(temp_db):
    """記録が数件しかない使い始めでも、語が全部捨てられて何も返らない、とはならない。"""
    topic_id = add_topic(title="t", description="d", tags=["domain:test"])["topic_id"]
    log_id = add_logs([{"topic_id": topic_id, "content": "Linux機のGPU"}])["created"][0]["log_id"]

    assert [r["id_raw"] for r in _call({"question": "Linux機のGPUは？"})["records"]] == [log_id]


def test_no_match_returns_empty_records(temp_db):
    assert _call({"question": "Linux機のGPUのVRAMは？"})["records"] == []
