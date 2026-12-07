"""skill_card_service（get_skill_cards・write_skill_card）の単体テスト。

ファイルの取り込み・退避は tmp_path の下に .claude/skills・.claude/rules を作って試す。
退避先（DBのあるディレクトリの下）は temp_db の一時ディレクトリに入る。
"""
from pathlib import Path

import pytest

from src.db import get_connection
from src.services import skill_card_service as svc


def _create(name="deploy-steps", **overrides) -> dict:
    fields = {
        "name": name,
        "action": "create",
        "title": "本番デプロイの手順",
        "summary": "Mac miniの本番へ出すとき",
        "body": "1. mainを取り込む\n2. プラグインを更新する",
        "kind": "workflow",
        "triggers": {"keywords": ["デプロイ"]},
        "tags": ["domain:calm"],
    }
    fields.update(overrides)
    return svc.write_skill_card(**fields)


def _card_row(name: str):
    conn = get_connection()
    try:
        return conn.execute(
            "SELECT c.*, m.title, m.content, m.source FROM skill_cards c "
            "JOIN materials m ON m.id = c.material_id WHERE c.name = ?",
            (name,),
        ).fetchone()
    finally:
        conn.close()


def _material_tags(material_id: int) -> set[str]:
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT t.namespace, t.name FROM material_tags mt JOIN tags t ON t.id = mt.tag_id "
            "WHERE mt.material_id = ?",
            (material_id,),
        ).fetchall()
        return {f"{r['namespace']}:{r['name']}" if r["namespace"] else r["name"] for r in rows}
    finally:
        conn.close()


@pytest.fixture
def skill_dir(tmp_path) -> Path:
    d = tmp_path / ".claude" / "skills" / "old-skill"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        "---\nname: old-skill\ndescription: 古い移行のときに使う\n---\n\n手順本文\n", encoding="utf-8"
    )
    (d / "helper.sh").write_text("echo hi\n", encoding="utf-8")
    return d


class TestCreate:
    def test_creates_card_backed_by_tagged_material(self, temp_db):
        result = _create()
        assert result["ok"], result
        card = result["card"]
        assert card["status"] == "active"
        assert card["origin"] == "ai"
        assert card["triggers"] == {"keywords": ["デプロイ"]}
        row = _card_row("deploy-steps")
        assert row["title"] == "本番デプロイの手順"
        assert row["content"].startswith("1. mainを取り込む")
        assert row["source"] == svc.MATERIAL_SOURCE
        assert _material_tags(row["material_id"]) == {"domain:calm", svc.CARD_TAG}

    def test_duplicate_name_rejected_and_no_extra_material(self, temp_db):
        assert _create()["ok"]
        conn = get_connection()
        before = conn.execute("SELECT COUNT(*) FROM materials").fetchone()[0]
        conn.close()
        result = _create()
        assert result["error"]["code"] == "DUPLICATE"
        conn = get_connection()
        after = conn.execute("SELECT COUNT(*) FROM materials").fetchone()[0]
        conn.close()
        assert after == before

    def test_requires_keywords(self, temp_db):
        result = _create(triggers={"keywords": []})
        assert result["error"]["code"] == "VALIDATION_ERROR"
        assert "keywords" in result["error"]["message"]

    def test_requires_domain_tag(self, temp_db):
        result = _create(tags=["intent:design"])
        assert result["error"]["code"] == "VALIDATION_ERROR"
        assert "domain:" in result["error"]["message"]

    def test_rejects_long_summary(self, temp_db):
        result = _create(summary="あ" * (svc.SUMMARY_MAX_LEN + 1))
        assert result["error"]["code"] == "VALIDATION_ERROR"

    def test_triggers_accept_json_string(self, temp_db):
        result = _create(triggers='{"keywords": ["リリース"], "repos": ["isizono/calm"]}')
        assert result["card"]["triggers"] == {"keywords": ["リリース"], "repos": ["isizono/calm"]}


class TestGetAndOpen:
    def test_list_has_no_body_and_open_counts(self, temp_db):
        _create()
        listed = svc.get_skill_cards()["cards"]
        assert [c["name"] for c in listed] == ["deploy-steps"]
        assert "body" not in listed[0]

        opened = svc.get_skill_cards(name="deploy-steps")["cards"][0]
        assert opened["body"].startswith("1. mainを取り込む")
        assert opened["opened_count"] == 1
        assert opened["last_opened_at"] is not None

    def test_query_matches_trigger_words(self, temp_db):
        _create()
        _create("other", title="別の手順", summary="別の用", triggers={"keywords": ["請求書"]})
        assert [c["name"] for c in svc.get_skill_cards(query="請求書")["cards"]] == ["other"]

    def test_archived_hidden_unless_asked(self, temp_db):
        _create()
        assert svc.write_skill_card(name="deploy-steps", action="archive", reason="使い終わった")["ok"]
        assert svc.get_skill_cards()["cards"] == []
        archived = svc.get_skill_cards(include_archived=True)["cards"]
        assert archived[0]["status"] == "archived"
        assert archived[0]["archived_reason"] == "使い終わった"

    def test_open_unknown_is_not_found(self, temp_db):
        assert svc.get_skill_cards(name="nope")["error"]["code"] == "NOT_FOUND"


class TestUpdate:
    def test_partial_update_keeps_other_fields(self, temp_db):
        _create()
        result = svc.write_skill_card(name="deploy-steps", action="update", summary="新しい説明")
        assert result["card"]["summary"] == "新しい説明"
        assert result["card"]["triggers"] == {"keywords": ["デプロイ"]}
        assert _card_row("deploy-steps")["content"].startswith("1. mainを取り込む")

    def test_body_and_tags_update_material_and_keep_card_tag(self, temp_db):
        _create()
        svc.write_skill_card(name="deploy-steps", action="update", body="新しい本文", tags=["domain:ops"])
        row = _card_row("deploy-steps")
        assert row["content"] == "新しい本文"
        assert _material_tags(row["material_id"]) == {"domain:ops", svc.CARD_TAG}

    def test_nothing_to_change_rejected(self, temp_db):
        _create()
        assert svc.write_skill_card(name="deploy-steps", action="update")["error"]["code"] == "VALIDATION_ERROR"

    def test_unknown_card(self, temp_db):
        result = svc.write_skill_card(name="nope", action="update", summary="x")
        assert result["error"]["code"] == "NOT_FOUND"


class TestArchiveRestore:
    def test_archive_then_restore(self, temp_db):
        _create()
        svc.write_skill_card(name="deploy-steps", action="archive")
        assert svc.write_skill_card(name="deploy-steps", action="archive")["error"]["code"] == "CONFLICT"
        restored = svc.write_skill_card(name="deploy-steps", action="restore")
        assert restored["card"]["status"] == "active"
        assert restored["card"]["archived_at"] is None

    def test_restore_active_card_is_conflict(self, temp_db):
        _create()
        assert svc.write_skill_card(name="deploy-steps", action="restore")["error"]["code"] == "CONFLICT"


class TestImportFile:
    def test_import_skill_dir_uses_frontmatter_and_leaves_file(self, temp_db, skill_dir):
        result = svc.write_skill_card(
            name="old-skill", action="import_file", path=str(skill_dir),
            triggers={"keywords": ["移行"]}, tags=["domain:calm"],
        )
        assert result["ok"], result
        card = result["card"]
        assert card["origin"] == "file"
        assert card["kind"] == "skill"
        assert card["title"] == "old-skill"
        assert card["summary"] == "古い移行のときに使う"
        assert card["source_path"] == str(skill_dir.resolve())
        assert card["archived_path"] is None
        assert (skill_dir / "SKILL.md").exists()
        assert "手順本文" in _card_row("old-skill")["content"]

    def test_import_twice_is_duplicate(self, temp_db, skill_dir):
        kwargs = dict(action="import_file", path=str(skill_dir), triggers={"keywords": ["移行"]}, tags=["domain:calm"])
        assert svc.write_skill_card(name="old-skill", **kwargs)["ok"]
        assert svc.write_skill_card(name="old-skill-2", **kwargs)["error"]["code"] == "DUPLICATE"

    def test_archive_retires_file_and_restore_file_puts_it_back(self, temp_db, skill_dir):
        svc.write_skill_card(
            name="old-skill", action="import_file", path=str(skill_dir),
            triggers={"keywords": ["移行"]}, tags=["domain:calm"],
        )
        archived = svc.write_skill_card(name="old-skill", action="archive", reason="移行は終わった")["card"]
        assert not skill_dir.exists()
        retired = Path(archived["archived_path"])
        assert (retired / "SKILL.md").exists() and (retired / "helper.sh").exists()
        assert retired.is_relative_to(Path(temp_db).parent / svc.ARCHIVE_DIRNAME)

        restored = svc.write_skill_card(name="old-skill", action="restore", restore_file=True)["card"]
        assert restored["status"] == "active"
        assert restored["archived_path"] is None
        assert (skill_dir / "helper.sh").read_text(encoding="utf-8") == "echo hi\n"
        assert not retired.exists()

    def test_restore_without_file_keeps_file_retired(self, temp_db, skill_dir):
        svc.write_skill_card(
            name="old-skill", action="import_file", path=str(skill_dir), retire_file=True,
            triggers={"keywords": ["移行"]}, tags=["domain:calm"],
        )
        assert not skill_dir.exists()
        card = svc.get_skill_cards(name="old-skill")["cards"][0]
        assert card["status"] == "active" and card["archived_path"]
        svc.write_skill_card(name="old-skill", action="archive")
        restored = svc.write_skill_card(name="old-skill", action="restore")["card"]
        assert restored["status"] == "active"
        assert restored["archived_path"] == card["archived_path"]
        assert not skill_dir.exists()

    def test_restore_file_refuses_to_overwrite(self, temp_db, skill_dir):
        svc.write_skill_card(
            name="old-skill", action="import_file", path=str(skill_dir), retire_file=True,
            triggers={"keywords": ["移行"]}, tags=["domain:calm"],
        )
        skill_dir.mkdir()
        result = svc.write_skill_card(name="old-skill", action="restore", restore_file=True)
        assert result["error"]["code"] == "FILE_ERROR"

    def test_import_rule_file(self, temp_db, tmp_path):
        rule = tmp_path / ".claude" / "rules" / "team" / "old-rule.md"
        rule.parent.mkdir(parents=True)
        rule.write_text("古いルール\n", encoding="utf-8")
        result = svc.write_skill_card(
            name="old-rule", action="import_file", path=str(rule), summary="古い作業のとき",
            triggers={"keywords": ["古い作業"]}, tags=["domain:calm"],
        )
        assert result["card"]["kind"] == "rule"
        assert result["card"]["title"] == "old-rule"

    @pytest.mark.parametrize(
        "relative",
        [
            ".claude/plugins/cache/x/skills/s",   # プラグインの skill
            "project/skills/s",                    # .claude の下でない
        ],
    )
    def test_rejects_paths_outside_skills_and_rules(self, temp_db, tmp_path, relative):
        d = tmp_path / relative
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text("x", encoding="utf-8")
        result = svc.write_skill_card(
            name="bad", action="import_file", path=str(d), summary="x",
            triggers={"keywords": ["xx"]}, tags=["domain:calm"],
        )
        assert result["error"]["code"] == "FILE_ERROR"
        assert d.exists()

    def test_rejects_habits_projection_file(self, temp_db, tmp_path, monkeypatch):
        projection = tmp_path / ".claude" / "rules" / "calm-habits.md"
        projection.parent.mkdir(parents=True)
        projection.write_text("x", encoding="utf-8")
        monkeypatch.setattr(svc.config, "HABITS_RULES_PATH", str(projection))
        result = svc.write_skill_card(
            name="habits", action="import_file", path=str(projection), summary="x",
            triggers={"keywords": ["xx"]}, tags=["domain:calm"],
        )
        assert result["error"]["code"] == "FILE_ERROR"
