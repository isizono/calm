"""hooks/session_start_hook.py の振る舞いの全文配信（Codex）のテスト"""
import io
import json
from pathlib import Path

import pytest

from hooks import session_start_hook
from src.db import get_connection
from src.services.habit_service import add_habit


def _add_always(content: str) -> None:
    habit_id = add_habit(content)["habit_id"]
    conn = get_connection()
    try:
        conn.execute("UPDATE habits SET trigger_mode = 'always' WHERE id = ?", (habit_id,))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("source", ["startup", "resume", "clear", "compact"])
def test_codex_gets_full_always_layer(temp_db, source):
    _add_always("常時の振る舞いA")

    context = session_start_hook.build_context(None, source, None, codex=True)

    assert context.startswith("# 振る舞い\n")
    assert "- 常時の振る舞いA" in context.splitlines()


def test_claude_code_keeps_startup_empty(temp_db):
    _add_always("常時の振る舞いA")

    assert session_start_hook.build_context(None, "startup", None) == ""


@pytest.mark.parametrize("harness", ["codex", ""])
def test_hook_entrypoint_selects_by_harness(temp_db, monkeypatch, capsys, harness):
    _add_always("常時の振る舞いA")
    monkeypatch.setenv("CALM_HARNESS", harness)
    monkeypatch.setattr("sys.stdin", io.StringIO('{"source": "startup"}'))

    session_start_hook.main()

    output = json.dumps(json.loads(capsys.readouterr().out or "{}"), ensure_ascii=False)
    assert ("常時の振る舞いA" in output) == (harness == "codex")


def test_codex_registers_the_hook_for_every_source():
    """compact以外のSessionStartでも呼ばれないと、Codexに振る舞いが届かない。"""
    path = Path(__file__).resolve().parents[2] / ".codex" / "hooks.json"
    blocks = json.loads(path.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
    matchers = [b.get("matcher") for b in blocks if any("session_start_hook.py" in h["command"] for h in b["hooks"])]

    assert matchers == [None]
