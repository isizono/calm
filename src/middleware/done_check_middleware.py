"""作業を開いた応答と、人に聞く直前の応答の先頭に、待ちが済んだと分かる確かめ方を置く middleware。

対象の道具は check_in（開いた作業の待ち）・find_answers（これから聞く問いと同じ話の待ち）・add_ask
（積んだ問いと同じ話の待ちと、止めた作業の待ち）。見る対象のある待ちが無ければ何も足さない。
どんな失敗も応答を壊さない。
"""
from __future__ import annotations

import contextlib
import logging
from typing import Any

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from src.db import get_connection
from src.infra.session_identity import is_unidentified_http_caller
from src.middleware.response_head import prepend
from src.services import done_check_service

logger = logging.getLogger(__name__)

NOTICE_KEY = "check_before_waiting"


def _waits(conn: Any, tool: str, args: dict, structured: dict) -> list[done_check_service.Wait]:
    if tool == "check_in":
        return done_check_service.waits_of_activity(conn, int(args["activity_id"]))
    waits = done_check_service.waits_near(conn, str(args["question"]))
    if tool == "add_ask":
        for activity_id in args.get("blocks") or []:
            waits += [w for w in done_check_service.waits_of_activity(conn, int(activity_id)) if w not in waits]
        # いま積んだ問いそのものは、確かめる相手ではない
        own = structured.get("id_raw", structured.get("id"))
        bound = {c.get("condition_id_raw") for c in structured.get("goal_conditions") or []}
        waits = [
            w for w in waits
            if w.target or not ((w.kind == "ask" and w.id == own) or (w.kind == "condition" and w.id in bound))
        ]
    return waits


class DoneCheckMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        result = await call_next(context)
        tool = context.message.name
        if tool not in ("check_in", "find_answers", "add_ask"):
            return result
        try:
            structured = getattr(result, "structured_content", None)
            if not isinstance(structured, dict) or "error" in structured:
                return result
            with contextlib.closing(get_connection(load_vec=False)) as conn:
                text = done_check_service.render(
                    conn,
                    _waits(conn, tool, context.message.arguments or {}, structured),
                    asking=tool != "check_in",
                    remote=is_unidentified_http_caller(),
                    posted_ask_id=structured.get("id_raw", structured.get("id")) if tool == "add_ask" else None,
                )
            if text:
                prepend(result, NOTICE_KEY, text)
        except Exception:  # noqa: BLE001
            logger.warning("adding how to check the waits failed", exc_info=True)
        return result
