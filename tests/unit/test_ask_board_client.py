"""askボードのHTTPクライアントとサーバー見張りのテスト。

サーバー側は外部境界なので、同じプロセス内に標準ライブラリのHTTPサーバーを立てて
受け取ったリクエストを記録する（サブプロセスは起動しない）。
"""
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.ask_board.client import VIEW_TRIAGE, AskBoardError, AskClient


class _Stub:
    def __init__(self, port: int = 0, routes: dict | None = None) -> None:
        self.requests: list[tuple[str, str, dict | None]] = []
        self.routes = routes or {}
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                stub.requests.append((method, self.path, body))
                status, payload = stub.routes.get((method, self.path.split("?")[0]), (200, {"ok": True}))
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):  # noqa: N802
                self._reply("GET")

            def do_POST(self):  # noqa: N802
                self._reply("POST")

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub():
    s = _Stub()
    yield s
    s.close()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_answer_posts_the_body_to_the_answer_route(stub):
    AskClient(stub.url).answer(7, "はい")
    assert stub.requests == [("POST", "/api/asks/7/answer", {"answer_body": "はい"})]


def test_unreachable_server_is_recovered_once_and_the_request_retried():
    port = _free_port()
    started: list[_Stub] = []

    def recover() -> bool:
        started.append(_Stub(port))
        return True

    try:
        result = AskClient(f"http://127.0.0.1:{port}", recover=recover).dismiss(3, "済み")
        assert result == {"ok": True}
        assert len(started) == 1
        assert started[0].requests == [("POST", "/api/asks/3/dismiss", {"dismiss_reason": "済み"})]
    finally:
        for s in started:
            s.close()


def test_unreachable_server_without_recovery_raises_a_readable_error():
    url = f"http://127.0.0.1:{_free_port()}"
    with pytest.raises(AskBoardError, match="届かない"):
        AskClient(url, recover=lambda: False).list_asks("open")


def test_old_server_without_the_route_is_reported_as_needing_an_update():
    s = _Stub(routes={("POST", "/api/asks/1/withdraw"): (404, {"detail": "Not Found"})})
    try:
        with pytest.raises(AskBoardError, match="プラグインを更新"):
            AskClient(s.url).withdraw(1, "x")
    finally:
        s.close()


def test_old_server_ignoring_the_triage_filter_is_detected():
    s = _Stub(routes={("GET", "/api/asks"): (200, {"asks": [{"status": "open", "triage": None}], "total_count": 1})})
    try:
        with pytest.raises(AskBoardError, match="振り分け待ち"):
            AskClient(s.url).list_asks(VIEW_TRIAGE)
    finally:
        s.close()


def test_a_post_that_gets_no_reply_is_not_sent_again():
    """返事の来ない書き込みは届いたか分からないので、再送しない（二重回答を防ぐ）。"""
    received: list[bytes] = []
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]

        def accept_and_hang():
            conn, _ = listener.accept()
            received.append(conn.recv(65536))
            threading.Event().wait(3)
            conn.close()

        threading.Thread(target=accept_and_hang, daemon=True).start()
        recover_calls: list[int] = []
        client = AskClient(f"http://127.0.0.1:{port}", timeout=0.5, recover=lambda: recover_calls.append(1) or True)
        with pytest.raises(AskBoardError, match="送れたかは分からない"):
            client.answer(5, "はい")
    assert len(received) == 1
    assert received[0].startswith(b"POST /api/asks/5/answer")
    assert recover_calls == []


def test_a_recover_that_raises_is_reported_as_unreachable():
    def broken_recover() -> bool:
        raise RuntimeError("launcher import failed")

    url = f"http://127.0.0.1:{_free_port()}"
    with pytest.raises(AskBoardError, match="届かない"):
        AskClient(url, recover=broken_recover).list_asks("open")

