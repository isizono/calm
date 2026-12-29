"""受け箱に入らなかった問いを控え、応答の先頭で返す middleware。

- LostAskCaptureMiddleware: add_askが断られたら中身を控え、断った応答に直し方を添える。引数の形が違って
  ツールに届く前に断られた分も拾えるよう、引数を直すmiddlewareと例外を残すmiddlewareより外側に登録する
- LostAskNoticeMiddleware: 作業を人待ちにした応答と、同じ窓の次の応答・その作業を開いた応答に置く

記録だけをする窓には何もしない。どんな失敗も応答を壊さない。
"""
from __future__ import annotations

import contextlib
import logging
from typing import Any

import mcp.types as mt
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from src.db import get_connection
from src.infra.session_identity import (
    current_agent_id,
    delivery_key,
    get_caller_session_id,
    is_record_only_caller,
)
from src.middleware.response_head import fits, prepend
from src.services import lost_ask_service
from src.services.ask_handover_service import caller_takes_orphans
from src.services.wait_evidence_service import has_waiting_mark

logger = logging.getLogger(__name__)


def _structured(result: Any) -> dict:
    structured = getattr(result, "structured_content", None)
    return structured if isinstance(structured, dict) else {}


def _keep(args: object, refusal: str) -> str | None:
    try:
        if not isinstance(args, dict) or is_record_only_caller():
            return None
        with contextlib.closing(get_connection(load_vec=False)) as conn:
            note = lost_ask_service.keep_refused(conn, delivery_key(get_caller_session_id()), args, refusal)
            conn.commit()
            return note
    except Exception:  # noqa: BLE001
        logger.warning("keeping a refused question failed", exc_info=True)
        return None


class LostAskCaptureMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        if context.message.name != "add_ask":
            return await call_next(context)
        try:
            result = await call_next(context)
        except Exception as e:
            note = _keep(context.message.arguments, str(e))
            if note is None:
                raise
            raise ToolError(f"{e}\n{note}") from e
        response = _structured(result)
        error = response.get("error")
        # idが付いた失敗は、問い自体は受け箱に入っている
        if isinstance(error, dict) and "id" not in response:
            note = _keep(context.message.arguments, str(error.get("message") or error.get("code") or ""))
            if note:
                prepend(result, lost_ask_service.NOTICE_KEY, note)
        return result


def _put_on_human(tool: str, args: dict, response: dict) -> int | None:
    """この呼び出しが人待ちにした作業。題の印か、止まっている理由の相手で見る。"""
    if tool not in ("update_activity", "add_activity") or "error" in response:
        return None
    title = args.get("title")
    if args.get("stop_holder") != "human" and not (isinstance(title, str) and has_waiting_mark(title)):
        return None
    activity_id = response.get("activity_id")
    return activity_id if isinstance(activity_id, int) else None


def _opened(tool: str, args: dict, response: dict) -> int | None:
    """この呼び出しが開いた作業。"""
    if "error" in response:
        return None
    if tool == "check_in":
        activity_id = args.get("activity_id")
    else:
        inner = response.get("check_in_result")
        activity_id = response.get("activity_id") if isinstance(inner, dict) and "error" not in inner else None
    try:
        return int(activity_id) if activity_id is not None else None
    except (TypeError, ValueError):
        return None


class LostAskNoticeMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        result = await call_next(context)
        try:
            if not is_record_only_caller():
                _attach(context.message.name, context.message.arguments or {}, result)
        except Exception:  # noqa: BLE001
            logger.warning("adding the notice of lost questions failed", exc_info=True)
        return result


def _attach(tool: str, args: dict, result: Any) -> None:
    response = _structured(result)
    if tool == "add_ask" and "error" in response:
        # 外側で断りの文を同じキーに置くので、ほかの控えは次の応答に回す
        return
    caller = get_caller_session_id()
    key = delivery_key(caller)
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        waiting = _put_on_human(tool, args, response)
        text = lost_ask_service.keep_unasked_wait(conn, key, waiting) if waiting is not None else None
        if text is None:
            text = lost_ask_service.take_notices(
                conn, key,
                # サブエージェントには、自分が書いた控えだけを返す
                _opened(tool, args, response) if current_agent_id() is None else None,
                takes_unbound=caller_takes_orphans(conn, caller),
                fits=lambda t: fits(result, t),
            )
        # 応答に置いてから印を確定する。途中で落ちたら、次の呼び出しで出し直す
        if text:
            prepend(result, lost_ask_service.NOTICE_KEY, text)
        if conn.in_transaction:
            conn.commit()
