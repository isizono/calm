"""SessionEnd hook: 返事待ちの依頼を残したままセッションが終わったら、askにする（通知あり）。

absent_ask_hook.py（Stop）が待っている間にセッションが閉じられると、待っていた
hookも一緒に止められることがある。その場合に依頼が消えないよう、保留中の依頼が
あればここでaskにする。質問したこのセッションはもう起こせないが、同じ作業を
続ける窓が回答で起きられるよう（hooks/ask_waiter_hook.py）、通知ありで作る。

人が戻って下げた自動askが、答えに結ばれないまま番の途中で終わったときは、受け箱に戻す。

/clear で終わったとき（人がその場にいて会話を切り替えた）は作らず、このセッションが
前に自動で作って開いたままのaskも取り下げる（人が戻ってきたのと同じ扱い）。
サブエージェント・無人実行・リモート接続・待ち時間0の設定、ベータ機能 absent-ask を
有効にしていないとき（CALM_BETA）はaskを作らない。/clear での取り下げは、機能を切った後も
リモート接続でも行う（取り下げるのはこのセッションが前に作った自動askだけなので）。
想定外の例外はstderrに1行残して exit 0 にする。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_project_root = Path(__file__).resolve().parents[1]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from hooks.absent_ask_hook import (
    create_auto_ask,
    on_user_returned,
    restore_unanswered,
    threshold_minutes,
)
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
        # /clearは人が戻ってきた合図。ベータ機能を切った後でも、作り済みの自動askは取り下げる
        # （/clearで新しいsession_idになると、次の発話では元のセッションのaskを見つけられない）
        if data.get("reason") == "clear":
            on_user_returned(session_id)
            return 0
        # 番の途中で終わったときは、下げたまま答えに結ばれていない問いをここで受け箱に戻す
        restore_unanswered(session_id)
        if threshold_minutes() <= 0 or is_remote_connection():
            return 0
        pending = HookState(session_id).get_absent_ask_pending()
        if not pending:
            return 0
        create_auto_ask(session_id, pending.get("gen", ""), session_ended=True)
        return 0
    except Exception as e:
        print(f"absent_ask_session_end_hook.py error: {e!r}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
