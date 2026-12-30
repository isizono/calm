"""TUIのHTTPクライアントとサーバー見張りのテスト。

サーバー側は外部境界なので、同じプロセス内に標準ライブラリのHTTPサーバーを立てて
受け取ったリクエストを記録する（サブプロセスは起動しない）。
"""
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.cli.core.client import VIEW_TRIAGE, CalmClient, CalmError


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
    CalmClient(stub.url).answer(7, "はい")
    assert stub.requests == [("POST", "/api/asks/7/answer", {"answer_body": "はい"})]


def test_unreachable_server_is_recovered_once_and_the_request_retried():
    port = _free_port()
    started: list[_Stub] = []

    def recover() -> bool:
        started.append(_Stub(port))
        return True

    try:
        result = CalmClient(f"http://127.0.0.1:{port}", recover=recover).dismiss(3, "済み")
        assert result == {"ok": True}
        assert len(started) == 1
        assert started[0].requests == [("POST", "/api/asks/3/dismiss", {"dismiss_reason": "済み"})]
    finally:
        for s in started:
            s.close()


def test_unreachable_server_without_recovery_raises_a_readable_error():
    url = f"http://127.0.0.1:{_free_port()}"
    with pytest.raises(CalmError, match="Cannot reach"):
        CalmClient(url, recover=lambda: False).list_asks("open")


def test_old_server_without_the_route_is_reported_as_needing_an_update():
    s = _Stub(routes={("POST", "/api/asks/1/withdraw"): (404, {"detail": "Not Found"})})
    try:
        with pytest.raises(CalmError, match="update the plugin"):
            CalmClient(s.url).withdraw(1, "x")
    finally:
        s.close()


def test_old_server_ignoring_the_triage_filter_is_detected():
    s = _Stub(routes={("GET", "/api/asks"): (200, {"asks": [{"status": "open", "triage": None}], "total_count": 1})})
    try:
        with pytest.raises(CalmError, match="triage filter"):
            CalmClient(s.url).list_asks(VIEW_TRIAGE)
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
        client = CalmClient(f"http://127.0.0.1:{port}", timeout=0.5, recover=lambda: recover_calls.append(1) or True)
        with pytest.raises(CalmError, match="may or may not have been sent"):
            client.answer(5, "はい")
    assert len(received) == 1
    assert received[0].startswith(b"POST /api/asks/5/answer")
    assert recover_calls == []


def test_a_recover_that_raises_is_reported_as_unreachable():
    def broken_recover() -> bool:
        raise RuntimeError("launcher import failed")

    url = f"http://127.0.0.1:{_free_port()}"
    with pytest.raises(CalmError, match="Cannot reach"):
        CalmClient(url, recover=broken_recover).list_asks("open")


def _serve_raw_once(payload: bytes) -> tuple[str, threading.Thread, list[bytes]]:
    """1回だけ受けて、決まったバイト列をそのまま返して切る（壊れた応答の代わり）。"""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    received: list[bytes] = []

    def run() -> None:
        conn, _ = listener.accept()
        received.append(conn.recv(65536))
        conn.sendall(payload)
        conn.close()
        listener.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{listener.getsockname()[1]}", thread, received


_CUT_SHORT = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{\"asks\": ["
_NOT_UTF8 = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n\xff\xfe"


@pytest.mark.parametrize("payload, message", [(_CUT_SHORT, "cut off"), (_NOT_UTF8, "not JSON")], ids=["cut_short", "not_utf8"])
def test_a_broken_reply_to_a_read_is_a_board_error(payload, message):
    """本文が途中で切れた（サーバーの再起動等）・UTF-8でない応答は、画面を落とさずエラーとして出す。"""
    url, thread, _ = _serve_raw_once(payload)
    try:
        with pytest.raises(CalmError, match=message):
            CalmClient(url, timeout=5).list_asks("open")
    finally:
        thread.join(5)


@pytest.mark.parametrize("payload", [_CUT_SHORT, _NOT_UTF8], ids=["cut_short", "not_utf8"])
def test_a_broken_reply_to_a_write_says_it_may_have_gone_through(payload):
    url, thread, received = _serve_raw_once(payload)
    try:
        with pytest.raises(CalmError, match="may or may not have been sent"):
            CalmClient(url, timeout=5).answer(5, "はい")
    finally:
        thread.join(5)
    assert received[0].startswith(b"POST /api/asks/5/answer")


_OLD_BOARD = {
    "generated_at": "2026-12-22 00:00:00",
    "activities": [
        {"id": 1, "title": "[統合] 束ねた作業", "status": "in_progress", "tags": ["domain:x"], "parents": [], "children": [2, 3], "blocks": []},
        {"id": 2, "title": "先にやる", "status": "in_progress", "tags": ["domain:x"], "parents": [1], "children": [], "blocks": [3]},
        {"id": 3, "title": "後でやる", "status": "pending", "tags": ["domain:x"], "parents": [1], "children": [], "blocks": []},
    ],
    "counts": {"ask": 1},
    "kind_labels": {"ask": "人の回答待ち"},
}
_OLD_ASKS = {"asks": [{"id_raw": 9, "question": "どちらにする？", "context": "", "choices": None, "status": "open",
                       "blocks": [{"id_raw": 2, "title": "先にやる", "status": "in_progress"}]}], "total_count": 1}


def _old_server() -> _Stub:
    """/api/board も題・一言のルートも無い、前の版のサーバー（無いルートはStarletteと同じ素の404）。"""
    return _Stub(routes={
        ("GET", "/api/board"): (404, {"detail": "Not Found"}),
        ("GET", "/api/activities/board"): (200, _OLD_BOARD),
        ("GET", "/api/asks"): (200, _OLD_ASKS),
        ("POST", "/api/activities/2/title"): (404, {"detail": "Not Found"}),
        ("POST", "/api/activities/2/message"): (405, {"detail": "Method Not Allowed"}),
        ("POST", "/api/activities/5/title"): (404, {"error": {"code": "NOT_FOUND", "message": "Activity with id 5 not found"}}),
    })


def test_old_server_without_the_board_route_is_read_from_its_two_lists():
    s = _old_server()
    try:
        client = CalmClient(s.url)
        data = client.snapshot()
        again = client.snapshot()
    finally:
        s.close()
    assert data["legacy_server"] is True and again["legacy_server"] is True
    acts = {a["id"]: a for a in data["activities"]}
    assert acts[1]["is_orch"] and not acts[2]["is_orch"]
    assert acts[2]["unblocks"] == 1 and acts[2]["sessions"] == [] and acts[2]["session"] is None
    ask = data["asks"][0]
    assert ask["unblocks_ids"] == [3]
    assert [p["id"] for p in ask["path"]] == [1, 2]
    assert ask["version"]
    assert data["ask_counts"]["open"] == 1
    # 前の版だと分かったら /api/board は聞き直さない
    assert [path for _, path, _ in s.requests].count("/api/board?resting=false") == 1


def test_rename_and_message_on_an_old_server_say_a_newer_server_is_needed():
    s = _old_server()
    try:
        client = CalmClient(s.url)
        with pytest.raises(CalmError, match="Needs a newer CALM server") as renamed:
            client.rename(2, "新しい題")
        with pytest.raises(CalmError, match="Needs a newer CALM server"):
            client.send_message(2, "進んでる？")
        # 作業が無い（APIの形の404）はそのまま伝える
        with pytest.raises(CalmError, match="not found") as missing:
            client.rename(5, "x")
    finally:
        s.close()
    assert renamed.value.route_missing and not missing.value.route_missing


def test_a_board_route_refusal_that_is_not_a_missing_route_is_not_read_as_an_old_server():
    s = _Stub(routes={("GET", "/api/board"): (500, {"error": {"code": "DATABASE_ERROR", "message": "internal error"}})})
    try:
        client = CalmClient(s.url)
        with pytest.raises(CalmError, match="500"):
            client.snapshot()
    finally:
        s.close()
    assert client.legacy is False


def test_open_list_asks_for_the_most_important_first(stub):
    stub.routes[("GET", "/api/asks")] = (200, {"asks": [], "total_count": 0})
    CalmClient(stub.url).list_asks("open")
    assert "order=importance" in stub.requests[0][1]


def test_shared_awareness_health_reads_on_get_and_records_on_post(stub):
    stub.routes[("GET", "/api/shared-awareness/health")] = (200, {"runtimes": [], "alarms": []})
    stub.routes[("POST", "/api/shared-awareness/health")] = (200, {"runtimes": [], "alarms": [], "signals": []})
    client = CalmClient(stub.url)
    assert client.shared_awareness_health()["alarms"] == []
    assert client.shared_awareness_health(record=True)["signals"] == []
    assert [m for m, _, _ in stub.requests] == ["GET", "POST"]
    stub.routes[("GET", "/api/shared-awareness/health")] = (200, {"runtimes": []})
    with pytest.raises(CalmError, match="no alarms"):
        client.shared_awareness_health()
