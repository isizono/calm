"""起動役を通らない窓が作業を開いた応答の節（control.remote_window）と、申し出の数え分けのテスト。

実際の道具の呼び出しで見る。埋め込みは、語があるかどうかだけのベクトルで代える。
"""
import asyncio
import contextlib
import threading

import pytest
from fastmcp import Client

import src.services.embedding_service as emb
from src.db import get_connection
from src.infra import session_identity
from src.main import mcp
from src.services import feedback_service, remote_window_service
from src.services.activity_service import add_activity

pytestmark = pytest.mark.usefixtures("lessons_without_examples")

TAGS = ["domain:test", "intent:discuss"]
WORDS = ("リリース", "移行", "画像")
# fixtureが差し替える前の本物
_REAL_ENCODE_BATCH = emb._encode_batch
_REAL_START_IN_BACKGROUND = emb.start_in_background


@pytest.fixture(autouse=True)
def _db(temp_db, monkeypatch):
    def encode(texts, prefix, timeout=None):
        return [[1.0 if w in t else 0.0 for w in WORDS] + [0.1] + [0.0] * (384 - len(WORDS) - 1) for t in texts]

    monkeypatch.setattr(emb, "_encode_batch", encode)
    monkeypatch.setattr(emb, "_server_initialized", True)
    monkeypatch.setattr(emb, "_is_server_running", lambda: True)
    _connect(monkeypatch, {"mcp-session-id": "connection-1"})


def _connect(monkeypatch, headers: dict[str, str]) -> None:
    monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)
    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers", lambda **_: headers)


@pytest.fixture
def launcher(monkeypatch):
    def connect():
        _connect(monkeypatch, {session_identity.BRIDGE_SESSION_HEADER: "bridge-1"})

    return connect


def _call(tool: str, **arguments) -> dict:
    async def run():
        async with Client(mcp) as client:
            return (await client.call_tool(tool, arguments, raise_on_error=False)).structured_content

    return asyncio.run(run())


def _run(sql: str, *params) -> list:
    with contextlib.closing(get_connection()) as conn:
        rows = conn.execute(sql, params).fetchall()
        conn.commit()
        return rows


def _lesson(name: str, body: str, **extra) -> None:
    result = feedback_service.write_feedback_entry(
        name=name, action="create", body=body, strength="notify", timing="utterance", condition={}, **extra
    )
    assert result["ok"], result


def _lessons() -> None:
    _lesson("tag-first", "リリースの前にタグを確かめる", ref="docs/release.md")
    _lesson("backup-first", "移行の前に控えを取る")
    _lesson("shrink-image", "画像は縮めてから送る")


def _activity(title: str = "リリースと移行の段取り") -> int:
    return add_activity(title=title, description="説明", tags=TAGS, check_in=False)["activity_id"]


def _window(activity_id: int) -> dict:
    return _call("check_in", activity_id=activity_id)["control"][remote_window_service.KEY]


def _names(window: dict) -> set[str]:
    return {item["name"] for item in window.get("lessons", {}).get("items", [])}


# ---- 作業を開いた応答 ----


def test_window_without_launcher_gets_the_two_nearest_lessons_first_in_control():
    _lessons()
    result = _call("check_in", activity_id=_activity())

    assert next(iter(result["control"])) == remote_window_service.KEY
    items = result["control"][remote_window_service.KEY]["lessons"]["items"]
    assert {i["name"]: i for i in items} == {
        "tag-first": {"name": "tag-first", "body": "リリースの前にタグを確かめる", "ref": "docs/release.md"},
        "backup-first": {"name": "backup-first", "body": "移行の前に控えを取る"},
    }


def test_opening_by_creating_the_activity_carries_the_section_too():
    _lessons()
    result = _call("add_activity", title="画像を直す", description="説明", tags=TAGS)
    window = result["check_in_result"]["control"][remote_window_service.KEY]
    assert "shrink-image" in _names(window)
    assert f'"activity_id": {result["activity_id"]}' in window["when_told_again"]


def test_window_with_launcher_gets_no_section(launcher):
    _lessons()
    launcher()
    assert remote_window_service.KEY not in _call("check_in", activity_id=_activity())["control"]
    assert _run("SELECT SUM(attached_count) FROM feedback_entries")[0][0] == 0


@pytest.mark.parametrize("break_it", ["no_embedding", "raises", "switched_off", "no_lessons", "too_long"])
def test_the_way_to_report_is_given_even_when_lessons_cannot_be(monkeypatch, break_it):
    if break_it != "no_lessons":
        _lessons()
    activity = _activity()
    if break_it == "no_embedding":
        monkeypatch.setattr(emb, "_encode_batch", lambda *_a, **_k: None)
    elif break_it == "raises":
        _run("DROP TABLE feedback_vec")
    elif break_it == "switched_off":
        _run("UPDATE feedback_switch SET mode = 'off'")
    elif break_it == "too_long":
        monkeypatch.setattr(remote_window_service, "CHECKIN_HARD_MAX_CHARS", 10)

    assert set(_window(activity)) == {"when_told_again"}
    assert _run("SELECT COALESCE(SUM(attached_count), 0) FROM feedback_entries")[0][0] == 0


def test_opening_does_not_wait_for_a_stopped_embedding_server(monkeypatch):
    _lessons()
    activity = _activity()
    started = []
    monkeypatch.setattr(emb, "_is_server_running", lambda: False)
    monkeypatch.setattr(emb, "_ensure_server_running", lambda: pytest.fail("起動を待った"))
    monkeypatch.setattr(emb, "start_in_background", lambda: started.append(1))
    assert set(_window(activity)) == {"when_told_again"}
    assert started == [1]


def test_a_server_that_died_after_the_first_connection_is_started_again(monkeypatch):
    seen = threading.Event()
    monkeypatch.setattr(emb, "_ensure_initialized", lambda: seen.set() or emb._server_initialized)
    _REAL_START_IN_BACKGROUND()
    assert seen.wait(5)
    assert (emb._server_initialized, emb._backfill_rearm) == (False, True)


def test_giving_up_on_a_busy_embedding_server_does_not_mark_it_stopped(monkeypatch):
    waited = []
    monkeypatch.setattr(emb, "_encode_batch", _REAL_ENCODE_BATCH)

    class Busy:
        def open(self, _req, timeout):
            waited.append(timeout)
            raise TimeoutError

    monkeypatch.setattr(emb, "_NO_PROXY_OPENER", Busy())
    monkeypatch.setattr(emb, "_is_server_running", lambda: True)
    monkeypatch.setattr(emb, "_server_initialized", True)
    monkeypatch.setattr(emb, "_backfill_rearm", False)
    assert emb.encode_query_without_waiting("文") is None
    assert waited == [emb._NO_WAIT_TIMEOUT_SEC]
    assert (emb._server_initialized, emb._backfill_rearm) == (True, False)


@pytest.mark.parametrize("flavor", ["raw", "internal", "readable"])
def test_section_is_given_in_every_flavor(flavor):
    activity = _activity()
    window = _call("check_in", activity_id=activity, flavor=flavor)["control"][remote_window_service.KEY]
    assert f'"activity_id": {activity}' in window["when_told_again"]


# ---- 教訓の索引 ----


def _update(name: str, action: str, **changes) -> None:
    entry = feedback_service.get_feedback_entries(name=name, include_deleted=True)["entries"][0]
    result = feedback_service.write_feedback_entry(name=name, action=action, read_mark=entry["read_mark"], **changes)
    assert result["ok"], result


def test_index_follows_rewriting_deleting_and_restoring_a_lesson():
    _lessons()
    activity = _activity("画像")
    query = "SELECT rowid FROM feedback_vec"

    _update("backup-first", "update", body="画像の控えを取る")
    assert _names(_window(activity)) == {"backup-first", "shrink-image"}
    _update("backup-first", "delete")
    assert len(_run(query)) == 2
    assert "backup-first" not in _names(_window(activity))
    _update("backup-first", "create", body="画像の控えを取る", strength="notify", timing="utterance", condition={})
    assert _names(_window(activity)) == {"backup-first", "shrink-image"}


def test_lessons_written_while_embedding_was_down_are_filled_later(monkeypatch):
    with monkeypatch.context() as down:
        down.setattr(emb, "encode_document", lambda _text: None)
        _lessons()
    _update("shrink-image", "delete")
    assert _run("SELECT rowid FROM feedback_vec") == []

    assert emb.backfill_feedback_embeddings() == 2
    assert emb.backfill_feedback_embeddings() == 0
    assert _names(_window(_activity())) == {"tag-first", "backup-first"}


# ---- 申し出の数え分け ----


def _report(summary: str, activity_id: int, **context) -> dict:
    """節に載せた形のまま申し出る。"""
    return _call(
        "report_signal", kind="precedent_miss", summary=f"二度聞き: {summary}", detail="カンマ",
        context={"route": "A", "activity_id": activity_id, **context},
    )


def _counts(kind: str = "precedent_miss") -> dict:
    counts = _call("get_signals", include_stats=True)["stats"]["breaches"]["by_kind"][kind]
    return counts["local"], counts["remote_at_least"]


def test_report_in_the_given_form_reaches_the_next_window_and_is_counted_apart(launcher):
    activity = _activity()
    assert "error" not in _report("書き出しの区切り文字", activity)
    launcher()
    assert "error" not in _report("締め日の時刻帯", activity, without_launcher=True)

    assert _counts() == (1, 1)
    summaries = {i["summary"] for i in _call("check_in", activity_id=activity)["control"]["repeat_questions"]["items"]}
    assert "二度聞き: 書き出しの区切り文字" in summaries


@pytest.mark.parametrize("remote_first", [True, False])
def test_a_miss_reported_from_both_sides_counts_as_local(monkeypatch, launcher, remote_first):
    activity = _activity()
    sides = [lambda: _connect(monkeypatch, {"mcp-session-id": "connection-1"}), launcher]
    for connect in sides if remote_first else reversed(sides):
        connect()
        assert "error" not in _report("書き出しの区切り文字", activity)
    assert _counts() == (1, 0)


def test_rewriting_the_cause_from_a_local_window_keeps_it_remote(launcher):
    activity = _activity()
    signal = _report("書き出しの区切り文字", activity)["id"]
    launcher()
    _report("書き出しの区切り文字", activity, signal_id=signal)
    assert _counts() == (0, 1)


def test_silent_decision_is_counted_apart_too():
    _call("report_signal", kind="custom:silent_decision", summary="黙って決めた: 締め日")
    assert _counts("custom:silent_decision") == (0, 1)


@pytest.mark.parametrize("remote_first", [True, False])
def test_a_silent_decision_reported_from_both_sides_counts_as_local(monkeypatch, launcher, remote_first):
    sides = [lambda: _connect(monkeypatch, {"mcp-session-id": "connection-1"}), launcher]
    for connect in sides if remote_first else reversed(sides):
        connect()
        _call("report_signal", kind="custom:silent_decision", summary="黙って決めた: 締め日")
    assert _counts("custom:silent_decision") == (1, 0)


# ---- 仕組みの状態 ----


def test_attached_lessons_are_counted_apart_from_hook_deliveries(launcher):
    def status() -> dict:
        (entry,) = _call("get_mechanism_status", name="remote-lessons")["mechanisms"]
        return entry

    assert status()["zero_reason"] == "no_occasion"
    _lessons()
    _window(_activity())
    entry = status()
    assert (entry["reaches_this_connection"], entry["delivered"]) == (True, {"recent": None, "total": 2})
    assert _run("SELECT SUM(delivered_count) FROM feedback_entries")[0][0] == 0
    launcher()
    assert status()["reaches_this_connection"] is False
