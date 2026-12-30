"""hookの無い接続（launcherのヘッダが無いHTTPの接続）にだけ、利用ガイドに人の教えたことを残す1行が入る。

launcherの接続（ヘッダ付き）が受け取る利用ガイドは、その1行を足す前と同じ文のまま。
"""
import asyncio
import socket
import threading
import time

import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

import src.main as main
from src.db import init_database
from src.infra.session_identity import BRIDGE_SESSION_HEADER


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(params=[False, True], ids=["stateful", "stateless"])
def server_url(request, tmp_path, monkeypatch):
    monkeypatch.setenv("DISCUSSION_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.delenv("CALM_DB_PATH", raising=False)
    monkeypatch.setattr(main, "_always_habits", ["いつもの振る舞い"])
    main.mcp.instructions = main.build_instructions_with_habits(main._always_habits)
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(main.mcp.http_app(stateless_http=request.param), host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    thread.join(5)
    main.mcp.instructions = main.RULES


def _instructions(url: str, headers: dict | None, mode: str) -> str:
    async def _run():
        async with Client(StreamableHttpTransport(url, headers=headers or {}), mode=mode) as client:
            return client.instructions

    return asyncio.run(_run())


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_launcher_connection_gets_the_guide_without_the_hookless_line(server_url, mode):
    text = _instructions(server_url, {BRIDGE_SESSION_HEADER: "bridge-1"}, mode)

    assert text == main.build_instructions_with_habits(["いつもの振る舞い"])
    assert main._HOOKLESS_LINE not in text


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_connection_without_launcher_gets_the_hookless_line_before_the_question_rule(server_url, mode):
    text = _instructions(server_url, None, mode)

    assert main._HOOKLESS_LINE + main._HOOKLESS_BEFORE in text
    assert "- いつもの振る舞い" in text
    assert text == main.build_instructions_with_habits(["いつもの振る舞い"], hookless=True)


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_only_a_connection_without_launcher_gets_the_way_to_report_when_opening_work(server_url, mode):
    init_database()

    def open_work(headers: dict | None) -> dict:
        async def _run():
            async with Client(StreamableHttpTransport(server_url, headers=headers or {}), mode=mode) as client:
                result = await client.call_tool(
                    "add_activity", {"title": "書き出しを直す", "description": "説明", "tags": ["domain:t", "intent:discuss"]}
                )
                return result.structured_content["check_in_result"]["control"]

        return asyncio.run(_run())

    assert "report_signal(" in open_work(None)["remote_window"]["when_told_again"]
    assert "remote_window" not in open_work({BRIDGE_SESSION_HEADER: "bridge-1"})
