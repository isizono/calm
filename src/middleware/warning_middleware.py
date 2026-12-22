"""食い違いの警告の返事待ちを、窓の呼び出しの応答の先頭に置く middleware。

返事を書くまで、呼ぶたびに出す（返事を求める押し）。サブエージェントの呼び出しには出さない
（宛先は親の窓とその作業）。どんな失敗も応答を壊さない。
"""
from __future__ import annotations

import contextlib
import sys
from typing import Any

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from mcp.types import TextContent

from src.db import get_connection
from src.infra.session_identity import delivery_key, get_caller_session_id
from src.services import warning_service


class WarningDeliveryMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        result = await call_next(context)
        try:
            deliver(get_caller_session_id(), result)
        except Exception as e:
            print(f"warning_middleware.on_call_tool error: {e}", file=sys.stderr)
        return result


def deliver(session_id: str | None, result: Any) -> None:
    if session_id is None or delivery_key(session_id) != session_id:
        return
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        items = warning_service.pending_for_session(conn, session_id)
        if not items:
            return
        warning_service.mark_delivered(conn, [i["warning_id"] for i in items if not i["delivered"]], session_id)
        conn.commit()
    text = warning_service.render(items)
    result.content.insert(0, TextContent(type="text", text=text))
    if result.structured_content is not None:
        # 構造化された値のある応答では、Claude Code は値だけを窓に見せて content の文を捨てる。
        # 届けた印を付けた以上、文は値の先頭にも置く
        rest = {k: v for k, v in result.structured_content.items() if k != "warnings_text"}
        result.structured_content.clear()
        result.structured_content.update({"warnings_text": text, **rest})
        result.structured_content["pending_warnings"] = [i["warning_id"] for i in items]
