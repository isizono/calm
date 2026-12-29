"""ツールを呼んだセッションをセッション台帳(sessions)に載せ、最後に動いた時刻を残す middleware。

launcherの登録（/session/register）が届かない接続（別の機械からCALM_URLでつなぐ
launcher、リモート接続）も、最初のツール呼び出しで台帳に行ができる。呼び出しの
経路で行うのはプロセス内の辞書の確認だけで、DBへの書き込みはセッションごとに
TOUCH_INTERVAL_SEC に1回まで、別スレッドでまとめて行う（応答を待たせない）。
書き込みのついでに、動きの無い行を閉じる掃除（close_idle_sessions）を
IDLE_SWEEP_INTERVAL_SEC に1回まで走らせる。

識別子が取れない呼び出し（ヘッダも Mcp-Session-Id も無い、HTTPの外）は何もしない。

同じ別スレッドで、他の書き口（目印の書き込み: session_marks_middleware）の仕事も
submit() で受けて、台帳の書き込みの後に順に走らせる。
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any, Literal, cast

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from src.infra import inflight, session_identity
from src.services import session_ledger_service

logger = logging.getLogger(__name__)

IdKind = Literal["bridge", "ephemeral"]

TOUCH_INTERVAL_SEC = 60.0
IDLE_SWEEP_INTERVAL_SEC = 300.0
# 間引き用の辞書がこれを超えたら、間引きの窓を過ぎた（次の呼び出しで書く）エントリを捨てる
_THROTTLE_PRUNE_AT = 1024
# submit() で待たせておける仕事の上限。書き込みが詰まったときに溜め込み続けないため、
# 超えた分は捨てる（載せるのは落としてもよい補助の記録だけ。目印のヘッダーは、捨てたら
# 覚えた値を忘れて次の送り直しで書き直す）
_MAX_PENDING_JOBS = 1000
# 別スレッドは、処理中のリクエストが無くなるまで最大この秒数待ってから書く。処理中の
# ツールの書き込み（読んでから書くトランザクション）の間に別の接続がコミットすると、
# そちらが「database is locked」で失敗するため、書き込みの時期をずらす
QUIET_WAIT_MAX_SEC = 1.0
_QUIET_POLL_SEC = 0.02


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
        self._jobs: deque[Callable[[], None]] = deque()
        # 待ちがあふれて捨てた仕事の数（次の flush で jobs_dropped として数える）
        self._dropped = 0
        # flush() を同時に1つだけ走らせる（テストや終了時の明示のflushが、別スレッドの
        # 書き込みの途中で戻らないように）
        self._flush_lock = threading.Lock()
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
            self._ensure_thread_locked()
        if self._background:
            self._wake.set()

    def submit(self, job: Callable[[], None]) -> bool:
        """応答の外で走らせる仕事を積む。台帳の書き込みの後に、積んだ順に走る。

        待ちが _MAX_PENDING_JOBS に達していれば積まずに False を返す。
        """
        with self._lock:
            if len(self._jobs) >= _MAX_PENDING_JOBS:
                self._dropped += 1
                return False
            self._jobs.append(job)
            self._ensure_thread_locked()
        if self._background:
            self._wake.set()
        return True

    def _ensure_thread_locked(self) -> None:
        # 別スレッドが（想定外の例外などで）死んでいたら立て直す。立て直さないと、
        # 以後の台帳・目印・突き合わせの書き込みが黙って止まる
        if self._background and (self._thread is None or not self._thread.is_alive()):
            self._thread = threading.Thread(
                target=self._run, name="calm-session-touch", daemon=True
            )
            self._thread.start()

    def flush(self) -> None:
        """待っている書き込みを今のスレッドで済ませる（掃除の番なら掃除も、積まれた仕事も）。"""
        with self._flush_lock:
            with self._lock:
                batch = self._pending
                self._pending = {}
            if batch:
                try:
                    session_ledger_service.touch_tool_calls(
                        cast(list[tuple[str, IdKind]], list(batch.items()))
                    )
                except Exception:
                    logger.warning("session ledger touch failed", exc_info=True)
                    with self._lock:
                        for sid in batch:
                            self._last_noted.pop(sid, None)
                    from src.services import session_marks_service

                    session_marks_service.bump_counter(None, session_marks_service.COUNTER_WRITE_FAILED)
            self._maybe_sweep()
            self._run_jobs()
            self._count_dropped()

    def _count_dropped(self) -> None:
        with self._lock:
            dropped, self._dropped = self._dropped, 0
        if not dropped:
            return
        logger.warning("Dropped %d background job(s): the session-awareness queue was full", dropped)
        from src.services import session_marks_service

        session_marks_service.bump_counter(None, session_marks_service.COUNTER_JOBS_DROPPED, dropped)

    def _run_jobs(self) -> None:
        while True:
            with self._lock:
                if not self._jobs:
                    return
                job = self._jobs.popleft()
            try:
                job()
            except Exception:
                logger.warning("background job failed", exc_info=True)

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
        try:
            from src.services import session_notes_service

            moved = session_notes_service.takeover_expired_remote_notes()
            if moved:
                logger.info("Handed over %d note(s) from expired remote session row(s)", moved)
        except Exception:
            logger.warning("session notes takeover failed", exc_info=True)

    def _wait_for_quiet(self) -> None:
        deadline = time.monotonic() + QUIET_WAIT_MAX_SEC
        while inflight.inflight_count() > 0 and time.monotonic() < deadline:
            time.sleep(_QUIET_POLL_SEC)

    def _run(self) -> None:
        while True:
            self._wake.wait()
            self._wake.clear()
            try:
                self._wait_for_quiet()
                self.flush()
            except Exception:
                # ここで抜けるとスレッドが死に、以後の書き込みが黙って止まる
                logger.warning("session touch background loop failed", exc_info=True)


_recorder = ToolCallTouchRecorder()


def get_recorder() -> ToolCallTouchRecorder:
    return _recorder


class SessionTouchMiddleware(Middleware):
    """全ツール呼び出しで、呼び出し元セッションの「最後に動いた時刻」を記録に回す。"""

    def __init__(self, recorder: ToolCallTouchRecorder | None = None) -> None:
        self._recorder = recorder

    def before_call(self) -> None:
        """ツール呼び出しの前（応答の経路）: 識別子を引いて間引きの辞書に記録を回すだけ。"""
        try:
            identity = session_identity.get_caller_ledger_identity()
            if identity is not None:
                (self._recorder or _recorder).note(*identity)
        except Exception:
            logger.debug("session touch skipped", exc_info=True)

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        self.before_call()
        return await call_next(context)
