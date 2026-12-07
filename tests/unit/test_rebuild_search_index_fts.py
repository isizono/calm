"""scripts/rebuild_search_index_fts.py のテスト

健全性チェックが索引の不整合を報告したときに案内する保守スクリプト。実DB（temp_db）に
孤立行や取り下げ済みの残りを作り、スクリプトの main を in-process で呼んで、それが消えること・
作り直す前にスナップショットを取ること・前後の件数を表示することを確かめる。
"""
import re
import sqlite3
from pathlib import Path

import pytest
import sqlite_vec

from scripts.rebuild_search_index_fts import main
from src.db import get_connection
from src.services.backup_service import snapshot_dir_for
from src.services.material_service import add_material
from src.services.search_health_service import (
    count_search_index_inconsistencies,
    purge_retracted_from_search_index_with_conn,
    rebuild_search_index_fts_with_conn,
)
from src.services.topic_service import add_topic
from tests.helpers import add_decision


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


def _leave_retracted_in_index(material_id: int) -> int:
    """retract が索引から消すようになる前に取り下げた記録と同じ状態（retracted_at だけ立つ）にする。

    vec_index にも行を置き、その search_index の id を返す。
    """
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE materials SET retracted_at = '2026-01-01 00:00:00' WHERE id = ?", (material_id,)
        )
        si_id = conn.execute(
            "SELECT id FROM search_index WHERE source_type = 'material' AND source_id = ?",
            (material_id,),
        ).fetchone()[0]
        conn.execute("DELETE FROM vec_index WHERE rowid = ?", (si_id,))
        conn.execute(
            "INSERT INTO vec_index (rowid, embedding) VALUES (?, ?)",
            (si_id, sqlite_vec.serialize_float32([0.1] * _vec_dim(conn))),
        )
        conn.commit()
        return si_id
    finally:
        conn.close()


def _vec_dim(conn) -> int:
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'vec_index'").fetchone()[0]
    return int(re.search(r"float\[(\d+)\]", sql)[1])


def _search_hits(conn, word: str) -> list[int]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT si.source_id FROM search_index_fts f JOIN search_index si ON si.id = f.rowid "
            "WHERE search_index_fts MATCH ?",
            (word,),
        )
    ]


def _leave_retracted_decision_in_index() -> int:
    topic = add_topic(title="t", description="d", tags=["domain:test"])["topic_id"]
    d = add_decision("decisionmarker", "reason", topic)["decision_id"]
    conn = get_connection()
    try:
        conn.execute("UPDATE decisions SET retracted_at = '2026-01-01 00:00:00' WHERE id = ?", (d,))
        conn.commit()
    finally:
        conn.close()
    return d


def test_rebuild_removes_retracted_leftovers_with_their_vectors(temp_db, capsys):
    live = add_material(title="m1", content="keepmarker", tags=["domain:test"], source="test")["material_id"]
    gone = add_material(title="m2", content="gonemarker", tags=["domain:test"], source="test")["material_id"]
    gone_si = _leave_retracted_in_index(gone)
    _leave_retracted_decision_in_index()

    assert main(["--db-path", temp_db, "--no-snapshot"]) == 0

    conn = get_connection()
    try:
        assert count_search_index_inconsistencies(conn) == (0, 0)
        assert conn.execute("SELECT COUNT(*) FROM vec_index WHERE rowid = ?", (gone_si,)).fetchone()[0] == 0
        assert _search_hits(conn, "gonemarker") == []
        assert _search_hits(conn, "decisionmarker") == []
        assert _search_hits(conn, "keepmarker") == [live]
    finally:
        conn.close()
    out = capsys.readouterr().out
    assert "作り直し前: 対応行の無い行0件、取り下げ済みで残る行2件" in out
    assert "取り下げ済みの2行を索引から消し、" in out
    assert "作り直し後: 対応行の無い行0件、取り下げ済みで残る行0件" in out


def test_purge_without_vec_table_removes_search_index_rows(temp_db):
    """vec_index の無い DB（sqlite-vec を読み込めない環境で作った DB）でも search_index の行は消す。"""
    live = add_material(title="m1", content="keepmarker", tags=["domain:test"], source="test")["material_id"]
    gone = add_material(title="m2", content="gonemarker", tags=["domain:test"], source="test")["material_id"]
    _leave_retracted_in_index(gone)
    conn = get_connection()
    try:
        conn.execute("DROP TABLE vec_index")
        assert purge_retracted_from_search_index_with_conn(conn) == 1
        rebuild_search_index_fts_with_conn(conn)
        conn.commit()
        assert count_search_index_inconsistencies(conn) == (0, 0)
        assert _search_hits(conn, "gonemarker") == []
        assert _search_hits(conn, "keepmarker") == [live]
    finally:
        conn.close()


def test_purge_refuses_vec_index_without_sqlite_vec(temp_db):
    """vec_index があるのに sqlite-vec を読み込んでいない接続では、ベクトルだけを残さないよう何も消さない。"""
    gone = add_material(title="m2", content="gonemarker", tags=["domain:test"], source="test")["material_id"]
    _leave_retracted_in_index(gone)
    conn = sqlite3.connect(temp_db)
    try:
        with pytest.raises(RuntimeError):
            purge_retracted_from_search_index_with_conn(conn)
        assert count_search_index_inconsistencies(conn) == (0, 1)
    finally:
        conn.close()


def test_purge_then_rebuild_is_a_no_op_on_a_clean_index(temp_db):
    add_material(title="m1", content="cleanmarker", tags=["domain:test"], source="test")
    conn = get_connection()
    try:
        assert purge_retracted_from_search_index_with_conn(conn) == 0
        rebuild_search_index_fts_with_conn(conn)
        conn.commit()
        assert count_search_index_inconsistencies(conn) == (0, 0)
        assert len(_search_hits(conn, "cleanmarker")) == 1
    finally:
        conn.close()


def test_rebuild_still_runs_when_sqlite_vec_cannot_load(temp_db, capsys, monkeypatch):
    """sqlite-vec を読み込めない環境では、取り下げ済みの行は残し、孤立行の作り直しだけ行う。"""
    import scripts.rebuild_search_index_fts as script

    def _fail(conn):
        raise AttributeError("enable_load_extension")

    monkeypatch.setattr(script, "load_sqlite_vec", _fail)
    gone = add_material(title="m2", content="gonemarker", tags=["domain:test"], source="test")["material_id"]
    _leave_retracted_in_index(gone)
    _plant_orphan()

    assert main(["--db-path", temp_db, "--no-snapshot"]) == 0

    out = capsys.readouterr().out
    assert "作り直し後: 対応行の無い行0件、取り下げ済みで残る行1件" in out
