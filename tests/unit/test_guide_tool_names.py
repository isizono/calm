"""配る利用ガイドに出てくる道具の名が、その接続で実際に呼べることを検証する。

利用ガイドは接続の種類ごとに違う版が届く。呼べない道具の名が残っていると、その接続の
Claudeは手順の途中で止まる。名前の一覧は手で持たず、届く文から拾い、同じ接続の道具の
一覧と突き合わせる。
"""
import asyncio
import re

import pytest
from fastmcp import Client

import src.main as main
from src import launcher

# habitが入り切らないと「残りの引き方」として道具の名が1つ足されるので、入り切らない数を渡す
_HABITS = [f"{i:02d}" + "あ" * 98 for i in range(99)]

# バッククォートで囲んだ1語と、囲んでいないスネークケースの語。`domain:`のようなタグの頭、
# `ask.decided_by`のような項目の中のキー、`calm:man`のようなskillの名は拾わない
_BACKQUOTED = re.compile(r"`([a-z][a-z_]*)`")
_SNAKE_CASE = re.compile(r"(?<![\w.:/-])([a-z]+(?:_[a-z]+)+)(?![\w.:/-])")


def _names(text: str) -> set[str]:
    return set(_BACKQUOTED.findall(text)) | set(_SNAKE_CASE.findall(text))


def _remote_server(monkeypatch):
    from src.middleware import warning_middleware
    from src.remote import create_remote_server

    monkeypatch.setenv("CALM_ALLOWED_USERS", "alice")
    monkeypatch.setenv("GITHUB_CLIENT_ID", "id")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "secret")
    monkeypatch.setenv("CALM_BASE_URL", "http://localhost:9")
    monkeypatch.setattr(main, "_remote_servers", [])
    # create_remote_serverがこの値を書き換える。先に今の値をmonkeypatchへ預け、テストの後に戻させる
    monkeypatch.setattr(warning_middleware, "HOOKS_CARRY_STOPS", warning_middleware.HOOKS_CARRY_STOPS)
    return create_remote_server()


def _tools(server) -> dict[str, set[str]]:
    """その接続から見える道具の名と、引数の名。"""
    async def _run():
        async with Client(server) as client:
            return {t.name: set(t.input_schema.get("properties", {})) for t in await client.list_tools()}

    return asyncio.run(_run())


def _guide(remote: bool, hookless: bool) -> str:
    return main.build_instructions_with_habits(_HABITS, remote=remote, hookless=hookless)


# 文はテストの中で組み立てる（引数に文を置くと、組み立ての失敗が収集エラーになる）
@pytest.mark.parametrize(
    ("remote", "build_guide"),
    [
        pytest.param(False, lambda: _guide(False, False), id="local-launcher"),
        # 短い版は、launcherが手元のサーバーにつないだときにだけ差し込む。リモートにつないだ
        # Codexにはリモート向けの版（remote-launcher）がそのまま届く
        pytest.param(False, lambda: launcher.CODEX_INSTRUCTIONS, id="local-codex"),
        pytest.param(False, lambda: _guide(False, True), id="local-hookless"),
        pytest.param(True, lambda: _guide(True, False), id="remote-launcher"),
        pytest.param(True, lambda: _guide(True, True), id="remote-hookless"),
    ],
)
def test_every_tool_named_in_the_guide_is_callable_on_that_connection(remote, build_guide, monkeypatch):
    tools = _tools(_remote_server(monkeypatch) if remote else main.mcp)
    arguments = set().union(*tools.values())

    unknown = _names(build_guide()) - set(tools) - arguments

    assert not unknown, f"利用ガイドにあるが、この接続で呼べない名前: {sorted(unknown)}"


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("hookless", [False, True])
def test_names_are_actually_picked_up_from_the_guide(remote, hookless):
    """拾い方が壊れて空の集合になり、上の検査が素通りになるのを防ぐ。"""
    assert {"search", "add_activity", "check_in", "add_decisions", "find_answers", "get_habits"} <= _names(
        _guide(remote, hookless)
    )
