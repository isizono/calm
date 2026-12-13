"""手元のCALMサーバーを、ボードを開いている間だけ起こしておく。

CALMの手元サーバーはClaude Codeのセッションが1つも無いと30秒ほどで自分から
止まる。ボードだけを開いたとき（Claudeを閉じている夜など）にも使えるよう、
手元のサーバー（localhost / 127.0.0.1 の既定ポート）につなぐ場合に限って次をする。

- `/session/register` に `ledger: false` で登録し、一定間隔で登録し直して
  サーバーが止まらないようにする。セッション台帳には行を作らない
- サーバーが動いていなければ起こす。起こすのはプラグインのインストール先の版
  だけ（本番のDBを開くのは配備された版でなければならない）。インストール先が
  見つからなければ起こさず、動いているサーバーに登録するだけにする
- 終了時に登録を解除する（他にセッションが無ければ、サーバーは猶予後に止まる）
"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from src.http_config import HTTP_PORT
from src.infra.plugin_install import checkout_plugin_key, resolve_installed_root_for_key

REREGISTER_INTERVAL_SECONDS = 20.0
_TIMEOUT_SECONDS = 5.0
_LOCAL_HOSTS = ("localhost", "127.0.0.1")
REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def is_local_server(base_url: str) -> bool:
    """手元の既定サーバー（localhost / 127.0.0.1 の既定ポート）を指すか。"""
    parsed = urllib.parse.urlsplit(base_url)
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return False
    return parsed.scheme == "http" and parsed.hostname in _LOCAL_HOSTS and port == HTTP_PORT


def installed_plugin_root(repo_root: Path) -> Path | None:
    """このリポジトリのプラグインがインストールされている場所（venv済みのとき）。"""
    key = checkout_plugin_key(repo_root)
    installed = resolve_installed_root_for_key(key) if key else None
    if installed is None or not (installed / ".venv" / "bin" / "python").exists():
        return None
    return installed


class ServerKeeper:
    def __init__(
        self,
        base_url: str,
        interval: float = REREGISTER_INTERVAL_SECONDS,
        start_root: Path | None = None,
        name: str = "ask-board",
    ) -> None:
        """start_rootはサーバーを起こすときの起動元。省略時はプラグインのインストール先。
        nameはサーバーに登録するときの識別子の頭（どのボードが開いているか見分ける）。"""
        self.base_url = base_url.rstrip("/")
        self.enabled = is_local_server(self.base_url)
        self.interval = interval
        self.start_root = start_root if start_root is not None else installed_plugin_root(REPO_ROOT)
        self.name = name
        self.session_id = f"{name}-{uuid.uuid4()}"
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def can_start(self) -> bool:
        return self.enabled and self.start_root is not None

    def ensure(self) -> bool:
        """登録する。サーバーが動いていなければ（起こせるなら）起こしてから登録する。

        起動待ち（最大30秒ほど）はロックの外でする。ロックは登録と解除のPOSTの
        順序だけを守る。起動待ちの間に stop() されたら、起こした後でも登録しない。
        """
        if not self.enabled:
            return False
        if self._register_unless_stopped():
            return True
        if self.start_root is None or self._stop.is_set():
            return False
        # 遅延import: launcherは読み込み時に環境変数を読むので、必要になるまで触らない
        from src import launcher

        if not launcher._ensure_server_running(root=(self.start_root, "installed")):
            return False
        return self._register_unless_stopped()

    def _register_unless_stopped(self) -> bool:
        with self._lock:
            if self._stop.is_set():
                return False
            return self._register()

    def start(self) -> None:
        """登録し直しを背後で回し始める。"""
        if not self.enabled or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name=f"{self.name}-keeper", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """登録し直しを止め、登録を解除する。"""
        if not self.enabled:
            return
        self._stop.set()
        # 進行中の登録が解除の後に届かないよう、登録のPOSTが終わるのを待ってから解除する
        with self._lock:
            self._post("/session/unregister", {"session_id": self.session_id})

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.ensure()
            except Exception:  # noqa: BLE001 背後の見張りは落とさない。次の周回でやり直す
                pass

    def _register(self) -> bool:
        return self._post("/session/register", {"session_id": self.session_id, "ledger": False})

    def _post(self, path: str, body: dict) -> bool:
        request = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=_TIMEOUT_SECONDS) as response:
                return 200 <= response.status < 300
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            return False
