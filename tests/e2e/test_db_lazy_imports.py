"""`import src.db` が重い依存（sqlite_vec・numpy・yoyo）を読まないことを確かめる。

hookは起動のたびに新しいPythonプロセスで `src.db` を読み、多くは `get_db_path` や
拡張なしの接続しか使わない。sqlite_vec（numpyを引く）とyoyoをモジュールの先頭で読むと、
それだけで1回あたり約100ms遅くなる。テスト用プロセスは既に読み込み済みなので、
子プロセスで確かめる。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_importing_src_db_does_not_load_sqlite_vec_numpy_or_yoyo(tmp_path):
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "CALM_DB_PATH": str(tmp_path / "discussion-test.db"),
    }
    code = (
        "import sys, src.db; "
        "print(','.join(m for m in ('sqlite_vec', 'numpy', 'yoyo') if m in sys.modules))"
    )

    result = subprocess.run(
        [sys.executable, "-c", code], cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=60
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""
