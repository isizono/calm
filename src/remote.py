"""リモートMCPサーバー（GitHub OAuth認証付き）

mount方式でmain.pyのmcpインスタンスを取り込み、
GitHub OAuth認証付きの別サーバーとして起動する。取り込むのはMCPのツール等だけで、
main.pyのHTTPルート（/api/asks 等、localhost前提で認証なし）は公開しない。
MCP指示文はmountでは引き継がれないため、main.pyと同じbuild_instructions()のリモート向けの版で渡す。

環境変数:
    GITHUB_CLIENT_ID: GitHub OAuth AppのClient ID
    GITHUB_CLIENT_SECRET: GitHub OAuth AppのClient Secret
    CALM_BASE_URL: 公開URL（例: https://cc-memory.example.com）。このホスト宛のリクエストを受け付ける
    CALM_ALLOWED_USERS: 許可するGitHubユーザー名（カンマ区切り、例: "alice,bob"）
    CALM_REMOTE_PORT: リモートサーバーのポート（デフォルト: 8001）

    CALM_ 系は旧名（CCM_ / CC_MEMORY_）へのフォールバックが効く（src/env_compat.py）。
"""
import logging
import os
import signal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import fastmcp
from fastmcp import FastMCP
from fastmcp.server.auth.providers.github import GitHubProvider

from src.db import init_database, refresh_planner_stats, verify_sqlite_vec
from src.env_compat import env_get, env_names
from src.main import build_instructions, run_startup_tasks, serve_instructions_to
from src.main import mcp as internal_mcp
from src.services import unattended_pickup

logger = logging.getLogger(__name__)

REMOTE_PORT = int(env_get("CALM_REMOTE_PORT", "8001"))


def _require_env(key: str) -> str:
    value = os.environ.get(key)
    if not value:
        raise SystemExit(f"環境変数 {key} が未設定です")
    return value


def _require_calm_env(name: str) -> str:
    """CALM_ 系の環境変数を旧名フォールバック込みで必須読みする。"""
    value = env_get(name)
    if not value:
        candidates = " / ".join(env_names(name))
        raise SystemExit(f"環境変数 {candidates} がいずれも未設定です")
    return value


def _parse_allowed_users(raw: str) -> frozenset[str]:
    return frozenset(u.strip().lower() for u in raw.split(",") if u.strip())


class RestrictedGitHubProvider(GitHubProvider):
    """許可リストに基づいてGitHubユーザーを制限するプロバイダー"""

    def __init__(self, *, allowed_users: frozenset[str], **kwargs):
        super().__init__(**kwargs)
        self._allowed_users = allowed_users

    async def verify_token(self, token: str):
        access_token = await super().verify_token(token)
        if access_token is None:
            return None
        login = access_token.claims.get("login")
        if login is None or login.lower() not in self._allowed_users:
            logger.warning("Rejected user: %s (not in allowed_users)", login)
            return None
        return access_token


class _RemoteFastMCP(FastMCP):
    """mount先のHTTPルートを公開しないリモートサーバー。

    fastmcpはmountした内側サーバーの custom_route（main.pyの /api/asks・
    /session/register・/health など）も親のHTTPアプリに足す。だが認証が掛かるのは
    MCPの口（/mcp）だけで、custom_route は素通りになる。main.py のそれらは
    localhost から認証なしで叩かれる前提で作られており（ローカルでは Host ヘッダを
    TrustedHost で絞っているが、その仕組みもリモートには付かない）、公開すると
    ask の閲覧・回答・取り下げを誰でもできてしまう。

    リモートが公開するのは、自分自身に登録したルート（認証まわりを含む）と /mcp だけにする。

    fastmcp 3.2.0 の非公開メソッド `_get_additional_http_routes`（mount先のルートを
    再帰で集める。server/mixins/transport.py）を上書きしている。名前や挙動が変わると
    上書きが効かなくなるので、tests/unit/test_remote.py の TestRemoteHttpRoutes が
    実際のルート一覧と応答コードで確かめる。
    """

    def _get_additional_http_routes(self):
        return list(self._additional_http_routes)


def create_remote_server() -> FastMCP:
    """認証付きリモートサーバーを作成する"""
    allowed_users = _parse_allowed_users(_require_calm_env("CALM_ALLOWED_USERS"))

    auth = RestrictedGitHubProvider(
        allowed_users=allowed_users,
        client_id=_require_env("GITHUB_CLIENT_ID"),
        client_secret=_require_env("GITHUB_CLIENT_SECRET"),
        base_url=_require_calm_env("CALM_BASE_URL"),
    )

    # mountはツールを取り込むが、内側のサーバーの指示文は引き継がない。コネクタは
    # hookもrulesファイルも持たないので、ローカルと同じ組み立て関数から、hookに頼らない
    # 頼み方を足したリモート向けの版を渡す
    remote = _RemoteFastMCP("calm-remote", auth=auth, instructions=build_instructions(remote=True))
    remote.mount(internal_mcp)
    from src.middleware import warning_middleware

    warning_middleware.HOOKS_CARRY_STOPS = False
    serve_instructions_to(remote)
    import src.main as calm_main
    from src.middleware.hookless_instructions_middleware import (
        HooklessInstructionsMiddleware,
    )
    from src.middleware.rule_update_middleware import RuleBaselineMiddleware

    remote.add_middleware(RuleBaselineMiddleware(calm_main.guide_for))
    remote.add_middleware(
        HooklessInstructionsMiddleware(
            lambda: calm_main.build_instructions_with_habits(calm_main._always_habits, remote=True, hookless=True)
        )
    )
    return remote


def _public_url_guard(base_url: str) -> dict[str, Any]:
    """公開URLのホストと自分のOriginを、fastmcpのHost/Origin検査に通す引数を返す。

    localhostで待ち受けるサーバーに対して、fastmcpはlocalhost以外のHostヘッダを421で断る。
    トンネルやリバースプロキシは公開ホスト名をそのまま渡すので、許可しないと外から1つもつながらない。
    明示した引数は環境変数 FASTMCP_HTTP_ALLOWED_* を上書きするため、その値も引き継ぐ。
    """
    url = urlsplit(base_url)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise SystemExit(f"CALM_BASE_URL は https://ホスト名 の形で書いてください: {base_url}")
    settings = fastmcp.settings
    return {
        "allowed_hosts": [*(settings.http_allowed_hosts or []), url.hostname],
        "allowed_origins": [*(settings.http_allowed_origins or []), f"{url.scheme}://{url.netloc}"],
    }


def _serve(server: FastMCP) -> None:
    server.run(
        transport="streamable-http",
        host="127.0.0.1",
        port=REMOTE_PORT,
        **_public_url_guard(_require_calm_env("CALM_BASE_URL")),
    )


def _start_staleness_watchdog() -> None:
    """古い版のまま動き続けないよう、手元サーバーと同じ陳腐化検知を回す。

    プラグイン更新（installPathの付け替え）か、起動元のファイル内容の変化を
    検知したら、処理中のリクエストが捌けてから自分を止める。起こし直しと
    新しい版の解決は常駐管理側（launchdのKeepAliveと起動スクリプト）に任せる。
    CALM_STALENESS_CHECK_INTERVAL_SEC=0 で無効化できる。
    """
    from src.infra.inflight import shutdown_when_idle
    from src.infra.staleness_watchdog import StalenessWatchdog

    def _send() -> None:
        logger.info("Shutdown triggered by staleness watchdog, sending SIGINT")
        signal.raise_signal(signal.SIGINT)

    StalenessWatchdog(
        project_root=Path(__file__).resolve().parent.parent,
        shutdown_callback=lambda: shutdown_when_idle(_send),
    ).start()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    verify_sqlite_vec()
    init_database()
    refresh_planner_stats()

    from src.config import removed_settings_in_use

    for _name, _note in removed_settings_in_use():
        logger.warning("%sは設定されているが読まない: %s", _name, _note)

    run_startup_tasks(heal_habit_projection=False)
    unattended_pickup.enable()

    server = create_remote_server()
    _start_staleness_watchdog()
    logger.info(f"Starting remote server on port {REMOTE_PORT}")
    _serve(server)
