"""PreToolUse hook（CALMの道具）: user_prompt_submit_hook が預けた一言を、窓が最初にCALMの道具を
呼ぶ直前に1回だけ文脈に足す。

預けるのは、check-in前の発話で、はじめの一言に続く頼みと発話への一言（作りの形・人の声・
破れの合図）。サブエージェントの呼び出しでは出さない（預けたのは親の窓）。失敗したときは
何も足さずに通す。
"""
import os
import sys
from pathlib import Path

_project_root = Path(__file__).resolve().parents[1]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from hooks.hook_state import HookState
from src.harness import select_harness


def main() -> None:
    harness = select_harness(hook_event_name="PreToolUse")
    try:
        if os.environ.get("HOOK_STATE_DIR"):
            HookState.BASE_DIR = Path(os.environ["HOOK_STATE_DIR"])
        data = harness.read_hook_input()
        session_id = data.get("session_id")
        if not session_id or data.get("agent_type"):
            harness.emit_empty()
            return
        text = HookState(session_id).pop_deferred_context()
        if text:
            harness.emit_additional_context(text)
        else:
            harness.emit_empty()
    except Exception as e:
        print(f"deferred_context_hook.py error: {e!r}", file=sys.stderr)
        harness.emit_empty()


if __name__ == "__main__":
    main()
