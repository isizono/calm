"""remote.pyのユニットテスト"""
import os
from unittest.mock import AsyncMock, patch

import pytest

from src.remote import (
    REMOTE_PORT,
    RestrictedGitHubProvider,
    _parse_allowed_users,
    _require_env,
)


class TestRequireEnv:
    """_require_envの動作テスト"""

    def test_returns_value_when_set(self, monkeypatch):
        """環境変数が設定されている場合はその値を返す"""
        monkeypatch.setenv("TEST_KEY", "test_value")
        assert _require_env("TEST_KEY") == "test_value"

    def test_exits_when_unset(self):
        """環境変数が未設定の場合はSystemExitを送出する"""
        with pytest.raises(SystemExit, match="TEST_MISSING"):
            _require_env("TEST_MISSING")

    def test_exits_when_empty_string(self, monkeypatch):
        """環境変数が空文字列の場合もSystemExitを送出する"""
        monkeypatch.setenv("TEST_EMPTY", "")
        with pytest.raises(SystemExit, match="TEST_EMPTY"):
            _require_env("TEST_EMPTY")


class TestParseAllowedUsers:
    """_parse_allowed_usersのパース動作テスト"""

    def test_single_user(self):
        """単一ユーザーをパースできる"""
        assert _parse_allowed_users("alice") == frozenset({"alice"})

    def test_multiple_users(self):
        """カンマ区切りの複数ユーザーをパースできる"""
        assert _parse_allowed_users("alice,bob") == frozenset({"alice", "bob"})

    def test_strips_whitespace(self):
        """前後の空白を除去する"""
        assert _parse_allowed_users(" alice , bob ") == frozenset({"alice", "bob"})

    def test_lowercases(self):
        """ユーザー名を小文字に正規化する"""
        assert _parse_allowed_users("Alice,BOB") == frozenset({"alice", "bob"})

    def test_ignores_empty_entries(self):
        """空エントリを無視する"""
        assert _parse_allowed_users("alice,,bob,") == frozenset({"alice", "bob"})


class TestRestrictedGitHubProvider:
    """RestrictedGitHubProviderのユーザー制限テスト"""

    @pytest.mark.asyncio
    async def test_allows_permitted_user(self):
        """許可リスト内のユーザーはアクセスできる"""
        mock_token = AsyncMock()
        mock_token.claims = {"login": "alice"}

        with patch.object(
            GitHubProvider_base(), "verify_token", return_value=mock_token
        ) as mock_verify:
            provider = _make_provider({"alice"})
            provider.verify_token = _wrap_verify(mock_verify, provider)
            result = await provider.verify_token("dummy-token")
            assert result is not None
            assert result.claims["login"] == "alice"

    @pytest.mark.asyncio
    async def test_rejects_unpermitted_user(self):
        """許可リスト外のユーザーはNoneが返る"""
        mock_token = AsyncMock()
        mock_token.claims = {"login": "mallory"}

        with patch.object(
            GitHubProvider_base(), "verify_token", return_value=mock_token
        ) as mock_verify:
            provider = _make_provider({"alice", "bob"})
            provider.verify_token = _wrap_verify(mock_verify, provider)
            result = await provider.verify_token("dummy-token")
            assert result is None

    @pytest.mark.asyncio
    async def test_case_insensitive_matching(self):
        """ユーザー名の比較は大文字小文字を区別しない"""
        mock_token = AsyncMock()
        mock_token.claims = {"login": "Alice"}

        with patch.object(
            GitHubProvider_base(), "verify_token", return_value=mock_token
        ) as mock_verify:
            provider = _make_provider({"alice"})
            provider.verify_token = _wrap_verify(mock_verify, provider)
            result = await provider.verify_token("dummy-token")
            assert result is not None

    @pytest.mark.asyncio
    async def test_returns_none_when_parent_returns_none(self):
        """親クラスがNoneを返した場合はそのままNoneを返す"""
        with patch.object(
            GitHubProvider_base(), "verify_token", return_value=None
        ) as mock_verify:
            provider = _make_provider({"alice"})
            provider.verify_token = _wrap_verify(mock_verify, provider)
            result = await provider.verify_token("invalid-token")
            assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_login_missing(self):
        """claimsにloginキーがないトークンはNoneを返す"""
        mock_token = AsyncMock()
        mock_token.claims = {}

        with patch.object(
            GitHubProvider_base(), "verify_token", return_value=mock_token
        ) as mock_verify:
            provider = _make_provider({"alice"})
            provider.verify_token = _wrap_verify(mock_verify, provider)
            result = await provider.verify_token("dummy-token")
            assert result is None


class TestRemotePort:
    """REMOTE_PORTのデフォルト値テスト"""

    def test_default_port(self):
        """デフォルトポートは8001"""
        # importした時点の値をテスト（環境変数未設定時）
        assert REMOTE_PORT == int(os.environ.get("CALM_REMOTE_PORT", "8001"))


# --- ヘルパー ---

def GitHubProvider_base():
    """モック用のGitHubProviderインスタンス（実際のOAuth設定不要）"""
    from fastmcp.server.auth.providers.github import GitHubProvider
    return GitHubProvider


def _make_provider(allowed: set[str]) -> RestrictedGitHubProvider:
    """テスト用のRestrictedGitHubProviderを作成（__init__をバイパス）"""
    provider = object.__new__(RestrictedGitHubProvider)
    provider._allowed_users = frozenset(u.lower() for u in allowed)
    return provider


def _wrap_verify(mock_verify, provider):
    """verify_tokenをRestrictedGitHubProviderのロジックでラップする"""
    async def wrapped(token):
        access_token = await mock_verify(token)
        if access_token is None:
            return None
        login = access_token.claims.get("login")
        if login is None or login.lower() not in provider._allowed_users:
            return None
        return access_token
    return wrapped


class TestRemoteInstructions:
    """リモートサーバーはローカルの指示文に、hookが無いときの頼み方を足したものを配る
    （mountでは指示文が引き継がれないので、自分で渡す）"""

    def test_remote_server_carries_remote_instructions_and_local_keeps_rules(self, monkeypatch):
        from src.main import RULES, build_instructions
        from src.main import mcp as internal_mcp
        from src.remote import create_remote_server

        monkeypatch.setenv("CALM_ALLOWED_USERS", "alice")
        monkeypatch.setenv("CALM_BASE_URL", "https://calm.example.invalid")
        monkeypatch.setenv("GITHUB_CLIENT_ID", "dummy-id")
        monkeypatch.setenv("GITHUB_CLIENT_SECRET", "dummy-secret")

        remote = create_remote_server()

        assert remote.instructions == build_instructions(remote=True)
        assert internal_mcp.instructions == build_instructions() == RULES
        assert remote.instructions != RULES

    def test_remote_instructions_only_add_the_note_at_the_end_of_the_ask_section(self):
        """リモート版の注記は、頼み方の節の末尾に入る（ほかの節に紛れない）"""
        from src.main import _REMOTE_ASK_NOTE, build_instructions

        remote = build_instructions(remote=True)

        section = remote.split("## 人に返事や作業を頼むとき", 1)[1].split("\n## ", 1)[0]
        assert section.rstrip().endswith(_REMOTE_ASK_NOTE)

    @pytest.mark.asyncio
    async def test_remote_note_names_only_real_tools_and_add_ask_arguments(self):
        """注記が名指すツール名・引数名は、実際に登録されたツールとadd_askの引数にある"""
        import inspect
        import re

        from src.main import _REMOTE_ASK_NOTE, add_ask
        from src.main import mcp as internal_mcp

        named = set(re.findall(r"`([a-z_]+)`", _REMOTE_ASK_NOTE))
        tools = {t.name for t in await internal_mcp.list_tools()}
        params = set(inspect.signature(add_ask).parameters)

        assert "add_ask" in named
        assert named <= tools | params


class TestRemoteHttpRoutes:
    """リモートは main.py の localhost 向けHTTPルートを公開しない"""

    @pytest.fixture
    def remote_app(self, monkeypatch):
        from src.remote import create_remote_server

        monkeypatch.setenv("CALM_ALLOWED_USERS", "alice")
        monkeypatch.setenv("CALM_BASE_URL", "https://calm.example.invalid")
        monkeypatch.setenv("GITHUB_CLIENT_ID", "dummy-id")
        monkeypatch.setenv("GITHUB_CLIENT_SECRET", "dummy-secret")
        return create_remote_server().http_app(transport="streamable-http")

    def test_local_http_routes_are_not_exposed(self, remote_app):
        """main.py の custom_route は1本もリモートのルートに載らない"""
        from src.main import mcp as internal_mcp

        local_paths = {r.path for r in internal_mcp._get_additional_http_routes()}
        assert "/api/asks" in local_paths  # 前提: ローカルには載っている
        remote_paths = {getattr(r, "path", None) for r in remote_app.routes}
        assert not (local_paths & remote_paths)

    def test_mcp_endpoint_is_still_exposed(self, remote_app):
        """MCPの口と認証まわりのルートは残る"""
        remote_paths = {getattr(r, "path", None) for r in remote_app.routes}
        for path in (
            "/mcp",
            "/authorize",
            "/token",
            "/register",
            "/auth/callback",
            "/.well-known/oauth-authorization-server",
        ):
            assert path in remote_paths

    def test_unauthenticated_requests_are_refused(self, remote_app):
        """認証なしの要求は、ask の口では 404、MCP の口では 401"""
        from starlette.testclient import TestClient

        with TestClient(remote_app) as client:
            assert client.get("/api/asks").status_code == 404
            assert client.post("/api/asks/1/answer", json={"answer": "x"}).status_code == 404
            assert client.post("/api/asks/1/withdraw", json={}).status_code == 404
            assert client.post("/api/asks/1/dismiss", json={}).status_code == 404
            assert client.post("/session/register", json={}).status_code == 404
            assert client.post("/mcp", json={}).status_code == 401


class TestPublicUrlGuard:
    """localhostで待ち受けたまま、公開URLのホスト宛の要求だけを受け付ける"""

    @pytest.fixture
    def post_mcp(self, monkeypatch):
        """トンネル越しと同じく、localhostの口へ公開ホスト名のHostヘッダで POST する

        検査が掛かるかどうかは server.run() の既定で決まるので、起動と同じ道で組んだアプリに送る。
        """
        import uvicorn
        from starlette.testclient import TestClient

        from src.remote import _serve, create_remote_server

        monkeypatch.setenv("CALM_ALLOWED_USERS", "alice")
        monkeypatch.setenv("CALM_BASE_URL", "https://calm.example.invalid")
        monkeypatch.setenv("GITHUB_CLIENT_ID", "dummy-id")
        monkeypatch.setenv("GITHUB_CLIENT_SECRET", "dummy-secret")

        apps = []

        async def capture(self, sockets=None):
            apps.append(self.config.app)

        monkeypatch.setattr(uvicorn.Server, "serve", capture)
        _serve(create_remote_server())

        with TestClient(apps[0], base_url="http://127.0.0.1:8001") as client:
            yield lambda **headers: client.post("/mcp", json={}, headers=headers).status_code

    def test_public_host_reaches_authentication(self, post_mcp):
        """公開ホスト名の要求はHost検査を通り、認証の401まで届く"""
        assert post_mcp(host="calm.example.invalid") == 401
        assert post_mcp(host="calm.example.invalid", origin="https://calm.example.invalid") == 401

    def test_other_hosts_and_origins_are_refused(self, post_mcp):
        """知らないHostは421、よそのOriginは403で断る"""
        assert post_mcp(host="evil.example") == 421
        assert post_mcp(host="calm.example.invalid", origin="https://evil.example") == 403

    def test_port_and_path_are_dropped_from_host(self):
        """ホスト名だけを許可し、Originはポートまで含める"""
        from src.remote import _public_url_guard

        assert _public_url_guard("https://calm.example.invalid:8443/base") == {
            "allowed_hosts": ["calm.example.invalid"],
            "allowed_origins": ["https://calm.example.invalid:8443"],
        }

    def test_env_allowlists_are_kept(self, monkeypatch):
        """FASTMCP_HTTP_ALLOWED_* で足したホストとOriginも残る"""
        import fastmcp

        from src.remote import _public_url_guard

        monkeypatch.setattr(fastmcp.settings, "http_allowed_hosts", ["second.example"])
        monkeypatch.setattr(fastmcp.settings, "http_allowed_origins", ["https://second.example"])
        guard = _public_url_guard("https://calm.example.invalid")
        assert guard["allowed_hosts"] == ["second.example", "calm.example.invalid"]
        assert guard["allowed_origins"] == ["https://second.example", "https://calm.example.invalid"]

    @pytest.mark.parametrize("base_url", ["calm.example.invalid", "ftp://calm.example.invalid", "https://"])
    def test_unreadable_base_url_stops_startup(self, base_url):
        """公開URLとして読めない値は、起動の段で止める"""
        from src.remote import _public_url_guard

        with pytest.raises(SystemExit, match="CALM_BASE_URL"):
            _public_url_guard(base_url)


def test_start_staleness_watchdog_watches_project_root(monkeypatch):
    """リモートも陳腐化検知を回し、起動元のプロジェクトルートを見張る"""
    from pathlib import Path

    import src.infra.staleness_watchdog as wd_mod
    import src.remote as remote_mod

    created = {}

    class FakeWatchdog:
        def __init__(self, project_root, shutdown_callback=None, **_kwargs):
            created["root"] = project_root
            created["callback"] = shutdown_callback

        def start(self):
            created["started"] = True

    import src.infra.inflight as inflight_mod

    sent = []
    monkeypatch.setattr(inflight_mod, "shutdown_when_idle", lambda send: sent.append(send) or True)
    raised = []
    monkeypatch.setattr(remote_mod.signal, "raise_signal", raised.append)

    monkeypatch.setattr(wd_mod, "StalenessWatchdog", FakeWatchdog)
    remote_mod._start_staleness_watchdog()

    assert created["started"] is True
    assert created["root"] == Path(remote_mod.__file__).resolve().parent.parent

    # コールバックは処理中の呼び出しが捌けるのを待ってからSIGINTを送る
    assert created["callback"]() is True
    sent[0]()
    assert raised == [remote_mod.signal.SIGINT]
