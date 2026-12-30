"""CALMサーバーのHTTP API（/api/board・/api/asks系・/api/activities系）を呼ぶ小さなクライアント。

標準ライブラリ（urllib）だけで書く。届かなければ一度だけサーバーを起こして送り直す。
書き込みのタイムアウトは届いたか分からないので送り直さない。接続先は既定で手元のCALMサーバー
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

from src.cli.core import compat
from src.http_config import HTTP_HOST, HTTP_PORT

DEFAULT_URL = f"http://{HTTP_HOST}:{HTTP_PORT}"
_TIMEOUT_SECONDS = 10.0
_MAX_LIMIT = 100
# 前の版のサーバーに無いルートを叩いたときの状態コード
_MISSING_ROUTE = (404, 405)
NEEDS_NEWER_SERVER = "Needs a newer CALM server"

# 表示の切り替え先。名前は画面に出す。
VIEW_OPEN = "open"
VIEW_TRIAGE = "triage"
VIEW_RECENT = "recent"
VIEWS = (VIEW_OPEN, VIEW_TRIAGE, VIEW_RECENT)
VIEW_LABELS = {
    VIEW_OPEN: "Open",
    VIEW_TRIAGE: "Triage",
    VIEW_RECENT: "Recent",
}


class CalmError(Exception):
    """サーバーに届かない・サーバーが断った、を表す。messageは画面にそのまま出す。

    statusはサーバーが断ったときのHTTPの状態コード（届かなかったときはNone）。
    """

    status: int | None = None
    # サーバーにそのルートが無かった（404・405で、APIのエラーの形でない）。前の版のサーバー
    route_missing: bool = False


class CalmClient:
    def __init__(
        self,
        base_url: str = DEFAULT_URL,
        timeout: float = _TIMEOUT_SECONDS,
        recover: Callable[[], bool] | None = None,
    ) -> None:
        """recoverはサーバーに届かなかったときに一度だけ呼ぶ（サーバーを起こす等）。
        Trueを返したら同じ問い合わせをもう一度だけ送る。"""
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.recover = recover
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        # /api/board を持たない前の版のサーバーだと分かったか（snapshotが読み替えに切り替える）
        self.legacy = False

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

    def _unreachable_error(self, reason: object) -> CalmError:
        return CalmError(f"Cannot reach the CALM server ({self.base_url}). Check that it is running: {reason}")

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
            message, from_api = _describe_http_error(e)
            refused = CalmError(message)
            refused.status = e.code
            refused.route_missing = e.code in _MISSING_ROUTE and not from_api
            raise refused from e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            # 届いたかどうか分からない書き込み（タイムアウト）は再送しない
            if method != "GET" and not _is_refused(e):
                raise CalmError(
                    f"No reply from the CALM server ({self.base_url}). "
                    f"It may or may not have been sent; reload and check: {e}"
                ) from e
            raise _Unreachable(e) from e
        except http.client.HTTPException as e:
            # 応答の途中で切れた（サーバーの再起動等）。書き込みはサーバーに届いて処理されたかもしれない
            raise CalmError(
                f"The reply from the CALM server ({self.base_url}) was cut off. {self._maybe_sent(method)}"
                f"{type(e).__name__}"
            ) from e
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise CalmError(f"The server reply is not JSON. {self._maybe_sent(method)}{e}") from e

    @staticmethod
    def _maybe_sent(method: str) -> str:
        if method == "GET":
            return "Reload: "
        return "It may or may not have been sent; reload and check: "

    def list_asks(self, view: str) -> dict:
        """表示ごとの一覧。{"asks": [...], "total_count": int}。"""
        if view == VIEW_OPEN:
            # 大事な順にする
            params = {"status": "open", "order": "importance", "limit": _MAX_LIMIT}
        elif view == VIEW_TRIAGE:
            params = {"triage_pending_only": "true", "limit": _MAX_LIMIT}
        elif view == VIEW_RECENT:
            # その場で決めて決定と一緒に残した判断（origin=inline）は受け箱の問いではないので並べない
            params = {"status": "null", "origin": "inbox", "limit": 50}
        else:
            raise ValueError(f"unknown view: {view}")
        result = self._request("GET", "/api/asks?" + urllib.parse.urlencode(params))
        if view == VIEW_TRIAGE:
            _check_triage_supported(result)
        return result

    def count(self, view: str) -> int:
        """表示ごとの件数（見出しの数字用）。一覧より軽い問い合わせにする。"""
        if view == VIEW_OPEN:
            params = {"status": "open", "limit": 1}
        elif view == VIEW_TRIAGE:
            params = {"triage_pending_only": "true", "limit": 1}
        else:
            raise ValueError(f"count is not supported for view: {view}")
        result = self._request("GET", "/api/asks?" + urllib.parse.urlencode(params))
        if view == VIEW_TRIAGE:
            _check_triage_supported(result)
        return int(result.get("total_count", 0))

    def snapshot(self, include_resting: bool = False) -> dict:
        """作業と回答待ちのaskを同じ瞬間でまとめて読む（/api/board）。

        /api/board を持たない前の版のサーバーなら、作業の一覧とaskの一覧から手元で組み立てる
        （compat.build_snapshot。``legacy_server`` が付く）。一度そうと分かったら、この
        クライアントの間は /api/board を問い合わせ直さない。"""
        if not self.legacy:
            query = urllib.parse.urlencode({"resting": "true" if include_resting else "false"})
            try:
                result = self._request("GET", "/api/board?" + query)
            except CalmError as e:
                if not e.route_missing:
                    raise
                self.legacy = True
            else:
                if not isinstance(result.get("activities"), list) or not isinstance(result.get("asks"), list):
                    raise CalmError("The server reply has no activities or asks (update the plugin to read it)")
                return result
        board = self.board(include_resting)
        asks = self._request("GET", "/api/asks?" + urllib.parse.urlencode({"status": "open", "limit": _MAX_LIMIT}))
        if not isinstance(asks.get("asks"), list):
            raise CalmError("The server reply has no asks")
        try:
            triage = self.count(VIEW_TRIAGE)
        except CalmError:
            triage = 0
        return compat.build_snapshot(board, asks, triage)

    def answer(
        self,
        ask_id: int,
        answer_body: str,
        expected_question: str | None = None,
        expected_version: str | None = None,
    ) -> dict:
        """回答を送る。expected_* は読んだ問いの文と版。読んだ後に書き換わっていればサーバーが409で断る。"""
        body: dict = {"answer_body": answer_body}
        if expected_question is not None:
            body["expected_question"] = expected_question
        if expected_version is not None:
            body["expected_version"] = expected_version
        return self._request("POST", f"/api/asks/{int(ask_id)}/answer", body)

    def withdraw(self, ask_id: int, reason: str) -> dict:
        return self._request("POST", f"/api/asks/{int(ask_id)}/withdraw", {"reason": reason})

    def dismiss(self, ask_id: int, dismiss_reason: str) -> dict:
        return self._request("POST", f"/api/asks/{int(ask_id)}/dismiss", {"dismiss_reason": dismiss_reason})


    def set_status(self, activity_id: int, status: str, reason: str | None = None) -> dict:
        body: dict = {"status": status}
        if reason is not None:
            body["reason"] = reason
        return self._request("POST", f"/api/activities/{int(activity_id)}/status", body)

    def set_stop_reason(
        self, activity_id: int, reason: str, holder: str | None, seen_touch_at: str | None = None
    ) -> dict:
        """見回りとして止まっている理由を書く。reasonが空文字なら消す。seen_touch_atは一覧で
        読んだlast_touch_at（その後に作業が動いていればサーバーが409で断る）。"""
        body = {"reason": reason, "holder": holder}
        if seen_touch_at is not None:
            body["seen_touch_at"] = seen_touch_at
        return self._request("POST", f"/api/activities/{int(activity_id)}/stop-reason", body)

    def rename(self, activity_id: int, title: str) -> dict:
        """作業の題を付け直す（サーバーがupdate_activityと同じ検証をする）。"""
        return self._newer_only(lambda: self._request("POST", f"/api/activities/{int(activity_id)}/title", {"title": title}))

    def send_message(self, activity_id: int, text: str, session_id: str | None = None, alias: str | None = None) -> dict:
        """作業のセッションへ一言送る。サーバーはaskとして積んで人の回答にし、待っているセッションが拾う。"""
        body: dict = {"text": text, "session_id": session_id}
        if alias:
            body["alias"] = alias
        return self._newer_only(lambda: self._request("POST", f"/api/activities/{int(activity_id)}/message", body))

    @staticmethod
    def _newer_only(call: Callable[[], dict]) -> dict:
        """前の版のサーバーに無いルート。無ければ（404・405）その旨の一行にして返す。"""
        try:
            return call()
        except CalmError as e:
            if e.route_missing:
                missing = CalmError(NEEDS_NEWER_SERVER)
                missing.status = e.status
                missing.route_missing = True
                raise missing from e
            raise

    def resolve_condition(self, condition_id: int, state: str, note: str) -> dict:
        return self._request(
            "POST", f"/api/goal-conditions/{int(condition_id)}/resolve", {"state": state, "note": note}
        )

    def board(self, include_resting: bool = False) -> dict:
        """{"activities": [...], "counts": {...}, "kind_labels": {...}, "generated_at": str}"""
        query = urllib.parse.urlencode({"resting": "true" if include_resting else "false"})
        result = self._request("GET", "/api/activities/board?" + query)
        if not isinstance(result.get("activities"), list):
            raise CalmError("The server reply has no activities")
        return result

    def shared_awareness_health(self, record: bool = False) -> dict:
        """共有意識が黙って壊れていないかの見回り。recordがTrueなら挙がった異常をシグナルに書く。
        {"runtimes": [...], "alarms": [{harness, kind, summary, detail}], "signals"?: [...]}"""
        if record:
            result = self._request("POST", "/api/shared-awareness/health", {})
        else:
            result = self._request("GET", "/api/shared-awareness/health")
        if not isinstance(result.get("alarms"), list):
            raise CalmError("The server reply has no alarms")
        return result

    def progress(self, activity_id: int) -> dict:
        """{"logs": [...], "decisions": [...], "materials": [...], "sessions": [...], "prs": [...], "branches": [...]}"""
        result = self._request("GET", f"/api/activities/{int(activity_id)}/progress")
        if not isinstance(result.get("logs"), list):
            raise CalmError("The server reply has no logs")
        return result


class _Unreachable(Exception):
    def __init__(self, reason: object) -> None:
        super().__init__(str(reason))
        self.reason = reason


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
            raise CalmError("The server does not support the triage filter yet (update the plugin to use it)")


def _describe_http_error(error: urllib.error.HTTPError) -> tuple[str, bool]:
    """画面に出す一行と、サーバーのAPIが返したエラーの形だったか。"""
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
        return "The server does not support this action yet (update the plugin to use it)", False
    if error.code == 400 and message == "Invalid host header":
        return "The server refused the Host header. Connect to localhost or 127.0.0.1", from_api
    return f"The server refused ({error.code}): {message or error.reason}", from_api


_PR_STATE_LABELS = {"MERGED": "merged", "CLOSED": "closed"}


def pr_state(url: str, timeout: float = 10.0) -> str:
    """手元の gh でPRの状態を調べて短い言葉にする。gh が無い・失敗したときはその旨を返す。

    サーバーはGitHubに問い合わせない（DBの記録だけを返す）ので、PRの今の状態は
    TUIを開いている人の gh の権限で、押したときにだけ読む。
    """
    import shutil
    import subprocess

    if shutil.which("gh") is None:
        return "cannot check: gh is not installed"
    try:
        done = subprocess.run(
            ["gh", "pr", "view", url, "--json", "state,isDraft,title"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "could not check (gh did not answer)"
    if done.returncode != 0:
        return "could not check (gh: " + (done.stderr.strip().splitlines() or ["?"])[0][:60] + ")"
    try:
        data = json.loads(done.stdout)
    except ValueError:
        return "could not check"
    state = data.get("state")
    if state == "OPEN":
        label = "draft" if data.get("isDraft") else "open"
    else:
        label = _PR_STATE_LABELS.get(state, str(state))
    title = data.get("title") or ""
    return f"{label} {title}".strip()
