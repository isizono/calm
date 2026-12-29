"""セッション台帳・目印・知らせの3つの middleware を、1つの層にまとめて登録する middleware。

ツール呼び出しのたびに通る層を1つにして、層ごとの呼び出しの手間を省く（中身はそれぞれの
middleware のまま）。順番は次のとおり:

1. 呼び出しの前: 台帳の「最後に動いた時刻」を記録に回す（session_touch_middleware）、
   launcherの目印ヘッダーを前回の値と比べる（session_marks_middleware）
2. 呼び出しの後: add_logs のログを目印の書き込みに回す（session_marks_middleware）、
   届ける知らせがあれば応答の末尾に足す（session_notes_middleware）

引数名の書き換え（arg_alias_middleware）の後、差分通知（delta_middleware）より外側に
置く（add_logs の正しい名前の引数を見て、知らせが応答の一番最後に来るように）。
"""
from __future__ import annotations

from typing import Any

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from src.middleware.session_marks_middleware import SessionMarksMiddleware
from src.middleware.session_notes_middleware import SessionNotesMiddleware
from src.middleware.session_touch_middleware import SessionTouchMiddleware


class SharedAwarenessMiddleware(Middleware):
    def __init__(
        self,
        touch: SessionTouchMiddleware | None = None,
        marks: SessionMarksMiddleware | None = None,
        notes: SessionNotesMiddleware | None = None,
    ) -> None:
        self._touch = touch or SessionTouchMiddleware()
        self._marks = marks or SessionMarksMiddleware()
        self._notes = notes or SessionNotesMiddleware()

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        self._touch.before_call()
        self._marks.before_call()
        result = await call_next(context)
        self._marks.after_call(context, result)
        return await self._notes.after_call(context, result)
