"""窓が読んだ決定を覚え、読んだ後に変わったら次の呼び出しの応答の先頭に1回置く middleware。

サブエージェントは親と別に覚える（親が読んだ決定はサブエージェントに見えていない）。窓を見分けられない
接続と、記録だけをする窓では何もしない。どんな失敗も応答を壊さない。
"""
from __future__ import annotations

import contextlib
import sys
from typing import Any

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from src.db import get_connection
from src.infra.session_identity import (
    delivery_key,
    get_caller_session_id,
    is_record_only_caller,
)
from src.middleware.response_head import fits, prepend
from src.services import premise_service


class PremiseChangeMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        session_id = get_caller_session_id()
        key = delivery_key(session_id)
        if session_id is None or key is None or is_record_only_caller():
            return await call_next(context)
        named = ints_in(context.message.arguments)
        gap: list[premise_service.Change] = []
        before: set[int] = set()
        forgot = key == session_id and not premise_service.is_known(key)
        try:
            replies = context.message.name == "reply_warning"
            if forgot or replies or premise_service.has_read(key, named):
                with contextlib.closing(get_connection(load_vec=False)) as conn:
                    if replies:
                        named |= premise_service.named_by_reply(conn, (context.message.arguments or {}).get("warning_id"))
                    # 台帳の「前の呼び出し」は、この呼び出しが済むと書き換わるので先に読む
                    if forgot:
                        gap = premise_service.gap_changes(conn, session_id)
                    before = {c.decision_id for c in premise_service.changed(conn, key, only=named)}
        except Exception as e:
            print(f"premise_middleware before call error: {e}", file=sys.stderr)

        result = await call_next(context)

        try:
            with contextlib.closing(get_connection(load_vec=False)) as conn:
                # 引数に名指しされた（または置き換えた先が名指しされた）決定で、この呼び出しの間に
                # 変わったものは、窓が自分で変えた
                premise_service.settle(
                    key, [c for c in premise_service.changed(conn, key, only=named) if c.decision_id not in before]
                )
                # 並んで走った呼び出しか道具の前のhookが先に作り直していれば、gap はもう知らせたか、そちらが持っている
                premise_service.hold_gap(conn, key, gap)
                premise_service.note_read(conn, key, premise_service.decision_ids_in(result.structured_content))
                notice = premise_service.unread(conn, key)
            # 収まらなければ本来の結果を優先し、次の呼び出しで渡す
            if notice and fits(result, notice.text):
                prepend(result, premise_service.NOTICE_KEY, notice.text)
                premise_service.told(key, notice)
        except Exception as e:
            print(f"premise_middleware after call error: {e}", file=sys.stderr)
        return result


def ints_in(value: Any) -> set[int]:
    if type(value) is int:
        return {value}
    if isinstance(value, dict):
        return set().union(*(ints_in(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(ints_in(v) for v in value))
    return set()
