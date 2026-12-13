"""MCP instructions（RULES + always層のhabit）の組み立てと配り方。"""
import asyncio
import os

import pytest
from fastmcp import Client, FastMCP

import src.main as main
from src.db import get_connection, init_database
from src.services import habit_projection, habit_service


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCUSSION_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.delenv("CALM_DB_PATH", raising=False)
    init_database()
    # 初期データの振る舞いを外し、テストが足した分だけで上限を超えないようにする
    conn = get_connection()
    try:
        conn.execute("UPDATE habits SET trigger_mode = 'intelligently'")
        conn.commit()
    finally:
        conn.close()
    yield os.environ["DISCUSSION_DB_PATH"]


@pytest.fixture(autouse=True)
def _restore_instruction_state(monkeypatch):
    """起動処理が書き換えるモジュール状態をテストごとに戻す。"""
    monkeypatch.setattr(main, "_remote_servers", [])
    monkeypatch.setattr(main, "_always_habits", [])
    monkeypatch.setattr(habit_projection, "_commit_listeners", [])
    original = main.mcp.instructions
    yield
    main.mcp.instructions = original


def _add_always_habit(content: str) -> int:
    habit_id = habit_service.add_habit(content)["habit_id"]
    assert "error" not in habit_service.update_habit(habit_id, trigger_mode="always")
    return habit_id


def _initialize_instructions(server, mode: str = "auto") -> str:
    async def _run():
        async with Client(server, mode=mode) as client:
            return client.instructions

    return asyncio.run(_run())


def test_no_habits_yields_rules_only():
    assert main.build_instructions_with_habits([]) == main.RULES


def test_habits_are_one_line_each_after_full_rules():
    text = main.build_instructions_with_habits(["一つ目\n改行あり", "二つ目"])

    assert text.startswith(main.RULES)
    assert "- 一つ目 改行あり\n- 二つ目\n" in text


def test_overflow_keeps_whole_lines_and_counts_the_rest():
    habits = [f"{i:03d}" + "あ" * 97 for i in range(60)]

    text = main.build_instructions_with_habits(habits)

    assert len(text) <= 2048  # クライアントがこの字数で切る
    lines = text[len(main.RULES):].splitlines()
    kept = [line for line in lines if line.startswith("- 0")]
    assert kept == [f"- {h}" for h in habits[: len(kept)]]
    assert lines[-1] == f"- 他{60 - len(kept)}件 → get_habits"


def test_startup_puts_habits_into_initialize_response(temp_db):
    _add_always_habit("起動前に登録した振る舞い")

    main.run_startup_tasks(heal_habit_projection=False)

    # 従来の初期化と、初期化を持たないプロトコルの両方の接続に届く
    for mode in ("legacy", "auto"):
        assert "起動前に登録した振る舞い" in _initialize_instructions(main.mcp, mode)


def test_habit_write_after_startup_refreshes_instructions(temp_db):
    main.run_startup_tasks(heal_habit_projection=False)

    habit_id = _add_always_habit("起動後に登録した振る舞い")
    assert "起動後に登録した振る舞い" in main.mcp.instructions

    habit_service.update_habit(habit_id, active=False)
    assert "起動後に登録した振る舞い" not in main.mcp.instructions


def test_mount_alone_does_not_carry_instructions():
    outer = FastMCP("outer")
    outer.mount(main.mcp)

    assert not _initialize_instructions(outer)


def test_remote_server_serves_same_instructions_and_follows_updates(temp_db, monkeypatch):
    from src.remote import create_remote_server

    monkeypatch.setenv("CALM_ALLOWED_USERS", "alice")
    monkeypatch.setenv("GITHUB_CLIENT_ID", "id")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "secret")
    monkeypatch.setenv("CALM_BASE_URL", "http://localhost:9")
    main.run_startup_tasks(heal_habit_projection=False)

    remote = create_remote_server()
    _add_always_habit("リモートにも届く振る舞い")

    assert remote.instructions.startswith(main.build_instructions(remote=True))
    assert "リモートにも届く振る舞い" in remote.instructions
    assert "リモートにも届く振る舞い" in main.mcp.instructions


def test_startup_survives_broken_db(tmp_path, monkeypatch):
    broken = tmp_path / "broken.db"
    broken.write_text("not a database")
    monkeypatch.setenv("DISCUSSION_DB_PATH", str(broken))
    monkeypatch.delenv("CALM_DB_PATH", raising=False)

    main.run_startup_tasks(heal_habit_projection=True)

    assert main.mcp.instructions == main.RULES


def test_startup_heals_habits_projection_only_when_asked(temp_db, monkeypatch, tmp_path):
    import src.config as config

    path = tmp_path / "projection.md"
    monkeypatch.setattr(config, "HABITS_RULES_PATH", str(path))

    main.run_startup_tasks(heal_habit_projection=False)
    assert not path.exists()

    main.run_startup_tasks(heal_habit_projection=True)
    assert path.exists()


@pytest.mark.parametrize("habits", [[], ["habit"]])
def test_rules_over_the_limit_are_cut_and_nothing_is_added(monkeypatch, habits):
    long_rules = "# 長いRULES\n" + "あ" * (main.INSTRUCTIONS_MAX_CHARS + 100)
    monkeypatch.setattr(main, "RULES", long_rules)

    assert main.build_instructions_with_habits(habits) == long_rules[: main.INSTRUCTIONS_MAX_CHARS]


def test_rules_near_limit_get_no_habit_lines_and_no_remainder_line_that_would_overflow(monkeypatch):
    # 見出しと「他N件」の行すら入らない余白しか無い
    rules = "R" * (main.INSTRUCTIONS_MAX_CHARS - 20)
    monkeypatch.setattr(main, "RULES", rules)

    text = main.build_instructions_with_habits(["a" * 50, "b" * 50])

    assert text == rules
    assert len(text) <= main.INSTRUCTIONS_MAX_CHARS


def test_remainder_line_only_when_no_habit_fits_but_the_line_does(monkeypatch):
    head_len = len("\n## 振る舞い\n\n")
    remainder = "- 他2件 → get_habits\n"
    rules = "R" * (main.INSTRUCTIONS_MAX_CHARS - head_len - len(remainder))
    monkeypatch.setattr(main, "RULES", rules)

    text = main.build_instructions_with_habits(["a" * 50, "b" * 50])

    assert text == f"{rules}\n## 振る舞い\n\n- 他2件 → get_habits\n"
    assert len(text) == main.INSTRUCTIONS_MAX_CHARS
