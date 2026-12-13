#!/usr/bin/env python3
"""判定済みgoalに残ったopenの条件を、一度だけwaivedにする保守CLI

`uv run --directory "${CLAUDE_PLUGIN_ROOT}" python "${CLAUDE_PLUGIN_ROOT}/scripts/waive_closed_goal_leftovers.py"`
として実行する。judge_goal は判定時に残りの条件を waived にするが、そうなる前に判定した
goal には open の条件が残っている（監査の closed_goal_leftover が数える）。その旧データを
差し戻しで open に戻る目印付きの note で片付ける（目印は保守スクリプトで閉じたことを示し、
確認の主体は claude）。

既定は対象の一覧を出すだけで、書き換えない。--apply を付けたときだけ、書き換える前に
manual のスナップショットを取ってから、1つの書き込みトランザクションで書き換える。
実装本体は src/services/goal_service.py の waive_closed_goal_leftovers_with_conn。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from src.db import get_db_path  # noqa: E402
from src.services.backup_service import take_snapshot  # noqa: E402
from src.services.goal_service import (  # noqa: E402
    find_closed_goal_leftovers_with_conn,
    waive_closed_goal_leftovers_with_conn,
)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="判定済みgoalに残ったopenの条件を一度だけwaivedにする")
    parser.add_argument("--db-path", dest="db_path", default=None, help="対象DBのパス（省略時はCALM_DB_PATH等から解決）")
    parser.add_argument("--apply", action="store_true", help="書き換える（無ければ対象の一覧を出すだけ）")
    args = parser.parse_args(argv)

    db_path = args.db_path or get_db_path()
    if not Path(db_path).exists():
        print(f"DBが見つかりません: {db_path}", file=sys.stderr)
        return 1

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        leftovers = find_closed_goal_leftovers_with_conn(conn)
        total = sum(g["open_conditions"] for g in leftovers)
        print(f"判定済みgoal {len(leftovers)}件に、openの条件が{total}件残っている")
        for g in leftovers:
            print(f"  {g['handle']}（判定 {g['judged_at']}、{g['judged_by']}）: {g['open_conditions']}件")
        if not args.apply or not leftovers:
            if leftovers:
                print("書き換えるには --apply を付ける（書き換える前にスナップショットを取る）")
            return 0

        snapshot = take_snapshot(db_path, kind="manual")
        print(f"スナップショット: {snapshot}")
        conn.execute("BEGIN IMMEDIATE")
        try:
            # 一覧を出してから書き込みの鍵を取るまでに状態が変わりうるので、鍵を取ってから数え直す
            expected = sum(g["open_conditions"] for g in find_closed_goal_leftovers_with_conn(conn))
            waived = waive_closed_goal_leftovers_with_conn(conn)
        except Exception:
            conn.rollback()
            raise
        conn.commit()
        remaining = sum(g["open_conditions"] for g in find_closed_goal_leftovers_with_conn(conn))
    finally:
        conn.close()

    if expected != total:
        print(f"注意: 一覧を出したあとに状態が変わった（一覧 {total}件、書き込み時 {expected}件）", file=sys.stderr)
    print(f"{waived}件をwaivedにした（差し戻せばopenに戻る）。残り{remaining}件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
