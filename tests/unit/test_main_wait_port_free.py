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
