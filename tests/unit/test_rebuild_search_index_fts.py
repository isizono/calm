"""scripts/rebuild_search_index_fts.py のテスト

健全性チェックが「対応行の無い行」を報告したときに案内する保守スクリプト。実DB（temp_db）に
孤立行を作り、スクリプトの main を in-process で呼んで、孤立行が消えること・作り直す前に
スナップショットを取ること・前後の件数を表示することを確かめる。
"""
import sqlite3
from pathlib import Path

from scripts.rebuild_search_index_fts import main
from src.db import get_connection
from src.services.backup_service import snapshot_dir_for
from src.services.material_service import add_material
from src.services.search_health_service import count_search_index_inconsistencies


def _plant_orphan() -> None:
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO search_index_fts (rowid, title, body) VALUES (?, ?, ?)",
            (987654, "孤立", "orphanmarker"),
        )
        conn.commit()
    finally:
        conn.close()


def test_rebuild_clears_orphans_and_reports_counts(temp_db, capsys):
    live = add_material(title="m1", content="livemarker", tags=["domain:test"], source="test")["material_id"]
    _plant_orphan()

    assert main(["--db-path", temp_db, "--no-snapshot"]) == 0

    conn = get_connection()
    try:
        assert count_search_index_inconsistencies(conn) == (0, 0)
        hits = conn.execute(
            "SELECT si.source_id FROM search_index_fts f JOIN search_index si ON si.id = f.rowid "
            "WHERE search_index_fts MATCH 'livemarker'"
        ).fetchall()
        assert [r[0] for r in hits] == [live]
    finally:
        conn.close()
    out = capsys.readouterr().out
    assert "作り直し前: 対応行の無い行1件、取り下げ済みで残る行0件" in out
    assert "作り直し後: 対応行の無い行0件、取り下げ済みで残る行0件" in out
    assert not snapshot_dir_for(temp_db, "manual").exists()


def test_rebuild_takes_manual_snapshot_first(temp_db):
    _plant_orphan()

    assert main(["--db-path", temp_db]) == 0

    snapshots = sorted(snapshot_dir_for(temp_db, "manual").glob("*.db"))
    assert len(snapshots) == 1
    # スナップショットは作り直す前の状態（孤立行が残っている）
    snap = sqlite3.connect(snapshots[0])
    try:
        assert count_search_index_inconsistencies(snap) == (1, 0)
    finally:
        snap.close()


def test_missing_db_path_fails_without_creating_it(tmp_path):
    missing = tmp_path / "nope.db"

    assert main(["--db-path", str(missing), "--no-snapshot"]) == 1
    assert not Path(missing).exists()
