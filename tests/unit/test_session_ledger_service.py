"""session_ledger_service のユニットテスト

resolve_cli_session()(祖先pidチェーン探索・ファイルI/O)は外部境界としてmonkeypatchし、
register/mark_ended/record_checkinのDB書き込み契約のみを実DB(temp_db)で検証する。
"""
import threading

from src.db import get_connection
from src.services import ask_handover_service, session_ledger_service


def _fetch_row(session_id: str) -> dict:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        assert row is not None, f"session {session_id} not found"
        return dict(row)
    finally:
        conn.close()


def _fetch_row_or_none(session_id: str):
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def _row_count() -> int:
    conn = get_connection()
    try:
        return conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    finally:
        conn.close()


class TestRegister:
    def test_resolved_cli_identity_fills_columns(self, temp_db, monkeypatch):
        """会話識別子が解決できた場合、cli_session_id等を埋めてcli_resolve_status='resolved'にする。"""
        monkeypatch.setattr(
            session_ledger_service, "resolve_cli_session",
            lambda sid: {"cli_session_id": "cli-1", "cli_pid": 111, "cwd": "/tmp/work"},
        )
        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="myhost", mode="interactive",
        )
        row = _fetch_row("s1")
        assert row["id_kind"] == "bridge"
        assert row["harness"] == "claude_code"
        assert row["host"] == "myhost"
        assert row["cli_session_id"] == "cli-1"
        assert row["cli_pid"] == 111
        assert row["cwd"] == "/tmp/work"
        assert row["cli_resolve_status"] == "resolved"
        assert row["mode"] == "interactive"
        assert row["last_heartbeat_at"] is not None
        assert row["ended_at"] is None
        assert row["ended_reason"] is None

    def test_cli_session_found_without_session_id_is_marked_stale_not_resolved(self, temp_db, monkeypatch):
        """resolve_cli_sessionがcli_session_id=Noneの辞書を返す場合、'resolved'を名乗らない。

        read_cli_session()はCLIセッションファイルにnameさえあればsessionIdフィールドが
        無くても辞書を返しうる(src/infra/cli_session.py)。このとき会話識別子として使える
        値が無いのにcli_resolve_status='resolved'にすると、宛先候補側が「識別子が使える」
        と誤解する。
        """
        monkeypatch.setattr(
            session_ledger_service, "resolve_cli_session",
            lambda sid: {"cli_session_id": None, "cli_pid": 111, "cwd": "/tmp/work"},
        )
        session_ledger_service.register(
            "s1", id_kind="bridge", harness=None, host="myhost", mode="interactive",
        )
        row = _fetch_row("s1")
        assert row["cli_session_id"] is None
        assert row["cli_resolve_status"] == "stale"

    def test_unresolvable_cli_identity_leaves_columns_null(self, temp_db, monkeypatch):
        """会話識別子が解決できない場合、行の作成自体は失敗させずNULL埋めで進める。"""
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: None)
        session_ledger_service.register(
            "s1", id_kind="bridge", harness=None, host="myhost", mode="interactive",
        )
        row = _fetch_row("s1")
        assert row["cli_session_id"] is None
        assert row["cli_pid"] is None
        assert row["cwd"] is None
        assert row["cli_resolve_status"] == "not_found"

    def test_heartbeat_resend_updates_same_row_without_duplicate(self, temp_db, monkeypatch):
        """同一session_idの再登録(heartbeat)は新規行を作らずUPDATEする。"""
        monkeypatch.setattr(
            session_ledger_service, "resolve_cli_session",
            lambda sid: {"cli_session_id": "cli-1", "cli_pid": 111, "cwd": "/tmp"},
        )
        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )
        # last_heartbeat_at(CURRENT_TIMESTAMPは秒精度)が実際に更新されたことを
        # 検証するため、いったん過去日時へ書き換えてから2回目のregisterを呼ぶ。
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE sessions SET last_heartbeat_at = '2000-01-01T00:00:00Z' WHERE session_id = 's1'"
            )
            conn.commit()
        finally:
            conn.close()

        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )
        second = _fetch_row("s1")
        assert _row_count() == 1
        assert second["last_heartbeat_at"] != "2000-01-01T00:00:00Z"
        assert second["last_heartbeat_at"] is not None

    def test_generational_handover_closes_old_row_and_creates_new_one(self, temp_db, monkeypatch):
        """起動器プロセス再起動(同じcli_session_id・異なるsession_id)は旧行をsupersededで閉じる。"""
        monkeypatch.setattr(
            session_ledger_service, "resolve_cli_session",
            lambda sid: {"cli_session_id": "cli-1", "cli_pid": 111, "cwd": "/tmp"},
        )
        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )
        session_ledger_service.register(
            "s2", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )
        old = _fetch_row("s1")
        new = _fetch_row("s2")
        assert old["ended_at"] is not None
        assert old["ended_reason"] == "superseded"
        assert new["ended_at"] is None
        assert new["cli_session_id"] == "cli-1"

    def test_different_harness_with_same_cli_session_id_does_not_supersede(self, temp_db, monkeypatch):
        """harnessが異なれば同じcli_session_idでも世代交代とみなさず、両方生存する。

        会話識別子の番号体系はharnessごとに異なるため、別harnessの行が偶然
        同じcli_session_id値を持っても、同一会話の新世代とはみなさない。
        """
        monkeypatch.setattr(
            session_ledger_service, "resolve_cli_session",
            lambda sid: {"cli_session_id": "cli-1", "cli_pid": 111, "cwd": "/tmp"},
        )
        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )
        session_ledger_service.register(
            "s2", id_kind="bridge", harness="codex", host="host-a", mode="interactive",
        )
        row1 = _fetch_row("s1")
        row2 = _fetch_row("s2")
        assert row1["ended_at"] is None
        assert row2["ended_at"] is None

    def test_ended_row_is_not_revived_by_late_heartbeat(self, temp_db, monkeypatch):
        """supersededで閉じた旧行に遅延heartbeatが届いても復活させない。"""
        monkeypatch.setattr(
            session_ledger_service, "resolve_cli_session",
            lambda sid: {"cli_session_id": "cli-1", "cli_pid": 111, "cwd": "/tmp"},
        )
        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )
        session_ledger_service.register(
            "s2", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )
        # s1(旧世代)へ遅延heartbeatが届く想定の再register呼び出し
        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )
        old = _fetch_row("s1")
        new = _fetch_row("s2")
        assert old["ended_at"] is not None
        assert old["ended_reason"] == "superseded"
        assert new["ended_at"] is None
        # 部分一意索引違反を起こさず、生存行はs2のみであること
        conn = get_connection()
        try:
            live = conn.execute(
                "SELECT session_id FROM sessions WHERE cli_session_id = 'cli-1' AND ended_at IS NULL"
            ).fetchall()
        finally:
            conn.close()
        assert [r["session_id"] for r in live] == ["s2"]

    def test_heartbeat_revives_row_closed_by_ttl(self, temp_db, monkeypatch):
        """TTLで閉じた行は、同じsession_idのheartbeatが届けば生存に戻る。"""
        monkeypatch.setattr(
            session_ledger_service, "resolve_cli_session",
            lambda sid: {"cli_session_id": "cli-1", "cli_pid": 111, "cwd": "/tmp"},
        )
        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )
        session_ledger_service.mark_ended("s1", "ttl")

        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )

        row = _fetch_row("s1")
        assert row["ended_at"] is None
        assert row["ended_reason"] is None

    def test_ttl_row_stays_closed_when_newer_generation_is_live(self, temp_db, monkeypatch):
        """TTLで閉じている間に同じ会話識別子の新しい世代が立ったら、古い行は戻さない。"""
        monkeypatch.setattr(
            session_ledger_service, "resolve_cli_session",
            lambda sid: {"cli_session_id": "cli-1", "cli_pid": 111, "cwd": "/tmp"},
        )
        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )
        session_ledger_service.mark_ended("s1", "ttl")
        session_ledger_service.register(
            "s2", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )

        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )

        old = _fetch_row("s1")
        new = _fetch_row("s2")
        assert old["ended_reason"] == "ttl"
        assert new["ended_at"] is None

    def test_ttl_row_with_unresolved_identity_stays_closed_when_newer_generation_is_live(
        self, temp_db, monkeypatch
    ):
        """今回のheartbeatで会話識別子を解決できなくても(stale)、既知の識別子で
        新しい世代が生きているかを見て、生きていれば古い行は戻さない。"""
        resolved = {"cli_session_id": "cli-1", "cli_pid": 111, "cwd": "/tmp"}
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: resolved)
        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )
        session_ledger_service.mark_ended("s1", "ttl")
        session_ledger_service.register(
            "s2", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )
        monkeypatch.setattr(
            session_ledger_service, "resolve_cli_session",
            lambda sid: {"cli_session_id": None, "cli_pid": 111, "cwd": "/tmp"},
        )

        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )

        old = _fetch_row("s1")
        assert old["ended_reason"] == "ttl"
        assert old["cli_session_id"] == "cli-1"
        assert _fetch_row("s2")["ended_at"] is None

    def test_revived_ttl_row_keeps_known_identity_when_unresolved(self, temp_db, monkeypatch):
        resolved = {"cli_session_id": "cli-1", "cli_pid": 111, "cwd": "/tmp"}
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: resolved)
        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )
        session_ledger_service.mark_ended("s1", "ttl")
        monkeypatch.setattr(
            session_ledger_service, "resolve_cli_session",
            lambda sid: {"cli_session_id": None, "cli_pid": 111, "cwd": "/tmp"},
        )

        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )

        row = _fetch_row("s1")
        assert row["ended_at"] is None
        assert row["cli_session_id"] == "cli-1"

    def test_transient_resolve_failure_keeps_previously_resolved_identity(self, temp_db, monkeypatch):
        """resolve_cli_session()のfail-close設計により、一時的な解決失敗で既知の会話識別子をNULLに戻さない。"""
        monkeypatch.setattr(
            session_ledger_service, "resolve_cli_session",
            lambda sid: {"cli_session_id": "cli-1", "cli_pid": 111, "cwd": "/tmp/work"},
        )
        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: None)
        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
        )
        row = _fetch_row("s1")
        assert row["cli_session_id"] == "cli-1"
        assert row["cli_pid"] == 111
        assert row["cwd"] == "/tmp/work"
        assert row["cli_resolve_status"] == "resolved"

    def test_concurrent_registrations_with_same_cli_session_id_do_not_violate_unique_index(
        self, temp_db, monkeypatch
    ):
        """トランザクション境界により、同時登録でも一意制約違反で書き込みが落ちない。"""
        monkeypatch.setattr(
            session_ledger_service, "resolve_cli_session",
            lambda sid: {"cli_session_id": "cli-1", "cli_pid": 111, "cwd": "/tmp"},
        )
        errors: list[Exception] = []

        def _register(sid: str) -> None:
            try:
                session_ledger_service.register(
                    sid, id_kind="bridge", harness="claude_code", host="host-a", mode="interactive",
                )
            except Exception as e:  # pragma: no cover - 失敗時のみ使う診断経路
                errors.append(e)

        threads = [threading.Thread(target=_register, args=(sid,)) for sid in ("s1", "s2")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        assert errors == []
        conn = get_connection()
        try:
            live = conn.execute(
                "SELECT session_id FROM sessions WHERE cli_session_id = 'cli-1' AND ended_at IS NULL"
            ).fetchall()
        finally:
            conn.close()
        assert len(live) == 1


class TestMarkEnded:
    def test_sets_ended_at_and_reason_unregister(self, temp_db, monkeypatch):
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: None)
        session_ledger_service.register(
            "s1", id_kind="bridge", harness=None, host="host-a", mode="interactive",
        )
        session_ledger_service.mark_ended("s1", "unregister")
        row = _fetch_row("s1")
        assert row["ended_at"] is not None
        assert row["ended_reason"] == "unregister"

    def test_sets_ended_at_and_reason_ttl(self, temp_db, monkeypatch):
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: None)
        session_ledger_service.register(
            "s1", id_kind="bridge", harness=None, host="host-a", mode="interactive",
        )
        session_ledger_service.mark_ended("s1", "ttl")
        row = _fetch_row("s1")
        assert row["ended_reason"] == "ttl"

    def test_is_idempotent_once_already_ended(self, temp_db, monkeypatch):
        """既にended済みの行への2回目のmark_endedはended_reasonを上書きしない(冪等)。"""
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: None)
        session_ledger_service.register(
            "s1", id_kind="bridge", harness=None, host="host-a", mode="interactive",
        )
        session_ledger_service.mark_ended("s1", "unregister")
        session_ledger_service.mark_ended("s1", "ttl")
        row = _fetch_row("s1")
        assert row["ended_reason"] == "unregister"

    def test_unknown_session_id_is_noop(self, temp_db):
        session_ledger_service.mark_ended("does-not-exist", "unregister")
        assert _fetch_row_or_none("does-not-exist") is None


class TestRecordCheckin:
    def test_updates_last_checkin_columns(self, temp_db, monkeypatch):
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: None)
        session_ledger_service.register(
            "s1", id_kind="bridge", harness=None, host="host-a", mode="interactive",
        )
        session_ledger_service.record_checkin("s1", 42)
        row = _fetch_row("s1")
        assert row["last_checkin_activity_id"] == 42
        assert row["last_checkin_at"] is not None

    def test_none_session_id_is_noop(self, temp_db):
        session_ledger_service.record_checkin(None, 42)
        assert _row_count() == 0

    def test_unknown_session_id_is_noop(self, temp_db):
        session_ledger_service.record_checkin("does-not-exist", 42)
        assert _fetch_row_or_none("does-not-exist") is None


def _backdate_heartbeat(session_id: str, seconds_ago: int) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE sessions SET last_heartbeat_at = datetime('now', ?) WHERE session_id = ?",
            (f"-{seconds_ago} seconds", session_id),
        )
        conn.commit()
    finally:
        conn.close()


class TestCloseStaleSessions:
    def test_closes_rows_whose_heartbeat_exceeds_timeout(self, temp_db, monkeypatch):
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: None)
        session_ledger_service.register(
            "stale-1", id_kind="bridge", harness=None, host="host-a", mode="interactive",
        )
        _backdate_heartbeat("stale-1", 999)

        closed = session_ledger_service.close_stale_sessions(300)

        assert closed == 1
        row = _fetch_row("stale-1")
        assert row["ended_at"] is not None
        assert row["ended_reason"] == "stale_on_startup"

    def test_heartbeat_revives_row_closed_on_startup(self, temp_db, monkeypatch):
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: None)
        session_ledger_service.register(
            "alive-1", id_kind="bridge", harness=None, host="host-a", mode="interactive",
        )
        _backdate_heartbeat("alive-1", 999)
        session_ledger_service.close_stale_sessions(300)

        session_ledger_service.register(
            "alive-1", id_kind="bridge", harness=None, host="host-a", mode="interactive",
        )

        row = _fetch_row("alive-1")
        assert row["ended_at"] is None
        assert row["ended_reason"] is None

    def test_heartbeat_does_not_revive_row_ended_by_unregister(self, temp_db, monkeypatch):
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: None)
        session_ledger_service.register(
            "gone-1", id_kind="bridge", harness=None, host="host-a", mode="interactive",
        )
        session_ledger_service.mark_ended("gone-1", "unregister")

        session_ledger_service.register(
            "gone-1", id_kind="bridge", harness=None, host="host-a", mode="interactive",
        )

        assert _fetch_row("gone-1")["ended_reason"] == "unregister"

    def test_does_not_close_rows_with_recent_heartbeat(self, temp_db, monkeypatch):
        """heartbeatがTTL内であれば(=まだ生きている可能性がある)閉じない。"""
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: None)
        session_ledger_service.register(
            "live-1", id_kind="bridge", harness=None, host="host-a", mode="interactive",
        )

        closed = session_ledger_service.close_stale_sessions(300)

        assert closed == 0
        row = _fetch_row("live-1")
        assert row["ended_at"] is None
        assert row["ended_reason"] is None

    def test_does_not_overwrite_already_ended_rows(self, temp_db, monkeypatch):
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: None)
        session_ledger_service.register(
            "ended-1", id_kind="bridge", harness=None, host="host-a", mode="interactive",
        )
        _backdate_heartbeat("ended-1", 999)
        session_ledger_service.mark_ended("ended-1", "unregister")

        closed = session_ledger_service.close_stale_sessions(300)

        assert closed == 0
        row = _fetch_row("ended-1")
        assert row["ended_reason"] == "unregister"

    def test_closes_rows_with_null_heartbeat(self, temp_db):
        """last_heartbeat_atがNULLの行(登録経路の異常等)も「途絶している」側に倒して閉じる。"""
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO sessions (session_id, id_kind, last_heartbeat_at) "
                "VALUES ('null-heartbeat', 'bridge', NULL)"
            )
            conn.commit()
        finally:
            conn.close()

        closed = session_ledger_service.close_stale_sessions(300)

        assert closed == 1
        row = _fetch_row("null-heartbeat")
        assert row["ended_reason"] == "stale_on_startup"

    def test_noop_when_liveness_timeout_disabled(self, temp_db, monkeypatch):
        """liveness_timeout_sec<=0(reaper自体が無効化された設定)の場合は何もしない。"""
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: None)
        session_ledger_service.register(
            "stale-2", id_kind="bridge", harness=None, host="host-a", mode="interactive",
        )
        _backdate_heartbeat("stale-2", 999)

        closed = session_ledger_service.close_stale_sessions(0)

        assert closed == 0
        row = _fetch_row("stale-2")
        assert row["ended_at"] is None


def _backdate(session_id: str, column: str, seconds_ago: int) -> None:
    assert column in ("last_heartbeat_at", "last_tool_call_at")
    conn = get_connection()
    try:
        conn.execute(
            f"UPDATE sessions SET {column} = datetime('now', ?) WHERE session_id = ?",
            (f"-{seconds_ago} seconds", session_id),
        )
        conn.commit()
    finally:
        conn.close()


class TestCloseStaleSessionsWithToolCalls:
    def test_keeps_row_without_heartbeat_that_recently_called_a_tool(self, temp_db):
        """heartbeatを送らない接続（リモート）の行は、最後のツール呼び出しが新しければ閉じない。"""
        session_ledger_service.touch_tool_calls([("remote-1", "ephemeral")])
        _backdate("remote-1", "last_tool_call_at", 1800)

        closed = session_ledger_service.close_stale_sessions(300)

        assert closed == 0
        assert _fetch_row("remote-1")["ended_at"] is None

    def test_closes_row_whose_heartbeat_and_tool_call_are_both_old(self, temp_db, monkeypatch):
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: None)
        session_ledger_service.register(
            "old-1", id_kind="bridge", harness=None, host="host-a", mode="interactive",
        )
        session_ledger_service.touch_tool_calls([("old-1", "bridge")])
        _backdate("old-1", "last_heartbeat_at", 999)
        _backdate("old-1", "last_tool_call_at", 3700)

        closed = session_ledger_service.close_stale_sessions(300)

        assert closed == 1
        assert _fetch_row("old-1")["ended_reason"] == "stale_on_startup"


class TestTouchToolCalls:
    def test_creates_row_with_id_kind_and_null_harness_and_host(self, temp_db):
        session_ledger_service.touch_tool_calls([("b-1", "bridge"), ("mcp-1", "ephemeral")])

        bridge = _fetch_row("b-1")
        remote = _fetch_row("mcp-1")
        assert (bridge["id_kind"], bridge["harness"], bridge["host"]) == ("bridge", None, None)
        assert (remote["id_kind"], remote["harness"], remote["host"]) == ("ephemeral", None, None)
        assert bridge["last_tool_call_at"] is not None
        assert bridge["ended_at"] is None and remote["ended_at"] is None

    def test_updates_existing_live_row_without_touching_registration_columns(self, temp_db, monkeypatch):
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: None)
        session_ledger_service.register(
            "s1", id_kind="bridge", harness="codex", host="host-a", mode="interactive",
        )
        session_ledger_service.touch_tool_calls([("s1", "bridge")])
        _backdate("s1", "last_tool_call_at", 500)
        before = _fetch_row("s1")["last_tool_call_at"]

        session_ledger_service.touch_tool_calls([("s1", "ephemeral")])

        row = _fetch_row("s1")
        assert row["last_tool_call_at"] > before
        assert (row["id_kind"], row["harness"], row["host"]) == ("bridge", "codex", "host-a")
        assert _row_count() == 1

    def test_registration_after_touch_fills_harness_and_host(self, temp_db, monkeypatch):
        """ツール呼び出しで先にできた行へ、後から届いたlauncherの登録が申告値を埋める。"""
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: None)
        session_ledger_service.touch_tool_calls([("s1", "bridge")])
        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="host-b", mode="interactive",
        )
        row = _fetch_row("s1")
        assert (row["harness"], row["host"]) == ("claude_code", "host-b")
        assert row["last_tool_call_at"] is not None

    def test_revives_rows_closed_by_guess(self, temp_db, monkeypatch):
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: None)
        session_ledger_service.touch_tool_calls([("ttl-1", "ephemeral"), ("boot-1", "bridge")])
        session_ledger_service.mark_ended("ttl-1", "ttl")
        session_ledger_service.mark_ended("boot-1", "stale_on_startup")

        session_ledger_service.touch_tool_calls([("ttl-1", "ephemeral"), ("boot-1", "bridge")])

        for sid in ("ttl-1", "boot-1"):
            row = _fetch_row(sid)
            assert (row["ended_at"], row["ended_reason"]) == (None, None)

    def test_does_not_revive_rows_closed_by_fact(self, temp_db, monkeypatch):
        monkeypatch.setattr(
            session_ledger_service, "resolve_cli_session",
            lambda sid: {"cli_session_id": "cli-1", "cli_pid": 111, "cwd": "/tmp"},
        )
        session_ledger_service.register(
            "old", id_kind="bridge", harness="claude_code", host="h", mode="interactive",
        )
        session_ledger_service.register(
            "new", id_kind="bridge", harness="claude_code", host="h", mode="interactive",
        )
        session_ledger_service.touch_tool_calls([("gone", "bridge")])
        session_ledger_service.mark_ended("gone", "unregister")

        session_ledger_service.touch_tool_calls([("old", "bridge"), ("gone", "bridge")])

        assert _fetch_row("old")["ended_reason"] == "superseded"
        assert _fetch_row("gone")["ended_reason"] == "unregister"

    def test_ttl_row_stays_closed_when_newer_generation_is_live(self, temp_db, monkeypatch):
        """同じ会話識別子の新しい世代が生きていれば、古い行は生き返らせない（一意索引を破らない）。"""
        monkeypatch.setattr(
            session_ledger_service, "resolve_cli_session",
            lambda sid: {"cli_session_id": "cli-1", "cli_pid": 111, "cwd": "/tmp"},
        )
        session_ledger_service.register(
            "s1", id_kind="bridge", harness="claude_code", host="h", mode="interactive",
        )
        session_ledger_service.mark_ended("s1", "ttl")
        session_ledger_service.register(
            "s2", id_kind="bridge", harness="claude_code", host="h", mode="interactive",
        )

        session_ledger_service.touch_tool_calls([("s1", "bridge"), ("fresh", "bridge")])

        assert _fetch_row("s1")["ended_reason"] == "ttl"
        assert _fetch_row("s2")["ended_at"] is None
        assert _fetch_row("fresh")["ended_at"] is None


class TestCloseIdleSessions:
    def test_closes_only_rows_idle_for_both_heartbeat_and_tool_call(self, temp_db, monkeypatch):
        monkeypatch.setattr(session_ledger_service, "resolve_cli_session", lambda sid: None)
        session_ledger_service.touch_tool_calls(
            [("idle-remote", "ephemeral"), ("busy-remote", "ephemeral")]
        )
        _backdate("idle-remote", "last_tool_call_at", 3700)
        _backdate("busy-remote", "last_tool_call_at", 3000)
        session_ledger_service.register(
            "launcher", id_kind="bridge", harness="claude_code", host="h", mode="interactive",
        )
        session_ledger_service.touch_tool_calls([("launcher", "bridge")])
        _backdate("launcher", "last_tool_call_at", 7200)  # 心拍は今届いている

        closed = session_ledger_service.close_idle_sessions()

        assert closed == 1
        assert _fetch_row("idle-remote")["ended_reason"] == "ttl"
        assert _fetch_row("busy-remote")["ended_at"] is None
        assert _fetch_row("launcher")["ended_at"] is None

    def test_closed_idle_row_comes_back_on_next_tool_call(self, temp_db):
        session_ledger_service.touch_tool_calls([("r1", "ephemeral")])
        _backdate("r1", "last_tool_call_at", 3700)
        session_ledger_service.close_idle_sessions()

        session_ledger_service.touch_tool_calls([("r1", "ephemeral")])

        assert _fetch_row("r1")["ended_at"] is None


class TestLiveSessionRows:
    def test_remote_row_is_live_only_until_the_idle_timeout(self, temp_db):
        """心拍の無い行は、閉じる掃除がまだ走っていなくても、最後のツール呼び出しから1時間で生きた窓に数えない。"""
        session_ledger_service.touch_tool_calls([("quiet", "ephemeral"), ("busy", "ephemeral")])
        _backdate("quiet", "last_tool_call_at", 3700)
        _backdate("busy", "last_tool_call_at", 3000)

        conn = get_connection()
        try:
            live = {row["session_id"] for row in ask_handover_service.live_session_rows(conn)}
        finally:
            conn.close()

        assert live == {"busy"}


class TestRecordCheckinCreatesRow:
    def test_creates_missing_row_when_id_kind_is_known(self, temp_db):
        """最初の呼び出しがcheck_inで、ツール呼び出しの書き込みがまだでも行が残る。"""
        session_ledger_service.record_checkin("mcp-1", 42, id_kind="ephemeral")

        row = _fetch_row("mcp-1")
        assert (row["id_kind"], row["last_checkin_activity_id"]) == ("ephemeral", 42)
        assert row["last_checkin_at"] is not None and row["last_tool_call_at"] is not None

    def test_updates_existing_row_keeping_its_id_kind(self, temp_db):
        session_ledger_service.touch_tool_calls([("b-1", "bridge")])
        session_ledger_service.record_checkin("b-1", 7, id_kind="ephemeral")

        row = _fetch_row("b-1")
        assert (row["id_kind"], row["last_checkin_activity_id"]) == ("bridge", 7)
        assert _row_count() == 1
