#!/usr/bin/env python3
"""全文索引（search_index_fts）を全量で作り直す保守CLI

`uv run --directory "${CLAUDE_PLUGIN_ROOT}" python "${CLAUDE_PLUGIN_ROOT}/scripts/rebuild_search_index_fts.py"`
として実行する。SessionStart の検索の健全性チェックが「対応行の無い行」を報告したときの
直し方で、migration 0097 と同じ作り直しをいつでも呼べるようにしたもの。「取り下げ済みで残る行」
（retract が索引から消すようになる前に取り下げた記録）も、作り直しの前に vec_index ごと消す。

作り直す前に manual のスナップショットを取る（--no-snapshot で省ける）。消すのと作り直しは1つの
書き込みトランザクションで行うので、サーバーが動いたままでも走らせられる。前後の不整合の
件数を表示する。実装本体は src/services/search_health_service.py の
purge_retracted_from_search_index_with_conn と rebuild_search_index_fts_with_conn。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from src.db import get_db_path, load_sqlite_vec  # noqa: E402
from src.services.backup_service import take_snapshot  # noqa: E402
from src.services.search_health_service import (  # noqa: E402
    count_search_index_inconsistencies,
    purge_retracted_from_search_index_with_conn,
    rebuild_search_index_fts_with_conn,
)


def _format_counts(counts: tuple[int, int]) -> str:
    fts_orphan, retracted_indexed = counts
    return f"対応行の無い行{fts_orphan}件、取り下げ済みで残る行{retracted_indexed}件"


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="calm の全文索引（search_index_fts）を全量で作り直す")
    parser.add_argument("--db-path", dest="db_path", default=None, help="対象DBのパス（省略時はCALM_DB_PATH等から解決）")
    parser.add_argument("--no-snapshot", dest="no_snapshot", action="store_true", help="作り直す前のスナップショットを取らない")
    args = parser.parse_args(argv)

    db_path = args.db_path or get_db_path()
    if not Path(db_path).exists():
        print(f"DBが見つかりません: {db_path}", file=sys.stderr)
        return 1

    if not args.no_snapshot:
        snapshot = take_snapshot(db_path, kind="manual")
        print(f"スナップショット: {snapshot}")

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        # vec_index（vec0 仮想表）の行を消すには sqlite-vec の読み込みが要る。読み込めない
        # 環境では取り下げ済みの行は消さず、作り直しだけ行う（ベクトルだけが残るのを避ける）
        try:
            load_sqlite_vec(conn)
            vec_loaded = True
        except Exception as e:
            vec_loaded = False
            print(f"sqlite-vec を読み込めなかった: {e!r}", file=sys.stderr)
        before = count_search_index_inconsistencies(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            purged = purge_retracted_from_search_index_with_conn(conn) if vec_loaded else 0
            inserted = rebuild_search_index_fts_with_conn(conn)
        except Exception:
            conn.rollback()
            raise
        conn.commit()
        after = count_search_index_inconsistencies(conn)
    finally:
        conn.close()

    print(f"作り直し前: {_format_counts(before)}")
    print(f"取り下げ済みの{purged}行を索引から消し、{inserted}行を入れ直した")
    print(f"作り直し後: {_format_counts(after)}")
    if after[1] and not vec_loaded:
        print("sqlite-vec を読み込めないため取り下げ済みの行は消していません。sqlite-vec を読み込める環境でもう一度実行してください")
    return 0


if __name__ == "__main__":
    sys.exit(main())
