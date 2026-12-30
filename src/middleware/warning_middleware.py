"""食い違いの警告の返事待ちを、窓の呼び出しの応答の先頭に置く middleware。

返事を書くまで、呼ぶたびに出す（返事を求める押し。近い決定との関係の欄だけは、求める回数と件数に上限がある）。サブエージェントの呼び出しには出さない
（宛先は親の窓とその作業）。どんな失敗も応答を壊さない。
"""
from __future__ import annotations

import contextlib
import sys
import time
from typing import Any

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from src.db import get_connection
from src.infra.session_identity import (
    delivery_key,
    get_bridge_session_id,
    get_caller_session_id,
)
from src.middleware.response_head import prepend
from src.services import (
    conflict_service,
    near_decision_service,
    stop_notice_service,
    warning_service,
)

# リモートサーバー（OAuth のコネクタ・CALM_URL の launcher の受け口）では False にする。そこの窓には
# 止める指示を運ぶ hook が無い（hook は CALM_URL のとき止める指示を取りに行かない）
HOOKS_CARRY_STOPS = True


class WarningDeliveryMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        called_at = time.time()
        result = await call_next(context)
        try:
            hooks = HOOKS_CARRY_STOPS and get_bridge_session_id() is not None
            session_id = get_caller_session_id()
            # 返事待ちの警告が一番上に来るよう、決着の行を先に置く
            deliver_conflicts(session_id, result)
            deliver(session_id, result, hooks=hooks, called_at=called_at)
        except Exception as e:
            print(f"warning_middleware.on_call_tool error: {e}", file=sys.stderr)
        return result


def deliver_conflicts(session_id: str | None, result: Any) -> None:
    """食い違いの結果の1行と、直していない分の促しを出す。失敗しても、続く返事待ちは出す。"""
    if session_id is None or delivery_key(session_id) != session_id:
        return
    try:
        with contextlib.closing(get_connection(load_vec=False)) as conn:
            lines = conflict_service.take_lines(conn, session_id)
            if conn.in_transaction:
                conn.commit()
    except Exception as e:  # noqa: BLE001
        print(f"warning_middleware.deliver_conflicts error: {e}", file=sys.stderr)
        return
    if lines:
        prepend(result, "conflict_text", "\n".join(lines))


def deliver(session_id: str | None, result: Any, hooks: bool = True, called_at: float | None = None) -> None:
    """hooks: 呼び出し元の窓に、止める指示を運ぶ hook（PreToolUse・Stop）があるか。called_at: 呼び出しの始まり（epoch秒）。"""
    if session_id is None or delivery_key(session_id) != session_id:
        return
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        # 人の止める指示は hook（PreToolUse・Stop）だけで届ける。道具の結果に混ぜると、窓は
        # 道具の結果の中の指示として扱い、従わないことがある
        pending = warning_service.pending_for_session(conn, session_id)
        read = warning_service.mark_read(conn, pending, session_id, time.time() if called_at is None else called_at)
        # 止める指示を出した窓に範囲を求める文（role='writer'）は指示ではないので、どの窓にも出す
        items = [i for i in pending if not hooks or i.get("human_words") is None or i.get("role") == "writer"]
        own = stop_notice_service.own_session_ids(conn, session_id)
        # 起動器が入れ替わった窓が、前の行で自分の出した指示を受け取らないようにする
        items = [i for i in items if i.get("role") == "writer" or i.get("sender_session_id") not in own]
        items = near_decision_service.to_show(items)
        followups, _ = stop_notice_service.take_followups(conn, own, stops=not hooks)
        if not items and not followups:
            if read:
                conn.commit()
            return
        warning_service.mark_items_delivered(conn, items, session_id)
        conn.commit()
    prepend(result, "warnings_text", "\n".join(t for t in (warning_service.render(items) if items else None, followups) if t))
    if items and result.structured_content is not None:
        result.structured_content["pending_warnings"] = [i["warning_id"] for i in items if "warning_id" in i]
