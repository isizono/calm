"""CALMサーバーの /api/activities 系HTTP APIを呼ぶクライアント。

通信のしかた（プロキシを使わない・届かなければ一度だけサーバーを起こして送り直す・
書き込みのタイムアウトは送り直さない）はaskボードのクライアントと同じものを使う。
"""
from __future__ import annotations

import urllib.parse

from src.ask_board.client import DEFAULT_URL, AskBoardError, AskClient

BoardError = AskBoardError

__all__ = ["DEFAULT_URL", "BoardError", "WorkClient"]


class WorkClient(AskClient):
    def board(self, include_resting: bool = False) -> dict:
        """{"activities": [...], "counts": {...}, "kind_labels": {...}, "generated_at": str}"""
        query = urllib.parse.urlencode({"resting": "true" if include_resting else "false"})
        result = self._request("GET", "/api/activities/board?" + query)
        if not isinstance(result.get("activities"), list):
            raise BoardError("サーバーの応答に activities が無い")
        return result

    def set_status(self, activity_id: int, status: str, reason: str | None = None) -> dict:
        body: dict = {"status": status}
        if reason is not None:
            body["reason"] = reason
        return self._request("POST", f"/api/activities/{int(activity_id)}/status", body)

    def set_stop_reason(
        self, activity_id: int, reason: str, holder: str | None, seen_touch_at: str | None = None
    ) -> dict:
        """見回りとして止まっている理由を書く。reasonが空文字なら消す。seen_touch_atはボードで
        読んだlast_touch_at（その後に作業が動いていればサーバーが409で断る）。"""
        body = {"reason": reason, "holder": holder}
        if seen_touch_at is not None:
            body["seen_touch_at"] = seen_touch_at
        return self._request("POST", f"/api/activities/{int(activity_id)}/stop-reason", body)

    def shared_awareness_health(self, record: bool = False) -> dict:
        """共有意識が黙って壊れていないかの見回り。recordがTrueなら挙がった異常をシグナルに書く。
        {"runtimes": [...], "alarms": [{harness, kind, summary, detail}], "signals"?: [...]}"""
        if record:
            result = self._request("POST", "/api/shared-awareness/health", {})
        else:
            result = self._request("GET", "/api/shared-awareness/health")
        if not isinstance(result.get("alarms"), list):
            raise BoardError("サーバーの応答に alarms が無い")
        return result

    def resolve_condition(self, condition_id: int, state: str, note: str) -> dict:
        return self._request(
            "POST", f"/api/goal-conditions/{int(condition_id)}/resolve", {"state": state, "note": note}
        )

    def progress(self, activity_id: int) -> dict:
        """{"logs": [...], "decisions": [...], "materials": [...], "sessions": [...], "prs": [...], "branches": [...]}"""
        result = self._request("GET", f"/api/activities/{int(activity_id)}/progress")
        if not isinstance(result.get("logs"), list):
            raise BoardError("サーバーの応答に logs が無い")
        return result


_PR_STATE_LABELS = {"MERGED": "マージ済み", "CLOSED": "閉じた"}


def pr_state(url: str, timeout: float = 10.0) -> str:
    """手元の gh でPRの状態を調べて短い言葉にする。gh が無い・失敗したときはその旨を返す。

    サーバーはGitHubに問い合わせない（DBの記録だけを返す）ので、PRの今の状態は
    ボードを開いている人の gh の権限で、押したときにだけ読む。
    """
    import json
    import shutil
    import subprocess

    if shutil.which("gh") is None:
        return "gh が無いので調べられない"
    try:
        done = subprocess.run(
            ["gh", "pr", "view", url, "--json", "state,isDraft,title"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "調べられなかった（gh が応えない）"
    if done.returncode != 0:
        return "調べられなかった（gh: " + (done.stderr.strip().splitlines() or ["?"])[0][:60] + "）"
    try:
        data = json.loads(done.stdout)
    except ValueError:
        return "調べられなかった"
    state = data.get("state")
    if state == "OPEN":
        label = "下書き" if data.get("isDraft") else "開いている"
    else:
        label = _PR_STATE_LABELS.get(state, str(state))
    title = data.get("title") or ""
    return f"{label} {title}".strip()
