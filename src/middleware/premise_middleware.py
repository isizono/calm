"""窓が読んだ決定を覚え、読んだ後に変わったら次の呼び出しの応答の先頭に1回置く middleware。

サブエージェントは親と別に覚える（親が読んだ決定はサブエージェントに見えていない）。窓を見分けられない
接続では何もしない。どんな失敗も応答を壊さない。
"""
from __future__ import annotations

import contextlib
import sys
from typing import Any

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from src.db import get_connection
from src.infra.session_identity import delivery_key, get_caller_session_id
from src.middleware.response_head import prepend
from src.services import premise_service


class PremiseChangeMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        session_id = get_caller_session_id()
        key = delivery_key(session_id)
        if session_id is None or key is None:
            return await call_next(context)
        named = _ints_in(context.message.arguments)
        gap: list[premise_service.Change] = []
        before: set[int] = set()
        forgot = key == session_id and not premise_service.is_known(key)
        try:
            if forgot or premise_service.has_read(key, named):
                with contextlib.closing(get_connection(load_vec=False)) as conn:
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
                own = {c.decision_id for c in premise_service.changed(conn, key, only=named)} - before
                if premise_service.is_known(key):
                    gap = []  # 並んで走った呼び出しか書き換え前のhookが、もう知らせた
                premise_service.note_read(conn, key, premise_service.decision_ids_in(result.structured_content))
                text = premise_service.take(conn, key, gap, own)
            if text:
                prepend(result, premise_service.NOTICE_KEY, text)
        except Exception as e:
            print(f"premise_middleware after call error: {e}", file=sys.stderr)
        return result


def _ints_in(value: Any) -> set[int]:
    if type(value) is int:
        return {value}
    if isinstance(value, dict):
        return set().union(*(_ints_in(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_ints_in(v) for v in value))
    return set()
