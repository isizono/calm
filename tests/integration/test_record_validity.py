"""記録に持たせる、いつ時点の話か・終わりの日・前提の版のテスト

書く道具から欄を付けられること、過ぎた日・古い版・版の分からない外の人の話にだけ1行が付くこと、
付けずに書いた変わりそうな話に付けるよう頼むことを、MCPの道具を通して見る。
"""
import asyncio
import contextlib
import json
from datetime import date, timedelta

import pytest
from fastmcp import Client

import src.services.embedding_service as emb
from src.db import get_connection
from src.main import mcp
from src.services import checkin_notices_service, validity_service
from src.services.topic_service import add_topic

TODAY = date.today()
PAST = (TODAY - timedelta(days=4)).isoformat()
FUTURE = (TODAY + timedelta(days=30)).isoformat()


@pytest.fixture(autouse=True)
def _db(temp_db, monkeypatch):
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: False)
    monkeypatch.setattr(checkin_notices_service, "server_version", "git new1111")
    with contextlib.closing(get_connection()) as conn:
        conn.executemany(
            "INSERT INTO server_versions (version, started_at) VALUES (?, ?)",
            [("git old0000", "2026-08-01 00:00:00"), ("git new1111", "2026-10-05 00:00:00")],
        )
        conn.commit()


@pytest.fixture
def topic() -> int:
    return add_topic(title="話題", description="d", tags=["domain:test"])["topic_id"]


def _call(tool: str, **args) -> dict:
    async def run():
        async with Client(mcp) as client:
            result = await client.call_tool(tool, args)
            return json.loads(result.content[-1].text)

    return asyncio.run(run())


def _material(title: str = "資材", content: str = "本文です", source: str = "計測結果", **extra) -> dict:
    result = _call("add_material", title=title, content=content, tags=["domain:test"], source=source, **extra)
    assert "error" not in result, result
    return result


def _note(material_id: int) -> str | None:
    return _call("get_material", material_id=material_id).get("validity_note")


def test_expired_record_says_so_before_its_body():
    mid = _material(validity={"as_of": "2026-01-02", "valid_until": PAST})["material_id"]

    opened = _call("get_material", material_id=mid)

    assert opened["validity"] == {"as_of": "2026-01-02", "valid_until": PAST}
    assert f"終わりの日 {PAST} を4日過ぎている" in opened["validity_note"]
    assert "2026-01-02 時点" in opened["validity_note"]
    keys = list(opened)
    assert keys.index("validity_note") < keys.index("content")


@pytest.mark.parametrize("until", [TODAY.isoformat(), FUTURE])
def test_record_is_valid_through_its_last_day(until):
    mid = _material(validity={"valid_until": until})["material_id"]

    opened = _call("get_material", material_id=mid)

    assert "validity_note" not in opened
    assert opened["validity"] == {"valid_until": until}


def test_every_reading_tool_carries_the_line(topic):
    activity = _call(
        "add_activity", title="[調査] 期限", description="d", tags=["domain:test", "intent:investigate"],
        related=[{"type": "topic", "ids": [topic]}],
    )["activity_id"]
    until = {"validity": {"valid_until": PAST}}
    mid = _material("古い機械の手引き", related=[{"type": "activity", "ids": [activity]}], **until)["material_id"]
    log = _call("add_logs", items=[{"topic_id": topic, "title": "古い機械の記録", "content": "止まる", **until}])
    dec = _call("add_decisions", items=[
        {"topic_id": topic, "title": "古い機械の決定", "decision": "古い機械を使わない", "reason": "r",
         "ask": {"decided_by": "claude", "question": "使うか"}, **until},
    ])
    assert not log["errors"] and not dec["errors"], (log, dec)
    did = dec["created"][0]["decision_id"]
    _call("add_pin", source_type="activity", source_ref=activity, target_type="decision", target_ref=did)

    opened = _call("check_in", activity_id=activity)
    rows = {
        "check_in 資材": opened["context"]["materials"],
        "check_in 決定": opened["context"]["decisions"],
        "check_in 最新のログ": [opened["context"]["latest_log"]],
        "check_in ピン": opened["anchor"]["pinned"]["decisions"],
        "search": _call("search", keyword="古い機械")["results"],
        "find_answers": _call("find_answers", question="古い機械の手引きはどこか")["records"],
        "get_by_ids": [
            r["data"] for r in _call("get_by_ids", items=[
                {"type": "material", "id": mid}, {"type": "decision", "id": did},
            ])["results"]
        ],
        "get_logs": _call("get_logs", entity_type="topic", entity_id=topic)["logs"],
        "get_decisions": _call("get_decisions", entity_type="topic", entity_id=topic)["decisions"],
        "get_timeline": _call("get_timeline", topic_id=topic)["items"],
        "pull_precedents": _call("pull_precedents", context="機械", topic_ids=[topic])["topics"][0]["decisions"],
    }

    assert len(rows["search"]) == 3
    for where, found in rows.items():
        assert found and all("過ぎている" in r.get("validity_note", "") for r in found), (where, found)


def test_calm_version_is_compared_with_the_running_one(monkeypatch):
    now = _material(validity={"versions": {"CALM": "current"}})
    old = _material(validity={"versions": {"calm": "old0000"}})

    assert now["validity"] == {"versions": {"calm": "git new1111"}}
    assert _note(now["material_id"]) is None
    assert "2026-10-05 まで動いていた版" in _note(old["material_id"])
    assert "今は git new1111" in _note(old["material_id"])

    monkeypatch.setattr(checkin_notices_service, "server_version", "git next222")
    assert "今は git next222" in _note(now["material_id"])


@pytest.mark.parametrize(("days", "warned"), [(1, False), (29, False), (30, True)])
def test_a_commit_version_is_called_stale_only_after_it_has_been_gone_a_while(monkeypatch, days, warned):
    mid = _material(validity={"versions": {"calm": "current"}})["material_id"]
    replaced = (TODAY - timedelta(days=days)).isoformat()
    with contextlib.closing(get_connection()) as conn:
        conn.executemany(
            "INSERT INTO server_versions (version, started_at) VALUES (?, ?)",
            [("git next222", f"{replaced} 00:00:00"), ("git last333", f"{TODAY.isoformat()} 00:00:00")],
        )
        conn.commit()
    monkeypatch.setattr(checkin_notices_service, "server_version", "git last333")

    note = _note(mid)

    assert f"{replaced} まで動いていた版" in note and "今は git last333" in note
    assert note.startswith("⚠") is warned


@pytest.mark.parametrize("running", ["3876746a46dc", "git 3876746a"])
@pytest.mark.parametrize("written", ["3876746", "3876746A", "git 3876746a", "3876746a46dc"])
def test_a_commit_written_in_another_length_is_the_same_version(monkeypatch, written, running):
    replaced = (TODAY - timedelta(days=40)).isoformat()
    monkeypatch.setattr(checkin_notices_service, "server_version", running)
    mid = _material(validity={"versions": {"calm": written}})["material_id"]
    assert _note(mid) is None

    with contextlib.closing(get_connection()) as conn:
        conn.executemany(
            "INSERT INTO server_versions (version, started_at) VALUES (?, ?)",
            [(running, "2026-10-06 00:00:00"), ("f595c8cf4e2e", f"{replaced} 00:00:00")],
        )
        conn.commit()
    monkeypatch.setattr(checkin_notices_service, "server_version", "f595c8cf4e2e")
    note = _note(mid)
    assert note.startswith("⚠") and f"{replaced} まで動いていた版" in note


def test_unreadable_running_version_is_not_taken_for_a_version(monkeypatch):
    mid = _material(validity={"versions": {"calm": "current"}})["material_id"]
    monkeypatch.setattr(checkin_notices_service, "server_version", "git（番号は不明）")

    assert _note(mid) is None
    refused = _call("set_validity", entity_type="material", entity_id=mid, versions={"calm": "current"})
    assert refused["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.parametrize(("written", "noted"), [("1.9.0", True), ("1.12.0", False), ("1.13.0", False)])
def test_numbered_versions_are_compared_as_numbers(monkeypatch, written, noted):
    monkeypatch.setattr(checkin_notices_service, "server_version", "1.12.0")
    mid = _material(validity={"versions": {"calm": written}})["material_id"]

    assert bool(_note(mid)) is noted


def test_other_tools_version_is_only_shown():
    mid = _material(validity={"versions": {"Claude Code": "2.1.0"}})["material_id"]

    assert _note(mid) == "Claude Code 2.1.0 での話（今の版は比べていない）"


def test_outsiders_word_without_version_is_unconfirmed():
    result = _material(validity={"told_by": "開発元の掲示板"})
    assert "どの版でのことかが無い" in result["validity_request"]
    assert "今の版では未確認" in _note(result["material_id"])

    fixed = _call(
        "set_validity", entity_type="material", entity_id=result["material_id"], versions={"Claude Code": "2.1.0"},
    )

    assert "未確認" not in fixed["validity_note"]
    assert "外の人の話（開発元の掲示板）" in fixed["validity_note"]


def test_set_validity_extends_and_clears_a_written_log(topic):
    log = _call("add_logs", items=[
        {"topic_id": topic, "content": "機械が止まっている", "validity": {"as_of": "2026-01-02", "valid_until": PAST}},
    ])["created"][0]["log_id"]

    extended = _call("set_validity", entity_type="log", entity_id=log, valid_until=FUTURE)
    assert extended["validity"] == {"as_of": "2026-01-02", "valid_until": FUTURE}
    assert "validity_note" not in extended

    cleared = _call("set_validity", entity_type="log", entity_id=log, as_of="", valid_until="")
    assert cleared["validity"] == {}
    assert "validity" not in _call("get_by_ids", items=[{"type": "log", "id": log}])["results"][0]["data"]


@pytest.mark.parametrize("validity", [
    {"valid_until": "来週"}, {"valid_until": "2026-13-01"}, {"until": "2026-01-01"},
    {"versions": "2.1.0"}, {"told_by": "あ" * 61}, {"as_of": "2026-02-02", "valid_until": "2026-02-01"}, "2026-01-01",
])
def test_bad_values_leave_no_record(topic, validity):
    result = _call("add_logs", items=[{"topic_id": topic, "content": "本文", "validity": validity}])

    assert result["created"] == [] and "validity" in result["errors"][0]["error"]["message"]
    assert _call("get_logs", entity_type="topic", entity_id=topic)["logs"] == []


def test_bad_material_value_leaves_no_material():
    result = _call(
        "add_material", title="t", content="c", tags=["domain:test"], source="s",
        validity={"as_of": "2026-02-02", "valid_until": "2026-02-01"},
    )

    assert result["error"]["code"] == "VALIDATION_ERROR"
    with contextlib.closing(get_connection()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM materials").fetchone()[0] == 0


def test_set_validity_refuses_missing_and_retracted(topic):
    mid = _material()["material_id"]
    assert _call("set_validity", entity_type="material", entity_id=mid)["error"]["code"] == "VALIDATION_ERROR"
    _call("retract", entity_type="material", ids=[mid])

    for target in (mid, 9999):
        result = _call("set_validity", entity_type="material", entity_id=target, valid_until=FUTURE)
        assert result["error"]["code"] == "NOT_FOUND"


def test_changeable_records_are_asked_for_the_fields(topic):
    until = TODAY + timedelta(days=3)
    result = _call("add_logs", items=[
        {"topic_id": topic, "content": f"機械は{until.year}年{until.month}月{until.day}日ごろまで止まる"},
        {"topic_id": 9999, "content": "書けない記録"},
        {"topic_id": topic, "content": "原因は設定の書き間違いだった"},
        {"topic_id": topic, "content": "来週まで止まる", "validity": {"valid_until": FUTURE}},
    ])

    asked = result["validity_request"]
    first, second, third = (c["log_id"] for c in result["created"])
    assert f"entity_id={first}（" in asked
    assert f"entity_id={second}" not in asked and f"entity_id={third}" not in asked


def test_updating_a_stale_material_offers_to_fix_the_fields():
    mid = _material(validity={"valid_until": PAST})["material_id"]

    assert "欄も直す" in _call("update_material", material_id=mid, content="今の話")["validity_note"]
    assert "validity_note" not in _call("update_material", material_id=mid, title="新しい題")


def test_updating_only_the_body_still_looks_at_the_title():
    mid = _material("接続の手順", validity=None)["material_id"]

    assert "手順" in _call("update_material", material_id=mid, content="つなぐ")["validity_request"]


@pytest.mark.parametrize(("record", "asked"), [
    ({"type": "log", "text": "16日ごろまで止まる"}, True),
    ({"type": "log", "text": "12/20まで借りている"}, True),
    ({"type": "log", "text": "1/5まで休み"}, True),
    ({"type": "log", "text": "12/20までに終わらせる"}, False),
    ({"type": "log", "text": "12/1まで調べた"}, False),
    ({"type": "log", "text": "2026-08-10まで使っていた"}, False),
    ({"type": "log", "text": "2026年3月1日まで使っていた"}, False),
    ({"type": "log", "text": "2025年12月20日まで使っていた"}, False),
    ({"type": "log", "text": "9日まで動いていた"}, False),
    ({"type": "decision", "text": "復旧するまで別の機械を使う"}, True),
    ({"type": "log", "text": "田中さんによると、この設定は効かない"}, True),
    ({"type": "log", "text": "1.12.0 を入れた"}, False),
    ({"type": "material", "text": "1.12.0 で確かめた"}, True),
    ({"type": "material", "text": "192.168.0.6 につなぐ"}, False),
    ({"type": "material", "title": "接続の手順", "text": "つなぐ"}, True),
    ({"type": "material", "text": "読んだ", "source": "公開のissueのコメント"}, True),
    ({"type": "material", "text": "比べた結果", "source": "コード調査"}, False),
])
def test_which_words_are_asked_about(record, asked):
    request = validity_service.request_for([{"id_raw": 1, **record}], today=date(2026, 12, 10))

    assert (request is not None) is asked, request


def test_exported_material_carries_the_fields(monkeypatch, tmp_path):
    monkeypatch.setattr("src.services.material_service.DEFAULT_EXPORT_DIR", str(tmp_path))
    mid = _material(validity={"valid_until": PAST})["material_id"]

    path = _call("export_material", material_id=mid)["path"]

    with open(path, encoding="utf-8") as f:
        assert f"valid_until: '{PAST}'" in f.read()
