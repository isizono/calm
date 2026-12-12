"""hookが開くDBのパスを、サーバー本体（src.db.get_db_path）と同じ規則で解決する。

src.db は import 時に sqlite_vec 等の重いモジュールを読み込むため、ツール呼び出し
ごとに起動するhookからは import せず、ここに同じ解決順だけを写す。一致はテスト
（tests/unit/test_hook_db_path.py）で確かめる。
"""
from __future__ import annotations

import os
from pathlib import Path

from src.env_compat import env_get


def resolve_db_path() -> str:
    """CALM_DB_PATH（旧名含む）→ DISCUSSION_DB_PATH → 既定パスの順に解決する。

    空文字の環境変数は未設定とみなす（src.db.get_db_path と同じ）。既定パスの
    親ディレクトリは作らない（hookは読み取り専用で開くか、無ければ失敗して素通しする）。
    """
    db_path = env_get("CALM_DB_PATH") or os.environ.get("DISCUSSION_DB_PATH")
    if db_path:
        return db_path
    return str(Path.home() / ".claude" / ".claude-code-memory" / "discussion.db")
