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


def _add_on_demand(title: str) -> int:
    return add_habit(title)["habit_id"]


def test_codex_lists_other_habit_titles_after_always_layer(temp_db):
    _add_always("常時の振る舞いA")
    habit_id = _add_on_demand("必要なときの振る舞いB")

    context = session_start_hook.build_context(None, "startup", None, codex=True)

    listed = f"- 必要なときの振る舞いB (habit_id={habit_id})"
    assert context.index("- 常時の振る舞いA") < context.index(listed)


def test_codex_omits_the_section_without_other_habits(temp_db):
    _add_always("常時の振る舞いA")

    context = session_start_hook.build_context(None, "startup", None, codex=True)

    assert "他の振る舞い" not in context


def test_codex_falls_back_to_count_when_output_is_too_large(temp_db):
    _add_always("あ" * 900)
    for i in range(30):
        _add_on_demand(f"必要なときの振る舞いB{i:02}" + "い" * 40)

    context = session_start_hook.build_context(None, "startup", None, codex=True)

    assert len(context.encode("utf-8")) <= session_start_hook._HABIT_OUTPUT_MAX_BYTES
    assert context.splitlines()[-1] == "他の振る舞い: 30件 → get_habits で確認"
    assert "必要なときの振る舞いB" not in context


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
