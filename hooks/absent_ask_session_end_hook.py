"""SessionEnd hook: 返事待ちの依頼を残したままセッションが終わったら、通知なしのaskにする。

absent_ask_hook.py（Stop）が待っている間にセッションが閉じられると、待っていた
hookも一緒に止められることがある。その場合に依頼が消えないよう、保留中の依頼が
あればここでaskにする（質問したセッションはもう起こせないので notify=False）。

/clear で終わったとき（人がその場にいて会話を切り替えた）は作らない。
サブエージェント・無人実行・リモート接続・待ち時間0の設定では動かない。
想定外の例外はすべて握って exit 0 にする。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_project_root = Path(__file__).resolve().parents[1]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from hooks.absent_ask_hook import create_auto_ask, threshold_minutes
from hooks.hook_state import HookState
from hooks.remote_mode import is_remote_connection
from src.harness import select_harness


def main() -> int:
    try:
        if os.environ.get("HOOK_STATE_DIR"):
            HookState.BASE_DIR = Path(os.environ["HOOK_STATE_DIR"])

        data = select_harness(hook_event_name="SessionEnd").read_hook_input()
        session_id = data.get("session_id")
        if not session_id or data.get("agent_type"):
            return 0
        if os.environ.get("CLAUDE_CODE_SESSION_ATTENDED") == "0":
            return 0
        if threshold_minutes() <= 0 or is_remote_connection():
            return 0

        state = HookState(session_id)
        pending = state.get_absent_ask_pending()
        if not pending:
            return 0
        if data.get("reason") == "clear":
            state.clear_absent_ask_pending()
            state.clear_absent_ask_gen()
            return 0
        create_auto_ask(session_id, pending.get("gen", ""), notify=False)
        state.clear_absent_ask_gen()
        return 0
    except Exception:
        return 0


if __name__ == "__main__":
    sys.exit(main())
