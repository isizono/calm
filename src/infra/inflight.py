"""処理中のMCPリクエスト数の計測と、全リクエストが捌けるのを待つシャットダウンガード。

SIGINT直後に処理中だった呼び出しは、DB書き込みが完了していてもレスポンスが
切れて失敗に見え、クライアントのリトライで二重書き込みになる。これを避けるため、
シャットダウンは処理中が0件のときにだけ行う。
"""
import contextlib
import logging
import threading
import time
from collections.abc import Callable, Iterator

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

logger = logging.getLogger(__name__)

DEFAULT_IDLE_WAIT_SEC = 60.0
_POLL_SEC = 0.05

_lock = threading.Lock()
_count = 0


def inflight_count() -> int:
    with _lock:
        return _count


@contextlib.contextmanager
def counted_inflight() -> Iterator[None]:
    """MCPの外から来た書き込みを、処理中の件数に数える。"""
    global _count
    with _lock:
        _count += 1
    try:
        yield
    finally:
        with _lock:
            _count -= 1


class InflightMiddleware(Middleware):
    """MCPリクエストの処理中件数を数える。最も外側に登録する。"""

    async def on_message(self, context: MiddlewareContext, call_next: CallNext):
        with counted_inflight():
            return await call_next(context)


def shutdown_when_idle(
    send_shutdown: Callable[[], None],
    timeout_sec: float = DEFAULT_IDLE_WAIT_SEC,
    still_wanted: Callable[[], bool] | None = None,
) -> bool:
    """処理中が0件になるまで待ってから send_shutdown を呼ぶ。

    timeout_sec 内に0件にならなければ呼ばずに False を返す（呼び出し元が次の
    周期で再試行する）。0件確認から send_shutdown までの間に届いた新規リクエストは
    防げない。待機中に新規を拒否するゲートは入れない: 拒否もクライアントから見れば
    失敗で、停止を見送った場合には不要な失敗を生むため。この窓は極小で、取りこぼしは
    SIGINT直後の失敗と同じ症状になる。

    still_wanted を渡すと、待ち終えて送る直前にもう一度呼び、Falseなら送らずに
    False を返す（待つ間に停止の理由が無くなった場合。例: セッション0件での停止を
    待つ間に新しいセッションが登録された）。
    """
    deadline = time.monotonic() + timeout_sec
    while inflight_count() > 0:
        if time.monotonic() >= deadline:
            logger.warning(
                "Shutdown deferred: %d request(s) still in flight after %.0fs",
                inflight_count(), timeout_sec,
            )
            return False
        time.sleep(_POLL_SEC)
    if still_wanted is not None and not still_wanted():
        logger.info("Shutdown cancelled: the reason to shut down went away while waiting")
        return False
    send_shutdown()
    return True
