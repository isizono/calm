"""セッションが今触っているものの目印を、ツール呼び出しから拾って記録に回す middleware。

- launcherの目印ヘッダー（X-Calm-Marks）: 呼び出しの経路では、ヘッダーを読んで
  「このセッションが前回送ったものと同じか」をプロセス内の辞書で比べるだけ。違えば
  解読とDBへの書き込みを、セッション台帳の別スレッド（session_touch_middleware の
  recorder）に積む（同じセッションは MIN_APPLY_INTERVAL_SEC に1回まで）。launcherは
  変わったときと一定間隔でしか送らないので、ほとんどの呼び出しはヘッダーを持たない
- add_logs: 書き込みが成功したログの本文とタグを、同じ別スレッドに積み、そこで
  エラーと外部リソースの目印を抜いて書く（add_logs の応答を待たせない）

どちらも目印を書いた後、同じ別スレッドで他のセッションの目印と突き合わせ、強い一致を
知らせとして積む（session_notes_service.match_and_queue）。

目印はlauncherの識別子（サブエージェントも親と同じ）か、リモート接続の Mcp-Session-Id の
行に付ける。どちらも無い呼び出しは何もしない。
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

from src.infra import marks_protocol, session_identity
from src.middleware import session_touch_middleware
from src.middleware.session_touch_middleware import ToolCallTouchRecorder
from src.services import session_marks_service, session_notes_service

logger = logging.getLogger(__name__)

# 前回のヘッダーを覚えておくセッション数の上限。超えたら忘れる（次に届いたヘッダーを
# 書き直すだけで、害は無い）
_SEEN_LIMIT = 4096
# 同じセッションの目印の書き込み（と突き合わせ）は、この秒数に1回まで。間に届いた変化は
# 書かずにおき、間隔が空いた後の呼び出しで届いている最新の値を書く（launcherは集め直しを
# 15秒に1回までにしているので普段は効かない。変化を送り続ける相手から書き手のスレッドを守る）
MIN_APPLY_INTERVAL_SEC = 10.0


def _request_marks_headers() -> tuple[str | None, str | None]:
    """(目印ヘッダーの値, launcherの識別子)。HTTPリクエストの外なら (None, None)。"""
    try:
        from fastmcp.server.dependencies import get_http_request

        headers = get_http_request().headers
    except Exception:
        return None, None
    value = headers.get(marks_protocol.MARKS_HEADER_LOWER)
    if not value:
        return None, None
    bridge_id = headers.get(session_identity.BRIDGE_SESSION_HEADER) or headers.get(
        session_identity.LEGACY_BRIDGE_SESSION_HEADER
    )
    return value, bridge_id.strip() if bridge_id else None


class MarksHeaderTracker:
    """セッションごとに前回のヘッダーの値を覚え、変わったときだけ書き込みを積む。"""

    def __init__(
        self,
        recorder: ToolCallTouchRecorder | None = None,
        *,
        min_interval_sec: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._recorder = recorder
        # None なら呼ぶたびにモジュールの MIN_APPLY_INTERVAL_SEC を読む
        self._min_interval = min_interval_sec
        self._clock = clock
        self._lock = threading.Lock()
        self._seen: dict[str, str] = {}
        self._applied_at: dict[str, float] = {}

    def _get_recorder(self) -> ToolCallTouchRecorder:
        return self._recorder or session_touch_middleware.get_recorder()

    def note(self, session_id: str, value: str) -> None:
        if self._seen.get(session_id) == value:
            return
        now = self._clock()
        with self._lock:
            if self._seen.get(session_id) == value:
                return
            last = self._applied_at.get(session_id)
            interval = MIN_APPLY_INTERVAL_SEC if self._min_interval is None else self._min_interval
            if last is not None and now - last < interval:
                # 間隔が空くまで書かない（覚えないので、間隔の後の呼び出しで書く）
                return
            if len(self._seen) >= _SEEN_LIMIT:
                self._seen.clear()
                self._applied_at.clear()
            self._seen[session_id] = value
            self._applied_at[session_id] = now
        if len(value) > marks_protocol.MAX_HEADER_CHARS:
            job = lambda: session_marks_service.count_rejected_header(session_id)  # noqa: E731
        else:
            job = lambda: self._apply(session_id, value)  # noqa: E731
        if not self._get_recorder().submit(job):
            self.forget(session_id, value)

    def forget(self, session_id: str, value: str) -> None:
        """書けなかった値を忘れる（同じ値が次に届いたとき、間隔を待たずに書き直す）。"""
        with self._lock:
            if self._seen.get(session_id) == value:
                del self._seen[session_id]
                self._applied_at.pop(session_id, None)

    def _apply(self, session_id: str, value: str) -> None:
        payload = marks_protocol.decode_header(value)
        if payload is None:
            session_marks_service.count_rejected_header(session_id)
            return
        try:
            _, changed = session_marks_service.replace_launcher_marks(session_id, payload)
        except Exception:
            self.forget(session_id, value)
            raise
        if changed:
            # 目印が変わったので、他のセッションと突き合わせる（同じ別スレッドの中）。
            # 変わらない送り直し（定期・つなぎ直し）では突き合わせない
            session_notes_service.match_and_queue(session_id)


def _created_logs(items: object, result: Any) -> tuple[list[str], list[str]]:
    """add_logs の応答から、書けたログの本文と有効なタグを集める。"""
    structured = getattr(result, "structured_content", None)
    if not isinstance(structured, dict) or not isinstance(items, list):
        return [], []
    created = structured.get("created") or []
    failed = {e.get("index") for e in structured.get("errors") or [] if isinstance(e, dict)}
    ok_items = [item for i, item in enumerate(items) if i not in failed]
    if len(ok_items) != len(created):
        # 書けたログと入力の対応が取れない（応答の形が変わった）ときは拾わない
        return [], []
    texts: list[str] = []
    tags: list[str] = []
    for item, made in zip(ok_items, created, strict=True):
        if isinstance(item, dict) and isinstance(item.get("content"), str):
            texts.append(item["content"])
        if isinstance(made, dict):
            tags.extend(t for t in made.get("tags") or [] if isinstance(t, str))
    return texts, tags


class SessionMarksMiddleware(Middleware):
    """launcherの目印ヘッダーと add_logs の書き込みを、目印の記録に回す。"""

    def __init__(
        self,
        recorder: ToolCallTouchRecorder | None = None,
        tracker: MarksHeaderTracker | None = None,
    ) -> None:
        self._recorder = recorder
        self._tracker = tracker or MarksHeaderTracker(recorder)

    def _get_recorder(self) -> ToolCallTouchRecorder:
        return self._recorder or session_touch_middleware.get_recorder()

    def before_call(self) -> None:
        """ツール呼び出しの前（応答の経路）: 目印ヘッダーを前回の値と比べるだけ。"""
        try:
            value, bridge_id = _request_marks_headers()
            if value and bridge_id:
                self._tracker.note(bridge_id, value)
        except Exception:
            logger.debug("marks header skipped", exc_info=True)

    def after_call(self, context: MiddlewareContext[mt.CallToolRequestParams], result: Any) -> None:
        """ツール呼び出しの後: add_logs で書けたログを、目印の書き込みとして別スレッドに積む。"""
        if context.message.name == "add_logs":
            try:
                self._note_logs(context.message.arguments or {}, result)
            except Exception:
                logger.debug("log marks skipped", exc_info=True)

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        self.before_call()
        result = await call_next(context)
        self.after_call(context, result)
        return result

    def _note_logs(self, arguments: dict, result: Any) -> None:
        identity = session_identity.get_caller_ledger_identity()
        if identity is None:
            return
        texts, tags = _created_logs(arguments.get("items"), result)
        if not texts and not tags:
            return
        session_id = identity[0]
        def job() -> None:
            session_notes_service.after_log_marks(session_id, texts, tags)

        self._get_recorder().submit(job)
