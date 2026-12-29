"""作業を開いた窓に渡した片付け1件の結果を、道具が呼ばれた後に記録へ付ける middleware。

応答には何も足さない。どんな失敗も応答を壊さない。
"""
from __future__ import annotations

import contextlib
import logging
from typing import Any

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from src.db import get_connection
from src.infra.session_identity import get_caller_session_id
from src.services import tidy_service

logger = logging.getLogger(__name__)

# 片付けになりうる道具
SETTLING_TOOLS = frozenset({
    "judge_goal", "update_goal", "update_activity", "resolve_ask", "add_ask", "reply_warning",
    "resolve_destabilization", "retract", "add_decisions", "add_logs", "add_relation", "remove_relation",
})


class TidyMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        result = await call_next(context)
        if context.message.name in SETTLING_TOOLS:
            try:
                with contextlib.closing(get_connection(load_vec=False)) as conn:
                    if tidy_service.record_outcomes_with_conn(conn, get_caller_session_id()):
                        conn.commit()
            except Exception:  # noqa: BLE001
                logger.warning("recording what became of a tidy-up failed", exc_info=True)
        return result
