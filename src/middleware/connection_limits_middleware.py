"""窓の最初の応答に、そのつなぎ方で動かない働きを1行だけ置く middleware。

- 窓を見分けられる接続（起動器の識別子・接続のid）: 窓ごとに一度だけ。出した印はDBに残す
- どちらの識別子も無い接続: 最初の1回を決められないので、作業を開いた応答と問いを積んだ応答に毎回置く

手元のClaude Codeでhookが動いていれば、知らせる物は無い。サブエージェント・無人実行・記録だけの窓には
出さない。どんな失敗も応答を壊さない。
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
    get_caller_session_id,
    is_record_only_caller,
    is_unidentified_http_caller,
)
from src.middleware.response_head import fits, prepend
from src.services import handling_table_service, rule_update_service

logger = logging.getLogger(__name__)

NOTICE_KEY = "connection_limits"


def _starts_or_waits(tool_name: str, result: Any) -> bool:
    structured = getattr(result, "structured_content", None)
    if not isinstance(structured, dict) or "error" in structured:
        return False
    return tool_name in ("check_in", "add_ask") or isinstance(structured.get("check_in_result"), dict)


class ConnectionLimitsMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        result = await call_next(context)
        try:
            if current_agent_id() is None and not is_record_only_caller():
                _attach(context.message.name, result)
        except Exception:  # noqa: BLE001
            logger.warning("adding the connection limits line failed", exc_info=True)
        return result


def _attach(tool_name: str, result: Any) -> None:
    unidentified = is_unidentified_http_caller()
    # HTTPの外（stdio・メモリ内）からの呼び出しは、つなぎ方を見分けられないので対象にしない
    session_id = get_caller_session_id() if unidentified else get_bridge_session_id()
    if session_id is None and not (unidentified and _starts_or_waits(tool_name, result)):
        return
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        if session_id is not None and rule_update_service.limits_shown(conn, session_id):
            return
        connection = handling_table_service.current_connection(conn)
        if connection is None or connection.headless:
            return
        line = handling_table_service.limits_line(connection)
        if line and not fits(result, line):
            # 本来の結果を押し流さないよう、次の呼び出しで渡す
            return
        if session_id is not None:
            conn.execute("BEGIN IMMEDIATE")
            if rule_update_service.limits_shown(conn, session_id):
                return
            rule_update_service.record_limits(conn, session_id, connection.kind, line)
        if line:
            prepend(result, NOTICE_KEY, line)
        conn.commit()
