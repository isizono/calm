"""サーバー起動時のポート待ちのテスト"""
import socket
import threading
import time

from src.main import _wait_for_port_free


def _listen() -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    return sock, sock.getsockname()[1]


def test_waits_until_previous_server_releases_port():
    """止めた直後で旧サーバーがまだポートを持っていても、手放されれば起動を続ける"""
    sock, port = _listen()
    threading.Timer(0.6, sock.close).start()
    assert _wait_for_port_free("127.0.0.1", port, 10.0) is True


def test_gives_up_when_port_stays_taken():
    """ポートが空かないまま待つ秒数を過ぎたら諦める"""
    sock, port = _listen()
    try:
        started = time.monotonic()
        assert _wait_for_port_free("127.0.0.1", port, 0.5) is False
        assert time.monotonic() - started < 3.0
    finally:
        sock.close()


def test_returns_immediately_when_port_free():
    sock, port = _listen()
    sock.close()
    assert _wait_for_port_free("127.0.0.1", port, 10.0) is True


def _serve_like_uvicorn() -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    return sock, sock.getsockname()[1]


def test_port_with_only_time_wait_leftovers_counts_as_free():
    """サーバー側から接続を閉じて止まった直後のポートは、接続の名残（TIME_WAIT）が
    数十秒残る。サーバー本体は名残があっても同じポートで待ち受けられるので、
    空き確認がそれを「使用中」と見て起動を諦めてはいけない。"""
    server, port = _serve_like_uvicorn()
    client = socket.create_connection(("127.0.0.1", port))
    conn, _ = server.accept()
    conn.close()
    server.close()
    time.sleep(0.2)
    client.close()
    assert _wait_for_port_free("127.0.0.1", port, 0.5) is True


def test_port_held_by_a_live_listener_with_reuseaddr_is_still_busy():
    sock, port = _serve_like_uvicorn()
    try:
        assert _wait_for_port_free("127.0.0.1", port, 0.5) is False
    finally:
        sock.close()
