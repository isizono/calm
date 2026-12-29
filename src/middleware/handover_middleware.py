"""会話で最初の呼び出しの応答に、引き継ぎの要点を一度だけ置く middleware。

呼ぶ道具の種類は問わない。起動器を通らない接続は窓を見分けられず最初の1回を決められないので、対象に
しない（作業を開いた応答の一覧だけが届く）。サブエージェントと、記録だけをする窓の呼び出しにも
出さない。どんな失敗も応答を壊さない。
"""
from __future__ import annotations

import contextlib
import logging
from typing import Any

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from src.config import CHECKIN_HARD_MAX_CHARS
from src.db import get_connection
from src.infra.session_identity import (
    current_agent_id,
    get_bridge_session_id,
    is_record_only_caller,
    resolve_cli_session,
)
from src.middleware.response_head import prepend
from src.services import session_handover_service as handover
from src.services.response_budget import measure_chars

logger = logging.getLogger(__name__)


def _fits(result: Any, text: str) -> bool:
    """足しても応答が実用上限（超えるとクライアントが結果ごとファイルへ逃がす）に収まるか。"""
    structured = result.structured_content
    size = (
        measure_chars(structured) if structured is not None
        else sum(len(getattr(c, "text", "")) for c in result.content)
    )
    return size + len(text) <= CHECKIN_HARD_MAX_CHARS


class SessionHandoverMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        session_id = get_bridge_session_id() if current_agent_id() is None and not is_record_only_caller() else None
        if session_id is None:
            return await call_next(context)
        cli: dict = {}
        due, text = False, ""
        try:
            cli = resolve_cli_session(session_id) or {}
            with contextlib.closing(get_connection(load_vec=False)) as conn:
                due = handover.is_due(conn, session_id, cli.get("cli_session_id"))
                if due and not handover.is_reconnect(conn, session_id, cli.get("cli_session_id")):
                    # 呼び出しの前に組む。この呼び出し自身が開いた作業や答えた問いを、前の窓のものとして出さない
                    text = handover.build(conn, session_id, cli.get("cwd"))
        except Exception:  # noqa: BLE001
            due = False
            logger.warning("building the handover for a session failed", exc_info=True)
        result = await call_next(context)
        if not due:
            return result
        try:
            if text and not _fits(result, text):
                # 本来の結果を押し流さないよう、次の呼び出しで渡す
                return result
            with contextlib.closing(get_connection(load_vec=False)) as conn:
                if handover.claim(conn, session_id, cli.get("cli_session_id")):
                    # 応答に置いてから印を確定する。途中で落ちたら、次の呼び出しで渡し直す
                    if text:
                        prepend(result, handover.NOTICE_KEY, text)
                    conn.commit()
        except Exception:  # noqa: BLE001
            logger.warning("delivering the handover to a session failed", exc_info=True)
        return result
