"""手入れする仕組みがあるとき、作業を開いた応答と新着の応答の先頭に1行だけ置く middleware。

出すのは全体で1週間に1行まで。範囲の決まった仕事を任された呼び出し（サブエージェント・無人実行・
記録だけの窓）には出さない。どんな失敗も応答を壊さない。
"""
from __future__ import annotations

import contextlib
import logging
from typing import Any

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from src.db import get_connection
from src.infra.session_identity import get_caller_session_id, is_record_only_caller
from src.middleware.response_head import prepend
from src.services import mechanism_status_service
from src.services.ask_handover_service import caller_takes_orphans

logger = logging.getLogger(__name__)

NOTICE_KEY = "mechanism_notice"


def _opens_work_or_brings_news(tool_name: str, result: Any) -> bool:
    structured = getattr(result, "structured_content", None)
    if not isinstance(structured, dict) or "error" in structured:
        return False
    if tool_name == "check_in" or "delta" in structured:
        return True
    opened = structured.get("check_in_result")
    return isinstance(opened, dict) and "error" not in opened


class MechanismNoticeMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        result = await call_next(context)
        try:
            if _opens_work_or_brings_news(context.message.name, result) and not is_record_only_caller():
                with contextlib.closing(get_connection(load_vec=False)) as conn:
                    if caller_takes_orphans(conn, get_caller_session_id()):
                        line = mechanism_status_service.take_notice(conn)
                        if line:
                            # 出した時刻を残せなければ出さない（残せない間、毎回出続けるのを避ける）
                            conn.commit()
                            prepend(result, NOTICE_KEY, line)
        except Exception:  # noqa: BLE001
            logger.warning("adding the upkeep notice failed", exc_info=True)
        return result
