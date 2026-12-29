"""動いているサーバーの版を、人とAIが読める1語にする。"""
from __future__ import annotations

import subprocess
from pathlib import Path

_GIT_TIMEOUT_SEC = 5.0


def version_id_for_root(root: Path) -> str | None:
    """`root`のディレクトリ名を版識別子として返す。

    プラグインキャッシュ配置では`.../plugins/cache/<marketplace>/<plugin>/<version>/`の
    versionディレクトリ名がこれに当たり、installed_plugins.jsonのエントリと
    直接比較できる。gitチェックアウト（開発用worktree含む）から直接実行して
    いる場合はディレクトリ名がバージョンを意味しないため、Noneを返す
    （呼び出し側は版不明として扱う）。
    """
    if (root / ".git").exists():
        return None
    return root.name


def running_version(root: Path) -> str:
    """プラグインの配置ならその版のディレクトリ名、gitのチェックアウトなら今のcommitの短い番号。

    起動時に一度だけ呼ぶ。後から呼ぶと、動いているコードではなく更新後のcommitを返しうる。
    """
    version_id = version_id_for_root(root)
    if version_id is not None:
        return version_id
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, encoding="utf-8", check=True, cwd=root, timeout=_GIT_TIMEOUT_SEC,
        ).stdout.strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return "git（番号は不明）"
    return f"git {commit}"
