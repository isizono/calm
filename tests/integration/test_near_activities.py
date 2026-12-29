"""作業を作る・入る応答に、近い作業と、そこにいる窓が載ることのテスト。

実際の道具の呼び出しで見る。題と説明の近さは、題の頭の語ごとに向きの違う埋め込みで作る。
"""
import asyncio
import contextlib
import json
import os
import socket

import pytest
from fastmcp import Client

import src.main as main
import src.services.embedding_service as emb
from src.db import get_connection
from src.infra import cli_session
from src.main import mcp
from src.services import (
    first_write_service,
    goal_service,
    near_activity_service,
    session_ledger_service,
    session_roster_service,
)
from src.services.activity_service import add_activity, update_activity
from src.services.topic_service import add_topic
from tests.helpers import add_decision

TAGS = ["domain:test", "intent:discuss"]
HOST = socket.gethostname()


def _vector(text: str) -> list[float]:
    """「書き出し」の作業どうしは近く（「少し」は少し離れる）、ほかは遠い。"""
    if "書き出し" not in text:
        return [0.0, 0.0, 1.0] + [0.0] * 381
    return [0.8, 0.6, 0.0] + [0.0] * 381 if "少し" in text else [1.0, 0.0, 0.0] + [0.0] * 381


@pytest.fixture(autouse=True)
def _db(temp_db, monkeypatch, tmp_path):
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: True)
    monkeypatch.setattr(emb, "_backfill_done", True)
    monkeypatch.setattr(emb, "_encode_batch", lambda texts, prefix: [_vector(t) for t in texts])
    monkeypatch.setattr(first_write_service, "_settled", {})
    monkeypatch.setenv(cli_session.CLAUDE_SESSIONS_DIR_ENV, str(tmp_path / "cli"))
    monkeypatch.setenv("CALM_SESSION_REGISTRY_PATH", str(tmp_path / "aliases.json"))


def _sql(sql: str, params: tuple = ()) -> list:
    with contextlib.closing(get_connection()) as conn:
        rows = conn.execute(sql, params).fetchall()
        conn.commit()
    return rows


def _make(title: str, status: str | None = None, **kwargs) -> int:
    activity = add_activity(
        title=title, description=f"{title}の説明", tags=kwargs.pop("tags", TAGS), check_in=False, **kwargs
    )["activity_id"]
    if status:
        update_activity(activity, status=status)
    return activity


def _window(session_id: str, activity_id: int, *, minutes_ago: int = 10, **columns) -> None:
    """activity_id に入って動いている別の窓。"""
    session_ledger_service.record_checkin(session_id, activity_id, id_kind="bridge")
    at = f"-{minutes_ago} minutes"
    values = {"harness": "claude_code", "host": HOST, **columns}
    _sql(
        f"UPDATE sessions SET last_checkin_at = datetime('now', ?), activity_entered_at = datetime('now', ?), "
        f"{', '.join(f'{k} = ?' for k in values)} WHERE session_id = ?",
        (at, at, *values.values(), session_id),
    )


def _cli(tmp_path, name: str, cli_session_id: str) -> dict:
    """このテストのプロセスを、名前の付いた生きた Claude Code の窓に見せる。台帳に書く列を返す。"""
    folder = tmp_path / "cli"
    folder.mkdir(exist_ok=True)
    pid = os.getpid()
    (folder / f"{pid}.json").write_text(json.dumps({"pid": pid, "name": name, "sessionId": cli_session_id}))
    return {"cli_pid": pid, "cli_session_id": cli_session_id}


def _call(tool: str, args: dict, *, as_session: str | None = None, monkeypatch=None) -> dict:
    if as_session is not None:
        monkeypatch.setattr(main, "get_caller_session_id", lambda: as_session)

    async def run():
        async with Client(mcp) as client:
            return (await client.call_tool(tool, args, raise_on_error=False)).structured_content

    return asyncio.run(run())


def _create(title: str = "書き出しの不具合") -> dict:
    return _call("add_activity", {"title": title, "description": "区切りがずれる", "tags": TAGS})


def _enter_as(monkeypatch, session_id: str, activity_id: int) -> dict:
    """session_id の窓として作業に入る（台帳の行は先に作ってある）。"""
    session_ledger_service.record_checkin(session_id, activity_id)
    return _call("check_in", {"activity_id": activity_id}, as_session=session_id, monkeypatch=monkeypatch)


# --- 近い作業 ---


def test_creating_an_activity_returns_two_near_ones_with_their_last_move_first():
    going, stopped, done = _make("書き出しを直す", "in_progress"), _make("書き出しA", "snoozed"), _make("別の話")
    _sql("UPDATE activities SET updated_at = datetime('now', '-3 hours'), last_heartbeat_at = NULL WHERE id = ?", (going,))

    result = _create()

    assert next(iter(result)) == "near_activities"
    records = {r["id"]: r for r in result["near_activities"]["records"]}
    assert set(records) == {going, stopped}
    assert done not in records
    assert records[going]["status"] == "in_progress"
    assert records[going]["last_moved"] == "3時間前"
    assert records[going]["last_moved_at"].endswith("Z")
    assert "windows" not in records[going]
    assert "先に入った窓" not in result["near_activities"]["note"]
    assert "near_activities" not in result["check_in_result"]


def test_a_finished_activity_is_returned_too():
    done = _make("書き出しを直した", "completed")

    assert [(r["id"], r["status"]) for r in _create()["near_activities"]["records"]] == [(done, "completed")]


def test_nothing_is_attached_when_nothing_is_near_or_the_search_is_down(monkeypatch):
    _make("別の話")
    assert "near_activities" not in _create()

    monkeypatch.setattr(emb, "_ensure_server_running", lambda: False)
    monkeypatch.setattr(emb, "_server_initialized", False)
    result = _create("書き出しをもう一度")
    assert "activity_id" in result
    assert "near_activities" not in result


def test_nothing_is_attached_for_the_recorder(monkeypatch):
    """記録だけを許された呼び出しは作業を進めないので、段取りの決め方を渡さない。"""
    near = _make("書き出しを直す", "in_progress")
    _window("other", near)
    monkeypatch.setattr(main, "is_record_only_caller", lambda: True)

    assert "near_activities" not in _create()
    assert "near_activities" not in _call("check_in", {"activity_id": near})


def test_the_same_activity_is_not_repeated_in_the_similar_records():
    near = [_make(f"書き出し{i}") for i in range(3)]

    result = _create()

    assert list(result)[:2] == ["near_activities", "similar_records"]
    shown = [r["id"] for r in result["near_activities"]["records"]]
    similar = [r["id"] for r in result["similar_records"]["records"]]
    assert sorted(shown + similar) == near


def test_the_response_stays_within_the_overall_limit_with_the_reserved_room():
    for i in range(3):
        activity = _make(f"書き出し{i}" + "あ" * 28, "in_progress")
        _sql("UPDATE activities SET description = ? WHERE id = ?", ("い" * 500, activity))
        for w in range(3):
            _window(f"w{i}-{w}", activity, host="h" * 40)

    near = _create()["near_activities"]

    assert near["records"][0]["more_windows"] == 1
    assert len(json.dumps(near, ensure_ascii=False)) <= near_activity_service.RESERVE_CHARS


def test_entering_an_activity_returns_near_ones_but_not_those_already_linked():
    linked = _make("書き出しの設計", "completed")
    near = _make("書き出しを直す", "completed")
    mine = _make("書き出しの不具合", related=[{"type": "activity", "ids": [linked]}])

    records = _call("check_in", {"activity_id": mine})["near_activities"]["records"]
    assert [r["id"] for r in records] == [near]

    # 結んである作業でも、進んでいて相手の窓がいれば載る
    update_activity(linked, status="in_progress")
    _window("other", linked)
    records = _call("check_in", {"activity_id": mine})["near_activities"]["records"]
    assert {r["id"] for r in records} == {near, linked}


def test_the_works_split_by_one_orchestrator_are_not_near():
    parent, child, mine = _make("書き出しのまとめ"), _make("書き出し1"), _make("書き出し2")
    goal_service.set_goal(parent, {"new": {"handle": "split", "statement": "子が済む", "conditions": [
        {"statement": f"子{c}", "actor": "claude", "bound": {"type": "activity", "id": c}} for c in (child, mine)
    ]}})

    assert "near_activities" not in _call("check_in", {"activity_id": mine})

    # 自動の束は手分けではないので、束の子どうしは載る。束そのものは載らない
    update_activity(parent, tags=[*TAGS, "auto-bundle"])
    records = _call("check_in", {"activity_id": mine})["near_activities"]["records"]
    assert [r["id"] for r in records] == [child]


# --- 相手の窓 ---


def test_a_live_window_on_the_near_activity_comes_with_how_to_reach_it():
    near = _make("書き出しを直す", "in_progress")
    _window("codex", near, harness="codex", host="linux-box")

    result = _create()["near_activities"]

    (window,) = result["records"][0]["windows"]
    assert window["harness"] == "codex"
    assert window["host"] == "linux-box"
    assert window["entered"] == "before_you"
    assert "board" in window["talk"]
    # 出した別名は、掲示板がその窓として受け取る
    assert f"question_to: {window['alias']}" in window["talk"]
    with contextlib.closing(get_connection()) as conn:
        assert session_roster_service.board_window(conn, window["alias"]) == ("codex", near)
    assert "先に入った窓が続け" in result["note"]


def test_a_near_activity_with_a_window_takes_a_place_from_one_without():
    _make("書き出しA", "completed")
    _make("書き出しB", "completed")
    going = _make("書き出しに少し近い", "in_progress")
    assert going not in [r["id"] for r in _create()["near_activities"]["records"]]

    _window("other", going)
    assert going in [r["id"] for r in _create("書き出しの確認")["near_activities"]["records"]]


def test_windows_on_the_same_machine_talk_by_name(monkeypatch, tmp_path):
    near, mine = _make("書き出しを直す", "in_progress"), _make("書き出しの不具合")
    _window("other", near, **_cli(tmp_path, "workspace-a2", "cli-other"))
    _window("me", mine, minutes_ago=1)

    (window,) = _enter_as(monkeypatch, "me", mine)["near_activities"]["records"][0]["windows"]

    assert window["name"] == "workspace-a2"
    assert "SendMessage" in window["talk"] and "workspace-a2" in window["talk"]


def test_both_windows_on_one_activity_agree_on_who_came_first(monkeypatch):
    mine = _make("別の話")
    _window("first", mine, minutes_ago=30)
    _window("second", mine, minutes_ago=5)

    seen = {}
    # 先の窓が後から入り直しても、入った順は変わらない
    for me in ("first", "second", "first"):
        (record,) = _enter_as(monkeypatch, me, mine)["near_activities"]["records"]
        assert record["relation"] == "same_activity"
        seen[me] = record["windows"][0]["entered"]

    assert seen == {"first": "after_you", "second": "before_you"}


def test_a_window_whose_process_is_gone_is_not_shown():
    near = _make("書き出しを直す", "in_progress")
    _window("gone", near, cli_pid=2**22 + 1, cli_session_id="cli-gone")

    assert "windows" not in _create()["near_activities"]["records"][0]


@pytest.mark.parametrize("reason", ["unregister", "ttl"])
def test_a_window_ended_in_the_ledger_but_still_running_is_shown_and_repaired(monkeypatch, tmp_path, reason):
    near = _make("書き出しを直す", "in_progress")
    _window("other", near, **_cli(tmp_path, "workspace-a2", "cli-other"))
    _sql("UPDATE sessions SET ended_at = datetime('now', '-2 days'), ended_reason = ?, "
         "last_tool_call_at = datetime('now', '-3 days') WHERE session_id = 'other'", (reason,))

    (window,) = _create()["near_activities"]["records"][0]["windows"]

    assert (window["name"], window["idle"]) == ("workspace-a2", "10分前")
    (row,) = _sql("SELECT ended_at, ended_reason FROM sessions WHERE session_id = 'other'")
    assert tuple(row) == (None, None)


def test_a_reused_process_number_does_not_bring_a_window_back(monkeypatch, tmp_path):
    near = _make("書き出しを直す", "in_progress")
    columns = _cli(tmp_path, "workspace-a2", "cli-new")
    _window("other", near, **{**columns, "cli_session_id": "cli-old"})
    session_ledger_service.mark_ended("other", "unregister")

    assert "windows" not in _create()["near_activities"]["records"][0]
    assert _sql("SELECT ended_reason FROM sessions WHERE session_id = 'other'")[0][0] == "unregister"


def test_a_window_that_moved_on_is_not_brought_back_to_its_former_activity(monkeypatch, tmp_path):
    near, elsewhere = _make("書き出しを直す", "in_progress"), _make("別の話")
    columns = _cli(tmp_path, "workspace-a2", "cli-other")
    _window("old", near, minutes_ago=60, **columns)
    session_ledger_service.mark_ended("old", "unregister")
    _window("new", elsewhere, minutes_ago=5, **columns)
    session_ledger_service.mark_ended("new", "unregister")

    assert "windows" not in _create()["near_activities"]["records"][0]


def test_a_reconnected_window_takes_over_its_activity_and_the_time_it_entered(monkeypatch, tmp_path):
    near = _make("書き出しを直す", "in_progress")
    columns = _cli(tmp_path, "workspace-a2", "cli-other")
    _window("old", near, minutes_ago=30, **columns)
    session_ledger_service.mark_ended("old", "unregister")
    session_ledger_service.touch_tool_calls([("new", "bridge")])
    _sql("UPDATE sessions SET harness = 'claude_code', host = ?, cli_pid = ?, cli_session_id = ? WHERE session_id = 'new'",
         (HOST, columns["cli_pid"], columns["cli_session_id"]))

    (window,) = _create()["near_activities"]["records"][0]["windows"]

    assert window["name"] == "workspace-a2"
    rows = dict(_sql("SELECT session_id, activity_entered_at FROM sessions"))
    assert rows["new"] == rows["old"]
    # 入り直しても、つなぎ直す前に入った時刻のまま
    session_ledger_service.record_checkin("new", near)
    assert dict(_sql("SELECT session_id, activity_entered_at FROM sessions"))["new"] == rows["old"]


# --- 説明の後の決定・直しの作業 ---


def test_decisions_added_after_the_description_are_counted_until_it_is_rewritten():
    topic = add_topic(title="形式", description="d", tags=["domain:test"])["topic_id"]
    mine = _make("別の話", related=[{"type": "topic", "ids": [topic]}])
    for text in ("前の決定", *(f"後の決定{i}" for i in range(4))):
        add_decision(topic_id=topic, decision=text, reason="r")
    _sql("UPDATE activities SET created_at = datetime('now', '-1 hour') WHERE id = ?", (mine,))
    _sql("UPDATE decisions SET created_at = datetime('now', '-2 hours') WHERE decision = '前の決定'")

    found = _call("check_in", {"activity_id": mine})["control"]["decisions_after_description"]
    assert found["count"] == 4
    assert [d["title"] for d in found["latest"]] == ["後の決定3", "後の決定2", "後の決定1"]

    # 状態や題の変更では数え直さない
    update_activity(mine, title="別の話の続き")
    assert _call("check_in", {"activity_id": mine})["control"]["decisions_after_description"]["count"] == 4

    update_activity(mine, description="決定を入れて書き直した")
    assert "decisions_after_description" not in _call("check_in", {"activity_id": mine})["control"]


def test_a_decision_without_a_title_shows_only_the_head_of_its_text():
    topic = add_topic(title="形式", description="d", tags=["domain:test"])["topic_id"]
    mine = _make("別の話", related=[{"type": "topic", "ids": [topic]}])
    decision = add_decision(topic_id=topic, decision="長" * 3000, reason="r")
    _sql("UPDATE decisions SET title = NULL WHERE id = ?", (decision["decision_id"],))
    _sql("UPDATE activities SET created_at = datetime('now', '-1 hour') WHERE id = ?", (mine,))

    (latest,) = _call("check_in", {"activity_id": mine})["control"]["decisions_after_description"]["latest"]
    assert latest["title"] == "長" * 80


@pytest.mark.parametrize(
    ("title", "tags", "asked"),
    [
        ("一覧が空になる", ["domain:test", "intent:debug"], True),
        ("[作業] 一覧の不具合を直す", ["domain:test", "intent:implement"], True),
        ("[作業] 一覧に件数を足す", ["domain:test", "intent:implement"], False),
        ("不具合の扱いを話す", TAGS, False),
    ],
)
def test_a_fix_is_asked_to_confirm_the_problem_still_happens(title, tags, asked):
    topic = add_topic(title="話題", description="d", tags=["domain:test"])["topic_id"]
    decision = add_decision(topic_id=topic, decision="直す", reason="r")
    mine = _make(title, tags=tags, related=[{"type": "decision", "ids": [decision["decision_id"]]}])

    control = _call("check_in", {"activity_id": mine})["control"]

    assert ("confirm_still_happens" in control) is asked
