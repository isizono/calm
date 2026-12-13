"""ローカルサーバーを実プロセスで起動し、起動時の処理が走ることを確認する。"""
import os
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_local_entrypoint_takes_snapshot_and_leaves_habits_projection(tmp_path):
    db_path = tmp_path / "t.db"
    projection = tmp_path / "habits.md"
    projection.write_text("既存の投影ファイル\n", encoding="utf-8")
    env = {
        **os.environ,
        "DISCUSSION_DB_PATH": str(db_path),
        "CALM_DB_PATH": str(db_path),
        "CALM_HABITS_RULES_PATH": str(projection),
        "HOME": str(tmp_path / "home"),
    }

    # stdin を閉じて起動すると、待ち受けは直後にEOFで終わる
    result = subprocess.run(
        [sys.executable, "-m", "src.main"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        cwd=PROJECT_ROOT,
        env=env,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert list((tmp_path / "snapshots").glob("discussion_*.db"))
    assert projection.read_text(encoding="utf-8") == "既存の投影ファイル\n"
