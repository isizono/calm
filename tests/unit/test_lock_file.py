"""lock_fileモジュールのユニットテスト"""
import inspect
import json
import os
import socket
import subprocess
import sys
import time

import pytest

from src.infra import lock_file


def _unused_port() -> int:
    """どのプロセスもlistenしていないポート番号を返す。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(autouse=True)
def isolate_lock_file(tmp_path, monkeypatch):
    """テストごとにロックファイルのパスを一時ディレクトリに差し替える"""
    lock_dir = tmp_path / ".cc-memory"
    lock_dir.mkdir()
    monkeypatch.setattr(lock_file, "LOCK_DIR", lock_dir)
    monkeypatch.setattr(lock_file, "LOCK_FILE", lock_dir / "server.lock")


class TestAcquire:
    def test_acquire_creates_lock_file(self):
        """ロックファイルが作成される"""
        assert lock_file.acquire(52837) is True
        info = lock_file.read()
        assert info is not None
        assert info["pid"] == os.getpid()
        assert info["port"] == 52837

    def test_acquire_fails_when_process_alive(self, monkeypatch):
        """自プロセスでロック取得後、ポートもリスニング中なら再取得は失敗する"""
        monkeypatch.setattr(lock_file, "is_port_listening", lambda port, **kw: True)
        assert lock_file.acquire(52837) is True
        assert lock_file.acquire(52837) is False

    def test_acquire_reclaims_stale_lock(self, monkeypatch):
        """死んだプロセスのロックファイルは上書きされる"""
        # 存在しないPIDでロックファイルを手動作成
        stale_pid = 99999999
        monkeypatch.setattr(lock_file, "is_process_alive", lambda pid: False)
        lock_file.LOCK_FILE.write_text(
            json.dumps({"pid": stale_pid, "port": 52837}), encoding="utf-8"
        )

        assert lock_file.acquire(52837) is True
        info = lock_file.read()
        assert info["pid"] == os.getpid()

    def test_acquire_creates_directory(self, tmp_path, monkeypatch):
        """LOCK_DIRが存在しない場合も自動作成される"""
        new_dir = tmp_path / "nonexistent" / ".cc-memory"
        monkeypatch.setattr(lock_file, "LOCK_DIR", new_dir)
        monkeypatch.setattr(lock_file, "LOCK_FILE", new_dir / "server.lock")

        assert lock_file.acquire(52837) is True
        assert new_dir.exists()


class TestRead:
    def test_read_returns_none_when_no_file(self):
        """ファイルがない場合はNoneを返す"""
        assert lock_file.read() is None

    def test_read_returns_none_on_malformed_json(self):
        """JSONが壊れている場合はNoneを返す"""
        lock_file.LOCK_FILE.write_text("not json", encoding="utf-8")
        assert lock_file.read() is None

    def test_read_returns_none_on_missing_fields(self):
        """必須フィールドがない場合はNoneを返す"""
        lock_file.LOCK_FILE.write_text(json.dumps({"pid": 1}), encoding="utf-8")
        assert lock_file.read() is None

    def test_read_returns_info(self):
        """正常なロックファイルの読み取り"""
        lock_file.acquire(52837)
        info = lock_file.read()
        assert info is not None
        assert info["pid"] == os.getpid()
        assert info["port"] == 52837


class TestRelease:
    def test_release_removes_lock_file(self):
        """自プロセスのロックファイルを削除する"""
        lock_file.acquire(52837)
        lock_file.release()
        assert lock_file.read() is None

    def test_release_noop_when_no_file(self):
        """ファイルがない場合は何もしない"""
        lock_file.release()  # 例外が出なければOK

    def test_release_skips_other_process_lock(self):
        """他プロセスのロックファイルは削除しない"""
        lock_file.LOCK_FILE.write_text(
            json.dumps({"pid": 99999999, "port": 52837}), encoding="utf-8"
        )
        lock_file.release()
        assert lock_file.read() is not None  # 削除されていない

    def test_release_with_explicit_pid_removes_matching_lock(self):
        """pid引数を渡すと、自プロセスでなくそのpidを基準に判定する

        Windowsのterminate(TerminateProcess)は対象プロセスのfinally節を経由しない
        ため、外部から強制終了させたプロセスのロックは自分で後始末する必要がある。
        """
        lock_file.LOCK_FILE.write_text(
            json.dumps({"pid": 54321, "port": 52837}), encoding="utf-8"
        )
        lock_file.release(pid=54321)
        assert lock_file.read() is None

    def test_release_with_explicit_pid_skips_mismatched_lock(self):
        """pid引数が記録pidと一致しなければ削除しない(停止後に別プロセスが
        新たにロックを取り直していた場合に誤って消さないための確認)"""
        lock_file.LOCK_FILE.write_text(
            json.dumps({"pid": 54321, "port": 52837}), encoding="utf-8"
        )
        lock_file.release(pid=11111)
        assert lock_file.read() is not None


class TestAcquirePortCheck:
    def test_acquire_reclaims_when_pid_alive_but_port_not_listening(self, monkeypatch):
        """PIDが生きていてもポートに応答がなければstaleと判定してロックを取得する"""
        monkeypatch.setattr(lock_file, "is_process_alive", lambda pid: True)
        monkeypatch.setattr(lock_file, "is_port_listening", lambda port, **kw: False)
        lock_file.LOCK_FILE.write_text(
            json.dumps({"pid": 99999999, "port": 52837}), encoding="utf-8"
        )

        assert lock_file.acquire(52837) is True
        info = lock_file.read()
        assert info["pid"] == os.getpid()

    def test_acquire_fails_when_pid_alive_and_port_listening(self, monkeypatch):
        """PIDが生きていてポートにも応答がある場合はロック取得に失敗する"""
        monkeypatch.setattr(lock_file, "is_process_alive", lambda pid: True)
        monkeypatch.setattr(lock_file, "is_port_listening", lambda port, **kw: True)
        lock_file.LOCK_FILE.write_text(
            json.dumps({"pid": 99999999, "port": 52837}), encoding="utf-8"
        )

        assert lock_file.acquire(52837) is False


    def test_acquire_does_not_steal_lock_of_starting_server(self):
        """起動直後でまだlistenしていない生きたサーバーのロックは奪わない

        サーバーはロックを取ってから初期化を済ませてlistenするまで間がある。
        その間に起動した2つ目のサーバーが、ポートが閉じていることだけを見て
        1つ目のロックを消して取り直すと、2つのサーバーがそれぞれ自分が
        ロックを持っていると思い込んで動いてしまう。
        """
        from src.infra.process_signature import process_start_signature

        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            lock_file.LOCK_FILE.write_text(
                json.dumps({
                    "pid": sleeper.pid,
                    "port": _unused_port(),
                    "start_time": process_start_signature(sleeper.pid),
                }),
                encoding="utf-8",
            )
            assert lock_file.acquire(_unused_port()) is False
            assert lock_file.read()["pid"] == sleeper.pid
        finally:
            sleeper.kill()
            sleeper.wait()

    def test_acquire_waits_for_exiting_holder_then_takes_lock(self):
        """止めた直後に起動し直すと、終了処理中の旧サーバーが消えるのを待ってロックを取る

        旧サーバーをkillした直後は、プロセスがまだ生きていてロックも残っている。
        待たずに諦めると、止めてすぐ起動し直す手順で新サーバーが起動に失敗する。
        """
        from src.infra.process_signature import process_start_signature

        exiting = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.0)"])
        try:
            lock_file.LOCK_FILE.write_text(
                json.dumps({
                    "pid": exiting.pid,
                    "port": _unused_port(),
                    "start_time": process_start_signature(exiting.pid),
                }),
                encoding="utf-8",
            )
            assert lock_file.acquire(_unused_port(), wait_sec=10.0) is True
            assert lock_file.read()["pid"] == os.getpid()
        finally:
            exiting.kill()
            exiting.wait()

    def test_acquire_gives_up_when_holder_stays_alive(self):
        """待つ秒数を過ぎても持ち主が生きていればロックを奪わない"""
        from src.infra.process_signature import process_start_signature

        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            lock_file.LOCK_FILE.write_text(
                json.dumps({
                    "pid": sleeper.pid,
                    "port": _unused_port(),
                    "start_time": process_start_signature(sleeper.pid),
                }),
                encoding="utf-8",
            )
            assert lock_file.acquire(_unused_port(), wait_sec=0.5) is False
            assert lock_file.read()["pid"] == sleeper.pid
        finally:
            sleeper.kill()
            sleeper.wait()

    def test_acquire_stops_waiting_when_holder_starts_listening(self, monkeypatch):
        """待つ間に起動中だった持ち主がlistenし始めたら、期限を待たずに諦める"""
        from src.infra.process_signature import process_start_signature

        monkeypatch.setattr(lock_file, "is_port_listening", lambda port, **kw: True)
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            lock_file.LOCK_FILE.write_text(
                json.dumps({
                    "pid": sleeper.pid,
                    "port": 52837,
                    "start_time": process_start_signature(sleeper.pid),
                }),
                encoding="utf-8",
            )
            started = time.monotonic()
            assert lock_file.acquire(52837, wait_sec=10.0) is False
            assert time.monotonic() - started < 3.0
        finally:
            sleeper.kill()
            sleeper.wait()

    def test_acquire_reclaims_lock_when_pid_reused(self, monkeypatch):
        """記録した起動時刻と食い違う（PIDが別プロセスに再利用された）ロックは取り直す"""
        monkeypatch.setattr(lock_file, "is_process_alive", lambda pid: True)
        monkeypatch.setattr(lock_file, "is_port_listening", lambda port, **kw: False)
        monkeypatch.setattr(lock_file, "process_start_signature", lambda pid: "current-sig")
        lock_file.LOCK_FILE.write_text(
            json.dumps({"pid": 99999999, "port": 52837, "start_time": "recorded-sig"}),
            encoding="utf-8",
        )

        assert lock_file.acquire(52837) is True
        assert lock_file.read()["pid"] == os.getpid()


class TestIsProcessAlive:
    def test_current_process_is_alive(self):
        """自プロセスは生存している"""
        assert lock_file.is_process_alive(os.getpid()) is True

    def test_nonexistent_process(self):
        """存在しないPIDはFalse"""
        assert lock_file.is_process_alive(99999999) is False

    def test_alive_when_status_check_is_permission_denied(self, monkeypatch):
        """存在は確認できるがstatus取得だけ権限不足な場合は生存扱いにする"""
        import psutil

        monkeypatch.setattr(lock_file.psutil, "pid_exists", lambda pid: True)

        def raise_access_denied(pid):
            raise psutil.AccessDenied(pid)

        monkeypatch.setattr(lock_file.psutil, "Process", raise_access_denied)

        assert lock_file.is_process_alive(1234) is True

    def test_relies_on_psutil_pid_exists_not_os_kill(self, monkeypatch):
        """生死判定がpsutil.pid_exists経由であり、os.kill直書きでないことを確かめる。

        自プロセス（実在し、os.kill(pid, 0)なら必ず成功する）でも
        psutil.pid_existsがFalseと言えばFalseになることを確認する。
        os.kill(pid, 0)の直接呼び出しに戻すと、実在するpidなのでkillが
        成功してしまい、この結果はTrueのままになる。
        """
        monkeypatch.setattr(lock_file.psutil, "pid_exists", lambda pid: False)
        assert lock_file.is_process_alive(os.getpid()) is False


@pytest.mark.skipif(not hasattr(os, "fork"), reason="ゾンビプロセスはPOSIX専用")
class TestIsProcessAliveZombie:
    def test_zombie_process_is_treated_as_dead(self):
        """wait()せずに置いた子プロセスで作った本物のゾンビプロセスをis_process_aliveがFalse判定すること

        ゾンビ（defunct）はos.kill(pid, 0)が成功してしまうため、statがZで
        始まることを見て初めて死亡と判定できる。対策が無ければこのテストは
        is_process_alive(pid) is True のまま失敗する。
        """
        # 子プロセスは即終了する
        proc = subprocess.Popen([sys.executable, "-c", ""])
        pid = proc.pid

        try:
            # 子がexitしwait()で回収されるまでゾンビ(defunct)状態が続く。
            # ps出力のSTATがZで始まるまで待つ（最大5秒）。
            deadline = time.monotonic() + 5.0
            became_zombie = False
            while time.monotonic() < deadline:
                result = subprocess.run(
                    ["ps", "-o", "stat=", "-p", str(pid)],
                    capture_output=True, text=True,
                )
                if result.stdout.strip().startswith("Z"):
                    became_zombie = True
                    break
                time.sleep(0.05)

            assert became_zombie, "子プロセスがゾンビ化しなかった（テスト前提が崩れている）"
            assert lock_file.is_process_alive(pid) is False
        finally:
            proc.wait()  # ゾンビを回収して片付ける

    def test_is_zombie_false_for_normal_alive_process(self):
        """通常の生存プロセス（自プロセス）は_is_zombieがFalseを返す"""
        assert lock_file._is_zombie(os.getpid()) is False

    def test_is_zombie_skips_status_check_on_windows(self, monkeypatch):
        """Windowsではpsutil.Process().status()を呼ばず常にFalseを返す。

        psutil.Processが呼ばれたら失敗させることで、実際に呼ばれていない
        ことを確認する。
        """
        monkeypatch.setattr(lock_file.sys, "platform", "win32")

        def _boom(pid):
            raise AssertionError("Windowsではstatus確認のためにpsutil.Processを呼んではいけない")

        monkeypatch.setattr(lock_file.psutil, "Process", _boom)
        assert lock_file._is_zombie(os.getpid()) is False


class TestIsPortListening:
    def test_listening_port(self):
        """リスニング中のポートにはTrueを返す"""
        import socket as _socket
        with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as s:
            s.bind(("localhost", 0))
            s.listen(1)
            port = s.getsockname()[1]
            assert lock_file.is_port_listening(port) is True

    def test_closed_port(self):
        """閉じたポートにはFalseを返す"""
        import socket as _socket
        with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as s:
            s.bind(("localhost", 0))
            s.listen(1)
            port = s.getsockname()[1]
        # ソケットを閉じた後
        assert lock_file.is_port_listening(port) is False

    def test_default_host_is_ipv4_loopback(self):
        """既定hostがlocalhostに戻ると、ホスト名解決の仕方次第でIPv6優先環境との
        挙動差が生まれうる。既定が127.0.0.1であることを固定する。"""
        sig = inspect.signature(lock_file.is_port_listening)
        assert sig.parameters["host"].default == "127.0.0.1"


class TestAcquireRecordsStartTime:
    def test_acquire_records_own_start_time(self):
        """acquireが書き込むstart_timeは自プロセスのprocess_start_signatureと一致する"""
        from src.infra.process_signature import process_start_signature

        assert lock_file.acquire(52837) is True
        info = lock_file.read()
        assert info["start_time"] == process_start_signature(os.getpid())


class TestIsLockStale:
    def test_stale_when_pid_dead(self, monkeypatch):
        """PIDが死んでいれば無条件でstale"""
        monkeypatch.setattr(lock_file, "is_process_alive", lambda pid: False)
        info = lock_file.LockInfo(pid=99999999, port=52837, start_time="t1")
        assert lock_file.is_lock_stale(info) is True

    def test_not_stale_when_pid_alive_and_no_recorded_start_time(self, monkeypatch):
        """旧形式（start_time未記録）のロックはPID生存だけで判定する"""
        monkeypatch.setattr(lock_file, "is_process_alive", lambda pid: True)
        info = lock_file.LockInfo(pid=1234, port=52837, start_time=None)
        assert lock_file.is_lock_stale(info) is False

    def test_not_stale_when_start_time_matches(self, monkeypatch):
        """PIDが生きていて起動時刻も一致すれば同一プロセスとみなしstaleではない"""
        monkeypatch.setattr(lock_file, "is_process_alive", lambda pid: True)
        monkeypatch.setattr(lock_file, "process_start_signature", lambda pid: "same-sig")
        info = lock_file.LockInfo(pid=1234, port=52837, start_time="same-sig")
        assert lock_file.is_lock_stale(info) is False

    def test_stale_when_start_time_mismatches_due_to_pid_reuse(self, monkeypatch):
        """PIDが生きていても起動時刻が食い違えばPID再利用とみなしstale"""
        monkeypatch.setattr(lock_file, "is_process_alive", lambda pid: True)
        monkeypatch.setattr(lock_file, "process_start_signature", lambda pid: "new-sig")
        info = lock_file.LockInfo(pid=1234, port=52837, start_time="old-sig")
        assert lock_file.is_lock_stale(info) is True

    def test_not_stale_when_current_start_time_unobtainable(self, monkeypatch):
        """現在の起動時刻が取れない場合は比較できないため安全側(非stale)に倒す"""
        monkeypatch.setattr(lock_file, "is_process_alive", lambda pid: True)
        monkeypatch.setattr(lock_file, "process_start_signature", lambda pid: None)
        info = lock_file.LockInfo(pid=1234, port=52837, start_time="old-sig")
        assert lock_file.is_lock_stale(info) is False
