"""CALMサーバーの /api/asks 系HTTP APIを呼ぶ小さなクライアント。

標準ライブラリ（urllib）だけで書く。接続先は既定で手元のCALMサーバー
（http://localhost:52837）。環境変数のプロキシ設定は使わない（localhostへの接続が
プロキシに吸われて届かなくなるため）。
"""
from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from src.http_config import HTTP_HOST, HTTP_PORT

DEFAULT_URL = f"http://{HTTP_HOST}:{HTTP_PORT}"
_TIMEOUT_SECONDS = 10.0
_MAX_LIMIT = 100

# 表示の切り替え先。名前は画面に出す。
VIEW_OPEN = "open"
VIEW_TRIAGE = "triage"
VIEW_RECENT = "recent"
VIEWS = (VIEW_OPEN, VIEW_TRIAGE, VIEW_RECENT)
VIEW_LABELS = {
    VIEW_OPEN: "回答待ち",
    VIEW_TRIAGE: "振り分け待ち",
    VIEW_RECENT: "最近の全件",
}


class AskBoardError(Exception):
    """サーバーに届かない・サーバーが断った、を表す。messageは画面にそのまま出す。

    statusはサーバーが断ったときのHTTPの状態コード（届かなかったときはNone）。
    """

    status: int | None = None


class AskClient:
    def __init__(
        self,
        base_url: str = DEFAULT_URL,
        timeout: float = _TIMEOUT_SECONDS,
        recover: Callable[[], bool] | None = None,
    ) -> None:
        """recoverはサーバーに届かなかったときに一度だけ呼ぶ（サーバーを起こす等）。
        Trueを返したら同じ問い合わせをもう一度だけ送る。"""
        self.base_url = base_url.rstrip("/")
        # 最後に読んだ、本人が答える件数（一覧や件数の応答に付く。古いサーバーなら空のまま）
        self.human_waiting: dict = {}
        self.timeout = timeout
        self.recover = recover
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        try:
            return self._request_once(method, path, body)
        except _Unreachable as e:
            if self._try_recover():
                try:
                    return self._request_once(method, path, body)
                except _Unreachable as again:
                    raise self._unreachable_error(again.reason) from again
            raise self._unreachable_error(e.reason) from e

    def _try_recover(self) -> bool:
        if self.recover is None:
            return False
        try:
            return self.recover()
        except Exception:  # noqa: BLE001 起こせなかっただけ。届かない旨のエラーで返す
            return False

    def _unreachable_error(self, reason: object) -> AskBoardError:
        return AskBoardError(f"CALMサーバー（{self.base_url}）に届かない。サーバーが動いているか確かめて: {reason}")

    def _request_once(self, method: str, path: str, body: dict | None) -> dict:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        request = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            refused = AskBoardError(_describe_http_error(e))
            refused.status = e.code
            raise refused from e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            # 届いたかどうか分からない書き込み（タイムアウト）は再送しない
            if method != "GET" and not _is_refused(e):
                raise AskBoardError(
                    f"CALMサーバー（{self.base_url}）から返事が来なかった。"
                    f"送れたかは分からないので、一覧を読み直して確かめて: {e}"
                ) from e
            raise _Unreachable(e) from e
        except http.client.HTTPException as e:
            # 応答の途中で切れた（サーバーの再起動等）。書き込みはサーバーに届いて処理されたかもしれない
            raise AskBoardError(
                f"CALMサーバー（{self.base_url}）の応答が途中で切れた。{self._maybe_sent(method)}"
                f"{type(e).__name__}"
            ) from e
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise AskBoardError(f"サーバーの応答がJSONでない。{self._maybe_sent(method)}{e}") from e

    @staticmethod
    def _maybe_sent(method: str) -> str:
        if method == "GET":
            return "読み直して: "
        return "送れたかは分からないので、一覧を読み直して確かめて: "

    def list_asks(self, view: str) -> dict:
        """表示ごとの一覧。{"asks": [...], "total_count": int}。"""
        if view == VIEW_OPEN:
            # 大事な順にする
            params = {"status": "open", "with_human_waiting": "true", "order": "importance", "limit": _MAX_LIMIT}
        elif view == VIEW_TRIAGE:
            params = {"triage_pending_only": "true", "limit": _MAX_LIMIT}
        elif view == VIEW_RECENT:
            # その場で決めて決定と一緒に残した判断（origin=inline）は受け箱の問いではないので並べない
            params = {"status": "null", "origin": "inbox", "limit": 50}
        else:
            raise ValueError(f"unknown view: {view}")
        return self._read_asks(view, params)

    def count(self, view: str) -> int:
        """表示ごとの件数（見出しの数字用）。一覧より軽い問い合わせにする。"""
        if view == VIEW_OPEN:
            params = {"status": "open", "with_human_waiting": "true", "limit": 1}
        elif view == VIEW_TRIAGE:
            params = {"triage_pending_only": "true", "limit": 1}
        else:
            raise ValueError(f"count is not supported for view: {view}")
        return int(self._read_asks(view, params).get("total_count", 0))

    def _read_asks(self, view: str, params: dict) -> dict:
        result = self._request("GET", "/api/asks?" + urllib.parse.urlencode(params))
        if view == VIEW_TRIAGE:
            _check_triage_supported(result)
        self.human_waiting = result.get("human_waiting") or self.human_waiting
        return result

    def answer(self, ask_id: int, answer_body: str) -> dict:
        return self._request("POST", f"/api/asks/{int(ask_id)}/answer", {"answer_body": answer_body})

    def withdraw(self, ask_id: int, reason: str) -> dict:
        return self._request("POST", f"/api/asks/{int(ask_id)}/withdraw", {"reason": reason})

    def dismiss(self, ask_id: int, dismiss_reason: str) -> dict:
        return self._request("POST", f"/api/asks/{int(ask_id)}/dismiss", {"dismiss_reason": dismiss_reason})


class _Unreachable(Exception):
    def __init__(self, reason: object) -> None:
        super().__init__(str(reason))
        self.reason = reason


def not_in_inbox(result: dict) -> int:
    """一覧の応答から、受け箱に入らなかった問いの数を読む。数を返さない古いサーバーなら0。"""
    return int((result.get("not_in_inbox") or {}).get("open", 0))


def _is_refused(error: Exception) -> bool:
    """接続そのものを断られた（=サーバーに何も届いていない）か。"""
    if isinstance(error, ConnectionRefusedError):
        return True
    reason = getattr(error, "reason", None)
    return isinstance(reason, ConnectionRefusedError)


def _check_triage_supported(result: dict) -> None:
    """triage_pending_onlyを知らない古いサーバーは黙ってopenの一覧を返すので、中身で見分ける。"""
    for ask in result.get("asks", []):
        if ask.get("status") != "answered" or ask.get("triage") is not None:
            raise AskBoardError("サーバーが振り分け待ちの絞り込みにまだ対応していない（プラグインを更新すると使える）")


def _describe_http_error(error: urllib.error.HTTPError) -> str:
    raw = b""
    try:
        raw = error.read()
    except Exception:
        pass
    message = ""
    from_api = False
    try:
        payload = json.loads(raw.decode("utf-8"))
        api_error = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(api_error, dict):
            from_api = True
            message = str(api_error.get("message", ""))
    except Exception:
        message = raw.decode("utf-8", errors="replace").strip()
    if error.code == 404 and not from_api:
        # 取り下げ・見送りのルートが無い古いサーバー
        return "サーバーがこの操作にまだ対応していない（プラグインを更新すると使える）"
    if error.code == 400 and message == "Invalid host header":
        return "サーバーがHostを断った。接続先はlocalhostか127.0.0.1にして"
    return f"サーバーが断った（{error.code}）: {message or error.reason}"
