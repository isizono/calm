"""ツールを呼んだセッションをセッション台帳(sessions)に載せ、最後に動いた時刻を残す middleware。

launcherの登録（/session/register）が届かない接続（別の機械からCALM_URLでつなぐ
launcher、リモート接続）も、最初のツール呼び出しで台帳に行ができる。呼び出しの
経路で行うのはプロセス内の辞書の確認だけで、DBへの書き込みはセッションごとに
TOUCH_INTERVAL_SEC に1回まで、別スレッドでまとめて行う（応答を待たせない）。
書き込みのついでに、動きの無い行を閉じる掃除（close_idle_sessions）を
IDLE_SWEEP_INTERVAL_SEC に1回まで走らせる。

識別子が取れない呼び出し（ヘッダも Mcp-Session-Id も無い、HTTPの外）は何もしない。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from src.infra import session_identity
from src.services import session_ledger_service

logger = logging.getLogger(__name__)

TOUCH_INTERVAL_SEC = 60.0
IDLE_SWEEP_INTERVAL_SEC = 300.0
# 間引き用の辞書がこれを超えたら、間引きの窓を過ぎた（次の呼び出しで書く）エントリを捨てる
_THROTTLE_PRUNE_AT = 1024


class ToolCallTouchRecorder:
    """セッションごとのツール呼び出しを間引いて、別スレッドで台帳へ書く。

    note() は呼び出しの経路から呼ばれ、辞書の確認と（書く番なら）待ち行列への追加
    だけをする。書き込みに失敗したセッションは間引きの記録を消し、次の呼び出しで
    書き直す。
    """

    def __init__(
        self,
        *,
        interval_sec: float = TOUCH_INTERVAL_SEC,
        sweep_interval_sec: float = IDLE_SWEEP_INTERVAL_SEC,
        clock=time.monotonic,
        background: bool = True,
    ) -> None:
        self._interval = interval_sec
        self._sweep_interval = sweep_interval_sec
        self._clock = clock
        self._background = background
        self._lock = threading.Lock()
        self._last_noted: dict[str, float] = {}
        self._pending: dict[str, str] = {}
        self._last_sweep: float | None = None
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def note(self, session_id: str, id_kind: str) -> None:
        now = self._clock()
        last = self._last_noted.get(session_id)
        if last is not None and now - last < self._interval:
            return
        with self._lock:
            last = self._last_noted.get(session_id)
            if last is not None and now - last < self._interval:
                return
            if len(self._last_noted) >= _THROTTLE_PRUNE_AT:
                self._last_noted = {
                    sid: t for sid, t in self._last_noted.items() if now - t < self._interval
                }
            self._last_noted[session_id] = now
            self._pending[session_id] = id_kind
            if self._background and self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="calm-session-touch", daemon=True
                )
                self._thread.start()
        if self._background:
            self._wake.set()

    def flush(self) -> None:
        """待っている書き込みを今のスレッドで済ませる（掃除の番なら掃除も）。"""
        with self._lock:
            batch = self._pending
            self._pending = {}
        if batch:
            try:
                session_ledger_service.touch_tool_calls(list(batch.items()))
            except Exception:
                logger.warning("session ledger touch failed", exc_info=True)
                with self._lock:
                    for sid in batch:
                        self._last_noted.pop(sid, None)
        self._maybe_sweep()

    def _maybe_sweep(self) -> None:
        now = self._clock()
        if self._last_sweep is not None and now - self._last_sweep < self._sweep_interval:
            return
        self._last_sweep = now
        try:
            closed = session_ledger_service.close_idle_sessions()
            if closed:
                logger.info("Closed %d idle session row(s)", closed)
        except Exception:
            logger.warning("session ledger idle sweep failed", exc_info=True)

    def _run(self) -> None:
        while True:
            self._wake.wait()
            self._wake.clear()
            self.flush()


_recorder = ToolCallTouchRecorder()


def get_recorder() -> ToolCallTouchRecorder:
    return _recorder


class SessionTouchMiddleware(Middleware):
    """全ツール呼び出しで、呼び出し元セッションの「最後に動いた時刻」を記録に回す。"""

    def __init__(self, recorder: ToolCallTouchRecorder | None = None) -> None:
        self._recorder = recorder

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        try:
            identity = session_identity.get_caller_ledger_identity()
            if identity is not None:
                (self._recorder or _recorder).note(*identity)
        except Exception:
            logger.debug("session touch skipped", exc_info=True)
        return await call_next(context)
