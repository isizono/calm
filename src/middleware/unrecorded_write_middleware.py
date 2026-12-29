"""記録の道具が成功したら、その作業の「まだ記録の無い書き換え」の行を閉じる middleware。

数えるのは手元の hook（hooks/write_tally.py）で、行が閉じていれば次の書き換えから数え直す。
どんな失敗も応答を壊さない。
"""
from __future__ import annotations

import logging
from typing import Any

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from src.infra.session_identity import get_caller_session_id
from src.services import previous_window_service

logger = logging.getLogger(__name__)

_RECORD_TOOLS = frozenset({"add_logs", "add_decisions", "add_material", "update_material"})


class UnrecordedWriteMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        result = await call_next(context)
        try:
            if is_record(context.message.name, context.message.arguments, result):
                previous_window_service.close_unrecorded(get_caller_session_id())
        except Exception:
            logger.warning("closing unrecorded writes failed", exc_info=True)
        return result


def is_record(tool: str, arguments: dict | None, result: Any) -> bool:
    """作業の経緯・決定・成果物が書かれたか。作業の説明の書き直しも、済んだ所を残すので数える。"""
    if tool not in _RECORD_TOOLS and not (tool == "update_activity" and (arguments or {}).get("description")):
        return False
    body = getattr(result, "structured_content", None)
    if getattr(result, "is_error", False) or not isinstance(body, dict) or "error" in body:
        return False
    # まとめて書く道具は、1件も書けなければ created が空で返る
    return "created" not in body or bool(body["created"])
