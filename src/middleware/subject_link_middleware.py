"""記録を書いたあと、本文に出てくる対象（machine/repo など）へ自動でつなぐ middleware。

add_decisions / add_logs / add_material / add_activity が成功したら、作られた id を
レスポンスから読み、subject_service.autolink で about 行を張る。対象の事実を check_in
で出す（subject_service.subjects_for_activity_with_conn）ための入口で、書き手が
set_subject(link=...) を呼び忘れても、別名が本文にあればつながる。
"""
from __future__ import annotations

import sys
from typing import Any

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from src.services import subject_service

# ツール名 → (記録の種別, idのキー, created 配列の中にあるか。False ならトップレベル)
_WRITE_TOOLS: dict[str, tuple[str, str, bool]] = {
    "add_decisions": ("decision", "decision_id", True),
    "add_logs": ("log", "log_id", True),
    "add_material": ("material", "material_id", False),
    "add_activity": ("activity", "activity_id", False),
}


def created_records(tool_name: str, structured: dict) -> list[tuple[str, int]]:
    """書き込み系ツールのレスポンスから、作られた記録の (種別, id) を読む。"""
    spec = _WRITE_TOOLS.get(tool_name)
    if spec is None or not isinstance(structured, dict) or "error" in structured:
        return []
    etype, key, nested = spec
    if nested:
        ids = [c.get(key) for c in structured.get("created") or [] if isinstance(c, dict)]
    else:
        ids = [structured.get(key)]
    return [(etype, i) for i in ids if isinstance(i, int) and not isinstance(i, bool)]


class SubjectLinkMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        result = await call_next(context)
        # 自動リンクは後付けの便利機能。ここで失敗しても本来の書き込みは成功しているので握りつぶす
        try:
            records = created_records(context.message.name, getattr(result, "structured_content", None) or {})
            if records:
                subject_service.autolink(records)
        except Exception as e:
            print(f"subject_link_middleware error: {e}", file=sys.stderr)
        return result
