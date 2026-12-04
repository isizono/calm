"""askボードのサーバー見張り（登録・起動元の選び方）のテスト。

サーバー側は外部境界なので、同じプロセス内のHTTPサーバーで受け取ったリクエストを記録する。
サーバーの起動（launcherのプロセス起動）も外部境界として差し替える。
"""
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src import launcher
from src.ask_board import server_keeper as keeper_module
from src.ask_board.server_keeper import ServerKeeper, is_local_server


class _Recorder:
    def __init__(self, port: int = 0) -> None:
        self.requests: list[tuple[str, dict]] = []
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                recorder.requests.append((self.path, json.loads(self.rfile.read(length))))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def recorder(monkeypatch):
    r = _Recorder()
    monkeypatch.setattr(keeper_module, "HTTP_PORT", r.port)
    yield r
    r.close()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_keeper_registers_without_a_ledger_row_and_unregisters_on_stop(recorder):
    keeper = ServerKeeper(f"http://localhost:{recorder.port}", start_root=None)
    assert keeper.ensure() is True
    keeper.stop()
    assert recorder.requests == [
        ("/session/register", {"session_id": keeper.session_id, "ledger": False}),
        ("/session/unregister", {"session_id": keeper.session_id}),
    ]


def test_keeper_does_not_register_again_after_stop(recorder):
    keeper = ServerKeeper(f"http://127.0.0.1:{recorder.port}", start_root=None)
    keeper.stop()
    assert keeper.ensure() is False
    assert [path for path, _ in recorder.requests] == ["/session/unregister"]


@pytest.mark.parametrize(
    "url, local",
    [
        ("http://localhost:52837", True),
        ("http://127.0.0.1:52837/", True),
        ("http://localhost:8001", False),
        ("https://localhost:52837", False),
        ("http://mcp.example.com:52837", False),
    ],
)
def test_only_the_local_default_server_is_kept(monkeypatch, url, local):
    monkeypatch.setattr(keeper_module, "HTTP_PORT", 52837)
    assert is_local_server(url) is local


def test_keeper_never_starts_a_server_without_an_installed_plugin(monkeypatch, tmp_path):
    """チェックアウトの版で本番のDBを開かないよう、インストール先が無ければ起こさない。"""
    port = _free_port()
    monkeypatch.setattr(keeper_module, "HTTP_PORT", port)
    calls: list[object] = []
    monkeypatch.setattr(launcher, "_ensure_server_running", lambda root=None: calls.append(root) or True)

    keeper = ServerKeeper(f"http://127.0.0.1:{port}", start_root=None)
    assert keeper.can_start is False
    assert keeper.ensure() is False
    assert calls == []


def test_keeper_starts_the_server_from_the_installed_plugin_and_registers(monkeypatch, tmp_path):
    """落ちていたら、インストール先の版で起こしてから登録する。"""
    port = _free_port()
    monkeypatch.setattr(keeper_module, "HTTP_PORT", port)
    started: list[_Recorder] = []
    roots: list[object] = []

    def fake_start(root=None):
        roots.append(root)
        server = _Recorder(port=port)
        started.append(server)
        return True

    monkeypatch.setattr(launcher, "_ensure_server_running", fake_start)
    keeper = ServerKeeper(f"http://127.0.0.1:{port}", start_root=tmp_path)
    try:
        assert keeper.ensure() is True
        assert [root[0] for root in roots] == [tmp_path]
        assert started[0].requests == [("/session/register", {"session_id": keeper.session_id, "ledger": False})]
    finally:
        for server in started:
            server.close()


def test_stop_does_not_wait_for_a_server_that_is_still_starting(monkeypatch, tmp_path):
    """起動待ちの最中に閉じても終了が待たされず、起動後に登録もしない。"""
    port = _free_port()
    monkeypatch.setattr(keeper_module, "HTTP_PORT", port)
    entered = threading.Event()
    release = threading.Event()

    def slow_start(root=None):
        entered.set()
        release.wait(5)
        return True

    monkeypatch.setattr(launcher, "_ensure_server_running", slow_start)
    keeper = ServerKeeper(f"http://127.0.0.1:{port}", start_root=tmp_path)
    result: list[bool] = []
    worker = threading.Thread(target=lambda: result.append(keeper.ensure()))
    worker.start()
    assert entered.wait(5)

    stopper = threading.Thread(target=keeper.stop)
    stopper.start()
    stopper.join(2)
    assert not stopper.is_alive()

    release.set()
    worker.join(5)
    assert result == [False]
