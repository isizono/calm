"""PostToolUse hook: セッション自身がresolve_askで処理したaskで、そのセッションを起こさない。

自分で回答・振り分け・取り下げ・通知解除したaskは、自分はもう知っている。そのまま
だと、回答待ちのhook（ask_answer_rewake_hook.py・absent_ask_hook.py・
ask_waiter_hook.py）が自分を起こし、次の発話の一覧にも「新しく回答が来た」と出る。

resolve_askが成功したら:
- このセッションで知らせ済み（delivered）にし、追跡（tracked）から外す
- このセッションが質問したask（追跡していたもの）か、このセッションがcheck_inして
  いる作業を止めているaskなら、引き取りの印（hooks/ask_wake.py）も取る。同じ作業の
  別の窓を、自分が片付けた回答で起こさないため。それ以外のask（よその作業のaskに
  代わりに答えた等）は印を取らず、本来の窓が起きるのに任せる

サブエージェントの呼び出し・リモート接続では何もしない。DBは読み取り専用で開く。想定外の例外はすべて握って exit 0 にする。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

_project_root = Path(__file__).resolve().parents[1]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from hooks import ask_wake
from hooks.hook_state import HookState
from hooks.hook_transcript import _extract_short_name, _is_calm_tool
from hooks.remote_mode import is_remote_connection
from src.harness import select_harness


def _response_failed(tool_response) -> bool:
    """resolve_askの戻りにerrorがあればTrue。読めない形なら失敗扱い（何もしない）。"""
    content = tool_response.get("content") if isinstance(tool_response, dict) else tool_response
    texts: list[str] = []
    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                texts.append(part["text"])
    if isinstance(tool_response, dict) and "error" in tool_response:
        return True
    if not texts:
        return True
    for text in texts:
        try:
            value = json.loads(text)
        except ValueError:
            return True
        if not isinstance(value, dict) or "error" in value:
            return True
    return False


def _ask_id(tool_input) -> int | None:
    if not isinstance(tool_input, dict):
        return None
    raw = tool_input.get("ask_id")
    try:
        return int(raw) if raw is not None and not isinstance(raw, bool) else None
    except (TypeError, ValueError):
        return None


def _blocks(ask_id: int) -> list[int]:
    from src.db import get_db_path

    try:
        conn = sqlite3.connect(f"file:{get_db_path()}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        return ask_wake.ask_blocks(conn, ask_id)
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def main() -> int:
    try:
        if os.environ.get("HOOK_STATE_DIR"):
            HookState.BASE_DIR = Path(os.environ["HOOK_STATE_DIR"])
        data = select_harness(hook_event_name="PostToolUse").read_hook_input()
        tool_name = data.get("tool_name") or ""
        if not _is_calm_tool(tool_name) or _extract_short_name(tool_name) != "resolve_ask":
            return 0
        # サブエージェントの処理は親の窓が知っているとは限らないので、何もしない
        if data.get("agent_type"):
            return 0
        session_id = data.get("session_id")
        ask_id = _ask_id(data.get("tool_input"))
        if not session_id or ask_id is None or _response_failed(data.get("tool_response")):
            return 0
        if is_remote_connection():
            # askの番号はリモートのDBのもの。ローカルの印・状態と突き合わせない
            return 0

        state = HookState(session_id)
        mine = ask_id in state.get_tracked_ask_ids()
        state.mark_asks_delivered([ask_id])
        state.remove_tracked_ask_ids([ask_id])
        checked_in = state.get_checked_in_activity()
        if mine or (checked_in is not None and checked_in in _blocks(ask_id)):
            ask_wake.claim(ask_id, session_id)
        return 0
    except Exception:
        return 0


if __name__ == "__main__":
    sys.exit(main())
