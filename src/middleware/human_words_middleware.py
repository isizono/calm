"""まだ記録に結ばれていない人の言葉を、応答の先頭に置く middleware。

作業を開いた応答には、もう閉じた別の窓で言われた分を渡す。それ以外も含むどの応答でも、この会話で
言われた名前・値・状態の1行の確かめを、1つの発言につき1回だけ渡す（この呼び出し自身が結んだ分は出さない）。
サブエージェントと、記録だけをする窓の呼び出し、別の機械からの接続には出さない。どんな失敗も応答を壊さない。
"""
from __future__ import annotations

import contextlib
import logging
from typing import Any

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from src.db import get_connection
from src.infra.session_identity import (
    current_agent_id,
    get_bridge_session_id,
    is_record_only_caller,
    resolve_cli_session,
)
from src.middleware.response_head import fits, prepend
from src.services import human_words_service as words
from src.services.checkin_queries import checkin_scope

logger = logging.getLogger(__name__)


def _opened_activity(tool_name: str, result: Any) -> int | None:
    structured = getattr(result, "structured_content", None)
    if not isinstance(structured, dict):
        return None
    scope = checkin_scope(structured if tool_name == "check_in" else structured.get("check_in_result") or {})
    return scope[0] if scope else None


def _notice(tool_name: str, result: Any) -> str:
    parts = []
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        session_id = get_bridge_session_id()
        if session_id is None or not words.is_kept(conn) or not words.is_local_window(session_id):
            return ""
        conversation = words.caller_conversation(conn, session_id)
        activity_id = _opened_activity(tool_name, result)
        if activity_id is not None:
            # ベータ機能を切った後は控える時の掃除が来ないので、ここでも期限の過ぎた分を消す
            words.prune(conn)
            conn.commit()
            cwd = (resolve_cli_session(session_id) or {}).get("cwd")
            parts.append(words.take_for_opening(conn, conversation, activity_id, cwd))
        if conversation is not None:
            parts.append(words.take_nudge(conn, conversation))
        text = "\n\n".join(p for p in parts if p)
        # 本来の結果を押し流すなら、印を付けずに次の呼び出しへ回す
        if text and fits(result, text):
            conn.commit()
            return text
    return ""


class HumanWordsMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        carries = current_agent_id() is None and not is_record_only_caller()
        result = await call_next(context)
        try:
            if carries and (text := _notice(context.message.name, result)):
                prepend(result, words.NOTICE_KEY, text)
        except Exception:  # noqa: BLE001
            logger.warning("adding unrecorded human words failed", exc_info=True)
        return result
