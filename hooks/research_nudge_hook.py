"""PreToolUse hook: Web検索とページ取得を記録を残さずに続けたら、次の呼び出しの前に要点を残すよう1回だけ促す。

呼び出しは止めず、文脈を足すだけにする。続けた回数と促した印は表 research_runs に持つ
（src/services/research_service.py）。記録が残ったらサーバーが閉じ、次の調べものから数え直す。
CALMにつながっていない会話・サブエージェント（調べた結果は親へ返る）・リモート接続では何もしない。
"""
from __future__ import annotations

import contextlib
import os
import sqlite3
import sys
from pathlib import Path

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

from hooks.hook_db_path import resolve_db_path  # noqa: E402
from hooks.remote_mode import is_remote_connection  # noqa: E402
from hooks.signal_capture import try_capture_signal  # noqa: E402
from src.harness import select_harness  # noqa: E402
from src.services import research_service  # noqa: E402

_TOOLS = frozenset({"WebSearch", "WebFetch"})


def nudge(data: dict) -> str | None:
    cli_session_id = data.get("session_id")
    if not cli_session_id or data.get("tool_name") not in _TOOLS or data.get("agent_type") or is_remote_connection():
        return None
    db = resolve_db_path()
    if not os.path.exists(db):
        return None
    with contextlib.closing(sqlite3.connect(db, timeout=2, isolation_level=None)) as conn:
        return research_service.note_web_call(conn, cli_session_id)


def main() -> None:
    harness = select_harness(hook_event_name="PreToolUse")
    text = None
    try:
        text = nudge(harness.read_hook_input() or {})
    except Exception as e:
        print(f"research_nudge_hook.py error: {e!r}", file=sys.stderr)
        try_capture_signal(kind="machine_error", source="hook:research_nudge", summary=str(e)[:200])
    if text:
        harness.emit_additional_context(text)
    else:
        harness.emit_empty()


if __name__ == "__main__":
    main()
