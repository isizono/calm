"""TUIのHTTPクライアント（作業の道）と、PRの状態を gh で読む部分のテスト。

サーバーは同じプロセス内の標準ライブラリのHTTPサーバー、gh は subprocess.run の差し替えで代える
（どちらも外部境界）。
"""
import json
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.cli.core import client as wc


class _Stub:
    def __init__(self, routes: dict) -> None:
        self.requests: list[tuple[str, str, dict | None]] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                stub.requests.append((method, self.path, body))
                status, payload = routes.get((method, self.path), (200, {"ok": True}))
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):  # noqa: N802
                self._reply("GET")

            def do_POST(self):  # noqa: N802
                self._reply("POST")

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub():
    s = _Stub({
        ("GET", "/api/activities/board?resting=true"): (200, {"activities": [], "counts": {}}),
        ("GET", "/api/activities/3/progress"): (200, {"logs": [], "prs": []}),
        ("GET", "/api/activities/4/progress"): (200, {"error": "?"}),
        ("POST", "/api/activities/9/stop-reason"): (409, {"error": {"code": "CONFLICT", "message": "moved"}}),
    })
    yield s
    s.close()


def test_board_progress_status_and_resolve_use_their_routes(stub):
    client = wc.CalmClient(stub.url)
    assert client.board(include_resting=True)["activities"] == []
    assert client.progress(3)["logs"] == []
    client.set_status(5, "completed", "済んだ")
    client.set_status(6, "snoozed")
    client.resolve_condition(7, "waived", "要らない")
    assert stub.requests[2:] == [
        ("POST", "/api/activities/5/status", {"status": "completed", "reason": "済んだ"}),
        ("POST", "/api/activities/6/status", {"status": "snoozed"}),
        ("POST", "/api/goal-conditions/7/resolve", {"state": "waived", "note": "要らない"}),
    ]


def test_stop_reason_posts_the_seen_touch_and_keeps_the_refusal_status(stub):
    client = wc.CalmClient(stub.url)
    client.set_stop_reason(8, "理由不明", "claude", "2026-12-10 00:00:00")
    client.set_stop_reason(8, "", None)
    assert stub.requests[-2:] == [
        ("POST", "/api/activities/8/stop-reason",
         {"reason": "理由不明", "holder": "claude", "seen_touch_at": "2026-12-10 00:00:00"}),
        ("POST", "/api/activities/8/stop-reason", {"reason": "", "holder": None}),
    ]
    with pytest.raises(wc.CalmError) as refused:
        client.set_stop_reason(9, "x", "human")
    assert refused.value.status == 409


def test_a_reply_without_the_expected_list_is_an_error(stub):
    with pytest.raises(wc.CalmError, match="logs"):
        wc.CalmClient(stub.url).progress(4)
    with pytest.raises(wc.CalmError, match="activities"):
        wc.CalmClient(stub.url).board()  # resting=false の道は stub が {"ok": true} を返す


def _fake_gh(monkeypatch, returncode=0, stdout="", stderr=""):
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(subprocess, "run", run)
    return calls


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"state": "OPEN", "isDraft": True, "title": "ボード"}, "draft ボード"),
        ({"state": "OPEN", "isDraft": False, "title": "ボード"}, "open ボード"),
        ({"state": "MERGED", "title": "ボード"}, "merged ボード"),
        ({"state": "CLOSED", "title": ""}, "closed"),
    ],
)
def test_pr_state_reads_gh_and_names_the_state(monkeypatch, payload, expected):
    calls = _fake_gh(monkeypatch, stdout=json.dumps(payload))
    assert wc.pr_state("https://github.com/o/r/pull/1") == expected
    assert calls == [["gh", "pr", "view", "https://github.com/o/r/pull/1", "--json", "state,isDraft,title"]]


def test_pr_state_reports_gh_failures_instead_of_raising(monkeypatch):
    _fake_gh(monkeypatch, returncode=1, stderr="HTTP 404: Not Found\nmore")
    assert wc.pr_state("u") == "could not check (gh: HTTP 404: Not Found)"
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert wc.pr_state("u") == "cannot check: gh is not installed"
