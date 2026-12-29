"""掲示板の返事・答えの頼み・期限の知らせを、窓の次の呼び出しの応答の先頭に置く middleware。

呼ぶ道具の種類は問わず、どのつなぎ方でも効く。窓を見分けられない接続には、作業を開いた応答でだけ
届ける。サブエージェント（問いを出したのは親の窓）と、記録だけをする窓の呼び出しには出さない。
どんな失敗も応答を壊さない。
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
    get_caller_session_id,
    is_record_only_caller,
)
from src.middleware.response_head import fits, prepend
from src.services import board_delivery_service as delivery

logger = logging.getLogger(__name__)


def _opened_activity(message: mt.CallToolRequestParams, result: Any) -> int | None:
    """この呼び出しが開いた作業。開いていなければNone。"""
    structured = getattr(result, "structured_content", None)
    if not isinstance(structured, dict) or "error" in structured:
        return None
    if message.name == "check_in":
        value = (message.arguments or {}).get("activity_id")
    else:
        opened = structured.get("check_in_result")
        value = structured.get("activity_id") if isinstance(opened, dict) and "error" not in opened else None
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


class BoardDeliveryMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        result = await call_next(context)
        try:
            if current_agent_id() is None and not is_record_only_caller():
                deliver(get_caller_session_id(), _opened_activity(context.message, result), result)
        except Exception:  # noqa: BLE001
            logger.warning("delivering board replies to a session failed", exc_info=True)
        return result


def deliver(session_id: str | None, opened_activity_id: int | None, result: Any) -> None:
    if session_id is None and opened_activity_id is None:
        return
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        if delivery.route_waiting_questions(conn):
            conn.commit()
        text = delivery.take_notice(conn, session_id, opened_activity_id)
        if text and not fits(result, text):
            # 本来の結果を押し流さないよう、次の呼び出しで渡す（印も戻る）
            conn.rollback()
            return
        if text:
            prepend(result, delivery.NOTICE_KEY, text)
        conn.commit()
