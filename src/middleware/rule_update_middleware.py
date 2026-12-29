"""書き換わった決まりを、開いたままの窓へ届ける middleware。

窓（起動器の識別子）ごとに渡した版をDBに残し、次のツール呼び出しで今の文と違えば、変わった行だけを
応答の先頭に一度置く。サブエージェントの呼び出しには出さない。起動器を通らない接続は窓を見分けられない
ので対象にせず、check_inの1行（src/main.py）に任せる。どんな失敗も応答を壊さない。
"""
from __future__ import annotations

import contextlib
import logging
from typing import Any

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from mcp.types import TextContent

from src.db import get_connection
from src.infra.session_identity import current_agent_id, get_bridge_session_id
from src.services import rule_update_service
from src.services.rule_update_service import Change, GuideFor

logger = logging.getLogger(__name__)

# 決まりを書き換えるツール。自分で書いた行を書いた窓に送り返さないよう、呼ぶ前に比べておく
_RULE_WRITING_TOOLS = frozenset(
    {"add_decisions", "add_habit", "demote_tag_notes", "import_bundle", "update_habit", "update_tag"}
)


class RuleBaselineMiddleware(Middleware):
    """接続の初めに、その窓が読んだ版を残す。mount先の初期化は内側を通らないので、リモートにも登録する。"""

    def __init__(self, guide_for: GuideFor):
        self.guide_for = guide_for

    async def _record(self, context: MiddlewareContext, call_next: CallNext) -> Any:
        result = await call_next(context)
        try:
            session_id = get_bridge_session_id()
            if session_id is not None:
                with contextlib.closing(get_connection(load_vec=False)) as conn:
                    rule_update_service.record_opened(conn, session_id, self.guide_for)
                    conn.commit()
        except Exception:  # noqa: BLE001
            logger.warning("recording the rules given at connect failed", exc_info=True)
        return result

    on_initialize = _record
    on_discover = _record


class RuleUpdateMiddleware(Middleware):
    def __init__(self, guide_for: GuideFor):
        self.guide_for = guide_for

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        session_id = get_bridge_session_id() if current_agent_id() is None else None
        if session_id is None:
            return await call_next(context)
        writes = context.message.name in _RULE_WRITING_TOOLS
        # 呼び出しが失敗したときに届けた印だけが残らないよう、呼ぶ前の分はcommitしない
        before = self._take(session_id, None, commit=False) if writes else []
        result = await call_next(context)
        changes = self._take(session_id, result, commit=True)
        try:
            attach(result, before if writes else changes)
        except Exception:  # noqa: BLE001
            logger.warning("attaching rule changes failed", exc_info=True)
        return result

    def _take(self, session_id: str, result: Any, *, commit: bool) -> list[Change]:
        try:
            with contextlib.closing(get_connection(load_vec=False)) as conn:
                changes = rule_update_service.take_changes(conn, session_id, self.guide_for, _tag_notes_in(result))
                if commit:
                    conn.commit()
                else:
                    conn.rollback()
                return changes
        except Exception:  # noqa: BLE001
            logger.warning("comparing the rules given to a session failed", exc_info=True)
            return []


def _tag_notes_in(result: Any) -> list[dict]:
    """応答が運ぶtag_notes。置き場は、書き込み系の一番上・check_inのenv・add_activityの中のcheck_in。"""
    structured = getattr(result, "structured_content", None)
    if not isinstance(structured, dict):
        return []
    found: list[dict] = []
    for holder in (structured, structured.get("check_in_result")):
        if not isinstance(holder, dict):
            continue
        for place in (holder, holder.get("env")):
            notes = place.get("tag_notes") if isinstance(place, dict) else None
            if isinstance(notes, list):
                found.extend(n for n in notes if isinstance(n, dict))
    return found


def attach(result: Any, changes: list[Change]) -> None:
    """応答の先頭に置く。構造化された値だけを窓に見せるクライアントがあるので、値の最初のキーにも入れる。"""
    if not changes:
        return
    text = rule_update_service.render(changes)
    result.content.insert(0, TextContent(type="text", text=text))
    structured = result.structured_content
    if structured is not None:
        rest = {k: v for k, v in structured.items() if k != rule_update_service.NOTICE_KEY}
        structured.clear()
        structured.update({rule_update_service.NOTICE_KEY: text, **rest})
