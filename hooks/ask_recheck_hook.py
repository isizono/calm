"""PreToolUse hook: 質問の道具（AskUserQuestion）で聞こうとした問いに、人の前の答えがあれば1回だけ止めて見せる。

止めるのは、置き換わっていない人の答えが見つかったときだけ。同じ会話で同じ答えでは二度止めないので、
別の問いだった・状況が変わったときは、出し直せばそのまま通る。返事の終わりの依頼の欄は
stop_hook.py が同じ照合で見る。サブエージェントとリモート接続では動かない。失敗したら通す。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

from hooks.hook_state import HookState  # noqa: E402
from hooks.signal_capture import try_capture_signal  # noqa: E402
from src.harness import select_harness  # noqa: E402


def _questions(tool_input: object) -> list[str]:
    items = tool_input.get("questions") if isinstance(tool_input, dict) else None
    if not isinstance(items, list):
        return []
    return [q["question"] for q in items if isinstance(q, dict) and isinstance(q.get("question"), str)]


def main() -> None:
    harness = select_harness(hook_event_name="PreToolUse")
    reason = None
    try:
        data = harness.read_hook_input() or {}
        session_id = data.get("session_id")
        questions = _questions(data.get("tool_input"))
        if session_id and questions and not data.get("agent_type"):
            from hooks.past_answer_recheck import recheck_questions

            if os.environ.get("HOOK_STATE_DIR"):
                HookState.BASE_DIR = Path(os.environ["HOOK_STATE_DIR"])
            reason = recheck_questions(
                HookState(session_id), questions, harness, data.get("transcript_path"), data.get("cwd")
            )
    except Exception as e:
        print(f"ask_recheck_hook.py error: {e!r}", file=sys.stderr)
        try_capture_signal(kind="machine_error", source="hook:ask_recheck", summary=str(e)[:200])
    if reason:
        harness.emit_permission_decision("deny", reason)
    else:
        harness.emit_empty()


if __name__ == "__main__":
    main()
