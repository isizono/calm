"""check_in応答のenv.alerts / dashboard / notices の付け方（ツール呼び出し経由）。"""
import asyncio

import pytest
from fastmcp import Client

import src.main as main
from src.db import get_connection, init_database
from src.services import backup_service, checkin_notices_service, hint_service
from src.services.activity_service import add_activity
from src.services.checkin_tier_service import (
    TIER_FORM_BUDGET_POLICY,
    collect_and_assemble,
)


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    db_path = str(tmp_path / "t.db")
    monkeypatch.setenv("DISCUSSION_DB_PATH", db_path)
    monkeypatch.delenv("CALM_DB_PATH", raising=False)
    init_database()
    checkin_notices_service._shown_callers.clear()
    monkeypatch.setattr(backup_service, "_last_check_abnormal", False)
    return db_path


@pytest.fixture
def activity_id(temp_db):
    return add_activity(title="[作業] 付け方の確認", description="d", tags=["domain:test"], check_in=False)["activity_id"]


def _as_caller(monkeypatch, bridge_id: str | None) -> None:
    monkeypatch.setattr(checkin_notices_service.session_identity, "get_bridge_session_id", lambda: bridge_id)


def _call(tool: str, args: dict) -> dict:
    async def _run():
        async with Client(main.mcp) as client:
            return (await client.call_tool(tool, args)).data

    return asyncio.run(_run())


def test_dashboard_and_notices_appear_only_on_first_check_in_of_a_caller(activity_id, monkeypatch):
    from src.services.signal_service import record_signal

    record_signal("machine_error", "boom", source="tool:test")
    _as_caller(monkeypatch, "bridge-a")

    first = _call("check_in", {"activity_id": activity_id})["env"]
    second = _call("check_in", {"activity_id": activity_id})["env"]

    assert "[作業] 付け方の確認" in first["dashboard"]
    assert "未トリアージのシグナル: 1件" in first["notices"]
    assert "dashboard" not in second and "notices" not in second

    _as_caller(monkeypatch, "bridge-b")
    assert "dashboard" in _call("check_in", {"activity_id": activity_id})["env"]


def test_unidentified_caller_gets_them_every_time(activity_id, monkeypatch):
    _as_caller(monkeypatch, None)

    for _ in range(2):
        assert "dashboard" in _call("check_in", {"activity_id": activity_id})["env"]


def test_subagent_gets_neither_and_does_not_consume_the_parents_turn(activity_id, monkeypatch):
    _as_caller(monkeypatch, "bridge-a")

    from_agent = _call("check_in", {"activity_id": activity_id, "_calm_agent_id": "agent-1"})["env"]
    from_parent = _call("check_in", {"activity_id": activity_id})["env"]

    assert "dashboard" not in from_agent and "notices" not in from_agent
    assert "dashboard" in from_parent


def test_add_activity_check_in_result_carries_them(temp_db, monkeypatch):
    _as_caller(monkeypatch, "bridge-a")

    result = _call("add_activity", {"title": "[作業] 起票と同時", "description": "d", "tags": ["domain:test", "intent:implement"]
                   , "related": [{"type": "decision", "ids": [_seed_decision()]}]})

    assert "[作業] 起票と同時" in result["check_in_result"]["env"]["dashboard"]


def _seed_decision() -> int:
    conn = get_connection()
    try:
        decision_id = conn.execute("INSERT INTO decisions (decision, reason) VALUES ('d', 'r')").lastrowid
        conn.commit()
        return decision_id
    finally:
        conn.close()


def test_self_session_heartbeat_is_not_listed_as_other_session(activity_id, monkeypatch):
    mine = add_activity(title="[作業] 自分が先に進めていた", description="d", tags=["domain:test"], check_in=False)[
        "activity_id"
    ]
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE activities SET status='in_progress', last_heartbeat_at=datetime('now'), "
            "last_heartbeat_session_id='cli-me' WHERE id = ?",
            (mine,),
        )
        conn.commit()
    finally:
        conn.close()
    _as_caller(monkeypatch, "bridge-a")
    monkeypatch.setattr(
        checkin_notices_service.session_identity, "resolve_cli_session", lambda b: {"cli_session_id": "cli-me"}
    )
    monkeypatch.setattr(
        checkin_notices_service.dashboard_service.session_registry_service,
        "is_session_alive",
        lambda s: s == "cli-me",
    )

    dashboard = _call("check_in", {"activity_id": activity_id})["env"]["dashboard"]

    assert "## 作業中（別セッション）" not in dashboard
    assert "[作業] 自分が先に進めていた" in dashboard


def test_check_in_on_a_long_idle_activity_does_not_close_it(temp_db, monkeypatch):
    idle = add_activity(
        title="止まっていた相談", description="d", tags=["domain:chat", "intent:discuss"], check_in=False
    )["activity_id"]
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE activities SET status='in_progress', updated_at=datetime('now', '-60 days'), "
            "created_at=datetime('now', '-60 days') WHERE id = ?",
            (idle,),
        )
        conn.commit()
    finally:
        conn.close()
    _as_caller(monkeypatch, None)

    env = _call("check_in", {"activity_id": idle})["env"]

    assert "自動で閉じた" not in env.get("notices", "")
    conn = get_connection()
    try:
        assert conn.execute("SELECT status FROM activities WHERE id = ?", (idle,)).fetchone()["status"] == "in_progress"
    finally:
        conn.close()


def test_extras_are_added_outside_the_response_budget(activity_id, monkeypatch):
    """全体予算を使い切る応答でも、追加キー以外の形は予算適用だけの応答と変わらない。"""
    from src.services import response_budget

    _as_caller(monkeypatch, "bridge-a")
    conn = get_connection()
    try:
        conn.execute("UPDATE activities SET description = ? WHERE id = ?", ("あ" * 12_000, activity_id))
        conn.commit()
    finally:
        conn.close()
    plain = response_budget.apply_budget(collect_and_assemble(activity_id), TIER_FORM_BUDGET_POLICY)

    finalized = main._finalize_checkin_result(collect_and_assemble(activity_id), "raw")

    for key in ("alerts", "dashboard", "notices"):
        finalized["env"].pop(key, None)
    for response in (plain, finalized):
        response["env"].pop("flow_guide", None)
        response["env"].pop("tag_notes", None)
    assert finalized == plain


def test_anomaly_alert_is_attached_on_every_check_in(activity_id, temp_db, monkeypatch):
    conn = get_connection()
    try:
        conn.executemany(
            "INSERT INTO discussion_topics (title, description) VALUES (?, 'd')", [(f"t{i}",) for i in range(120)]
        )
        conn.commit()
        backup_service.take_snapshot(temp_db)
        conn.execute("DELETE FROM discussion_topics")
        conn.commit()
    finally:
        conn.close()
    _as_caller(monkeypatch, "bridge-a")

    for _ in range(2):
        assert "DBデータ異常減少" in _call("check_in", {"activity_id": activity_id})["env"]["alerts"]


def _count_health_checks(monkeypatch) -> list[int]:
    calls: list[int] = []
    real = backup_service.health_check

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(backup_service, "health_check", counting)
    return calls


def test_health_check_runs_on_first_check_in_and_when_a_snapshot_is_due(activity_id, monkeypatch):
    _as_caller(monkeypatch, "bridge-a")
    monkeypatch.setattr(backup_service, "should_take_snapshot", lambda *a, **k: False)
    calls = _count_health_checks(monkeypatch)

    _call("check_in", {"activity_id": activity_id})
    _call("check_in", {"activity_id": activity_id})
    assert len(calls) == 1

    monkeypatch.setattr(backup_service, "should_take_snapshot", lambda *a, **k: True)
    _call("check_in", {"activity_id": activity_id})
    assert len(calls) == 2


def test_unidentified_caller_is_not_health_checked_on_every_check_in(activity_id, monkeypatch):
    _as_caller(monkeypatch, None)
    monkeypatch.setattr(backup_service, "should_take_snapshot", lambda *a, **k: False)
    calls = _count_health_checks(monkeypatch)

    _call("check_in", {"activity_id": activity_id})
    _call("check_in", {"activity_id": activity_id})

    assert calls == []


def test_health_check_keeps_running_while_the_last_result_was_abnormal(activity_id, monkeypatch):
    _as_caller(monkeypatch, "bridge-a")
    monkeypatch.setattr(backup_service, "should_take_snapshot", lambda *a, **k: False)
    _call("check_in", {"activity_id": activity_id})
    monkeypatch.setattr(backup_service, "_last_check_abnormal", True)
    calls = _count_health_checks(monkeypatch)

    _call("check_in", {"activity_id": activity_id})
    _call("check_in", {"activity_id": activity_id})

    # 1回目で正常と分かるので、2回目は調べない
    assert len(calls) == 1


def test_check_in_takes_snapshot(activity_id, temp_db, monkeypatch):
    from pathlib import Path

    _call("check_in", {"activity_id": activity_id})

    assert list((Path(temp_db).parent / "snapshots").glob("discussion_*.db"))


def test_check_in_survives_failures_of_every_extra(activity_id, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(backup_service, "check_health_and_snapshot", boom)
    monkeypatch.setattr(checkin_notices_service, "_build_overview", boom)

    result = _call("check_in", {"activity_id": activity_id})

    assert result["anchor"]["activity"]["title"] == "[作業] 付け方の確認"
    assert not {"alerts", "dashboard", "notices"} & set(result["env"])


def test_one_failing_section_leaves_the_others(activity_id, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(checkin_notices_service.dashboard_service, "get_active_domains_with_conn", boom)
    from src.services.signal_service import record_signal

    record_signal("machine_error", "other", source="tool:test")
    _as_caller(monkeypatch, "bridge-a")

    env = _call("check_in", {"activity_id": activity_id})["env"]

    assert "dashboard" not in env
    assert "未トリアージのシグナル" in env["notices"]


def _first_dashboard(env: dict) -> bool:
    return "dashboard" in env


def test_failed_build_does_not_mark_the_caller_as_shown(activity_id, monkeypatch):
    """組み立てが例外で落ちたセッションにも、次のcheck_inで一覧が出る。"""
    _as_caller(monkeypatch, "bridge-a")
    real = checkin_notices_service.get_connection
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db busy")
        return real()

    monkeypatch.setattr(checkin_notices_service, "get_connection", flaky)

    first = _call("check_in", {"activity_id": activity_id})["env"]
    second = _call("check_in", {"activity_id": activity_id})["env"]
    third = _call("check_in", {"activity_id": activity_id})["env"]

    assert not _first_dashboard(first)
    assert _first_dashboard(second)
    assert not _first_dashboard(third)


def test_all_sections_failing_leaves_the_caller_unmarked(activity_id, monkeypatch):
    """dashboardもnoticesも節の失敗で空になったときは、出し済みにしない。"""
    _as_caller(monkeypatch, "bridge-a")

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    with monkeypatch.context() as broken:
        broken.setattr(checkin_notices_service.dashboard_service, "get_active_domains_with_conn", boom)
        broken.setattr(
            checkin_notices_service,
            "_NOTICE_SECTIONS",
            [checkin_notices_service.Section("boom", boom, 100, priority=0)],
        )
        env = _call("check_in", {"activity_id": activity_id})["env"]
    assert "dashboard" not in env and "notices" not in env

    assert _first_dashboard(_call("check_in", {"activity_id": activity_id})["env"])


def test_partial_section_failure_that_still_delivers_marks_the_caller(activity_id, monkeypatch):
    """一部の節が失敗しても何か出せたなら出し済みにする（失敗が続く節で毎回出直さない）。"""
    _as_caller(monkeypatch, "bridge-a")

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(
        checkin_notices_service,
        "_NOTICE_SECTIONS",
        [checkin_notices_service.Section("boom", boom, 100, priority=0)],
    )

    assert _first_dashboard(_call("check_in", {"activity_id": activity_id})["env"])
    assert not _first_dashboard(_call("check_in", {"activity_id": activity_id})["env"])


def test_new_cli_session_on_same_bridge_gets_the_dashboard_again(activity_id, monkeypatch):
    """同じブリッジで/clearやresumeをしてCLIのセッションが替わったら、再び出る。"""
    _as_caller(monkeypatch, "bridge-a")
    cli = {"id": "cli-1"}
    monkeypatch.setattr(
        checkin_notices_service.session_identity,
        "resolve_cli_session",
        lambda bridge: {"cli_session_id": cli["id"]},
    )

    assert _first_dashboard(_call("check_in", {"activity_id": activity_id})["env"])
    assert not _first_dashboard(_call("check_in", {"activity_id": activity_id})["env"])
    cli["id"] = "cli-2"
    assert _first_dashboard(_call("check_in", {"activity_id": activity_id})["env"])
    assert not _first_dashboard(_call("check_in", {"activity_id": activity_id})["env"])


def test_resume_with_a_new_bridge_gets_the_dashboard_again(activity_id, monkeypatch):
    """resumeはCLIのセッションが同じままブリッジだけが替わる。"""
    monkeypatch.setattr(
        checkin_notices_service.session_identity, "resolve_cli_session", lambda bridge: {"cli_session_id": "cli-1"}
    )
    _as_caller(monkeypatch, "bridge-a")
    assert _first_dashboard(_call("check_in", {"activity_id": activity_id})["env"])
    _as_caller(monkeypatch, "bridge-b")
    assert _first_dashboard(_call("check_in", {"activity_id": activity_id})["env"])


@pytest.mark.parametrize("tool", ["check_in", "add_activity"])
def test_failed_check_in_keeps_the_autoclose_notice_for_the_next_one(activity_id, monkeypatch, tool):
    idle = add_activity(
        title="止まっていた相談", description="d", tags=["domain:chat", "intent:discuss"], check_in=False
    )["activity_id"]
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE activities SET status='in_progress', updated_at=datetime('now', '-60 days'), "
            "created_at=datetime('now', '-60 days') WHERE id = ?",
            (idle,),
        )
        conn.commit()
    finally:
        conn.close()
    _as_caller(monkeypatch, "bridge-a")
    args = (
        {"activity_id": activity_id}
        if tool == "check_in"
        else {"title": "新しい作業", "description": "d", "tags": ["domain:test", "intent:investigate"]}
    )

    def unwrap(response):
        return response if tool == "check_in" else response["check_in_result"]

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    with monkeypatch.context() as m:
        m.setattr(hint_service, "apply_hint_cooldowns_with_conn", boom)
        failed = unwrap(_call(tool, args))

    assert "error" in failed
    assert "env" not in failed
    env = unwrap(_call(tool, args))["env"]
    assert "自動で閉じた" in env["notices"]
    assert _first_dashboard(env)


def test_unresolvable_cli_session_falls_back_to_the_bridge_once(activity_id, monkeypatch):
    _as_caller(monkeypatch, "bridge-a")
    monkeypatch.setattr(checkin_notices_service.session_identity, "resolve_cli_session", lambda bridge: None)

    assert _first_dashboard(_call("check_in", {"activity_id": activity_id})["env"])
    assert not _first_dashboard(_call("check_in", {"activity_id": activity_id})["env"])


def _over_http(monkeypatch, headers: dict[str, str]) -> None:
    """ツール呼び出しがHTTPで届いた状態（ヘッダは外部境界なので差し替える）。"""
    from src.infra import session_identity

    monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)

    def fake_get_http_headers(include_all=False, include=None):
        hidden = set() if include_all else {"mcp-session-id"} - {h.lower() for h in include or ()}
        return {k: v for k, v in headers.items() if k not in hidden}

    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers", fake_get_http_headers)


def test_remote_session_checking_in_first_shows_up_as_nearby_for_launcher_session(activity_id, monkeypatch):
    """Mcp-Session-Idだけのリモート接続が最初にcheck_inしても台帳に載り、同じ作業へ
    check_inしたlauncherのセッションの「近くにいるセッション」に出る。自分自身は出ない。"""
    from src.infra import session_identity
    from src.middleware import session_touch_middleware

    recorder = session_touch_middleware.ToolCallTouchRecorder(background=False)
    monkeypatch.setattr(session_touch_middleware, "_recorder", recorder)

    _over_http(monkeypatch, {"mcp-session-id": "remote-conn-1"})
    remote_env = _call("check_in", {"activity_id": activity_id})["env"]
    assert "nearby_sessions" not in remote_env

    _over_http(monkeypatch, {session_identity.BRIDGE_SESSION_HEADER: "bridge-local"})
    _as_caller(monkeypatch, "bridge-local")
    local_env = _call("check_in", {"activity_id": activity_id})["env"]
    recorder.flush()

    assert local_env["nearby_sessions"] == [
        {
            "harness": None, "host": None, "activity_title": "[作業] 付け方の確認", "idle_min": 0,
            "alias": "[作業] 付け方の確認@remote", "relation": "same_activity", "activity_id_raw": activity_id,
        }
    ]
    import contextlib

    with contextlib.closing(get_connection()) as conn:
        rows = {
            r["session_id"]: (r["id_kind"], r["last_checkin_activity_id"], r["last_tool_call_at"] is not None)
            for r in conn.execute("SELECT * FROM sessions")
        }
    assert rows == {
        "remote-conn-1": ("ephemeral", activity_id, True),
        "bridge-local": ("bridge", activity_id, True),
    }

    _over_http(monkeypatch, {"mcp-session-id": "remote-conn-1"})
    again = _call("check_in", {"activity_id": activity_id})["env"]
    assert [e["relation"] for e in again["nearby_sessions"]] == ["same_activity"]
