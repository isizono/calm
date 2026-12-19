"""PostToolUse hook: セッション自身が処理したaskで、そのセッションを起こさない。

処理とみなすのは、resolve_ask（回答・振り分け・取り下げ・通知解除。reopenは下記）と、
add_decisions / add_logs の resolves、add_decisions の answers_asks で答えを記録して閉じたもの。

自分で回答・振り分け・取り下げ・通知解除したaskは、自分はもう知っている。そのまま
だと、回答待ちのhook（ask_answer_rewake_hook.py・absent_ask_hook.py・
ask_waiter_hook.py）が自分を起こし、次の発話の一覧にも「新しく回答が来た」と出る。

処理が成功したら、そのaskについて:
- このセッションで知らせ済み（delivered）にし、追跡（tracked）から外す
- このセッションが質問したask（追跡していたもの）か、このセッションがcheck_inして
  いる作業を止めているaskなら、引き取りの印（hooks/ask_wake.py）も取る。同じ作業の
  別の窓を、自分が片付けた回答で起こさないため。それ以外のask（よその作業のaskに
  代わりに答えた等）は印を取らず、本来の窓が起きるのに任せる

resolve_ask の reopen（取り下げたaskをopenに戻す）は逆向きに扱う。取り下げのときに
このセッションや一覧が付けた知らせ済みの印と引き取りの印が残ると、開き直した後の回答で
誰も起きず、一覧にも出ない。そこで、このセッションの知らせ済みの印を外して追跡に戻し、
引き取りの印（誰が取ったものでも）を外す。ほかのセッションが付けた知らせ済みの印は
そのセッションの状態なので、ここからは外せない。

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
from src.services.ask_constants import RESOLVES_CLOSED_MARK

# add_logsのresolvesで閉じたaskを引くときに、直前とみなす秒数
RECENT_SECONDS = 120


def _response_values(tool_response) -> list | None:
    """MCPの戻り（テキストのJSON）を読む。読めない形ならNone。"""
    content = tool_response.get("content") if isinstance(tool_response, dict) else tool_response
    texts: list[str] = []
    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                texts.append(part["text"])
    if not texts:
        return None
    values = []
    for text in texts:
        try:
            values.append(json.loads(text))
        except ValueError:
            return None
    return values


def _response_failed(tool_response) -> bool:
    """resolve_askの戻りにerrorがあればTrue。読めない形なら失敗扱い（何もしない）。"""
    if isinstance(tool_response, dict) and "error" in tool_response:
        return True
    values = _response_values(tool_response)
    if not values:
        return True
    return any(not isinstance(v, dict) or "error" in v for v in values)


def _has_resolves(tool_input) -> bool:
    items = tool_input.get("items") if isinstance(tool_input, dict) else None
    return isinstance(items, list) and any(
        isinstance(i, dict) and (i.get("resolves") or i.get("answers_asks")) for i in items
    )


def _created_with_resolves(tool_response) -> list[int]:
    """add_decisions / add_logs の戻りから、resolves・answers_asksでaskや条件を閉じた記録のidを拾う。"""
    out: list[int] = []
    for value in _response_values(tool_response) or []:
        if not isinstance(value, dict):
            continue
        for item in value.get("created") or []:
            if not isinstance(item, dict) or not (
                item.get("resolved_conditions") or item.get("answered_asks")
            ):
                continue
            # add_decisionsの作った要素はdecision_idで返る（id_raw/idは古い形・他の記録向け）
            raw = item.get("decision_id", item.get("id_raw", item.get("id")))
            if isinstance(raw, int) and not isinstance(raw, bool):
                out.append(raw)
    return out


def _asks_closed_by_records(kind: str, record_ids: list[int]) -> list[int]:
    """resolvesで記録と同じ書き込みで閉じたask。decisionはpromoted_decision_idで引き、
    logは直前に「resolvesで閉じた」として見送られたものを引く（記録のidを持たないため）。"""
    from src.db import get_db_path

    try:
        conn = sqlite3.connect(f"file:{get_db_path()}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        if kind == "add_decisions":
            if not record_ids:
                return []
            marks = ",".join("?" * len(record_ids))
            rows = conn.execute(
                f"SELECT id FROM asks WHERE promoted_decision_id IN ({marks})", record_ids
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id FROM asks
                WHERE status = 'dismissed' AND triage_reason LIKE ?
                  AND triaged_at >= datetime('now', ?)
                """,
                (f"%{RESOLVES_CLOSED_MARK}%", f"-{RECENT_SECONDS} seconds"),
            ).fetchall()
        return [r[0] for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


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
        short = _extract_short_name(tool_name) if _is_calm_tool(tool_name) else None
        if short not in ("resolve_ask", "add_decisions", "add_logs"):
            return 0
        # サブエージェントの処理は親の窓が知っているとは限らないので、何もしない
        if data.get("agent_type"):
            return 0
        session_id = data.get("session_id")
        if not session_id:
            return 0
        tool_input = data.get("tool_input")
        state = HookState(session_id)
        checked_in = state.get_checked_in_activity()
        tracked = set(state.get_tracked_ask_ids())

        if short == "resolve_ask":
            ask_id = _ask_id(tool_input)
            if ask_id is None or _response_failed(data.get("tool_response")):
                return 0
            if is_remote_connection():
                # askの番号はリモートのDBのもの。ローカルの印・状態と突き合わせない
                return 0
            if isinstance(tool_input, dict) and tool_input.get("action") == "reopen":
                state.unmark_asks_delivered([ask_id])
                state.add_tracked_ask_ids([ask_id])
                ask_wake.release(ask_id)
                return 0
            ask_ids = [ask_id]
            # 自分で直接処理したaskは、どこの作業のものでも自分は知っている
            mine = {ask_id} if ask_id in tracked else set()
        else:
            if not _has_resolves(tool_input) or is_remote_connection():
                return 0
            ask_ids = _asks_closed_by_records(short, _created_with_resolves(data.get("tool_response")))
            if short == "add_logs":
                # logは時刻で引くので、別の窓が同じころ閉じたものを混ぜないよう、自分の
                # 質問か自分の作業を止めていたものに限る
                ask_ids = [
                    a for a in ask_ids
                    if a in tracked or (checked_in is not None and checked_in in _blocks(a))
                ]
            mine = set(ask_ids) & tracked
        if not ask_ids:
            return 0

        state.mark_asks_delivered(ask_ids)
        state.remove_tracked_ask_ids(ask_ids)
        for ask_id in ask_ids:
            if ask_id in mine or (checked_in is not None and checked_in in _blocks(ask_id)):
                ask_wake.claim(ask_id, session_id)
        return 0
    except Exception:
        return 0


if __name__ == "__main__":
    sys.exit(main())
