"""人の言葉を控えるhook（ベータ機能 human-words を有効にした窓だけ）。

- 発話: user_prompt_submit_hook.py が on_prompt を呼ぶ。直前にClaudeが聞いていたことも一緒に控える
- 選択肢の画面（AskUserQuestion）で選んだ答え: 発話にならないので、PostToolUse でこのファイルが控える
- 圧縮の直後: session_start_hook.py が after_compact_lines を呼ぶ

リモート接続・サブエージェント・人のいない窓・記録役の窓では何もしない。DBのファイルや表がまだ無ければ黙って抜ける。
"""
from __future__ import annotations

import contextlib
import os
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path

_project_root = Path(__file__).resolve().parents[1]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from hooks.hook_state import HookState  # noqa: E402
from hooks.recorder_marker import is_recorder_cwd  # noqa: E402
from hooks.remote_mode import is_remote_connection  # noqa: E402
from hooks.signal_capture import try_capture_signal  # noqa: E402
from src.beta import is_enabled  # noqa: E402
from src.harness import CodexHarness, select_harness  # noqa: E402
from src.services import human_words_service as words  # noqa: E402

# 直前の問いを探すのに読む、transcriptの末尾の量
_TAIL_BYTES = 256 * 1024


# spawn_pane.py が、Claudeの依頼文で始める窓に付ける印
ORDERED_WINDOW_ENV = "CALM_ORDERED_WINDOW"


def _nobody_here(harness=None) -> bool:
    """この窓の発話が、人でなくClaudeの依頼文か（claude -p・claude --bg・ペインの子・Claudeが起こしたCodex）。

    Claude Codeは、対話の窓なら 1、人のいない窓なら 0 を CLAUDE_CODE_SESSION_ATTENDED でhookに渡す。
    渡さない古い版では、起動のしかたで見分ける。
    """
    if os.environ.get(ORDERED_WINDOW_ENV):
        return True
    if isinstance(harness, CodexHarness):
        return bool(os.environ.get("CLAUDECODE"))
    attended = os.environ.get("CLAUDE_CODE_SESSION_ATTENDED")
    if attended is not None:
        return attended == "0"
    return os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk-") or bool(os.environ.get("CLAUDE_JOB_DIR"))


def _applies(data: dict, harness=None) -> bool:
    return (
        is_enabled(words.BETA_FEATURE)
        and bool(data.get("session_id"))
        and not data.get("agent_type")
        and not is_recorder_cwd(data.get("cwd"))
        and not is_remote_connection()
        and not _nobody_here(harness)
    )


def _with_db[T](work: Callable[[sqlite3.Connection], T]) -> T | None:
    """サーバーがDBを作る前・新しい移行を当てる前の窓では何もしない。空のDBファイルは作らない。"""
    from src.db import get_connection, get_db_path

    if not Path(get_db_path()).exists():
        return None
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        try:
            result = work(conn)
            conn.commit()
            return result
        except sqlite3.OperationalError as e:
            if "no such table" not in str(e) and "no such column" not in str(e):
                raise
            return None


def _last_said_by_claude(harness, path: str | None, prompt: str) -> str | None:
    """今の発話の前に、Claudeが最後に書いた文。今の発話がもうtranscriptにあれば飛ばす。"""
    if not path:
        return None
    file = Path(path).expanduser()
    if not file.exists():
        return None
    entries, _, _ = harness.read_transcript_entries_from_offset(path, max(0, file.stat().st_size - _TAIL_BYTES))
    for entry in reversed(entries):
        text = "\n".join(b.get("text") or "" for b in entry.content if b.get("type") == "text").strip()
        if not text or entry.is_meta:
            continue
        if entry.kind == "assistant":
            return text
        if entry.kind == "user" and text != prompt.strip():
            return None
    return None


def on_prompt(data: dict, harness, *, show: bool) -> str | None:
    """人の発話を控え、前の発話のうちまだ結ばれていない分の確かめの1行を返す。

    show=False なら確かめは出さず、次の機会（次の発話か道具の応答）に残す。
    """
    if not _applies(data, harness):
        return None
    session_id, prompt = data["session_id"], data.get("prompt")
    if not isinstance(prompt, str):
        return None
    asked = words.question_tail(_last_said_by_claude(harness, data.get("transcript_path"), prompt))
    activity_id = HookState(session_id).get_checked_in_activity()

    def work(conn: sqlite3.Connection) -> str | None:
        # 今の発話を控える前に見る。言われたばかりの言葉には、まだ書く番が来ていない
        nudge = words.take_nudge(conn, session_id) if show else None
        words.record(conn, session_id, prompt, cwd=data.get("cwd"), activity_id=activity_id, asked=asked)
        return nudge

    return _with_db(work)


def on_choice(data: dict) -> None:
    """選択肢の画面で人が選んだ・書いた答えを、問いと一緒に控える。"""
    response = data.get("tool_response")
    answers = response.get("answers") if isinstance(response, dict) else None
    if not _applies(data) or not isinstance(answers, dict):
        return
    activity_id = HookState(data["session_id"]).get_checked_in_activity()

    def work(conn: sqlite3.Connection) -> None:
        for question, answer in answers.items():
            said = "、".join(map(str, answer)) if isinstance(answer, list) else answer
            if isinstance(said, str):
                words.record(
                    conn, data["session_id"], said, cwd=data.get("cwd"), activity_id=activity_id, asked=str(question)
                )

    _with_db(work)


def after_compact_lines(session_id: str) -> list[str]:
    if is_remote_connection():
        return []
    return _with_db(lambda conn: words.after_compact(conn, session_id)) or []


def main() -> None:
    harness = select_harness(hook_event_name="PostToolUse")
    try:
        on_choice(harness.read_hook_input())
    except Exception as e:
        print(f"human_words_hook.py error: {e!r}", file=sys.stderr)
        try_capture_signal(kind="machine_error", source="hook:human_words", summary=str(e)[:200])
    harness.emit_empty()


if __name__ == "__main__":
    main()
