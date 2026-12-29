"""書き込みの途中でサーバーが落ちても、起動器が預かって送り直し、記録がちょうど1件ずつ残る。

本物の起動器と本物のサーバーを別プロセスで動かし、窓と同じくstdinとstdoutだけでやりとりする。
"""
import json
import os
import queue
import socket
import sqlite3
import stat
import subprocess
import sys
import textwrap
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIXのプロセスの後始末と権限を前提とする")

_ROOT = Path(__file__).resolve().parents[2]
_SERVER = Path(__file__).with_name("_server_that_dies_while_writing.py")

# 起動器を別のポートで動かし、サーバーを上の起動口で起こす
_LAUNCHER = textwrap.dedent(
    """
    import subprocess, sys
    import src.http_config as http_config
    http_config.HTTP_PORT = int(sys.argv[1])
    from src import launcher

    def start(root=None):
        p = subprocess.Popen([sys.executable, sys.argv[2], sys.argv[1]], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        with open(sys.argv[3], "a") as f:
            f.write(f"{p.pid}\\n")
        return True

    launcher._start_http_server = start
    launcher.TAKE_OVER_DELAY_SEC = 0.1
    launcher.RESEND_FAILURES_BEFORE_START = 1
    launcher.main()
    """
)


class Window:
    """1つの窓。起動器をstdioで動かす。"""

    def __init__(self, env, port, pids):
        self.proc = subprocess.Popen(
            [sys.executable, "-c", _LAUNCHER, str(port), str(_SERVER), str(pids)],
            cwd=_ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
        self._lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self._id = 0
        self.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"},
        })
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self):
        for line in self.proc.stdout:
            self._lines.put(json.loads(line))

    def _send(self, message):
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def request(self, method, params, timeout=60):
        self._id += 1
        self._send({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            message = self._lines.get(timeout=max(0.1, deadline - time.monotonic()))
            if message.get("id") == self._id:
                return message

    def call(self, tool, **arguments):
        return self.request("tools/call", {"name": tool, "arguments": arguments})

    def close(self):
        if self.proc.poll() is None:
            self.proc.stdin.close()
            self.proc.wait(timeout=30)


@pytest.fixture
def machine(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CALM_", "CCM_", "CC_MEMORY_"))}
    env.pop("DISCUSSION_DB_PATH", None)
    env.update(
        HOME=str(tmp_path), RELAY_STATE_DIR=str(tmp_path / "relay"), CALM_DB_PATH=str(tmp_path / "db" / "c.db"),
        DIE_FILE=str(tmp_path / "die"), CALM_EMBEDDING_WARMUP="0", CALM_LAUNCHER_STDIN_EOF_GRACE_SEC="1",
    )
    (tmp_path / "db").mkdir()
    pids = tmp_path / "pids"
    windows = []

    def open_window():
        windows.append(Window(env, port, pids))
        return windows[-1]

    yield open_window, tmp_path
    for window in windows:
        window.proc.kill()
        window.proc.wait()
    for pid in pids.read_text().split() if pids.exists() else []:
        _kill(int(pid))


def _kill(pid):
    try:
        os.kill(pid, 9)
    except ProcessLookupError:
        pass


def _held(tmp_path):
    return list((tmp_path / "db" / "held-writes").glob("*.json"))


def _count(tmp_path, title):
    with closing(sqlite3.connect(tmp_path / "db" / "c.db")) as conn:
        return conn.execute("SELECT COUNT(*) FROM materials WHERE title = ?", (title,)).fetchone()[0]


def _wait_until(condition, timeout=60):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "時間内に変わらなかった"
        time.sleep(0.1)


def _material(title):
    return {"title": title, "content": f"{title}の本文", "tags": ["domain:shop"], "source": "テスト"}


@pytest.mark.parametrize("moment", ["before", "after"])
def test_write_cut_by_a_dying_server_ends_up_recorded_exactly_once(machine, moment):
    open_window, tmp_path = machine
    window = open_window()
    assert "result" in window.call("add_material", **_material("先に入れた資材"))

    (tmp_path / "die").write_text(moment)
    failed = window.call("add_material", **_material("途中で切れた資材"))
    assert "手元に預かった" in failed["error"]["message"]
    (path,) = _held(tmp_path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

    _wait_until(lambda: not _held(tmp_path))
    assert _count(tmp_path, "途中で切れた資材") == 1

    line = window.call("get_habits")["result"]["structuredContent"]["resent_writes"]
    assert "1件を送り直した" in line
    assert ("既に入っていた" in line) == (moment == "after")
    assert "resent_writes" not in window.call("get_habits")["result"]["structuredContent"]


@pytest.mark.parametrize("moment", ["before", "after"])
def test_identical_retry_by_the_window_is_not_written_twice(machine, moment):
    """Claudeが失敗を見てすぐ同じ中身を書き直しても、送り直しと合わせて1件だけ残る。"""
    open_window, tmp_path = machine
    window = open_window()
    window.call("get_habits")
    (tmp_path / "die").write_text(moment)
    assert "error" in window.call("add_material", **_material("書き直した資材"))
    # つながり直すまでの呼び出しは失敗しうる。番号が返るまで同じ中身で呼ぶ
    for _ in range(10):
        response = window.call("add_material", **_material("書き直した資材"))
        if "result" in response:
            break
    retried = response["result"]["structuredContent"]
    assert "material_id" in retried or retried["already_recorded"][0]["type"] == "material"
    _wait_until(lambda: not _held(tmp_path))
    assert _count(tmp_path, "書き直した資材") == 1


def test_next_window_sends_what_a_closed_window_left(machine):
    open_window, tmp_path = machine
    first = open_window()
    first.call("get_habits")
    (tmp_path / "die").write_text("before")
    assert "error" in first.call("add_material", **_material("閉じた窓の資材"))
    first.close()
    assert len(_held(tmp_path)) == 1

    second = open_window()
    _wait_until(lambda: not _held(tmp_path))
    assert _count(tmp_path, "閉じた窓の資材") == 1
    assert "1件を送り直した" in second.call("get_habits")["result"]["structuredContent"]["resent_writes"]
