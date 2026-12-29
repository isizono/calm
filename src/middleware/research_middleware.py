"""調べた結果の資料に見た元と確かめ方が欠けていれば、書いた応答の先頭で1回だけ尋ねる middleware。

調べた結果とみなすのは、add_material の出典が外の資料を指すときと、この窓が調べものを続けた後で最初に
残した資料のとき。前者はどのつなぎ方でも働く。資料は保存済みで、尋ねても書き込みは取り消さない。
窓が記録を残したら、続いていた調べものを残った回として閉じる（途中の促しの数え方）。
どんな失敗も応答を壊さない。
"""
from __future__ import annotations

import contextlib
import logging
import sqlite3
from typing import Any

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from src.db import get_connection
from src.infra.session_identity import (
    current_agent_id,
    get_bridge_session_id,
    is_record_only_caller,
)
from src.middleware.response_head import prepend
from src.services import research_service, validity_service

logger = logging.getLogger(__name__)

_MATERIAL_TOOLS = ("add_material", "update_material")
_RECORD_TOOLS = (*_MATERIAL_TOOLS, "add_logs", "add_decisions")


def _wrote(tool: str, args: dict, structured: dict) -> bool:
    if "error" in structured:
        return False
    if tool == "update_material":
        return bool(args.get("content"))
    return tool == "add_material" or bool(structured.get("created"))


def _question(conn: sqlite3.Connection, tool: str, args: dict, material_id: Any, run_calls: int) -> str | None:
    """update_material は、調べものを続けた後の最初の記録のときだけ見る。尋ねた後の書き足しでは尋ね直さない。"""
    after_research = run_calls >= research_service.NUDGE_AFTER
    if not after_research and not (
        tool == "add_material" and research_service.is_web_source(str(args.get("source") or ""))
    ):
        return None
    row = conn.execute("SELECT content FROM materials WHERE id = ?", (material_id,)).fetchone()
    return research_service.missing_evidence_text(material_id, row["content"]) if row else None


def _drop_validity_request(structured: dict) -> None:
    """確かめ直す日を行ごとに頼んだ応答では、期限の欄を頼む文を重ねない。版の欠けの頼みは残す。"""
    request = structured.get("validity_request")
    if not request:
        return
    if request.startswith(validity_service.VERSION_MISSING):
        structured["validity_request"] = validity_service.VERSION_MISSING
    else:
        del structured["validity_request"]


class ResearchMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        result = await call_next(context)
        tool = context.message.name
        if tool not in _RECORD_TOOLS:
            return result
        try:
            structured = getattr(result, "structured_content", None)
            args = context.message.arguments or {}
            if not isinstance(structured, dict) or not _wrote(tool, args, structured):
                return result
            # 回数は会話の親の窓で数えているので、サブエージェントの記録では閉じない
            window = get_bridge_session_id() if current_agent_id() is None else None
            text = None
            with contextlib.closing(get_connection(load_vec=False)) as conn:
                run_calls = research_service.open_run_calls(conn, window) if window else 0
                # 記録だけをする窓は update_material を使えないので尋ねない
                if tool in _MATERIAL_TOOLS and not is_record_only_caller():
                    text = _question(conn, tool, args, structured.get("material_id"), run_calls)
                if run_calls:
                    research_service.mark_saved(conn, window)
                    conn.commit()
            if text:
                prepend(result, research_service.NOTICE_KEY, text)
                _drop_validity_request(result.structured_content)
        except Exception:  # noqa: BLE001
            logger.warning("asking for the evidence of a research material failed", exc_info=True)
        return result
