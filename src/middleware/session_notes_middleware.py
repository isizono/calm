"""同じものを触っている別のセッションの知らせを、宛先の次のツール呼び出しの応答の末尾に載せる middleware。

ツール呼び出しの経路でするのは、呼び出し元に未配達の知らせがあるかをメモリの集合
（session_notes_service.PendingIndex）で見ることだけ。あるときだけDBを読んで、
1件1〜2行を応答の末尾に足し、届けた印を付ける（差分通知 delta_middleware と同じ形で
result.content に足し、structured_content にも shared_awareness として入れる）。

- サブエージェント（current_agent_id がある呼び出し）には載せず、親の呼び出しで届ける。
  サブエージェントの check_in では突き合わせない（台帳の作業は親のもので、変わらない）
- check_in（add_activity の check_in も）の後は、突き合わせ（session_notes_service.on_checkin）を
  セッション台帳の別スレッドに積む。応答の経路では突き合わせない
- 接続IDの無い呼び出し元の check_in には、作業・日付ごとに1回だけ、その作業の強い一致を
  その応答で渡す（受け手を区別できないので積まない）

DBを読み書きする届け（deliver・anon_notes_for_checkin）は、イベントループを止めないよう
ワーカースレッドで走らせる（書き込みのロック待ちで他のセッションの呼び出しまで止めないため）。
失敗はツール呼び出しを失敗させず、deliver_failed として数える。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import anyio
import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from mcp.types import TextContent

from src.infra import session_identity
from src.middleware import response_head, session_touch_middleware
from src.middleware.session_touch_middleware import ToolCallTouchRecorder
from src.services import session_marks_service, session_notes_service
from src.services.checkin_queries import checkin_scope
from src.services.session_notes_service import PendingIndex

logger = logging.getLogger(__name__)

# check_inの結果を返すツール → 結果の入っているキー（Noneならトップレベル）
_CHECKIN_TOOLS: dict[str, str | None] = {"check_in": None, "add_activity": "check_in_result"}

STRUCTURED_KEY = "shared_awareness"
# 1回の応答に載せる知らせ（2件、content と structured_content の分）のために空けておく字数
NOTES_ROOM_CHARS = 2000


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
        return await self.after_call(context, await call_next(context))

    async def after_call(self, context: MiddlewareContext[mt.CallToolRequestParams], result: Any) -> Any:
        """ツール呼び出しの後: 届ける知らせがあれば応答の末尾に足す（result を返す）。"""
        # 知らせは後付けの補助。ここでの失敗でツール呼び出しを失敗させない
        try:
            fetch = self._plan(context.message.name, result)
        except Exception:
            logger.debug("session notes skipped", exc_info=True)
            return result
        if fetch is not None:
            try:
                inject_notes(result, await anyio.to_thread.run_sync(fetch))
            except Exception:
                logger.warning("session notes delivery failed", exc_info=True)
                self._get_recorder().submit(
                    lambda: session_marks_service.bump_counter(None, COUNTER_DELIVER_FAILED)
                )
        return result

    def _plan(self, tool_name: str, result: Any) -> Callable[[], list[dict]] | None:
        """メモリだけで決める。DBを読む届けが要るなら、その関数を返す（ワーカースレッドで呼ぶ）。"""
        if getattr(result, "is_error", False):
            return None
        identity = session_identity.get_caller_ledger_identity()
        is_subagent = session_identity.current_agent_id() is not None
        activity_id = _checkin_activity(tool_name, result) if tool_name in _CHECKIN_TOOLS else None

        if identity is None:
            if activity_id is not None and not is_subagent:
                anon_activity = activity_id
                return lambda: session_notes_service.anon_notes_for_checkin(anon_activity)
            return None

        session_id = identity[0]
        if is_subagent:
            return None
        if activity_id is not None:
            self._get_recorder().submit(lambda: session_notes_service.on_checkin(session_id))
        # 実用上限を超えた応答はファイルへ逃がされて知らせが読まれないので、入らないときは次の応答へ回す
        if self._get_index().has(session_id) and response_head.fits(result, " " * NOTES_ROOM_CHARS):
            return lambda: session_notes_service.deliver(session_id)
        return None


COUNTER_DELIVER_FAILED = session_notes_service.COUNTER_DELIVER_FAILED
