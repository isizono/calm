"""session_roster_service のユニットテスト（実DB）。

台帳の行は session_ledger_service の書き込み関数（touch_tool_calls・record_checkin）と、
時刻を過去へずらす直接のUPDATEで作る。CLIのセッションファイルやプロセスの生死は
一切用意しない（名簿は台帳の列だけで決まることを確かめるため）。
"""
import contextlib

import pytest

from src.db import get_connection
from src.services import goal_service, session_ledger_service, session_roster_service
from src.services.activity_service import add_activity
from src.services.topic_service import add_topic


@pytest.fixture(autouse=True)
def _no_embedding(disable_embedding):
    """embedding呼び出しを無効化する"""


def _topic(title: str, related: list[int] | None = None) -> int:
    rel = [{"type": "topic", "ids": related}] if related else None
    return add_topic(title=title, description="d", tags=["domain:test"], related=rel)["topic_id"]


def _activity(title: str, topic_id: int) -> int:
    return add_activity(
        title=title, description="d", tags=["domain:test"],
        related=[{"type": "topic", "ids": [topic_id]}], check_in=False,
    )["activity_id"]


def _session(
    session_id: str,
    activity_id: int | None,
    *,
    kind: str = "bridge",
    harness: str | None = None,
    host: str | None = None,
    moved_seconds_ago: int = 0,
) -> None:
    session_ledger_service.touch_tool_calls([(session_id, kind)])
    if activity_id is not None:
        session_ledger_service.record_checkin(session_id, activity_id)
    with contextlib.closing(get_connection()) as conn:
        conn.execute(
            "UPDATE sessions SET harness = ?, host = ?, last_tool_call_at = datetime('now', ?), "
            "last_checkin_at = CASE WHEN last_checkin_at IS NULL THEN NULL ELSE datetime('now', ?) END "
            "WHERE session_id = ?",
            (harness, host, f"-{moved_seconds_ago} seconds", f"-{moved_seconds_ago} seconds", session_id),
        )
        conn.commit()


def _sql(sql: str, params: tuple = ()) -> None:
    with contextlib.closing(get_connection()) as conn:
        conn.execute(sql, params)
        conn.commit()


def _nearby(activity_id: int, self_id: str | None = "me") -> list[dict]:
    with contextlib.closing(get_connection()) as conn:
        return session_roster_service.nearby_sessions(conn, activity_id, self_id)


def _bind_children(parent: int, children: list[int]) -> None:
    result = goal_service.set_goal(parent, {"new": {
        "handle": f"orch-{parent}", "statement": "子が済む",
        "conditions": [
            {"statement": f"子{c}", "actor": "claude", "bound": {"type": "activity", "id": c}} for c in children
        ],
    }})
    assert "error" not in result, result


class TestNearbySessions:
    def test_orders_same_activity_then_near_topic_then_recency(self, temp_db):
        home = _topic("home")
        neighbor = _topic("neighbor", related=[home])
        far = _topic("far")
        mine = _activity("my work", home)
        same_topic = _activity("same topic work", home)
        neighbor_work = _activity("neighbor work", neighbor)
        far_work = _activity("far work", far)

        _session("far-recent", far_work, moved_seconds_ago=10)
        _session("neighbor-old", neighbor_work, moved_seconds_ago=1500)
        _session("topic-new", same_topic, moved_seconds_ago=60)
        _session("same-old", mine, moved_seconds_ago=1200, harness="codex", host="linux-box")
        _session("me", mine)

        result = _nearby(mine)

        assert [e["activity_title"] for e in result] == [
            "my work", "same topic work", "neighbor work", "far work",
        ]
        assert [e.get("relation") for e in result] == ["same_activity", "near_topic", "near_topic", None]
        assert result[0] == {
            "harness": "codex", "host": "linux-box", "activity_title": "my work",
            "idle_min": 20, "alias": "my work@codex", "relation": "same_activity", "activity_id_raw": mine,
        }
        assert result[1]["idle_min"] == 1
        assert all("session_id" not in e for e in result)

    def test_codex_and_remote_rows_need_no_cli_identity(self, temp_db):
        """cli_session_idもheartbeatも無い行（Codex・リモート）も、台帳の列だけで載る。"""
        topic = _topic("t")
        mine = _activity("mine", topic)
        other = _activity("other", topic)
        _session("codex-1", other, harness="codex", host="h1")
        _session("remote-1", other, kind="ephemeral")

        result = _nearby(mine)

        assert sorted(((e["harness"] or ""), (e["host"] or "")) for e in result) == [("", ""), ("codex", "h1")]

    def test_remote_caller_does_not_see_its_own_old_reconnect_row(self, temp_db):
        """リモートのつなぎ直しで残った自分の古い行は、近くのセッションに出さない。"""
        topic = _topic("t")
        mine = _activity("mine", topic)
        _session("old-conn", mine, kind="ephemeral", harness="claude_code", host="mac", moved_seconds_ago=300)
        _session("other-machine", mine, kind="ephemeral", harness="claude_code", host="linux", moved_seconds_ago=60)
        _session("me", mine, kind="ephemeral", harness="claude_code", host="mac")

        result = _nearby(mine)

        assert [(e["host"], e["idle_min"]) for e in result] == [("linux", 1)]

    def test_excludes_self_ended_and_idle_sessions(self, temp_db):
        topic = _topic("t")
        mine = _activity("mine", topic)
        _session("me", mine)
        _session("ended", mine)
        session_ledger_service.mark_ended("ended", "unregister")
        _session("idle", mine, moved_seconds_ago=3700)
        _session("alive", mine, moved_seconds_ago=3500)

        result = _nearby(mine)

        assert [e["idle_min"] for e in result] == [58]

    def test_heartbeat_keeps_session_alive_but_is_not_movement(self, temp_db, monkeypatch):
        """心拍だけ届いている行は生きているが、最後に動いた時刻はツール呼び出しとcheck_inで決める。"""
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: None)
        topic = _topic("t")
        mine = _activity("mine", topic)
        session_ledger_service.register("launcher", id_kind="bridge", harness="claude_code",
                                        host="mac", mode="interactive")
        session_ledger_service.record_checkin("launcher", mine)
        _sql("UPDATE sessions SET last_checkin_at = datetime('now', '-7200 seconds') WHERE session_id = 'launcher'")

        result = _nearby(mine)

        assert [(e["harness"], e["idle_min"]) for e in result] == [("claude_code", 120)]

    def test_excludes_orch_parent_and_siblings_and_own_children(self, temp_db):
        topic = _topic("t")
        orch = _activity("[統合] orch", topic)
        mine = _activity("child A", topic)
        sibling = _activity("child B", topic)
        grandchild = _activity("my child", topic)
        unrelated = _activity("unrelated", topic)
        _bind_children(orch, [mine, sibling])
        _bind_children(mine, [grandchild])
        for sid, aid in (("orch", orch), ("sib", sibling), ("kid", grandchild), ("free", unrelated)):
            _session(sid, aid)

        assert [e["activity_title"] for e in _nearby(mine)] == ["unrelated"]
        # orchから見ると自分の子（child A・child B）は出さず、孫と無関係の作業は出す
        assert sorted(e["activity_title"] for e in _nearby(orch, self_id="orch")) == ["my child", "unrelated"]

    def test_caps_at_five_and_sessions_without_checkin_come_last(self, temp_db):
        topic = _topic("t")
        mine = _activity("mine", topic)
        _session("never-checked-in", None, moved_seconds_ago=0)
        for i in range(5):
            _session(f"s{i}", _activity(f"w{i}", topic), moved_seconds_ago=60 * (i + 1))

        result = _nearby(mine)

        assert len(result) == 5
        assert [e["activity_title"] for e in result] == ["w0", "w1", "w2", "w3", "w4"]


    def test_mark_matches_show_as_reasons_and_lift_the_rank(self, temp_db):
        mine = _activity("mine", _topic("t1"))
        _session("me", mine)
        _session("branch-mate", _activity("x", _topic("t2")), harness="codex", moved_seconds_ago=30)
        _session("stranger", _activity("y", _topic("t3")), harness="codex")
        for sid in ("me", "branch-mate"):
            _sql("INSERT INTO session_marks (session_id, kind, fingerprint, label) "
                 "VALUES (?, 'branch', 'isizono/calm:main', 'main')", (sid,))
            _sql("INSERT INTO session_marks (session_id, kind, fingerprint, label) "
                 "VALUES (?, 'resource', 'res:prod-db', 'prod-db')", (sid,))
        nearby = _nearby(mine)
        assert [e["activity_title"] for e in nearby] == ["x", "y"]
        assert nearby[0]["reasons"] == ["同じ外部リソース（prod-db）", "同じブランチ（main）"]
        assert "reasons" not in nearby[1]


class TestListSessions:
    def test_returns_live_ledger_rows_with_compat_and_new_keys(self, temp_db):
        topic = _topic("t")
        first = _activity("First", topic)
        second = _activity("Second", topic)
        _session("remote", first, kind="ephemeral", moved_seconds_ago=600)
        _session("codex", second, harness="codex", host="box")
        _sql("UPDATE sessions SET cli_session_id = 'cli-9', cli_pid = 99, cwd = '/w' WHERE session_id = 'codex'")
        _session("gone", second)
        session_ledger_service.mark_ended("gone", "unregister")
        aliases = {"cli-9": {"name": "workspace-b1", "alias": "Second", "alias_source": "manual", "cwd": "/x"}}

        with contextlib.closing(get_connection()) as conn:
            rows = session_roster_service.list_sessions(conn, "codex", aliases)

        assert [r["activity_title"] for r in rows] == ["Second", "First"]
        codex, remote = rows
        assert {k: codex[k] for k in (
            "name", "alias", "alias_source", "activity_id", "activity_status", "cwd",
            "cli_session_id", "cli_pid", "is_self", "harness", "host", "id_kind",
        )} == {
            "name": "workspace-b1", "alias": "Second", "alias_source": "manual", "activity_id": second,
            "activity_status": "pending", "cwd": "/w", "cli_session_id": "cli-9", "cli_pid": 99,
            "is_self": True, "harness": "codex", "host": "box", "id_kind": "bridge",
        }
        assert codex["updated_at"].endswith("Z") and codex["last_active_at"].endswith("Z")
        assert {k: remote[k] for k in ("name", "alias", "alias_source", "is_self", "id_kind", "cli_session_id")} == {
            "name": None, "alias": "First@remote", "alias_source": "derived", "is_self": False,
            "id_kind": "ephemeral", "cli_session_id": None,
        }
        assert remote["last_active_at"] < codex["last_active_at"]


def _listed(alias_entries: dict | None = None) -> dict[str, dict]:
    with contextlib.closing(get_connection()) as conn:
        rows = session_roster_service.list_sessions(conn, "me", alias_entries)
    assert [r["last_active_at"] or "" for r in rows] == sorted((r["last_active_at"] or "" for r in rows), reverse=True)
    return {r["harness"]: r for r in rows}


class TestLastActive:
    def test_heartbeat_alone_does_not_make_an_unused_window_look_active(self, temp_db):
        work = _activity("w", _topic("t"))
        _session("unused", work, harness="claude_code", moved_seconds_ago=3 * 86400)
        _session("used", work, harness="codex", moved_seconds_ago=600)
        session_ledger_service.register("never", id_kind="bridge", harness="other", host="h", mode="interactive")
        _sql("UPDATE sessions SET last_heartbeat_at = CURRENT_TIMESTAMP")

        rows = _listed()

        assert list(rows) == ["codex", "claude_code", "other"]
        with contextlib.closing(get_connection()) as conn:
            days_ago = conn.execute("SELECT strftime('%Y-%m-%dT%H:', 'now', '-3 days')").fetchone()[0]
        assert rows["claude_code"]["last_active_at"].startswith(days_ago[:11])
        assert rows["other"]["last_active_at"] is None


class TestWindowAliases:
    def test_window_outside_the_alias_file_gets_an_address_from_its_work(self, temp_db):
        work = _activity("実装する", _topic("t"))
        _session("claude", work, harness="claude_code")
        _session("codex-1", work, harness="codex")
        _session("remote", work, kind="ephemeral")
        _session("idle", None, harness="idle")
        _session("batch", work, harness="batch")
        _sql("UPDATE sessions SET cli_session_id = 'cli-1' WHERE session_id = 'claude'")
        _sql("UPDATE sessions SET mode = 'headless' WHERE session_id = 'batch'")

        rows = _listed({"cli-1": {"name": "ws-a1", "alias": "実装する", "alias_source": "derived"}})

        assert (rows["claude_code"]["name"], rows["claude_code"]["alias"]) == ("ws-a1", "実装する")
        assert (rows["codex"]["name"], rows["codex"]["alias"], rows["codex"]["alias_source"]) == (
            None, "実装する@codex", "derived")
        assert rows[None]["alias"] == "実装する@remote"
        assert rows["idle"]["alias"] is None and rows["batch"]["alias"] is None

    def test_alias_is_the_same_in_check_in_and_leads_back_to_the_window(self, temp_db):
        work = _activity("実装する", _topic("t"))
        _session("codex-1", work, harness="codex", moved_seconds_ago=600)
        _session("codex-2", work, harness="codex")

        assert [e["alias"] for e in _nearby(work)] == ["実装する@codex-2", "実装する@codex"]
        with contextlib.closing(get_connection()) as conn:
            assert session_roster_service.board_window(conn, "実装する@codex") == ("codex-1", work)
            assert session_roster_service.board_window(conn, "実装する@codex-2") == ("codex-2", work)
            assert session_roster_service.board_window(conn, "実装する") is None
        _sql("UPDATE sessions SET ended_at = CURRENT_TIMESTAMP, ended_reason = 'unregister'")
        with contextlib.closing(get_connection()) as conn:
            assert session_roster_service.board_window(conn, "実装する@codex") is None
