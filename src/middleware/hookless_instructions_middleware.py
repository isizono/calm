"""launcherを通らないHTTPの接続（hookの無い窓）にだけ、初期化の応答の利用ガイドを差し替える middleware。

launcherの接続（ブリッジのヘッダ付き）の応答には手を付けない。どんな失敗も初期化を壊さない。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from src.infra.session_identity import _in_http_request, get_bridge_session_id

logger = logging.getLogger(__name__)


class HooklessInstructionsMiddleware(Middleware):
    def __init__(self, build: Callable[[], str]):
        self.build = build

    async def _swap(self, context: MiddlewareContext, call_next: CallNext) -> Any:
        result = await call_next(context)
        try:
            if not _in_http_request() or get_bridge_session_id() is not None:
                return result
            if isinstance(result, dict):
                if result.get("instructions"):
                    result["instructions"] = self.build()
            elif result is not None and getattr(result, "instructions", None):
                result.instructions = self.build()
        except Exception:  # noqa: BLE001
            logger.warning("hookless instructions swap failed", exc_info=True)
        return result

    on_initialize = _swap
    on_discover = _swap
