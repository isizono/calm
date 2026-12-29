"""呼び出し元の安定 identity 解決（src.infra.session_identity）のユニットテスト。

bridge identity ヘッダ優先、HTTPでは接続のセッションID、HTTPの外では ctx.session_id の契約に加え、
SessionStart hook 用の祖先 pid チェーンによる identity 解決
（ancestor_pids / register_launcher_session / resolve_identity_by_ancestry）を検証する。
"""
import json
import os
import sys

import pytest

from src.infra import cli_session, session_identity


def _inside_http_request(monkeypatch, headers: dict[str, str]) -> None:
    """HTTPリクエストの中で、get_http_headersが指定のヘッダを返す状態にする。

    get_http_headersは既定でMcp-Session-Idを落とすので、includeで頼まれたときだけ返す。
    """
    monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)

    def fake_get_http_headers(include_all=False, include=None):
        hidden = set() if include_all else {"mcp-session-id"} - {h.lower() for h in include or ()}
        return {k: v for k, v in headers.items() if k not in hidden}

    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers", fake_get_http_headers)


def _outside_http_request(monkeypatch) -> None:
    monkeypatch.setattr(session_identity, "_in_http_request", lambda: False)


class TestGetCallerLedgerIdentity:
    """セッション台帳の行の識別子と種類。値はget_caller_session_id()と揃う。"""

    def test_bridge_header_is_bridge_kind_even_with_mcp_session_id(self, monkeypatch):
        _inside_http_request(
            monkeypatch,
            {session_identity.BRIDGE_SESSION_HEADER: "bridge-1", "mcp-session-id": "negotiated-1"},
        )
        assert session_identity.get_caller_ledger_identity() == ("bridge-1", "bridge")
        assert session_identity.get_caller_session_id() == "bridge-1"

    def test_mcp_session_id_alone_is_ephemeral_kind(self, monkeypatch):
        _inside_http_request(monkeypatch, {"mcp-session-id": " negotiated-1 "})
        assert session_identity.get_caller_ledger_identity() == ("negotiated-1", "ephemeral")
        assert session_identity.get_caller_session_id() == "negotiated-1"

    def test_no_identity_header_is_not_on_the_ledger(self, monkeypatch):
        _inside_http_request(monkeypatch, {session_identity.BRIDGE_SESSION_HEADER: "  "})
        assert session_identity.get_caller_ledger_identity() is None

    def test_outside_http_request_is_not_on_the_ledger(self, monkeypatch):
        """stdio・メモリ内の接続のctx.session_idは台帳に載せない。"""
        _outside_http_request(monkeypatch)
        monkeypatch.setattr(session_identity, "_ephemeral_session_id", lambda: "ephemeral-session-id")
        assert session_identity.get_caller_ledger_identity() is None

    def test_resolved_once_per_request(self, monkeypatch):
        """1回のツール呼び出しで何度呼ばれても、ヘッダーを読むのはリクエストごとに1回。"""
        calls = []

        def counting_headers(include_all=False, include=None):
            calls.append(1)
            return {session_identity.BRIDGE_SESSION_HEADER: "bridge-1"}

        monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)
        monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers", counting_headers)
        first, second = type("Req", (), {"scope": {}})(), type("Req", (), {"scope": {}})()
        current = [first]
        monkeypatch.setattr("fastmcp.server.dependencies.get_http_request", lambda: current[0])

        assert session_identity.get_caller_ledger_identity() == ("bridge-1", "bridge")
        assert session_identity.get_caller_ledger_identity() == ("bridge-1", "bridge")
        assert len(calls) == 1
        current[0] = second  # 次のリクエストでは読み直す
        assert session_identity.get_caller_ledger_identity() == ("bridge-1", "bridge")
        assert len(calls) == 2


class TestGetCallerSessionId:
    def test_returns_header_value_when_present(self, monkeypatch):
        """ヘッダが存在する場合はその値を返し、ctx.session_idにはフォールバックしない"""
        _inside_http_request(monkeypatch, {session_identity.BRIDGE_SESSION_HEADER: "bridge-uuid-1"})
        called = {"fallback": False}

        def fake_fallback():
            called["fallback"] = True
            return "ephemeral-session-id"

        monkeypatch.setattr(session_identity, "_ephemeral_session_id", fake_fallback)
        assert session_identity.get_caller_session_id() == "bridge-uuid-1"
        assert called["fallback"] is False

    def test_http_caller_without_bridge_header_uses_negotiated_session_id(self, monkeypatch):
        """起動器を通らないHTTPの呼び出し元は、従来の初期化で張った接続のセッションIDを使う"""
        _inside_http_request(monkeypatch, {"mcp-session-id": "negotiated-1"})
        monkeypatch.setattr(
            session_identity, "_ephemeral_session_id", lambda: "ephemeral-session-id"
        )
        assert session_identity.get_caller_session_id() == "negotiated-1"

    def test_http_caller_without_any_session_header_has_no_identity(self, monkeypatch):
        """2026-07-28やstatelessの接続はリクエストごとにctx.session_idが変わるので使わない"""
        _inside_http_request(monkeypatch, {})
        monkeypatch.setattr(
            session_identity, "_ephemeral_session_id", lambda: "per-request-id"
        )
        assert session_identity.get_caller_session_id() is None

    def test_blank_headers_give_no_identity_over_http(self, monkeypatch):
        """ヘッダが空白のみなら、識別子が無いのと同じに扱う（安全側）"""
        _inside_http_request(
            monkeypatch,
            {session_identity.BRIDGE_SESSION_HEADER: "   ", "mcp-session-id": "  "},
        )
        monkeypatch.setattr(
            session_identity, "_ephemeral_session_id", lambda: "per-request-id"
        )
        assert session_identity.get_caller_session_id() is None

    def test_falls_back_outside_http_request(self, monkeypatch):
        """HTTPリクエストの外（stdio・メモリ内の接続）は ctx.session_id にフォールバックする"""
        _outside_http_request(monkeypatch)
        monkeypatch.setattr(
            session_identity, "_ephemeral_session_id", lambda: "ephemeral-session-id"
        )
        assert session_identity.get_caller_session_id() == "ephemeral-session-id"

    def test_falls_back_when_dependencies_import_fails(self, monkeypatch):
        """依存のimportが失敗しても例外を投げずフォールバックする"""
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "fastmcp.server.dependencies":
                raise ImportError("simulated import failure")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)
        monkeypatch.setattr(
            session_identity, "_ephemeral_session_id", lambda: "ephemeral-session-id"
        )
        assert session_identity.get_caller_session_id() == "ephemeral-session-id"

    def test_no_identity_when_get_http_headers_raises_inside_request(self, monkeypatch):
        """リクエストの中でヘッダの読み出しが失敗したら、識別子無しにする"""
        monkeypatch.setattr(session_identity, "_in_http_request", lambda: True)

        def raising_get_http_headers(include_all=False, include=None):
            raise RuntimeError("boom")

        monkeypatch.setattr(
            "fastmcp.server.dependencies.get_http_headers", raising_get_http_headers
        )
        monkeypatch.setattr(
            session_identity, "_ephemeral_session_id", lambda: "per-request-id"
        )
        assert session_identity.get_caller_session_id() is None

    def test_accepts_legacy_header_when_new_header_absent(self, monkeypatch):
        """改名前の launcher が送る旧ヘッダだけでも識別子を返す（移行期間の互換）"""
        _inside_http_request(
            monkeypatch,
            {session_identity.LEGACY_BRIDGE_SESSION_HEADER: "legacy-uuid", "mcp-session-id": "n"},
        )
        assert session_identity.get_caller_session_id() == "legacy-uuid"

    def test_new_header_wins_over_legacy_header(self, monkeypatch):
        """新旧両方のヘッダがある場合は新ヘッダの値を返す"""
        _inside_http_request(
            monkeypatch,
            {
                session_identity.BRIDGE_SESSION_HEADER: "new-uuid",
                session_identity.LEGACY_BRIDGE_SESSION_HEADER: "legacy-uuid",
            },
        )
        assert session_identity.get_caller_session_id() == "new-uuid"

    def test_blank_new_header_falls_back_to_legacy_header(self, monkeypatch):
        """新ヘッダが空白のみなら旧ヘッダを使う"""
        _inside_http_request(
            monkeypatch,
            {
                session_identity.BRIDGE_SESSION_HEADER: "   ",
                session_identity.LEGACY_BRIDGE_SESSION_HEADER: "legacy-uuid",
            },
        )
        assert session_identity.get_caller_session_id() == "legacy-uuid"

    def test_bridge_header_wins_over_negotiated_session_id(self, monkeypatch):
        """起動器のヘッダは、接続のセッションIDより優先する（サーバー再起動をまたいで不変なため）"""
        _inside_http_request(
            monkeypatch,
            {session_identity.BRIDGE_SESSION_HEADER: "bridge-uuid", "mcp-session-id": "negotiated"},
        )
        assert session_identity.get_caller_session_id() == "bridge-uuid"

    def test_strips_whitespace_from_header_value(self, monkeypatch):
        """ヘッダ値の前後空白は取り除いて返す"""
        _inside_http_request(
            monkeypatch, {session_identity.BRIDGE_SESSION_HEADER: "  bridge-uuid-2  "}
        )
        assert session_identity.get_caller_session_id() == "bridge-uuid-2"


def _fake_ppid_chain(monkeypatch, graph: dict[int, int | None]):
    """{pid: ppid} の固定マップで _get_ppid をモックする（実プロセスに依存しない）。"""
    monkeypatch.setattr(session_identity, "_get_ppid", lambda pid: graph.get(pid))


class TestGetPpidReal:
    """_get_ppid自体はモックせず、psutil経由の実際の親pid解決を検証する。"""

    def test_returns_real_parent_pid_of_self(self):
        assert session_identity._get_ppid(os.getpid()) == os.getppid()

    def test_none_for_nonexistent_pid(self):
        assert session_identity._get_ppid(999999999) is None

    def test_resolves_without_ps_command_on_path(self, monkeypatch):
        """psコマンドが引けない状態でも解決できることを確かめる。

        Windowsのネイティブ環境にはpsが無いため、`ps`をサブプロセスで呼ぶ
        実装に戻っていた場合、常にNoneになってしまう（psutilはpsを呼ばない）。
        PATHを空文字にしてpsを引けなくした状態で確認する（PATH自体を
        unsetすると、環境によってはos.defpathへフォールバックしてpsが
        見つかってしまい、この退行を検出できない）。
        """
        monkeypatch.setenv("PATH", "")
        assert session_identity._get_ppid(os.getpid()) == os.getppid()


@pytest.fixture
def sessions_state_dir(tmp_path, monkeypatch):
    """RELAY_STATE_DIR をtmp_pathに差し替え、_sessions_dir()を隔離する。"""
    monkeypatch.setenv("RELAY_STATE_DIR", str(tmp_path))
    return tmp_path


class TestAncestorPids:
    def test_walks_chain_until_pid_1(self, monkeypatch):
        # 100 -> 50 -> 10 -> 1（1到達で打ち切り、1自体はリストに含めない）
        _fake_ppid_chain(monkeypatch, {100: 50, 50: 10, 10: 1})
        assert session_identity.ancestor_pids(100) == [50, 10]

    def test_respects_max_depth(self, monkeypatch):
        # 5段より深い連鎖でも max_depth=2 なら2段で打ち切る
        _fake_ppid_chain(monkeypatch, {100: 50, 50: 10, 10: 5, 5: 2, 2: 1})
        assert session_identity.ancestor_pids(100, max_depth=2) == [50, 10]

    def test_stops_when_ppid_lookup_fails(self, monkeypatch):
        # 50のppidが取得不能（プロセス消滅等）ならそこで打ち切る
        _fake_ppid_chain(monkeypatch, {100: 50})
        assert session_identity.ancestor_pids(100) == [50]

    def test_empty_when_immediate_lookup_fails(self, monkeypatch):
        _fake_ppid_chain(monkeypatch, {})
        assert session_identity.ancestor_pids(999) == []


class TestRegisterLauncherSession:
    def test_writes_registration_file_with_expected_fields(
        self, sessions_state_dir, monkeypatch
    ):
        _fake_ppid_chain(monkeypatch, {4321: 999, 999: 1})
        path = session_identity.register_launcher_session("launcher-uuid-1", pid=4321)
        assert path == sessions_state_dir / "sessions" / "launcher-4321.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["session_id"] == "launcher-uuid-1"
        assert data["pid"] == 4321
        assert data["ancestor_pids"] == [999]
        assert "created_at" in data

    @pytest.mark.skipif(sys.platform == "win32", reason="chmod(0o600)相当はWindowsのst_modeに反映されない")
    def test_registration_file_is_owner_only_permission(
        self, sessions_state_dir, monkeypatch
    ):
        _fake_ppid_chain(monkeypatch, {})
        path = session_identity.register_launcher_session("launcher-uuid-1", pid=4321)
        mode = os.stat(path).st_mode & 0o777
        assert mode == 0o600

    def test_gcs_stale_registration_before_writing(self, sessions_state_dir, monkeypatch):
        """生存していないpidの登録ファイルは新規書込前にGCされる"""
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        stale = sessions_dir / "launcher-1111.json"
        stale.write_text(
            json.dumps({"session_id": "dead", "pid": 1111, "ancestor_pids": []}),
            encoding="utf-8",
        )
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: pid != 1111)
        _fake_ppid_chain(monkeypatch, {})
        session_identity.register_launcher_session("launcher-uuid-2", pid=2222)
        assert not stale.exists()
        assert (sessions_dir / "launcher-2222.json").exists()

    def test_gcs_corrupted_registration_file(self, sessions_state_dir, monkeypatch):
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        broken = sessions_dir / "launcher-9999.json"
        broken.write_text("not json", encoding="utf-8")
        _fake_ppid_chain(monkeypatch, {})
        session_identity.register_launcher_session("launcher-uuid-3", pid=3333)
        assert not broken.exists()

    def test_returns_none_on_write_failure(self, sessions_state_dir, monkeypatch):
        """書込失敗（OSError）は例外を投げずNoneを返す"""
        _fake_ppid_chain(monkeypatch, {})

        def raise_mkstemp(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(session_identity.tempfile, "mkstemp", raise_mkstemp)
        assert session_identity.register_launcher_session("launcher-uuid-4", pid=4444) is None


class TestUnregisterLauncherSession:
    def test_removes_registration_file(self, sessions_state_dir, monkeypatch):
        _fake_ppid_chain(monkeypatch, {})
        session_identity.register_launcher_session("launcher-uuid-5", pid=5555)
        path = sessions_state_dir / "sessions" / "launcher-5555.json"
        assert path.exists()
        session_identity.unregister_launcher_session(pid=5555)
        assert not path.exists()

    def test_no_error_when_file_absent(self, sessions_state_dir):
        # 存在しないpidを解除しても例外にならない
        session_identity.unregister_launcher_session(pid=99999999)


def _write_registration(
    sessions_dir, pid, session_id, ancestor_pids, created_at="2026-07-08T00:00:00Z"
):
    """launcher登録ファイルを直接書く（テスト用、register_launcher_sessionは経由しない）。"""
    (sessions_dir / f"launcher-{pid}.json").write_text(
        json.dumps(
            {
                "session_id": session_id,
                "pid": pid,
                "ancestor_pids": ancestor_pids,
                "created_at": created_at,
            }
        ),
        encoding="utf-8",
    )


class TestResolveIdentityByAncestry:
    """近傍窓交差（双方の直近_CLI_HOP_WINDOWホップ同士の交差）による解決の
    テーブル駆動テスト。共通祖先の「個数」ではなく「窓内の位置」で判定する
    ことを、実測トポロジ（iTerm2・tmux）の再現と、個数閾値/argmin案が落ちる
    境界ケースで固定する。
    """

    def test_returns_none_when_no_common_ancestor(self, sessions_state_dir, monkeypatch):
        """共通祖先が全く無ければ（窓内外を問わず）Noneを返すこと"""
        _fake_ppid_chain(monkeypatch, {300: 999})
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        (sessions_dir / "launcher-400.json").write_text(
            json.dumps(
                {"session_id": "unrelated", "pid": 400, "ancestor_pids": [200]}
            ),
            encoding="utf-8",
        )
        assert session_identity.resolve_identity_by_ancestry(pid=300) is None

    def test_picks_most_recent_when_multiple_candidates_match(
        self, sessions_state_dir, monkeypatch
    ):
        """複数の登録ファイルが窓内で交差する場合、created_atが新しい方を
        採用すること（旧実装から維持される tiebreak の仕様）"""
        _fake_ppid_chain(monkeypatch, {300: 200})
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        (sessions_dir / "launcher-400.json").write_text(
            json.dumps(
                {
                    "session_id": "older",
                    "pid": 400,
                    "ancestor_pids": [200],
                    "created_at": "2026-07-01T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )
        (sessions_dir / "launcher-401.json").write_text(
            json.dumps(
                {
                    "session_id": "newer",
                    "pid": 401,
                    "ancestor_pids": [200],
                    "created_at": "2026-07-08T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )
        assert session_identity.resolve_identity_by_ancestry(pid=300) == "newer"

    def test_iterm2_two_tabs_picks_own_tab_rejects_other_tab(
        self, sessions_state_dir, monkeypatch
    ):
        """iTerm2 2タブ（実測形状の再現）: 自launcher採用、他タブlauncher棄却"""
        # 自hookプロセスの祖先: uv(250) -> claude(210) -> zsh(180) -> login(160)
        # -> iTermServer(100) -> 1
        _fake_ppid_chain(
            monkeypatch, {300: 250, 250: 210, 210: 180, 180: 160, 160: 100}
        )
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        # 自タブのlauncher: 別のuvラッパー(245)を持つが同じclaude(210)の子
        _write_registration(sessions_dir, 400, "tabA-launcher", [245, 210, 180, 160, 100])
        # 他タブのlauncher: 別のclaude(211)配下だが同じiTermServer(100)を共有
        _write_registration(sessions_dir, 401, "tabB-launcher", [246, 211, 181, 161, 100])
        assert session_identity.resolve_identity_by_ancestry(pid=300) == "tabA-launcher"

    def test_production_regression_shape(self, sessions_state_dir, monkeypatch):
        """本番再現リグレッション: 生存launcher6件のうち5件は普遍的祖先
        （iTermServer相当）を1個共有するだけ、1件が近傍を共有する実測バグ形状。
        正解が選ばれ、正解の登録を消すとNoneになること（従来コードなら
        誤って最新の偽物を返していた状況）を確認する。
        """
        _fake_ppid_chain(
            monkeypatch, {950: 900, 900: 910, 910: 920, 920: 930, 930: 963}
        )
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        _write_registration(
            sessions_dir, 1000, "prod-correct", [901, 910, 920, 930, 963]
        )
        for i in range(5):
            uv_pid = 1101 + i
            claude_pid = 1111 + i
            _write_registration(
                sessions_dir,
                1200 + i,
                f"prod-decoy-{i}",
                [uv_pid, claude_pid, 921 + i, 931 + i, 963],
                # 偽物ほど新しく登録された、という最悪ケースにしておく
                created_at=f"2026-08-2{i}T00:00:00Z",
            )
        assert session_identity.resolve_identity_by_ancestry(pid=950) == "prod-correct"

        (sessions_dir / "launcher-1000.json").unlink()
        assert session_identity.resolve_identity_by_ancestry(pid=950) is None

    def test_tmux_three_panes_picks_own_pane_rejects_adjacent_pane(
        self, sessions_state_dir, monkeypatch
    ):
        """tmux 3ペイン（実測形状の再現、3要素チェーン）: 自launcher採用、
        隣ペイン棄却"""
        # 自hookプロセスの祖先: uv(480) -> claude(490) -> tmuxサーバ(34565)
        _fake_ppid_chain(monkeypatch, {500: 480, 480: 490, 490: 34565})
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        _write_registration(sessions_dir, 600, "paneA-launcher", [481, 490, 34565])
        _write_registration(sessions_dir, 601, "paneB-launcher", [482, 491, 34565])
        assert session_identity.resolve_identity_by_ancestry(pid=500) == "paneA-launcher"

    def test_returns_none_when_no_launcher_registered_yet(
        self, sessions_state_dir, monkeypatch
    ):
        """launcher未登録（SessionStart先行）: None"""
        _fake_ppid_chain(monkeypatch, {700: 650, 650: 660})
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        assert session_identity.resolve_identity_by_ancestry(pid=700) is None

    def test_returns_none_when_only_other_session_exists(
        self, sessions_state_dir, monkeypatch
    ):
        """他セッションが1件だけ存在し自launcher不在: None
        （argmin/相対比較案との差分を固定する最重要ケース。窓外にしか
        交差しない唯一の候補を「最も近い」という理由で選んではならない）
        """
        _fake_ppid_chain(monkeypatch, {800: 750, 750: 760})
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        _write_registration(sessions_dir, 900, "other-session", [751, 761])
        assert session_identity.resolve_identity_by_ancestry(pid=800) is None

    def test_rejects_same_tab_stale_launcher_sharing_only_upper_chain(
        self, sessions_state_dir, monkeypatch
    ):
        """同一タブ残存launcher（zsh以上のみ共有）: 棄却
        （現行コードではここが偽陽性になっていた）"""
        _fake_ppid_chain(
            monkeypatch, {1000: 950, 950: 960, 960: 970, 970: 980, 980: 990}
        )
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        # 前セッションの残存launcher: uv・claudeは別物だがzsh/login/host以上を共有
        _write_registration(sessions_dir, 1100, "stale-same-tab", [951, 961, 970, 980, 990])
        assert session_identity.resolve_identity_by_ancestry(pid=1000) is None

    def test_accepts_pid1_direct_claude_two_element_chain(
        self, sessions_state_dir, monkeypatch
    ):
        """pid 1直下のclaude（2要素チェーン、cron/launchd起動のheadless
        `claude -p`等）: 採用（個数閾値案との差分を固定。共有pidはclaude本体
        1個のみだが、窓内の位置としては正しく一致する）"""
        _fake_ppid_chain(monkeypatch, {1200: 1150, 1150: 1160})
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        _write_registration(sessions_dir, 1300, "headless-launcher", [1151, 1160])
        assert session_identity.resolve_identity_by_ancestry(pid=1200) == "headless-launcher"

    def test_nested_claude_both_directions_reject_the_other_session(
        self, sessions_state_dir, monkeypatch
    ):
        """入れ子claude: 外hook×内launcher・内hook×外launcherの両方向とも
        棄却される（それぞれ自分自身のlauncherだけを解決する）"""
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        _write_registration(sessions_dir, 2200, "outer-launcher", [1951, 1960])
        _write_registration(sessions_dir, 2300, "inner-launcher", [2051, 2060, 2070, 1960])

        # 外側hook: uv(1950) -> claude_outer(1960)
        _fake_ppid_chain(monkeypatch, {2000: 1950, 1950: 1960})
        assert session_identity.resolve_identity_by_ancestry(pid=2000) == "outer-launcher"

        # 内側hook: uv(2050) -> claude_inner(2060)（claude_innerの親は
        # さらに外側claude(1960)へ合流するが、窓2の内側には現れない）
        _fake_ppid_chain(monkeypatch, {2100: 2050, 2050: 2060})
        assert session_identity.resolve_identity_by_ancestry(pid=2100) == "inner-launcher"

    def test_picks_most_recent_on_same_claude_generation_handover(
        self, sessions_state_dir, monkeypatch
    ):
        """同一claude配下のlauncher世代交代（MCP再接続等でuvラッパーだけが
        変わる）: created_at最新が返ること（正当なtiebreakの仕様固定）"""
        _fake_ppid_chain(monkeypatch, {2500: 2450, 2450: 2460})
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        _write_registration(
            sessions_dir, 2600, "older-gen", [2451, 2460], created_at="2026-07-01T00:00:00Z"
        )
        _write_registration(
            sessions_dir, 2601, "newer-gen", [2452, 2460], created_at="2026-07-08T00:00:00Z"
        )
        assert session_identity.resolve_identity_by_ancestry(pid=2500) == "newer-gen"

    def test_returns_none_when_sessions_dir_missing(self, sessions_state_dir, monkeypatch):
        _fake_ppid_chain(monkeypatch, {300: 200})
        assert session_identity.resolve_identity_by_ancestry(pid=300) is None

    def test_returns_none_when_own_ancestors_empty(self, sessions_state_dir, monkeypatch):
        _fake_ppid_chain(monkeypatch, {})
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        _write_registration(sessions_dir, 400, "x", [1])
        assert session_identity.resolve_identity_by_ancestry(pid=999999) is None

    def test_skips_registration_whose_pid_is_dead(self, sessions_state_dir, monkeypatch):
        """窓内で交差しても登録元launcherのpidが死んでいれば候補から除外する"""
        _fake_ppid_chain(monkeypatch, {300: 200})
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: False)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        _write_registration(sessions_dir, 400, "dead-launcher", [200])
        assert session_identity.resolve_identity_by_ancestry(pid=300) is None

    def test_ignores_malformed_registration_file(self, sessions_state_dir, monkeypatch):
        _fake_ppid_chain(monkeypatch, {300: 200})
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        (sessions_dir / "launcher-400.json").write_text("not json", encoding="utf-8")
        assert session_identity.resolve_identity_by_ancestry(pid=300) is None

    def test_rejects_candidate_with_empty_ancestor_chain(
        self, sessions_state_dir, monkeypatch
    ):
        """登録ファイルのancestor_pidsが空リスト（launcherの親がpid 1直下、
        またはps失敗で記録時点から祖先を辿れなかった場合）でも、窓内の交差が
        取れないため素直に棄却されること（fail-close側に倒れることの固定）"""
        _fake_ppid_chain(monkeypatch, {300: 200})
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        _write_registration(sessions_dir, 400, "empty-chain-launcher", [])
        assert session_identity.resolve_identity_by_ancestry(pid=300) is None


@pytest.fixture
def cli_sessions_dir(tmp_path, monkeypatch):
    """cli_session.sessions_dir()（`~/.claude/sessions`相当）をtmp_pathに差し替える。"""
    cli_dir = tmp_path / "claude-sessions"
    cli_dir.mkdir()
    monkeypatch.setenv(cli_session.CLAUDE_SESSIONS_DIR_ENV, str(cli_dir))
    return cli_dir


def _write_cli_session(dir_path, pid, name="workspace-a2", session_id="cli-uuid-1"):
    (dir_path / f"{pid}.json").write_text(
        json.dumps({"pid": pid, "name": name, "sessionId": session_id}),
        encoding="utf-8",
    )


class TestFindLauncherRegistration:
    def test_returns_matching_registration(self, sessions_state_dir, monkeypatch):
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        (sessions_dir / "launcher-500.json").write_text(
            json.dumps({"session_id": "bridge-uuid-1", "pid": 500, "ancestor_pids": [600]}),
            encoding="utf-8",
        )
        entry = session_identity.find_launcher_registration("bridge-uuid-1")
        assert entry is not None
        assert entry["pid"] == 500
        assert entry["ancestor_pids"] == [600]

    def test_returns_none_when_no_match(self, sessions_state_dir, monkeypatch):
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        (sessions_dir / "launcher-500.json").write_text(
            json.dumps({"session_id": "other-bridge", "pid": 500, "ancestor_pids": []}),
            encoding="utf-8",
        )
        assert session_identity.find_launcher_registration("bridge-uuid-1") is None

    def test_returns_none_when_launcher_pid_dead(self, sessions_state_dir, monkeypatch):
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: False)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        (sessions_dir / "launcher-500.json").write_text(
            json.dumps({"session_id": "bridge-uuid-1", "pid": 500, "ancestor_pids": []}),
            encoding="utf-8",
        )
        assert session_identity.find_launcher_registration("bridge-uuid-1") is None

    def test_returns_none_when_sessions_dir_missing(self, sessions_state_dir):
        assert session_identity.find_launcher_registration("bridge-uuid-1") is None

    def test_ignores_malformed_registration_file(self, sessions_state_dir, monkeypatch):
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        (sessions_dir / "launcher-500.json").write_text("not json", encoding="utf-8")
        assert session_identity.find_launcher_registration("bridge-uuid-1") is None


class TestResolveCliSession:
    """bridge session id -> 呼び出し元 Claude Code CLI プロセスの解決。"""

    def test_resolves_via_ancestor_pid_chain(
        self, sessions_state_dir, cli_sessions_dir, monkeypatch
    ):
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        monkeypatch.setattr(cli_session, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        (sessions_dir / "launcher-500.json").write_text(
            json.dumps(
                {"session_id": "bridge-uuid-1", "pid": 500, "ancestor_pids": [600, 700]}
            ),
            encoding="utf-8",
        )
        _write_cli_session(cli_sessions_dir, 600, name="workspace-a2", session_id="cli-uuid-1")
        result = session_identity.resolve_cli_session("bridge-uuid-1")
        assert result == {
            "cli_pid": 600,
            "name": "workspace-a2",
            "cli_session_id": "cli-uuid-1",
            "cwd": None,
            "cli_status": None,
        }

    def test_returns_none_when_no_registration_matches(
        self, sessions_state_dir, cli_sessions_dir
    ):
        assert session_identity.resolve_cli_session("bridge-uuid-missing") is None

    def test_returns_none_when_launcher_pid_dead(
        self, sessions_state_dir, cli_sessions_dir, monkeypatch
    ):
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: False)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        (sessions_dir / "launcher-500.json").write_text(
            json.dumps({"session_id": "bridge-uuid-1", "pid": 500, "ancestor_pids": [600]}),
            encoding="utf-8",
        )
        _write_cli_session(cli_sessions_dir, 600)
        assert session_identity.resolve_cli_session("bridge-uuid-1") is None

    def test_returns_none_when_claude_sessions_dir_missing(
        self, sessions_state_dir, tmp_path, monkeypatch
    ):
        """~/.claude/sessions ディレクトリ自体が無くても例外にならずNoneを返す"""
        monkeypatch.setenv(
            cli_session.CLAUDE_SESSIONS_DIR_ENV, str(tmp_path / "does-not-exist")
        )
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        (sessions_dir / "launcher-500.json").write_text(
            json.dumps({"session_id": "bridge-uuid-1", "pid": 500, "ancestor_pids": [600]}),
            encoding="utf-8",
        )
        assert session_identity.resolve_cli_session("bridge-uuid-1") is None

    def test_prefers_launcher_pid_over_ancestors_when_both_resolve(
        self, sessions_state_dir, cli_sessions_dir, monkeypatch
    ):
        """launcher pid自身が先頭候補（ancestor_pidsより優先して解決される）"""
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        monkeypatch.setattr(cli_session, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        (sessions_dir / "launcher-500.json").write_text(
            json.dumps({"session_id": "bridge-uuid-1", "pid": 500, "ancestor_pids": [600]}),
            encoding="utf-8",
        )
        _write_cli_session(cli_sessions_dir, 500, name="launcher-pid-session")
        _write_cli_session(cli_sessions_dir, 600, name="ancestor-session")
        result = session_identity.resolve_cli_session("bridge-uuid-1")
        assert result["name"] == "launcher-pid-session"



def fake_ps(monkeypatch, table: dict[int, tuple[int, str]]):
    """{pid: (ppid, 実行ファイルパス)} で親pid（_get_ppid）と `ps -o comm=`（subprocess 境界）を差し替える。

    表に無い pid はプロセス不在として扱う（ppid は None、comm は returncode=1。実際の `ps` と同じ）。
    """
    import subprocess

    _fake_ppid_chain(monkeypatch, {pid: ppid for pid, (ppid, _) in table.items()})

    def fake_run(args, **kwargs):
        pid = int(args[-1])
        if args[:2] == ["ps", "-o"] and pid in table:
            _, comm = table[pid]
            return subprocess.CompletedProcess(args, 0, stdout=f"{comm}\n", stderr="")
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="")

    monkeypatch.setattr(session_identity.subprocess, "run", fake_run)


# Claude Code の Bash ツールから `codex exec` を起動したときのプロセス木:
# launcher(500) <- uv(501) <- codex(502) <- zsh(503) <- claude(504) <- login(505)
CODEX_NESTED_UNDER_CLAUDE = {
    500: (501, "/Users/u/products/calm/.venv/bin/python"),
    501: (502, "/opt/homebrew/bin/uv"),
    502: (503, "/opt/homebrew/Caskroom/codex/0.149.0/bin/codex"),
    503: (504, "/bin/zsh"),
    504: (505, "claude"),
    505: (1, "login"),
}


class TestDetectHarnessByAncestry:
    """祖先 pid 列から、最も近いエージェント CLI の種別を判定する。

    Claude Code の Bash ツールから `codex exec` を起動した入れ子構成では、
    Codex 側 launcher の祖先に Codex 本体と、その外側の Claude Code 本体の
    両方が現れる。近い側（Codex）を採用しなければならない。
    """

    def test_codex_nested_under_claude_code_resolves_to_codex(
        self, cli_sessions_dir, monkeypatch
    ):
        monkeypatch.setattr(cli_session, "is_process_alive", lambda pid: True)
        fake_ps(monkeypatch, CODEX_NESTED_UNDER_CLAUDE)
        _write_cli_session(cli_sessions_dir, 504, name="parent-claude")
        chain = session_identity.ancestor_pids(500)
        assert chain == [501, 502, 503, 504, 505]
        assert session_identity.detect_harness_by_ancestry(chain) == "codex"

    def test_claude_code_nested_under_codex_resolves_to_claude_code(
        self, cli_sessions_dir, monkeypatch
    ):
        # launcher(500) <- uv(501) <- claude(502) <- zsh(503) <- codex(504)
        monkeypatch.setattr(cli_session, "is_process_alive", lambda pid: True)
        fake_ps(
            monkeypatch,
            {501: (502, "uv"), 502: (503, "claude"), 503: (504, "zsh"), 504: (1, "codex")},
        )
        _write_cli_session(cli_sessions_dir, 502, name="child-claude")
        assert (
            session_identity.detect_harness_by_ancestry([501, 502, 503, 504])
            == "claude_code"
        )

    def test_claude_code_detected_by_process_name_without_session_file(
        self, cli_sessions_dir, monkeypatch
    ):
        """CLI の session file が未作成でも、プロセス名で Claude Code と判定する"""
        fake_ps(
            monkeypatch,
            {501: (502, "uv"), 502: (503, "/Users/u/.local/bin/claude"), 503: (1, "codex")},
        )
        assert (
            session_identity.detect_harness_by_ancestry([501, 502, 503])
            == "claude_code"
        )

    @pytest.mark.parametrize(
        "comm",
        [
            "codex",
            "/opt/homebrew/Caskroom/codex/0.149.0/bin/codex",
            "/usr/lib/node_modules/@openai/codex/vendor/aarch64-apple-darwin/codex/codex",
            "codex-aarch64-apple-darwin",
            # Linux の ps comm は15文字で切り詰められる
            "codex-x86_64-un",
        ],
    )
    def test_recognizes_codex_process_name_variants(
        self, cli_sessions_dir, monkeypatch, comm
    ):
        fake_ps(monkeypatch, {501: (502, "uv"), 502: (1, comm)})
        assert session_identity.detect_harness_by_ancestry([501, 502]) == "codex"

    def test_codex_helper_process_is_not_codex_cli(self, cli_sessions_dir, monkeypatch):
        fake_ps(monkeypatch, {501: (1, "codex-code-mode-host")})
        assert session_identity.detect_harness_by_ancestry([501]) is None

    def test_returns_none_when_no_cli_ancestor(self, cli_sessions_dir, monkeypatch):
        fake_ps(monkeypatch, {501: (502, "uv"), 502: (1, "zsh")})
        assert session_identity.detect_harness_by_ancestry([501, 502]) is None


class TestCodexNestedUnderClaudeCode:
    """Claude Code 配下で起動された Codex の launcher が、外側の Claude Code
    セッションとして解決されない（帰属の付け替えが起きない）ことの回帰テスト。
    """

    def test_registration_records_codex_harness(
        self, sessions_state_dir, cli_sessions_dir, monkeypatch
    ):
        monkeypatch.setattr(cli_session, "is_process_alive", lambda pid: True)
        fake_ps(monkeypatch, CODEX_NESTED_UNDER_CLAUDE)
        _write_cli_session(cli_sessions_dir, 504, name="parent-claude")
        path = session_identity.register_launcher_session("codex-bridge", pid=500)
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["harness"] == "codex"
        assert data["ancestor_pids"] == [501, 502, 503, 504, 505]

    def test_explicit_harness_is_recorded_as_is(
        self, sessions_state_dir, cli_sessions_dir, monkeypatch
    ):
        fake_ps(monkeypatch, {})
        path = session_identity.register_launcher_session(
            "codex-bridge", pid=500, harness="codex"
        )
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["harness"] == "codex"

    def test_codex_bridge_is_not_resolved_to_parent_claude_code_session(
        self, sessions_state_dir, cli_sessions_dir, monkeypatch
    ):
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        monkeypatch.setattr(cli_session, "is_process_alive", lambda pid: True)
        fake_ps(monkeypatch, CODEX_NESTED_UNDER_CLAUDE)
        _write_cli_session(
            cli_sessions_dir, 504, name="parent-claude", session_id="parent-cli-uuid"
        )
        session_identity.register_launcher_session("codex-bridge", pid=500)
        assert session_identity.resolve_cli_session("codex-bridge") is None

    def test_claude_code_bridge_still_resolves_to_its_cli(
        self, sessions_state_dir, cli_sessions_dir, monkeypatch
    ):
        """入れ子でない Claude Code 配下の launcher は従来通り CLI へ解決される"""
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        monkeypatch.setattr(cli_session, "is_process_alive", lambda pid: True)
        fake_ps(
            monkeypatch,
            {500: (501, "python"), 501: (504, "uv"), 504: (505, "claude"), 505: (1, "login")},
        )
        _write_cli_session(
            cli_sessions_dir, 504, name="workspace-a2", session_id="cli-uuid-1"
        )
        session_identity.register_launcher_session("claude-bridge", pid=500)
        result = session_identity.resolve_cli_session("claude-bridge")
        assert result is not None
        assert (result["cli_pid"], result["cli_session_id"]) == (504, "cli-uuid-1")

    def test_legacy_registration_without_harness_keeps_ancestor_resolution(
        self, sessions_state_dir, cli_sessions_dir, monkeypatch
    ):
        """harness フィールドを持たない旧 launcher の登録は従来通り解決する"""
        monkeypatch.setattr(session_identity, "is_process_alive", lambda pid: True)
        monkeypatch.setattr(cli_session, "is_process_alive", lambda pid: True)
        sessions_dir = sessions_state_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        (sessions_dir / "launcher-500.json").write_text(
            json.dumps({"session_id": "bridge-uuid-1", "pid": 500, "ancestor_pids": [600]}),
            encoding="utf-8",
        )
        _write_cli_session(cli_sessions_dir, 600, name="workspace-a2")
        result = session_identity.resolve_cli_session("bridge-uuid-1")
        assert result is not None and result["name"] == "workspace-a2"


class TestNearestAgentCliPid:
    """最も近いエージェントCLIの祖先だけを選ぶ（外側の起動元シェル等は選ばない）。"""

    def test_picks_nearest_cli_skipping_non_cli_ancestors(self, monkeypatch):
        names = {10: "uv", 20: "claude", 30: "zsh", 40: "claude"}
        monkeypatch.setattr(session_identity.cli_session, "read_cli_session", lambda pid: None)
        monkeypatch.setattr(session_identity, "_get_process_name", lambda pid: names.get(pid))
        assert session_identity.nearest_agent_cli_pid([10, 20, 30, 40]) == 20

    def test_detects_codex(self, monkeypatch):
        names = {10: "uv", 20: "codex"}
        monkeypatch.setattr(session_identity.cli_session, "read_cli_session", lambda pid: None)
        monkeypatch.setattr(session_identity, "_get_process_name", lambda pid: names.get(pid))
        assert session_identity.nearest_agent_cli_pid([10, 20]) == 20

    def test_none_when_no_cli(self, monkeypatch):
        monkeypatch.setattr(session_identity.cli_session, "read_cli_session", lambda pid: None)
        monkeypatch.setattr(session_identity, "_get_process_name", lambda pid: "zsh")
        assert session_identity.nearest_agent_cli_pid([10, 20]) is None
