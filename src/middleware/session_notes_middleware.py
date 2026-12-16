"""同じものを触っている別のセッションの知らせを、宛先の次のツール呼び出しの応答の末尾に載せる middleware。

ツール呼び出しの経路でするのは、呼び出し元に未配達の知らせがあるかをメモリの集合
（session_notes_service.PendingIndex）で見ることだけ。あるときだけDBを読んで、
1件1〜2行を応答の末尾に足し、届けた印を付ける（差分通知 delta_middleware と同じ形で
result.content に足し、structured_content にも shared_awareness として入れる）。

- サブエージェント（current_agent_id がある呼び出し）には載せず、親の呼び出しで届ける
- check_in（add_activity の check_in も）の後は、突き合わせ（session_notes_service.on_checkin）を
  セッション台帳の別スレッドに積む。応答の経路では突き合わせない
- 接続IDの無い呼び出し元の check_in には、作業・日付ごとに1回だけ、その作業の強い一致を
  その応答で渡す（受け手を区別できないので積まない）
"""
from __future__ import annotations

import logging
from typing import Any

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from mcp.types import TextContent

from src.infra import session_identity
from src.middleware import session_touch_middleware
from src.middleware.session_touch_middleware import ToolCallTouchRecorder
from src.services import session_notes_service
from src.services.checkin_queries import checkin_scope
from src.services.session_notes_service import PendingIndex

logger = logging.getLogger(__name__)

# check_inの結果を返すツール → 結果の入っているキー（Noneならトップレベル）
_CHECKIN_TOOLS: dict[str, str | None] = {"check_in": None, "add_activity": "check_in_result"}

STRUCTURED_KEY = "shared_awareness"


def _checkin_activity(tool_name: str, result: Any) -> int | None:
    if tool_name not in _CHECKIN_TOOLS:
        return None
    structured = getattr(result, "structured_content", None)
    if not isinstance(structured, dict):
        return None
    nested = _CHECKIN_TOOLS[tool_name]
    if nested is not None:
        structured = structured.get(nested)
        if not isinstance(structured, dict):
            return None
    scope = checkin_scope(structured)
    return scope[0] if scope else None


def inject_notes(result: Any, notes: list[dict]) -> None:
    """知らせを応答の末尾に足す（本文に1件1〜2行、structured_contentにも同じもの）。"""
    if not notes:
        return
    result.content.append(TextContent(type="text", text="\n".join(n["text"] for n in notes)))
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        structured[STRUCTURED_KEY] = notes


class SessionNotesMiddleware(Middleware):
    def __init__(
        self,
        recorder: ToolCallTouchRecorder | None = None,
        index: PendingIndex | None = None,
    ) -> None:
        self._recorder = recorder
        self._index = index

    def _get_recorder(self) -> ToolCallTouchRecorder:
        return self._recorder or session_touch_middleware.get_recorder()

    def _get_index(self) -> PendingIndex:
        return self._index or session_notes_service.get_index()

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        result = await call_next(context)
        # 知らせは後付けの補助。ここでの失敗でツール呼び出しを失敗させない
        try:
            self._after(context.message.name, result)
        except Exception:
            logger.debug("session notes skipped", exc_info=True)
        return result

    def _after(self, tool_name: str, result: Any) -> None:
        if getattr(result, "is_error", False):
            return
        identity = session_identity.get_caller_ledger_identity()
        is_subagent = session_identity.current_agent_id() is not None
        activity_id = _checkin_activity(tool_name, result) if tool_name in _CHECKIN_TOOLS else None

        if identity is None:
            if activity_id is not None and not is_subagent:
                inject_notes(result, session_notes_service.anon_notes_for_checkin(activity_id))
            return

        session_id = identity[0]
        if activity_id is not None:
            self._get_recorder().submit(lambda: session_notes_service.on_checkin(session_id))
        if is_subagent:
            return
        if self._get_index().has(session_id):
            inject_notes(result, session_notes_service.deliver(session_id))
