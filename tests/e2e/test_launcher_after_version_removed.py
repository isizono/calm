"""launcherが、自分のバージョンのディレクトリを消された後もサーバーを起こし直せることを確かめる。

プラグインを更新すると、動いているlauncherの置き場所ごと消されることがある。
"""
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# 実際のサーバーは起こさず、起動コマンドが出たかと、起動済みと見なせたかだけを見る。
_SCRIPT = textwrap.dedent(
    """
    import shutil, sys
    from src import launcher

    assert launcher.__file__.startswith(sys.argv[1]), launcher.__file__
    started = []
    launcher.popen_detached = lambda args, **kwargs: started.append(args)
    launcher._is_server_running = lambda: bool(started)
    shutil.rmtree(sys.argv[1])
    print(launcher._ensure_server_running(), started[0][1:3])
    """
)


def test_restarts_server_after_own_version_dir_is_removed(tmp_path):
    version_dir = tmp_path / "version"
    shutil.copytree(
        PROJECT_ROOT / "src", version_dir / "src", ignore=shutil.ignore_patterns("__pycache__")
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CALM_", "CC_MEMORY_"))}
    env.update(
        PYTHONPATH=str(version_dir),
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        CALM_DB_PATH=str(tmp_path / "discussion-test.db"),
    )

    result = subprocess.run(
        [sys.executable, "-c", _SCRIPT, str(version_dir)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "True ['-m', 'src.main']"
