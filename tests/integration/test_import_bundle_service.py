"""import_bundle_service(dry_run)の統合テスト

export_bundleで実際に書き出したバンドルを、別のDB(別インスタンスを模す)へ
import_bundle(mode="dry_run")で読み込み、以下を検証する:
- 副作用ゼロ(DBのエンティティ数・import_provenance件数が変化しない)
- 再import判定4状態(new/unchanged/updatable/upstream_changed_skip/self_origin)
- provenance UNIQUE制約と同じキーでの冪等判定
- タグ4区分レポート(merge/create/archived_hit/alias_hit)とnotes展開
- dangling refsの検知(バンドル内/provenance/自インスタンス出生の各解決経路との対比)
- ネイティブ重複疑い検知とembedding未起動時のdegraded表示
"""
import os
import sqlite3

import numpy as np
import pytest

from src.db import get_connection, init_database
from src.services import import_bundle_service, own_rule_writes
from src.services.activity_service import add_activity, update_activity
from src.services.export_bundle_service import export_bundle
from src.services.import_bundle_service import import_bundle
from src.services.instance_service import set_instance_identity
from src.services.material_service import add_material
from src.services.relation_service import add_relation
from src.services.retract_service import retract
from src.services.search_service import search
from src.services.tag_service import _injected_tags, update_tag
from src.services.topic_service import add_topic
from tests.helpers import add_decision, add_log

DEFAULT_TAGS = ["domain:test-import"]
EMBEDDING_DIM = 384


def _switch_db(db_path: str) -> None:
    os.environ["DISCUSSION_DB_PATH"] = db_path
    init_database()
    _injected_tags.clear()


@pytest.fixture
def dbs(tmp_path):
    """export元DB(db_a)・import先DB(db_b)の2パスを提供する(別インスタンスを模す)。"""
    db_a = str(tmp_path / "a.db")
    db_b = str(tmp_path / "b.db")
    yield db_a, db_b
    if "DISCUSSION_DB_PATH" in os.environ:
        del os.environ["DISCUSSION_DB_PATH"]


@pytest.fixture(autouse=True)
def _export_dir_under_tmp(monkeypatch, tmp_path):
    """パスガードの許可ルートをtmp_pathに向ける(export_bundle_serviceのテストと同じ作法)。"""
    monkeypatch.setattr("src.services.material_service.DEFAULT_EXPORT_DIR", str(tmp_path))


@pytest.fixture
def mock_embedding_server(monkeypatch):
    """embedding_serverへのHTTPリクエストをモック化(テキストごとに決定的なベクトルを返す)。

    query/documentのprefixに関わらずtext本体だけでシードする(実モデルはprefixが
    違ってもquery-document間の意味的近さを捉えるが、乱数モックでprefix込みシードに
    すると同一テキストのquery-documentですら別ベクトルになってしまうため、重複疑い
    検知テストの目的(完全一致に近い内容の検出)に合わせてシンプル化している)。
    """
    import src.services.embedding_service as emb

    def mock_encode_batch(texts, prefix):
        embeddings = []
        for text in texts:
            np.random.seed(hash(text) % (2**32))
            embeddings.append(np.random.rand(EMBEDDING_DIM).astype(np.float32).tolist())
        return embeddings

    monkeypatch.setattr(emb, "_encode_batch", mock_encode_batch)
    monkeypatch.setattr(emb, "_server_initialized", True)
    monkeypatch.setattr(emb, "_backfill_done", True)
    yield


@pytest.fixture
def mock_embedding_unavailable(monkeypatch):
    """embeddingサーバー未起動(encode系がNoneを返す)状態を決定的に再現する。"""
    import src.services.embedding_service as emb

    monkeypatch.setattr(emb, "_server_initialized", True)
    monkeypatch.setattr(emb, "_backfill_done", True)
    monkeypatch.setattr(emb, "_encode_batch", lambda texts, prefix: None)
    yield


def _topic(title="Topic", tags=None):
    result = add_topic(title=title, description=f"Description for {title}", tags=tags or DEFAULT_TAGS)
    assert "error" not in result
    return result["topic_id"]


def _activity(title="Activity", tags=None):
    result = add_activity(title=title, description=f"Description for {title}", tags=tags or DEFAULT_TAGS, check_in=False)
    assert "error" not in result
    return result["activity_id"]


def _material(title="Material", content="Content", tags=None, related=None):
    result = add_material(title=title, content=content, tags=tags or DEFAULT_TAGS, source="test", related=related)
    assert "error" not in result
    return result["material_id"]


def _decision(topic_id, decision="Decision text", reason="Reason text", tags=None):
    result = add_decision(decision=decision, reason=reason, topic_id=topic_id, tags=tags or DEFAULT_TAGS)
    assert "error" not in result
    return result["decision_id"]


def _log(topic_id, content="Log content", tags=None):
    result = add_log(topic_id=topic_id, content=content, tags=tags or DEFAULT_TAGS)
    assert "error" not in result
    return result["log_id"]


def _set_instance(instance_id="team-a", force=False):
    result = set_instance_identity(instance_id, force=force)
    assert "error" not in result
    return instance_id


def _count_rows(table: str) -> int:
    conn = get_connection(load_vec=False)
    try:
        return conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
    finally:
        conn.close()


class TestValidation:
    def test_invalid_mode_rejected(self, dbs):
        db_a, db_b = dbs
        _switch_db(db_b)
        result = import_bundle("/tmp/whatever", mode="bogus")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_empty_bundle_path_rejected(self, dbs):
        db_a, db_b = dbs
        _switch_db(db_b)
        result = import_bundle("")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_apply_rejects_unsupported_bundle_format(self, dbs, tmp_path):
        db_a, db_b = dbs
        _switch_db(db_b)
        _set_instance("team-b")
        bad_bundle = tmp_path / "bad-format-bundle"
        bad_bundle.mkdir()
        (bad_bundle / "manifest.yaml").write_text(
            "format: ccm-bundle/999\nbundle_id: x\nsource_instance: team-a\nentities: []\n",
            encoding="utf-8",
        )
        result = import_bundle(str(bad_bundle), mode="apply")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_apply_rejects_manifest_without_bundle_id_before_writing(self, dbs, mock_embedding_server):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Origin Material", content="hello from team-a")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])
        manifest_path = os.path.join(bundle["path"], "manifest.yaml")
        with open(manifest_path, encoding="utf-8") as f:
            lines = f.read().splitlines(keepends=True)
        kept = [line for line in lines if not line.startswith("bundle_id:")]
        assert len(kept) == len(lines) - 1
        with open(manifest_path, "w", encoding="utf-8") as f:
            f.writelines(kept)

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(bundle["path"], mode="apply")
        assert result["error"]["code"] == "VALIDATION_ERROR"
        assert "bundle_id" in result["error"]["message"]
        assert _count_rows("materials") == 0
        assert _count_rows("import_provenance") == 0

    def test_path_outside_export_dir_rejected(self, dbs):
        db_a, db_b = dbs
        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle("/etc/passwd-bundle")
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_missing_manifest_returns_not_found(self, dbs, tmp_path):
        db_a, db_b = dbs
        _switch_db(db_b)
        _set_instance("team-b")
        empty_dir = tmp_path / "empty-bundle"
        empty_dir.mkdir()
        result = import_bundle(str(empty_dir))
        assert result["error"]["code"] == "NOT_FOUND"


    def test_malformed_manifest_yaml_is_validation_error(self, dbs, tmp_path):
        db_a, db_b = dbs
        _switch_db(db_b)
        bundle_dir = tmp_path / "broken_bundle"
        bundle_dir.mkdir()
        (bundle_dir / "manifest.yaml").write_text("format: [unclosed\n", encoding="utf-8")
        result = import_bundle(str(bundle_dir), mode="dry_run")
        assert result["error"]["code"] == "VALIDATION_ERROR"
        assert "manifest.yaml" in result["error"]["message"]

    def test_malformed_frontmatter_yaml_is_reported_as_load_error(self, dbs, mock_embedding_server):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Broken Front")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])
        md_path = os.path.join(bundle["path"], "materials")
        md_file = os.path.join(md_path, os.listdir(md_path)[0])
        with open(md_file, "w", encoding="utf-8") as f:
            f.write("---\ntitle: [unclosed\n---\n\nbody\n")

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(bundle["path"], mode="dry_run", skip_duplicate_check=True)
        assert "error" not in result
        assert result["load_errors"] == [{"key": f"team-a:M{m1}", "error": "malformed_frontmatter"}]


class TestInstanceIdGate:
    def test_import_without_instance_id_fails(self, dbs, tmp_path):
        db_a, db_b = dbs
        _switch_db(db_b)
        empty_dir = tmp_path / "some-bundle"
        empty_dir.mkdir()
        (empty_dir / "manifest.yaml").write_text("format: ccm-bundle/1\n", encoding="utf-8")
        result = import_bundle(str(empty_dir))
        assert result["error"]["code"] == "INSTANCE_ID_NOT_SET"


class TestNoSideEffects:
    def test_dry_run_does_not_write_to_db(self, dbs):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Sample", content="hello world")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])
        assert "error" not in bundle

        _switch_db(db_b)
        _set_instance("team-b")
        materials_before = _count_rows("materials")
        provenance_before = _count_rows("import_provenance")

        result = import_bundle(bundle["path"])
        assert "error" not in result

        assert _count_rows("materials") == materials_before
        assert _count_rows("import_provenance") == provenance_before


class TestEntityClassification:
    def test_new_material_is_classified_as_new(self, dbs):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Sample", content="hello world")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(bundle["path"], skip_duplicate_check=True)
        assert "error" not in result
        assert result["format_version_ok"] is True
        assert result["bundle_id"] == bundle["bundle_id"]
        assert result["source_instance"] == "team-a"
        assert result["summary"]["material"]["new"] == 1

    def test_self_origin_entity_is_not_counted_as_new(self, dbs):
        """importする側自身が生み出したエンティティ(instance_idが自分と一致)は
        provenance行がなくても'new'ではなく'self_origin'に分類される。"""
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Roundtrip", content="came back home")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        # db_bをteam-a自身として扱う(往復シナリオの簡易再現)
        _switch_db(db_b)
        _set_instance("team-a")
        result = import_bundle(bundle["path"], skip_duplicate_check=True)
        assert "error" not in result
        assert result["summary"]["material"].get("new", 0) == 0
        assert result["summary"]["material"]["self_origin"] == 1


class TestProvenanceReimport:
    def _seed_provenance(self, entity_type, entity_id, origin_instance, origin_id, content_hash, bundle_id="prior-bundle"):
        conn = get_connection(load_vec=False)
        try:
            conn.execute(
                "INSERT INTO import_provenance "
                "(entity_type, entity_id, origin_instance, origin_id, content_hash, bundle_id) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (entity_type, entity_id, origin_instance, origin_id, content_hash, bundle_id),
            )
            conn.commit()
        finally:
            conn.close()

    def test_matching_hash_is_unchanged(self, dbs):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Stable", content="unchanged content")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        import yaml

        with open(os.path.join(bundle["path"], "manifest.yaml"), encoding="utf-8") as f:
            manifest = yaml.safe_load(f)
        content_hash = manifest["entities"][0]["content_hash"]

        _switch_db(db_b)
        _set_instance("team-b")
        local_m = _material(title="Local copy", content="local")
        self._seed_provenance("material", local_m, "team-a", m1, content_hash)

        result = import_bundle(bundle["path"], skip_duplicate_check=True)
        assert "error" not in result
        assert result["summary"]["material"]["unchanged"] == 1
        assert result["summary"]["material"].get("new", 0) == 0

    def test_material_hash_mismatch_is_updatable(self, dbs):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Changed", content="new content")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        local_m = _material(title="Local copy", content="local")
        self._seed_provenance("material", local_m, "team-a", m1, "stale-hash-does-not-match")

        result = import_bundle(bundle["path"], skip_duplicate_check=True)
        assert "error" not in result
        assert result["summary"]["material"]["updatable"] == 1
        assert result["summary"]["material"].get("unchanged", 0) == 0

    def test_decision_hash_mismatch_is_upstream_changed_skip_with_warning(self, dbs):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        t1 = _topic("Topic")
        d1 = _decision(t1, decision="Original decision", reason="Original reason")
        bundle = export_bundle(items=[{"type": "decision", "ids": [d1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        t_local = _topic("Local Topic")
        local_d = _decision(t_local, decision="Local decision", reason="Local reason")
        self._seed_provenance("decision", local_d, "team-a", d1, "stale-hash-does-not-match")

        result = import_bundle(bundle["path"], skip_duplicate_check=True)
        assert "error" not in result
        assert result["summary"]["decision"]["upstream_changed_skip"] == 1
        assert len(result["upstream_changed"]) == 1
        warning = result["upstream_changed"][0]
        assert warning["type"] == "decision"
        assert warning["local_entity_id"] == local_d


class TestDanglingRefs:
    def test_reference_outside_bundle_and_provenance_is_dangling(self, dbs):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Has Reference")
        m2 = _material(title="Outside Selection")
        rel = add_relation("material", m1, [{"type": "material", "ids": [m2]}], "related")
        assert "error" not in rel
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(bundle["path"], skip_duplicate_check=True)
        assert "error" not in result
        assert result["dangling_refs"]["count"] >= 1
        assert any(f"team-a:M{m2}" == k for k in result["dangling_refs"]["sample"])

    def test_reference_resolvable_via_provenance_is_not_dangling(self, dbs):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Has Reference")
        m2 = _material(title="Already Imported Elsewhere")
        rel = add_relation("material", m1, [{"type": "material", "ids": [m2]}], "related")
        assert "error" not in rel
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        local_m2 = _material(title="Local copy of m2")
        conn = get_connection(load_vec=False)
        try:
            conn.execute(
                "INSERT INTO import_provenance "
                "(entity_type, entity_id, origin_instance, origin_id, content_hash, bundle_id) "
                "VALUES ('material', ?, 'team-a', ?, 'whatever-hash', 'prior-bundle')",
                (local_m2, m2),
            )
            conn.commit()
        finally:
            conn.close()

        result = import_bundle(bundle["path"], skip_duplicate_check=True)
        assert "error" not in result
        assert f"team-a:M{m2}" not in result["dangling_refs"]["sample"]

    def test_belongs_to_auto_included_topic_is_resolved_within_bundle(self, dbs):
        """親topicは自動同梱されるため、decisionのbelongs_to参照はdangling判定されない。"""
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        t1 = _topic("Parent")
        d1 = _decision(t1)
        bundle = export_bundle(items=[{"type": "decision", "ids": [d1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(bundle["path"], skip_duplicate_check=True)
        assert "error" not in result
        assert result["dangling_refs"]["count"] == 0


class TestTagReport:
    def test_unknown_tag_is_classified_as_create_with_notes(self, dbs):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(tags=["domain:brand-new-tag"])
        update_tag("domain:brand-new-tag", notes="How to use this tag")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(bundle["path"], skip_duplicate_check=True)
        assert "error" not in result
        creates = {c["tag"]: c for c in result["tag_report"]["create"]}
        assert "domain:brand-new-tag" in creates
        entry = creates["domain:brand-new-tag"]
        assert entry["notes"] == "How to use this tag"
        assert entry["review_required"] is True  # domain namespace
        assert entry["incoming"]["count"] == 1

    def test_existing_tag_is_classified_as_merge_with_notes_diff(self, dbs):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(tags=["domain:shared-tag"])
        update_tag("domain:shared-tag", notes="incoming line one\nincoming line two")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        _material(title="Local User", tags=["domain:shared-tag"])
        update_tag("domain:shared-tag", notes="incoming line one")

        result = import_bundle(bundle["path"], skip_duplicate_check=True)
        assert "error" not in result
        merges = {m["tag"]: m for m in result["tag_report"]["merge"]}
        assert "domain:shared-tag" in merges
        entry = merges["domain:shared-tag"]
        assert entry["notes_diff"] == "incoming line two"
        assert "Local User" in entry["local"]["sample_titles"]

    def test_retracted_local_entity_is_excluded_from_tag_usage_sample(self, dbs):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(tags=["shared-retract-tag"])
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        _material(title="Live Local User", tags=["shared-retract-tag"])
        retracted_id = _material(title="Retracted Local User", tags=["shared-retract-tag"])
        retract("material", [retracted_id])

        result = import_bundle(bundle["path"], skip_duplicate_check=True)
        assert "error" not in result
        merges = {m["tag"]: m for m in result["tag_report"]["merge"]}
        entry = merges["shared-retract-tag"]
        assert entry["local"]["count"] == 1
        assert entry["local"]["sample_titles"] == ["Live Local User"]

    def test_archived_local_tag_is_classified_as_archived_hit(self, dbs):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(tags=["retiring-tag"])
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        _material(tags=["retiring-tag"])
        update_tag("retiring-tag", archived=True, archived_reason="superseded by new-tag")

        result = import_bundle(bundle["path"], skip_duplicate_check=True)
        assert "error" not in result
        archived = {a["tag"]: a for a in result["tag_report"]["archived_hit"]}
        assert "retiring-tag" in archived
        assert archived["retiring-tag"]["archived_reason"] == "superseded by new-tag"

    def test_alias_local_tag_is_classified_as_alias_hit_with_resolved_target(self, dbs):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(tags=["old-name"])
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        _material(title="Local Old Name User", tags=["old-name"])
        _material(title="Local New Name User", tags=["new-name"])
        update_tag("old-name", canonical="new-name")

        result = import_bundle(bundle["path"], skip_duplicate_check=True)
        assert "error" not in result
        aliases = {a["tag"]: a for a in result["tag_report"]["alias_hit"]}
        assert "old-name" in aliases
        entry = aliases["old-name"]
        assert entry["resolved_to"] == "new-name"
        # local usage は解決先canonicalタグ(new-name)に対して集計される。
        # エイリアス化によりold-name由来のjunction行もnew-name側のtag_idへ
        # 付け替わっているため、両方のtitleが含まれる。
        assert entry["local"]["count"] == 2
        assert set(entry["local"]["sample_titles"]) == {"Local Old Name User", "Local New Name User"}

    def test_plain_tag_without_notes_is_not_review_required(self, dbs):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(tags=["plain-tag"])
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(bundle["path"], skip_duplicate_check=True)
        assert "error" not in result
        creates = {c["tag"]: c for c in result["tag_report"]["create"]}
        assert creates["plain-tag"]["review_required"] is False


class TestDuplicatesSuspected:
    def test_similar_local_material_is_flagged(self, dbs, mock_embedding_server):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Duplicate Candidate", content="This exact content already exists locally")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        local_m = _material(
            title="Duplicate Candidate", content="This exact content already exists locally"
        )
        # backfill_embeddings相当: ローカル既存materialのembeddingを生成しておく
        from src.services.embedding_service import (
            build_embedding_text,
            generate_and_store_embedding,
        )

        generate_and_store_embedding("material", local_m, build_embedding_text("Duplicate Candidate", "This exact content already exists locally"))

        result = import_bundle(bundle["path"])
        assert "error" not in result
        assert result["degraded"] is False
        assert len(result["duplicates_suspected"]) == 1
        dup = result["duplicates_suspected"][0]
        assert dup["title"] == "Duplicate Candidate"
        assert any(s["id_raw"] == local_m and s["type"] == "material" for s in dup["similar"])

    def test_degraded_when_embedding_server_unavailable(self, dbs, mock_embedding_unavailable):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Whatever", content="content")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(bundle["path"])
        assert "error" not in result
        assert result["degraded"] is True
        assert result["duplicates_suspected"] == []

    def test_skip_duplicate_check_bypasses_search_entirely(self, dbs, mock_embedding_unavailable):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Whatever", content="content")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(bundle["path"], skip_duplicate_check=True)
        assert "error" not in result
        # embeddingが利用不可でも呼び出し自体をスキップするのでdegradedは立たない
        assert result["degraded"] is False

    def test_duplicate_check_sends_single_batched_encode_call(self, dbs, monkeypatch):
        """新規importエンティティが複数件あっても、クエリembeddingはHTTPリクエスト1回にまとめる。"""
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Alpha", content="alpha content")
        m2 = _material(title="Beta", content="beta content")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1, m2]}])

        _switch_db(db_b)
        _set_instance("team-b")

        import src.services.embedding_service as emb

        call_count = {"n": 0}

        def spy_encode_batch(texts, prefix):
            call_count["n"] += 1
            embeddings = []
            for text in texts:
                np.random.seed(hash(text) % (2**32))
                embeddings.append(np.random.rand(EMBEDDING_DIM).astype(np.float32).tolist())
            return embeddings

        monkeypatch.setattr(emb, "_encode_batch", spy_encode_batch)
        monkeypatch.setattr(emb, "_server_initialized", True)
        monkeypatch.setattr(emb, "_backfill_done", True)

        result = import_bundle(bundle["path"])
        assert "error" not in result
        assert result["degraded"] is False
        assert call_count["n"] == 1


def _fetch_row(table: str, entity_id: int) -> dict:
    conn = get_connection(load_vec=False)
    try:
        row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (entity_id,)).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def _fetch_provenance(entity_type: str, entity_id: int) -> dict:
    conn = get_connection(load_vec=False)
    try:
        row = conn.execute(
            "SELECT * FROM import_provenance WHERE entity_type = ? AND entity_id = ?",
            (entity_type, entity_id),
        ).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


class TestApplyEntityCreation:
    def test_apply_creates_material_with_import_time_created_at_and_provenance(self, dbs, mock_embedding_server):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Origin Material", content="hello from team-a")
        # created_at差分をwall-clockの秒精度に依存させないため、originのcreated_atを
        # 明確に過去の固定値へ書き換えてからexportする
        origin_created_at = "2020-01-01 00:00:00"
        conn = get_connection(load_vec=False)
        try:
            conn.execute("UPDATE materials SET created_at = ? WHERE id = ?", (origin_created_at, m1))
            conn.commit()
        finally:
            conn.close()
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(bundle["path"], mode="apply")
        assert "error" not in result
        assert result["created"]["material"] == 1
        assert result["updated"] == {}

        local_row = None
        conn = get_connection(load_vec=False)
        try:
            local_row = conn.execute(
                "SELECT id, title, content, created_at FROM materials WHERE title = ?", ("Origin Material",)
            ).fetchone()
        finally:
            conn.close()
        assert local_row is not None
        assert local_row["content"] == "hello from team-a"
        # import時刻を採用するため、origin側のcreated_atとは一致しない
        assert local_row["created_at"] != origin_created_at

        prov = _fetch_provenance("material", local_row["id"])
        assert prov["origin_instance"] == "team-a"
        assert prov["origin_id"] == m1
        assert prov["origin_created_at"] == origin_created_at
        assert prov["bundle_id"] == bundle["bundle_id"]

    def test_apply_creates_decision_with_auto_included_parent_topic_belongs_to(self, dbs, mock_embedding_server):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        t1 = _topic("Parent Topic")
        d1 = _decision(t1, decision="We decided X", reason="Because Y")
        bundle = export_bundle(items=[{"type": "decision", "ids": [d1]}])
        assert bundle["counts"].get("topic") == 1

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(bundle["path"], mode="apply")
        assert "error" not in result
        assert result["created"]["decision"] == 1
        assert result["created"]["topic"] == 1
        # このシナリオで張られるエッジはdecision→topicのbelongs_to 1本のみ
        assert result["created_edges"] == 1

        conn = get_connection(load_vec=False)
        try:
            topic_row = conn.execute(
                "SELECT id FROM discussion_topics WHERE title = ?", ("Parent Topic",)
            ).fetchone()
            decision_row = conn.execute(
                "SELECT id FROM decisions WHERE decision = ?", ("We decided X",)
            ).fetchone()
            edge = conn.execute(
                "SELECT 1 FROM relations WHERE source_type = 'decision' AND source_id = ? "
                "AND target_type = 'topic' AND target_id = ? AND relation_type = 'belongs_to'",
                (decision_row["id"], topic_row["id"]),
            ).fetchone()
        finally:
            conn.close()
        assert edge is not None

    def test_apply_preserves_activity_status_from_bundle_on_create(self, dbs, mock_embedding_server):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        a1 = _activity(title="In Flight")
        upd = update_activity(a1, status="in_progress")
        assert "error" not in upd
        bundle = export_bundle(items=[{"type": "activity", "ids": [a1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(bundle["path"], mode="apply")
        assert "error" not in result
        assert result["created"]["activity"] == 1

        conn = get_connection(load_vec=False)
        try:
            row = conn.execute(
                "SELECT status FROM activities WHERE title = ?", ("In Flight",)
            ).fetchone()
        finally:
            conn.close()
        # fableの推奨(未完了はshelvedに落とす)は不採用、export時点のstatusをそのまま使う
        assert row["status"] == "in_progress"


class TestApplyReferenceResolution:
    def test_apply_replaces_unresolved_body_citation_with_title(self, dbs, mock_embedding_server):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m2 = _material(title="Outside The Bundle", content="not selected")
        m1 = _material(
            title="Has Reference", content="See details in {{cite:M#" + str(m2) + "}} above."
        )
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(bundle["path"], mode="apply")
        assert "error" not in result
        assert result["unresolved_body_refs"] == 1

        conn = get_connection(load_vec=False)
        try:
            row = conn.execute(
                "SELECT content FROM materials WHERE title = ?", ("Has Reference",)
            ).fetchone()
        finally:
            conn.close()
        assert "「Outside The Bundle」(未取り込みの外部記録)" in row["content"]
        assert "{{cite:" not in row["content"]

    def test_apply_rewrites_in_bundle_body_citation_to_parseable_local_cite(self, dbs, mock_embedding_server):
        """バンドル内を指す本文citationは`{{cite:X#NNN}}`形式で書き戻し、引用として張られる。"""
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m2 = _material(title="Cited Target", content="target body")
        m1 = _material(title="Citer", content="see {{cite:M#" + str(m2) + "}} here")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1, m2]}])

        _switch_db(db_b)
        _set_instance("team-b")
        _material(title="Local Filler One")
        _material(title="Local Filler Two")
        result = import_bundle(bundle["path"], mode="apply")
        assert "error" not in result
        assert result["unresolved_body_refs"] == 0

        conn = get_connection(load_vec=False)
        try:
            citer = conn.execute("SELECT id, content FROM materials WHERE title = 'Citer'").fetchone()
            target = conn.execute("SELECT id FROM materials WHERE title = 'Cited Target'").fetchone()
            cites = conn.execute(
                "SELECT target_type, target_id FROM citations WHERE owner_type = 'material' AND owner_id = ?",
                (citer["id"],),
            ).fetchall()
        finally:
            conn.close()
        assert citer["content"] == "see {{cite:M#" + str(target["id"]) + "}} here"
        assert [tuple(r) for r in cites] == [("material", target["id"])]

    def test_apply_resolves_cite_in_untitled_decision_title_to_imported_record(
        self, dbs, mock_embedding_server
    ):
        """titleの無いdecisionは、本文先頭から導くtitleに含まれる参照もimport先のidで解決される。

        export元のローカルidのまま題に残ると、import先では無関係な別のdecisionを指してしまう。
        """
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        t = _topic()
        for i in range(3):
            _decision(t, decision=f"filler {i}")
        d_old = _decision(t, decision="old rule")
        d_new = _decision(t, decision="{{cite:D#" + str(d_old) + "}} を置き換える")
        bundle = export_bundle(items=[{"type": "decision", "ids": [d_old, d_new]}])

        _switch_db(db_b)
        _set_instance("team-b")
        tb = _topic("Local Topic")
        for i in range(5):
            _decision(tb, decision=f"unrelated local {i}")
        result = import_bundle(bundle["path"], mode="apply")
        assert "error" not in result

        conn = get_connection(load_vec=False)
        try:
            old_row = conn.execute("SELECT id FROM decisions WHERE decision = 'old rule'").fetchone()
            new_row = conn.execute(
                "SELECT title, decision, COALESCE(NULLIF(TRIM(title), ''), substr(decision, 1, 80)) AS shown "
                "FROM decisions WHERE decision LIKE '%を置き換える'"
            ).fetchone()
        finally:
            conn.close()
        expected = "{{cite:D#" + str(old_row["id"]) + "}} を置き換える"
        assert new_row["decision"] == expected
        assert new_row["shown"] == expected

    def test_apply_rewrites_cite_in_explicit_log_title(self, dbs, mock_embedding_server):
        """logに明示されたtitle中の参照も、本文と同じくimport先で解決し直す。"""
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        t = _topic()
        prev = add_log(topic_id=t, title="first", content="first body", tags=DEFAULT_TAGS)["log_id"]
        nxt = add_log(topic_id=t, title="L#" + str(prev) + " の続き", content="second body", tags=DEFAULT_TAGS)[
            "log_id"
        ]
        bundle = export_bundle(items=[{"type": "log", "ids": [prev, nxt]}])

        _switch_db(db_b)
        _set_instance("team-b")
        tb = _topic("Local Topic")
        for i in range(4):
            _log(tb, content=f"local {i}")
        result = import_bundle(bundle["path"], mode="apply")
        assert "error" not in result

        conn = get_connection(load_vec=False)
        try:
            first = conn.execute("SELECT id FROM discussion_logs WHERE content = 'first body'").fetchone()
            second = conn.execute("SELECT title FROM discussion_logs WHERE content = 'second body'").fetchone()
        finally:
            conn.close()
        assert second["title"] == "{{cite:L#" + str(first["id"]) + "}} の続き"

    def test_apply_resolves_related_reference_within_same_bundle(self, dbs, mock_embedding_server):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Has Reference", content="hello")
        m2 = _material(title="Referenced Together", content="world")
        rel = add_relation("material", m1, [{"type": "material", "ids": [m2]}], "related")
        assert "error" not in rel
        bundle = export_bundle(items=[{"type": "material", "ids": [m1, m2]}])

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(bundle["path"], mode="apply")
        assert "error" not in result
        assert result["dropped_edges"] == 0
        # m1↔m2双方のfrontmatterにrelatedが載るため2回addRelationが走るが、
        # 正規化された同一ペアへのINSERT OR IGNOREで実際に追加されるのは1本のみ
        assert result["created_edges"] == 1

        conn = get_connection(load_vec=False)
        try:
            row1 = conn.execute("SELECT id FROM materials WHERE title = ?", ("Has Reference",)).fetchone()
            row2 = conn.execute("SELECT id FROM materials WHERE title = ?", ("Referenced Together",)).fetchone()
            edge = conn.execute(
                "SELECT 1 FROM relations_view WHERE source_type = 'material' AND source_id = ? "
                "AND target_type = 'material' AND target_id = ? AND relation_type = 'related'",
                (row1["id"], row2["id"]),
            ).fetchone()
        finally:
            conn.close()
        assert edge is not None


class TestApplyTags:
    def test_apply_creates_new_tag_with_full_notes(self, dbs, mock_embedding_server):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(tags=["domain:brand-new-tag"])
        update_tag("domain:brand-new-tag", notes="How to use this tag")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(bundle["path"], mode="apply")
        assert "error" not in result

        conn = get_connection(load_vec=False)
        try:
            row = conn.execute(
                "SELECT notes, notes_updated_at FROM tags "
                "WHERE namespace = 'domain' AND name = 'brand-new-tag'"
            ).fetchone()
        finally:
            conn.close()
        assert row is not None
        assert row["notes"] == "How to use this tag"
        assert row["notes_updated_at"] is not None

    def test_apply_merges_notes_diff_into_existing_tag(self, dbs, mock_embedding_server):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(tags=["domain:shared-tag"])
        update_tag("domain:shared-tag", notes="incoming line one\nincoming line two")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        _material(title="Local User", tags=["domain:shared-tag"])
        update_tag("domain:shared-tag", notes="incoming line one")
        conn = get_connection(load_vec=False)
        try:
            conn.execute("UPDATE tags SET notes_updated_at = NULL WHERE name = 'shared-tag'")
            conn.commit()
        finally:
            conn.close()

        with own_rule_writes.collect() as own_writes:
            result = import_bundle(bundle["path"], mode="apply")
        assert "error" not in result

        conn = get_connection(load_vec=False)
        try:
            row = conn.execute(
                "SELECT notes, notes_updated_at FROM tags "
                "WHERE namespace = 'domain' AND name = 'shared-tag'"
            ).fetchone()
        finally:
            conn.close()
        assert row["notes"] == "incoming line one\n\nincoming line two"
        assert row["notes_updated_at"] is not None
        # 取り込んだ窓に自分の行を送り返さないための控え
        assert own_writes == [own_rule_writes.RuleWrite(
            "tag_notes", "domain:shared-tag", "incoming line one", "incoming line one\n\nincoming line two")]

    def test_apply_tag_renames_resolution_redirects_to_local_tag(self, dbs, mock_embedding_server):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(tags=["domain:api"])
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(
            bundle["path"],
            mode="apply",
            resolutions={"tag_renames": {"domain:api": "domain:teama-api"}},
        )
        assert "error" not in result

        conn = get_connection(load_vec=False)
        try:
            renamed = conn.execute(
                "SELECT id FROM tags WHERE namespace = 'domain' AND name = 'teama-api'"
            ).fetchone()
            original = conn.execute(
                "SELECT id FROM tags WHERE namespace = 'domain' AND name = 'api'"
            ).fetchone()
            material_row = conn.execute("SELECT id FROM materials WHERE title = 'Material'").fetchone()
            linked = conn.execute(
                "SELECT 1 FROM material_tags WHERE material_id = ? AND tag_id = ?",
                (material_row["id"], renamed["id"] if renamed else -1),
            ).fetchone()
        finally:
            conn.close()
        assert renamed is not None
        assert original is None
        assert linked is not None


    def test_apply_skips_notes_merge_over_ceiling_and_imports_the_rest(self, dbs, mock_embedding_server):
        """notesの追記で上限(4000字)を超えるタグは追記せず警告に上げ、取り込み全体は進める。

        dry_runも同じタグを警告で予告する。
        """
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Incoming", tags=["domain:shared-tag"])
        update_tag("domain:shared-tag", notes="\n".join(f"incoming line {i}" for i in range(150)))
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        _material(title="Local User", tags=["domain:shared-tag"])
        local_notes = "\n".join(f"local line {i}" for i in range(180))
        update_tag("domain:shared-tag", notes=local_notes)

        dry = import_bundle(bundle["path"], mode="dry_run", skip_duplicate_check=True)
        assert "error" not in dry
        assert [(w["kind"], w["tag"]) for w in dry["warnings"]] == [("tag_notes_over_ceiling", "domain:shared-tag")]

        result = import_bundle(bundle["path"], mode="apply")
        assert "error" not in result
        assert result["created"] == {"material": 1}
        assert [(w["kind"], w["tag"]) for w in result["warnings"]] == [
            ("tag_notes_over_ceiling", "domain:shared-tag")
        ]

        conn = get_connection(load_vec=False)
        try:
            row = conn.execute(
                "SELECT notes FROM tags WHERE namespace = 'domain' AND name = 'shared-tag'"
            ).fetchone()
        finally:
            conn.close()
        assert row["notes"] == local_notes

    def test_apply_rejects_invalid_tag_rename_target_before_writing(self, dbs, mock_embedding_server):
        """tag_renamesの行き先は通常の書き込みと同じ検証にかけ、不正ならVALIDATION_ERRORで何も書かない。"""
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(tags=["domain:api"])
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        before_materials = _count_rows("materials")
        before_tags = _count_rows("tags")
        result = import_bundle(
            bundle["path"], mode="apply", resolutions={"tag_renames": {"domain:api": "nosuchns:"}}
        )
        assert result["error"]["code"] == "VALIDATION_ERROR"
        assert "nosuchns:" in result["error"]["message"]
        assert _count_rows("materials") == before_materials
        assert _count_rows("tags") == before_tags

    def test_invalid_bundle_tag_is_reported_in_dry_run_and_rejected_in_apply(
        self, dbs, mock_embedding_server
    ):
        """バンドル側の不正なタグはdry_runで警告し、改名されないままのapplyは拒否する。"""
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(tags=["domain:api"])
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])
        # 送り手の版が新しい等で、こちらに無い名前空間のタグが来た状況を作る
        md_path = os.path.join(bundle["path"], "materials")
        md_file = os.path.join(md_path, os.listdir(md_path)[0])
        with open(md_file, encoding="utf-8") as f:
            text = f.read()
        with open(md_file, "w", encoding="utf-8") as f:
            f.write(text.replace("- domain:api", "- futurens:api"))

        _switch_db(db_b)
        _set_instance("team-b")
        dry = import_bundle(bundle["path"], mode="dry_run", skip_duplicate_check=True)
        assert "error" not in dry
        assert [(w["kind"], w["tag"]) for w in dry["warnings"]] == [("invalid_tag", "futurens:api")]
        assert all(e["tag"] != "futurens:api" for entries in dry["tag_report"].values() for e in entries)

        rejected = import_bundle(bundle["path"], mode="apply")
        assert rejected["error"]["code"] == "VALIDATION_ERROR"
        assert _count_rows("materials") == 0

        renamed = import_bundle(
            bundle["path"], mode="apply", resolutions={"tag_renames": {"futurens:api": "domain:api"}}
        )
        assert "error" not in renamed
        assert renamed["created"] == {"material": 1}


class TestApplySearchIndexing:
    def test_apply_created_material_is_findable_via_fts_search(self, dbs, mock_embedding_server):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Zzyzx Searchable Marker", content="unique searchable content")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(bundle["path"], mode="apply")
        assert "error" not in result

        search_result = search(keyword="Zzyzx", entity_type="material")
        assert "error" not in search_result
        titles = [r["title"] for r in search_result["results"]]
        assert "Zzyzx Searchable Marker" in titles

    def test_apply_created_material_has_vec_index_row(self, dbs, mock_embedding_server):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Vector Indexed Material", content="content for embedding")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(bundle["path"], mode="apply")
        assert "error" not in result

        conn = get_connection()
        try:
            local_id = conn.execute(
                "SELECT id FROM materials WHERE title = ?", ("Vector Indexed Material",)
            ).fetchone()["id"]
            search_index_id = conn.execute(
                "SELECT id FROM search_index WHERE source_type = 'material' AND source_id = ?",
                (local_id,),
            ).fetchone()["id"]
            vec_row = conn.execute(
                "SELECT 1 FROM vec_index WHERE rowid = ?", (search_index_id,)
            ).fetchone()
        finally:
            conn.close()
        assert vec_row is not None


class TestApplyReimport:
    def test_apply_second_run_with_unchanged_hash_is_all_skipped(self, dbs, mock_embedding_server):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Stable Content", content="does not change")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        first = import_bundle(bundle["path"], mode="apply")
        assert "error" not in first
        assert first["created"]["material"] == 1

        materials_after_first = _count_rows("materials")
        second = import_bundle(bundle["path"], mode="apply")
        assert "error" not in second
        assert second["created"] == {}
        assert second["skipped"]["material"] == 1
        assert second["skip_reasons"].get("unchanged") == 1
        assert _count_rows("materials") == materials_after_first

    @pytest.mark.parametrize(
        "resolutions_for",
        [
            lambda key: {"on_upstream_change": {"decision": "overwrite"}},
            lambda key: {"entity_overrides": {key: {"action": "import"}}},
        ],
        ids=["on_upstream_change_overwrite", "entity_override_import"],
    )
    def test_apply_never_overwrites_decision_body(self, dbs, mock_embedding_server, resolutions_for):
        """決定は本文を書き換えない。上流で変わったものに上書きを求めても更新せず、警告を返す。"""
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        t1 = _topic("Topic")
        d1 = _decision(t1, decision="Original decision", reason="Original reason")
        bundle = export_bundle(items=[{"type": "decision", "ids": [d1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        t_local = _topic("Local Topic")
        local_d = _decision(t_local, decision="Local decision", reason="Local reason")
        conn = get_connection(load_vec=False)
        try:
            conn.execute(
                "INSERT INTO import_provenance "
                "(entity_type, entity_id, origin_instance, origin_id, content_hash, bundle_id) "
                "VALUES ('decision', ?, 'team-a', ?, 'stale-hash-does-not-match', 'prior-bundle')",
                (local_d, d1),
            )
            conn.commit()
        finally:
            conn.close()

        key = f"team-a:D{d1}"
        result = import_bundle(bundle["path"], mode="apply", resolutions=resolutions_for(key))
        assert "error" not in result
        assert result["updated"] == {}
        assert result["skip_reasons"].get("upstream_changed_skip") == 1
        refused = [w for w in result["warnings"] if w["kind"] == "append_only_not_overwritten"]
        assert [(w["key"], w["type"], w["local_entity_id"]) for w in refused] == [(key, "decision", local_d)]

        row = _fetch_row("decisions", local_d)
        assert row["decision"] == "Local decision"
        assert row["reason"] == "Local reason"

    def test_apply_never_overwrites_log_body(self, dbs, mock_embedding_server):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        t1 = _topic("Topic")
        l1 = _log(t1, content="Original log")
        bundle = export_bundle(items=[{"type": "log", "ids": [l1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        t_local = _topic("Local Topic")
        local_l = _log(t_local, content="Local log")
        conn = get_connection(load_vec=False)
        try:
            conn.execute(
                "INSERT INTO import_provenance "
                "(entity_type, entity_id, origin_instance, origin_id, content_hash, bundle_id) "
                "VALUES ('log', ?, 'team-a', ?, 'stale-hash-does-not-match', 'prior-bundle')",
                (local_l, l1),
            )
            conn.commit()
        finally:
            conn.close()

        result = import_bundle(
            bundle["path"], mode="apply", resolutions={"on_upstream_change": {"log": "overwrite"}}
        )
        assert "error" not in result
        assert result["updated"] == {}
        assert [w["kind"] for w in result["warnings"]] == ["append_only_not_overwritten"]
        assert _fetch_row("discussion_logs", local_l)["content"] == "Local log"

    def test_apply_skips_update_of_locally_retracted_material(self, dbs, mock_embedding_server):
        """ローカルで取り下げた資材は、上流で中身が変わっていても更新しない。
        取り下げ済みの行は検索索引から外れているので、更新すると全文索引に
        孤立行ができ、後から作った別の記録が取り下げた資材の語で当たっていた。"""
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Upstream Material", content="xkqmarker upstream body")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        local_m = _material(title="Local Material", content="local body")
        conn = get_connection(load_vec=False)
        try:
            conn.execute(
                "INSERT INTO import_provenance "
                "(entity_type, entity_id, origin_instance, origin_id, content_hash, bundle_id) "
                "VALUES ('material', ?, 'team-a', ?, 'stale-hash-does-not-match', 'prior-bundle')",
                (local_m, m1),
            )
            conn.commit()
        finally:
            conn.close()
        retract("material", [local_m])

        result = import_bundle(bundle["path"], mode="apply")
        assert "error" not in result
        assert result["updated"] == {}
        assert result["skip_reasons"] == {"locally_retracted": 1}

        row = _fetch_row("materials", local_m)
        assert row["title"] == "Local Material"
        assert row["content"] == "local body"

        _material(title="Later Material", content="later body")
        conn = get_connection(load_vec=False)
        try:
            orphan_fts_rowids = conn.execute(
                "SELECT search_index_fts.rowid FROM search_index_fts "
                "LEFT JOIN search_index ON search_index.id = search_index_fts.rowid "
                "WHERE search_index.id IS NULL"
            ).fetchall()
            hits = conn.execute(
                "SELECT rowid FROM search_index_fts WHERE search_index_fts MATCH 'xkqmarker'"
            ).fetchall()
        finally:
            conn.close()
        assert orphan_fts_rowids == []
        assert hits == []

    def test_apply_on_upstream_change_overwrite_bumps_activity_updated_at(self, dbs, mock_embedding_server):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        a1 = _activity(title="Origin Activity")
        bundle = export_bundle(items=[{"type": "activity", "ids": [a1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        local_a = _activity(title="Local Activity")
        stale_updated_at = "2020-01-01 00:00:00"
        conn = get_connection(load_vec=False)
        try:
            conn.execute("UPDATE activities SET updated_at = ? WHERE id = ?", (stale_updated_at, local_a))
            conn.execute(
                "INSERT INTO import_provenance "
                "(entity_type, entity_id, origin_instance, origin_id, content_hash, bundle_id) "
                "VALUES ('activity', ?, 'team-a', ?, 'stale-hash-does-not-match', 'prior-bundle')",
                (local_a, a1),
            )
            conn.commit()
        finally:
            conn.close()

        result = import_bundle(
            bundle["path"],
            mode="apply",
            resolutions={"on_upstream_change": {"activity": "overwrite"}},
        )
        assert "error" not in result
        assert result["updated"]["activity"] == 1

        row = _fetch_row("activities", local_a)
        assert row["title"] == "Origin Activity"
        # 既存のupdate_activityサービスと同じ作法(updated_atを常にCURRENT_TIMESTAMPへ
        # 更新する)にapply経由の更新も揃える
        assert row["updated_at"] != stale_updated_at


class TestApplyEntityOverrides:
    def test_apply_entity_override_skip_excludes_entity(self, dbs, mock_embedding_server):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Skip Me", content="should not be imported")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        key = f"team-a:M{m1}"
        result = import_bundle(
            bundle["path"],
            mode="apply",
            resolutions={"entity_overrides": {key: "skip"}},
        )
        assert "error" not in result
        assert result["created"] == {}
        assert result["skipped"]["material"] == 1
        assert result["skip_reasons"].get("explicit_override") == 1

        conn = get_connection(load_vec=False)
        try:
            row = conn.execute("SELECT id FROM materials WHERE title = ?", ("Skip Me",)).fetchone()
        finally:
            conn.close()
        assert row is None

    def test_apply_warns_when_decision_gets_no_topic(self, dbs, mock_embedding_server):
        """親topicを取り込まないと所属を張れない。決定は作るが、所属が無いことを警告する"""
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        t1 = _topic("Parent Topic")
        d1 = _decision(t1, decision="Orphan decision", reason="Reason")
        bundle = export_bundle(items=[{"type": "decision", "ids": [d1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(
            bundle["path"],
            mode="apply",
            resolutions={"entity_overrides": {f"team-a:T{t1}": "skip"}},
        )
        assert "error" not in result
        assert result["created"].get("decision") == 1
        assert result["dropped_edges"] == 1
        no_topic = [w for w in result["warnings"] if w["kind"] == "no_topic_membership"]
        assert [(w["key"], w["type"]) for w in no_topic] == [(f"team-a:D{d1}", "decision")]

    def test_apply_drops_edge_to_missing_local_record(self, dbs, mock_embedding_server):
        """出自記録が指すローカルの相手が存在しなければ、関係を張らずにdropped_edgesに数える"""
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        t1 = _topic("Parent Topic")
        d1 = _decision(t1, decision="Decision with stale parent", reason="Reason")
        bundle = export_bundle(items=[{"type": "decision", "ids": [d1]}])

        _switch_db(db_b)
        _set_instance("team-b")
        conn = get_connection(load_vec=False)
        try:
            conn.execute(
                "INSERT INTO import_provenance "
                "(entity_type, entity_id, origin_instance, origin_id, content_hash, bundle_id) "
                "VALUES ('topic', 99999, 'team-a', ?, 'whatever-hash', 'prior-bundle')",
                (t1,),
            )
            conn.commit()
        finally:
            conn.close()

        result = import_bundle(
            bundle["path"],
            mode="apply",
            resolutions={"entity_overrides": {f"team-a:T{t1}": "skip"}},
        )
        assert "error" not in result
        assert result["created"].get("decision") == 1
        assert result["dropped_edges"] == 1
        assert any(w["kind"] == "no_topic_membership" for w in result["warnings"])
        conn = get_connection(load_vec=False)
        try:
            dangling = conn.execute(
                "SELECT COUNT(*) FROM relations WHERE target_type = 'topic' AND target_id = 99999"
            ).fetchone()[0]
        finally:
            conn.close()
        assert dangling == 0


class TestApplyRetractedNewEntity:
    def test_retracted_replacement_from_a_bundle_does_not_close_a_local_warning(self, dbs, mock_embedding_server):
        """取り下げ済みの決定がバンドルで入り、手元の決定を置き換える印を持っていても、置き換えは効いて
        いないので、手元の決定の警告を用済みにしない。"""
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        topic = _topic()
        base = _decision(topic, decision="Base decision")
        first = export_bundle(items=[{"type": "topic", "ids": [topic]}, {"type": "decision", "ids": [base]}])
        newer = _decision(topic, decision="Replacement withdrawn later")
        add_relation("decision", newer, [{"type": "decision", "ids": [base]}], "supersedes")
        retract("decision", [newer])
        second = export_bundle(items=[{"type": "decision", "ids": [base, newer]}])

        _switch_db(db_b)
        _set_instance("team-b")
        assert "error" not in import_bundle(first["path"], mode="apply", skip_duplicate_check=True)
        conn = get_connection(load_vec=False)
        try:
            local = conn.execute("SELECT id FROM decisions WHERE decision = 'Base decision'").fetchone()["id"]
            conn.execute("INSERT INTO warnings (decision_id, role, session_id) VALUES (?, 'writer', 'w')", (local,))
            conn.commit()
        finally:
            conn.close()

        result = import_bundle(second["path"], mode="apply", skip_duplicate_check=True)

        assert "error" not in result
        conn = get_connection(load_vec=False)
        try:
            assert conn.execute("SELECT COUNT(*) FROM decision_supersedes WHERE target_id = ?", (local,)).fetchone()[0] == 1
            assert conn.execute("SELECT obsolete_at FROM warnings").fetchone()["obsolete_at"] is None
        finally:
            conn.close()

    def test_apply_creates_retracted_material_without_orphan_fts_row(self, dbs, mock_embedding_server):
        """新規作成でretracted_atを持つエンティティをapplyしても、search_index_ftsに
        search_index側の対応行を持たない孤立行が残らないことを確認する
        (フェーズE本文UPDATE後にretract状態を適用する順序で防いでいる)。"""
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Retracted On Origin", content="will be retracted before export")
        retract("material", [m1])
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])
        assert bundle["counts"].get("material") == 1

        _switch_db(db_b)
        _set_instance("team-b")
        result = import_bundle(bundle["path"], mode="apply")
        assert "error" not in result
        assert result["created"]["material"] == 1

        conn = get_connection(load_vec=False)
        try:
            local_row = conn.execute(
                "SELECT id, retracted_at FROM materials WHERE title = ?", ("Retracted On Origin",)
            ).fetchone()
            assert local_row["retracted_at"] is not None

            search_index_row = conn.execute(
                "SELECT id FROM search_index WHERE source_type = 'material' AND source_id = ?",
                (local_row["id"],),
            ).fetchone()
            assert search_index_row is None

            orphan_fts_rowids = conn.execute(
                "SELECT search_index_fts.rowid FROM search_index_fts "
                "LEFT JOIN search_index ON search_index.id = search_index_fts.rowid "
                "WHERE search_index.id IS NULL"
            ).fetchall()
        finally:
            conn.close()
        assert orphan_fts_rowids == []


class TestBodyCitationBacktickParity:
    """バンドル本文のインラインバッククォート区間にある{{cite:...}}を、dry_runの
    dangling_refs集計とapplyの書き換え・unresolved_body_refs集計の両方で一致して
    除外することを保証する(コード例示として書かれた引用構文を実データの参照として
    誤検知しない)。"""

    def _inject_inline_backtick_cite(self, bundle_path: str, key: str) -> None:
        """バンドルmdファイルの本文へ、インラインバッククォートで囲んだ複合キー形式citeを
        直接注入する(他インスタンス由来バンドルが引用構文をコード例示した状態を模す)。"""
        import yaml

        with open(os.path.join(bundle_path, "manifest.yaml"), encoding="utf-8") as f:
            manifest = yaml.safe_load(f)
        entry = next(e for e in manifest["entities"] if e["key"] == key)
        md_path = os.path.join(bundle_path, entry["path"])
        with open(md_path, encoding="utf-8") as f:
            file_content = f.read()
        file_content = file_content.replace(
            "placeholder body", "syntax example: `{{cite:team-a:M999}}` end."
        )
        with open(md_path, "w", encoding="utf-8") as f:
            f.write(file_content)

    def test_inline_backtick_cite_excluded_from_dry_run_and_apply_alike(self, dbs, mock_embedding_server):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        m1 = _material(title="Has Code Example", content="placeholder body")
        bundle = export_bundle(items=[{"type": "material", "ids": [m1]}])
        self._inject_inline_backtick_cite(bundle["path"], f"team-a:M{m1}")

        _switch_db(db_b)
        _set_instance("team-b")

        dry = import_bundle(bundle["path"], skip_duplicate_check=True)
        assert "error" not in dry
        assert dry["dangling_refs"]["count"] == 0

        applied = import_bundle(bundle["path"], mode="apply")
        assert "error" not in applied
        assert applied["unresolved_body_refs"] == 0

        conn = get_connection(load_vec=False)
        try:
            row = conn.execute(
                "SELECT content FROM materials WHERE title = ?", ("Has Code Example",)
            ).fetchone()
        finally:
            conn.close()
        # コード例示なので書き換えられずそのまま残る
        assert "`{{cite:team-a:M999}}`" in row["content"]


class TestApplyAtomicity:
    """実装ロードマップの受け入れ基準(applyは全体1トランザクションで実行し、失敗時に
    部分書き込みを残さない)を保証する。"""

    def test_apply_rolls_back_all_writes_when_exception_occurs_mid_transaction(
        self, dbs, mock_embedding_server, monkeypatch
    ):
        db_a, db_b = dbs
        _switch_db(db_a)
        _set_instance("team-a")
        t1 = _topic("Topic One")
        t2 = _topic("Topic Two")
        bundle = export_bundle(items=[{"type": "topic", "ids": [t1, t2]}])
        assert bundle["counts"].get("topic") == 2

        _switch_db(db_b)
        _set_instance("team-b")

        before_topics = _count_rows("discussion_topics")
        before_provenance = _count_rows("import_provenance")
        before_tags = _count_rows("tags")

        real_create = import_bundle_service._create_entity_row_with_conn
        state = {"topic_creates": 0}

        def flaky_create(conn, etype, fm, fields, title_raw):
            # 実処理は必ず素通しし(1件目のtopicは実際にINSERTされる)、2件目のtopic
            # 作成完了の直後にのみ失敗を注入する(=途中まで書き込みが進んだ状態を作る)。
            local_id = real_create(conn, etype, fm, fields, title_raw)
            if etype == "topic":
                state["topic_creates"] += 1
                if state["topic_creates"] == 2:
                    raise sqlite3.OperationalError("simulated mid-apply failure")
            return local_id

        monkeypatch.setattr(import_bundle_service, "_create_entity_row_with_conn", flaky_create)

        result = import_bundle(bundle["path"], mode="apply")
        assert result["error"]["code"] == "DATABASE_ERROR"

        # 1件目のtopic作成・タグ解決・provenance登録まで進んでいたはずだが、
        # 2件目の失敗でトランザクション全体がロールバックされ、何も残らない。
        assert _count_rows("discussion_topics") == before_topics
        assert _count_rows("import_provenance") == before_provenance
        assert _count_rows("tags") == before_tags

        conn = get_connection(load_vec=False)
        try:
            leftover = conn.execute(
                "SELECT id FROM discussion_topics WHERE title IN ('Topic One', 'Topic Two')"
            ).fetchall()
        finally:
            conn.close()
        assert leftover == []
