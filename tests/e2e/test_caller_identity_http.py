"""起動器を通らないHTTPの呼び出し元の識別子を、実際のHTTP接続で確かめる。

FastMCP 4では、2026-07-28のプロトコルやstatelessの接続でctx.session_idが
リクエストごとに変わる。識別子として使うのは、従来の初期化で張った接続の
セッションIDだけにする。
"""
import asyncio
import socket
import threading
import time

import pytest
import uvicorn
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport

from src.infra.session_identity import get_caller_session_id

_probe = FastMCP("caller-identity-probe")


@_probe.tool
def who() -> str:
    return repr(get_caller_session_id())


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(params=[False, True], ids=["stateful", "stateless"])
def server_url(request):
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            _probe.http_app(stateless_http=request.param),
            host="127.0.0.1",
            port=port,
            log_level="error",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.05)
    yield request.param, f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    thread.join(5)


async def _three_calls(url: str, **client_kwargs) -> list[str]:
    async with Client(StreamableHttpTransport(url), **client_kwargs) as client:
        return [(await client.call_tool("who", {})).content[0].text for _ in range(3)]


def test_legacy_client_keeps_one_identity_only_on_stateful_server(server_url):
    stateless, url = server_url
    ids = asyncio.run(_three_calls(url, mode="legacy"))
    if stateless:
        assert ids == ["None"] * 3
    else:
        assert len(set(ids)) == 1
        assert ids[0] != "None"


def test_modern_protocol_client_has_no_identity(server_url):
    _, url = server_url
    assert asyncio.run(_three_calls(url)) == ["None"] * 3
