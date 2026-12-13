"""HTTPサーバーの重複起動が、動いているサーバーのDBに触れずに終了することを確かめる。

`python -m src.main --transport http`の起動処理は`if __name__ == "__main__":`
ブロックにあり関数として呼べないため、実プロセスを起動して検証する。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from src.infra.process_signature import process_start_signature

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_duplicate_http_server_exits_before_touching_db(tmp_path):
    """別のサーバーがロックを持っているとき、DBを作る・migrationを当てる前に終了する

    重複して起動したプロセスが、終了するだけなのに動いているサーバーの下で
    migrationを当てたり、起動時の後始末でセッション行を閉じたりしないこと。
    ロックの持ち主には生きているこのテストプロセス自身を記録する。
    """
    lock_dir = tmp_path / ".cc-memory"
    lock_dir.mkdir()
    (lock_dir / "server.lock").write_text(
        json.dumps({
            "pid": os.getpid(),
            "port": 52837,
            "start_time": process_start_signature(os.getpid()),
        }),
        encoding="utf-8",
    )
    db_path = tmp_path / "db" / "discussion.db"
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "CALM_DB_PATH": str(db_path),
    }

    result = subprocess.run(
        [sys.executable, "-m", "src.main", "--transport", "http"],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 1, result.stderr
    assert not db_path.exists()
    # ロックは持ち主のまま残っている
    assert json.loads((lock_dir / "server.lock").read_text(encoding="utf-8"))["pid"] == os.getpid()
