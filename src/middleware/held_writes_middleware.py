"""起動器が付けた書き込みの番号と、預かった記録の知らせを受け取る middleware。

- 番号の付いた書き込みは1回だけ受け付ける。同じ番号がもう入っていれば、書かずに前の記録を返す
- 起動器が送ってきた「送り直した件数・預かっている件数」の1行を応答の先頭に置く。入りきらなければ
  置かず、起動器が次の呼び出しでもう一度送る

起動器を通らない接続にはどちらのヘッダも無く、何も変わらない。
"""
from __future__ import annotations

from typing import Any
from urllib.parse import unquote

import mcp.types as mt
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult

from src.infra.held_writes import (
    HOLDABLE_TOOLS,
    NOTICE_HEADER,
    NOTICE_KEY,
    WRITE_ID_HEADER,
)
from src.middleware.response_head import fits, prepend
from src.services import write_receipt_service


def _header(name: str) -> str | None:
    try:
        from fastmcp.server.dependencies import get_http_headers

        value = get_http_headers().get(name)
    except Exception:  # noqa: BLE001
        return None
    return value.strip() or None if isinstance(value, str) else None


class HeldWritesMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        write_id = _header(WRITE_ID_HEADER) if context.message.name in HOLDABLE_TOOLS else None
        if write_id is None:
            result = await call_next(context)
        else:
            try:
                records, result = await write_receipt_service.run_once(write_id, lambda: call_next(context))
            except write_receipt_service.StillWriting as e:
                raise ToolError("同じ記録の書き込みがまだ終わっていません。少し待ってから確かめてください") from e
            if records:
                message = "この記録は、接続が切れる前か送り直しで既に入っていたので、二重には書いていません"
                if missing := write_receipt_service.missing_note(context.message.arguments, records):
                    message += f"。{missing}"
                if context.message.name == "add_activity":
                    message += "。この作業に入るにはcheck_inを呼んでください"
                result = ToolResult(structured_content={"already_recorded": records, "message": message})
        notice = _header(NOTICE_HEADER)
        if notice and fits(result, text := unquote(notice)):
            prepend(result, NOTICE_KEY, text)
        return result
