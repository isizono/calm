"""SessionStart hook: compact直後に、このセッションの立ち位置を出す。

Codexは~/.claude/rulesを読まないため、どのsourceでも常時の振る舞いの全文を出す。
sourceがcompactのときは、check_in済みアクティビティの題名・状態・goalのlabelと
次の一手、人が言ってまだ記録に結ばれていない言葉、transcript pathを出す（transcript pathはsync-memoryのステップ5が使う）。
Claude Codeでは、それ以外のsourceは何も出さない。DBが無い・壊れている場合も無言で正常終了する。
"""
import json
import os
import sys
from pathlib import Path

# プロジェクトルートをパスに追加（src.db等の参照用）
_project_root = Path(__file__).resolve().parents[1]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from hooks.hook_state import HookState
from hooks.remote_mode import is_remote_connection
from hooks.signal_capture import try_capture_signal
from src.beta import unknown_feature_notice
from src.harness import CodexHarness, select_harness

_HABIT_OUTPUT_MAX_BYTES = 9000


def _activity_lines(activity_id: int) -> list[str]:
    """check_in中のアクティビティの立ち位置。読めなければ空リスト。"""
    if is_remote_connection():
        # activity_idはリモートのDBの番号なので、ローカルDBを引かない
        return []
    try:
        from src.db import get_connection, get_db_path
        from src.services.goal_service import build_goal_block_for_activity

        if not Path(get_db_path()).exists():
            return []
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT title, status FROM activities WHERE id = ?", (activity_id,)
            ).fetchone()
            if row is None:
                return []
            lines = [f"check_in中のアクティビティ: {row['title']}（{row['status']}）"]
            goal = build_goal_block_for_activity(conn, activity_id)
        finally:
            conn.close()
    except Exception:
        return []
    lines.append(f"goal: {goal['label']}")
    what = (goal.get("next") or {}).get("what")
    if what:
        lines.append(f"次の一手: {what}")
    return lines


def _unrecorded_words(session_id: str) -> list[str]:
    """圧縮の前に人が言って、まだ記録に結ばれていない言葉。読めなければ空リスト。"""
    try:
        from hooks.human_words_hook import after_compact_lines

        return after_compact_lines(session_id)
    except Exception:
        return []


def _habit_lines() -> list[str]:
    """常時の振る舞いの全文と、それ以外の題の一覧（大きすぎるときは件数）。読めなければ空リスト。"""
    if is_remote_connection():
        return []
    try:
        from src.db import get_connection, get_db_path
        from src.services.habit_projection import render_manifest_section
        from src.services.habit_service import (
            get_active_habit_contents_with_conn,
            list_intelligently_habit_manifest_with_conn,
        )

        if not Path(get_db_path()).exists():
            return []
        conn = get_connection()
        try:
            always = get_active_habit_contents_with_conn(conn)
            others = list_intelligently_habit_manifest_with_conn(conn)
        finally:
            conn.close()
        manifest_section = render_manifest_section(others) if others else ""
    except Exception:
        return []
    if not always and not others:
        return []
    lines = ["# 振る舞い", *(f"- {content}" for content in always)]
    if not others:
        return lines
    listed = [*lines, "", manifest_section]
    # Codexはhookの出力を約10,000バイトまでしか受け取らない
    if len("\n".join(listed).encode("utf-8")) <= _HABIT_OUTPUT_MAX_BYTES:
        return listed
    return [*lines, f"他の振る舞い: {len(others)}件 → get_habits で確認"]


def build_context(
    session_id: str | None, source: str | None, transcript_path: str | None, *, codex: bool = False
) -> str:
    lines = _habit_lines() if codex else []
    notice = unknown_feature_notice()
    if notice:
        lines.append(notice)
    if source != "compact":
        return "\n".join(lines)
    if session_id:
        activity_id = HookState(session_id).get_checked_in_activity()
        if activity_id is not None:
            lines.extend(_activity_lines(activity_id))
        lines.extend(_unrecorded_words(session_id))
    if transcript_path:
        lines.append(f"このセッションのtranscript path: {transcript_path}")
    return "\n".join(lines)


def main() -> None:
    harness = select_harness(hook_event_name="SessionStart")
    try:
        # 環境変数によるテスト用オーバーライド（他hookと同じ規約）
        if os.environ.get("HOOK_STATE_DIR"):
            HookState.BASE_DIR = Path(os.environ["HOOK_STATE_DIR"])

        try:
            payload = harness.read_hook_input()
        except json.JSONDecodeError:
            payload = {}
        text = build_context(
            payload.get("session_id"),
            payload.get("source"),
            payload.get("transcript_path"),
            codex=isinstance(harness, CodexHarness),
        )
        if text:
            harness.emit_additional_context(text)
        else:
            harness.emit_empty()
    except Exception as e:
        print(f"session_start_hook.py error: {e}", file=sys.stderr)
        try_capture_signal(kind="machine_error", source="hook:session_start", summary=str(e)[:200])
        harness.emit_empty()


if __name__ == "__main__":
    main()
