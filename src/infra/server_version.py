"""動いているサーバーの版を、人とAIが読める1語にする。"""
from __future__ import annotations

import subprocess
from pathlib import Path

_GIT_TIMEOUT_SEC = 5.0


def running_version(root: Path) -> str:
    """プラグインの配置ならその版のディレクトリ名、gitのチェックアウトなら今のcommitの短い番号。

    起動時に一度だけ呼ぶ。後から呼ぶと、動いているコードではなく更新後のcommitを返しうる。
    """
    if not (root / ".git").exists():
        return root.name
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, encoding="utf-8", check=True, cwd=root, timeout=_GIT_TIMEOUT_SEC,
        ).stdout.strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return "git（番号は不明）"
    return f"git {commit}"
