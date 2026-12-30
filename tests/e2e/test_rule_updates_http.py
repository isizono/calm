"""サーバーを止めて新しい利用ガイドのサーバーを立てると、つなぎ直していない窓の次の呼び出しに変わった行が届く。

起動器は、サーバーが替わっても初期化をやり直さず、同じ識別子のヘッダでツールだけを呼ぶ。ここでも
2つ目のサーバーには初期化を送らない。
"""
import asyncio
import contextlib
import json
import socket
import threading
import time

import httpx2 as httpx
import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

import src.main as main
from src.infra.session_identity import BRIDGE_SESSION_HEADER

HEADERS = {BRIDGE_SESSION_HEADER: "bridge-restart"}


@contextlib.contextmanager
def _server():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(
        main.mcp.http_app(stateless_http=main.HTTP_STATELESS), host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        thread.join(5)


def _connect(url: str) -> None:
    async def _run():
        async with Client(StreamableHttpTransport(url, headers=HEADERS), mode="legacy") as client:
            await client.ping()

    asyncio.run(_run())


def _call_without_initialize(url: str, headers: dict) -> dict:
    response = httpx.post(
        url,
        headers={**headers, "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_habits", "arguments": {}}},
        trust_env=False, timeout=30,
    )
    data = next(line[5:] for line in response.text.splitlines() if line.startswith("data:"))
    return json.loads(data)["result"]["structuredContent"]


@pytest.mark.usefixtures("temp_db", "disable_embedding")
def test_changed_guide_line_reaches_the_window_after_the_server_is_replaced(monkeypatch):
    monkeypatch.setattr(main, "_remote_servers", [])
    with _server() as url:
        _connect(url)

    head = main._RULES_HEAD.replace("要約せず残す", "要約せずに全部残す")
    assert head != main._RULES_HEAD
    monkeypatch.setattr(main, "_RULES_HEAD", head)
    monkeypatch.setattr(main, "RULES", head + main._RULES_TAIL)

    with _server() as url:
        first = _call_without_initialize(url, HEADERS)
        assert next(iter(first)) == "rules_changed"
        assert "要約せずに全部残す" in first["rules_changed"]
        assert "rules_changed" not in _call_without_initialize(url, HEADERS)
        # 起動器を通らない接続には、窓を見分けられないので出さない
        assert "rules_changed" not in _call_without_initialize(url, {})
