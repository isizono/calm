"""migration 0094_subjects のテスト

- 既存のrelations行（related/belongs_to）が再構築後もそのまま残り、relations_viewにも出る
- subject_kinds に machine/repo が入り、未登録のkindはFKで拒否される
- 'about' は subject を片側に持つ行だけ、subject同士は不可、subjectを含む行に 'related' は不可
- 'about' 行は relations_view に出ない（既存の関係グラフ読み手を守る）
- subject を消すと、それを指す relations 行も消える
- 同じ subject・key の「現行の事実」は1件まで
"""
import sqlite3

import pytest

from src.db import get_connection, init_database
from test_migrations.conftest import db_before_migration

_REL = (
    "INSERT INTO relations (source_type, source_id, target_type, target_id, relation_type) "
    "VALUES (?, ?, ?, ?, ?)"
)


@pytest.fixture
def db_before_0094():
    with db_before_migration("0094") as db_path:
        yield db_path


def test_subject_rows_rejected_before_migration(db_before_0094):
    conn = get_connection(load_vec=False)
    try:
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'subjects'").fetchone() is None
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(_REL, ("decision", 1, "subject", 1, "about"))
    finally:
        conn.rollback()
        conn.close()


@pytest.fixture
def migrated_with_rows(db_before_0094):
    conn = get_connection(load_vec=False)
    try:
        conn.execute(_REL, ("decision", 1, "decision", 2, "related"))
        conn.execute(_REL, ("activity", 5, "topic", 3, "belongs_to"))
        conn.execute("UPDATE relations SET created_at = '2026-01-02 03:04:05'")
        conn.commit()
    finally:
        conn.close()
    init_database()
    yield db_before_0094


def _conn():
    conn = get_connection(load_vec=False)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _subject(conn, handle="linux-pc", kind="machine"):
    return conn.execute(
        "INSERT INTO subjects (kind, handle, name) VALUES (?, ?, ?)", (kind, handle, handle)
    ).lastrowid


def test_existing_relations_survive(migrated_with_rows):
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT source_type, source_id, target_type, target_id, relation_type, created_at "
            "FROM relations ORDER BY source_type"
        ).fetchall()
        assert [tuple(r) for r in rows] == [
            ("activity", 5, "topic", 3, "belongs_to", "2026-01-02 03:04:05"),
            ("decision", 1, "decision", 2, "related", "2026-01-02 03:04:05"),
        ]
        view = conn.execute(
            "SELECT source_type, source_id, target_type, target_id FROM relations_view "
            "WHERE source_type = 'decision' AND source_id = 2"
        ).fetchall()
        assert [tuple(r) for r in view] == [("decision", 2, "decision", 1)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'relations_old_0094'").fetchone() is None
    finally:
        conn.close()


def test_kinds_seeded_and_unknown_kind_rejected(migrated_with_rows):
    conn = _conn()
    try:
        kinds = [r["kind"] for r in conn.execute("SELECT kind FROM subject_kinds ORDER BY kind")]
        assert kinds == ["machine", "repo"]
        with pytest.raises(sqlite3.IntegrityError):
            _subject(conn, kind="printer")
    finally:
        conn.rollback()
        conn.close()


@pytest.mark.parametrize(
    "row",
    [
        ("decision", 1, "subject", 1, "related"),  # subjectを含むのにabout以外
        ("decision", 1, "decision", 2, "about"),  # aboutなのにsubjectが無い
        ("subject", 1, "subject", 2, "about"),  # subject同士
        ("subject", 1, "topic", 1, "about"),  # aboutの相手がtopic（subjectがsourceになる組）
    ],
)
def test_about_constraints(migrated_with_rows, row):
    conn = _conn()
    try:
        _subject(conn, "a")
        _subject(conn, "b")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(_REL, row)
    finally:
        conn.rollback()
        conn.close()


def test_about_hidden_from_view_and_cascades(migrated_with_rows):
    conn = _conn()
    try:
        sid = _subject(conn)
        conn.execute(_REL, ("decision", 1, "subject", sid, "about"))
        conn.commit()
        assert conn.execute("SELECT COUNT(*) AS c FROM relations_view WHERE target_type = 'subject' OR source_type = 'subject'").fetchone()["c"] == 0
        conn.execute("DELETE FROM subjects WHERE id = ?", (sid,))
        conn.commit()
        assert conn.execute("SELECT COUNT(*) AS c FROM relations WHERE target_type = 'subject'").fetchone()["c"] == 0
        # 他の行は巻き添えにならない
        assert conn.execute("SELECT COUNT(*) AS c FROM relations").fetchone()["c"] == 2
    finally:
        conn.close()


def test_one_current_fact_per_key(migrated_with_rows):
    conn = _conn()
    try:
        sid = _subject(conn)
        old = conn.execute(
            "INSERT INTO subject_facts (subject_id, key, value) VALUES (?, 'ip', '192.168.0.6')", (sid,)
        ).lastrowid
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO subject_facts (subject_id, key, value) VALUES (?, 'ip', '192.168.0.7')", (sid,))
        # 旧事実を置き換え済みにすれば新しい現行事実を入れられる
        conn.execute("UPDATE subject_facts SET superseded_by = id WHERE id = ?", (old,))
        new = conn.execute(
            "INSERT INTO subject_facts (subject_id, key, value) VALUES (?, 'ip', '192.168.0.7')", (sid,)
        ).lastrowid
        conn.execute("UPDATE subject_facts SET superseded_by = ? WHERE id = ?", (new, old))
        conn.commit()
        cur = conn.execute(
            "SELECT value FROM subject_facts WHERE subject_id = ? AND superseded_by IS NULL", (sid,)
        ).fetchall()
        assert [r["value"] for r in cur] == ["192.168.0.7"]
    finally:
        conn.close()


def test_alias_rules(migrated_with_rows):
    conn = _conn()
    try:
        sid = _subject(conn)
        conn.execute("INSERT INTO subject_aliases (subject_id, alias, auto_link) VALUES (?, 'ラボ', 0)", (sid,))
        # 2文字の別名は自動リンク不可
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO subject_aliases (subject_id, alias, auto_link) VALUES (?, 'pc', 1)", (sid,))
        conn.execute("INSERT INTO subject_aliases (subject_id, alias) VALUES (?, 'Linux機')", (sid,))
        # 大文字小文字違いの重複は不可
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO subject_aliases (subject_id, alias) VALUES (?, 'linux機')", (sid,))
    finally:
        conn.rollback()
        conn.close()


def test_existing_cascade_triggers_still_target_relations(migrated_with_rows):
    """legacy_alter_table=ON で再作成したので、既存のCASCADEトリガーは改名後の旧表でなく新しい relations を消す"""
    conn = _conn()
    try:
        bodies = [r["sql"] for r in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'trg_relations_cascade_delete_%'"
        )]
        assert len(bodies) == 6  # 既存5本 + subject
        assert all("relations_old_0094" not in b for b in bodies)
        did = conn.execute("INSERT INTO decisions (decision, reason) VALUES ('d', 'r')").lastrowid
        sid = _subject(conn)
        conn.execute(_REL, ("decision", did, "decision", did + 100, "related"))
        conn.execute(_REL, ("decision", did, "subject", sid, "about"))
        conn.commit()
        conn.execute("DELETE FROM decisions WHERE id = ?", (did,))
        conn.commit()
        left = conn.execute(
            "SELECT COUNT(*) AS c FROM relations WHERE (source_type = 'decision' AND source_id = ?) "
            "OR (target_type = 'decision' AND target_id = ?)",
            (did, did),
        ).fetchone()["c"]
        assert left == 0
    finally:
        conn.close()
