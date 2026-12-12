"""skill_card_service（get_skill_cards・write_skill_card）の単体テスト。

ファイルの取り込み・退避は tmp_path の下に .claude/skills・.claude/rules を作って試す。
退避先（DBのあるディレクトリの下）は temp_db の一時ディレクトリに入る。
"""
import os
import sqlite3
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


class _FailingCardWrites:
    """skill_cards への UPDATE だけを失敗させる接続の包み。"""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, *args):
        if sql.lstrip().startswith("UPDATE skill_cards"):
            raise sqlite3.OperationalError("database is locked")
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _fail_card_updates(monkeypatch) -> None:
    monkeypatch.setattr(svc, "get_connection", lambda: _FailingCardWrites(get_connection()))


def _count_materials() -> int:
    conn = get_connection()
    try:
        return conn.execute("SELECT COUNT(*) FROM materials").fetchone()[0]
    finally:
        conn.close()


def _import(name, path, **overrides) -> dict:
    fields = dict(name=name, action="import_file", path=str(path), triggers={"keywords": ["移行"]}, tags=["domain:calm"])
    fields.update(overrides)
    return svc.write_skill_card(**fields)


@pytest.fixture
def skill_dir(tmp_path) -> Path:
    d = tmp_path / ".claude" / "skills" / "old-skill"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        "---\nname: old-skill\ndescription: 古い移行のときに使う\n---\n\n手順本文\n", encoding="utf-8"
    )
    (d / "helper.sh").write_text("echo hi\n", encoding="utf-8")
    return d


@pytest.fixture
def lone_skill(tmp_path) -> Path:
    """SKILL.md だけのskill（退避できる）。"""
    d = tmp_path / ".claude" / "skills" / "lone"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: lone\ndescription: 一人で使う\n---\n本文\n", encoding="utf-8")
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

    def test_kind_and_triggers_update(self, temp_db):
        _create()
        card = svc.write_skill_card(
            name="deploy-steps", action="update", kind="rule", triggers={"keywords": ["リリース"], "exclude": ["雑談"]}
        )["card"]
        assert card["kind"] == "rule"
        assert card["triggers"] == {"keywords": ["リリース"], "exclude": ["雑談"]}

    def test_card_with_retracted_body_is_conflict(self, temp_db):
        _create()
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE materials SET retracted_at = CURRENT_TIMESTAMP WHERE id = ?",
                (_card_row("deploy-steps")["material_id"],),
            )
            conn.commit()
        finally:
            conn.close()
        result = svc.write_skill_card(name="deploy-steps", action="update", summary="x")
        assert result["error"]["code"] == "CONFLICT"
        assert "別の name" in result["error"]["fix"]

    def test_card_write_failure_after_body_update_says_how_to_recover(self, temp_db, monkeypatch):
        _create()
        _fail_card_updates(monkeypatch)
        result = svc.write_skill_card(name="deploy-steps", action="update", body="新しい本文", summary="新しい説明")
        assert result["error"]["code"] == "DATABASE_ERROR"
        assert "もう一度 update" in result["error"]["message"]
        assert _card_row("deploy-steps")["content"] == "新しい本文"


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

    def test_restore_without_file_keeps_file_retired(self, temp_db, lone_skill):
        _import("lone", lone_skill, retire_file=True)
        assert not lone_skill.exists()
        card = svc.get_skill_cards(name="lone")["cards"][0]
        assert card["status"] == "active" and card["archived_path"]
        svc.write_skill_card(name="lone", action="archive")
        restored = svc.write_skill_card(name="lone", action="restore")["card"]
        assert restored["status"] == "active"
        assert restored["archived_path"] == card["archived_path"]
        assert not lone_skill.exists()

    def test_restore_file_refuses_to_overwrite(self, temp_db, lone_skill):
        _import("lone", lone_skill, retire_file=True)
        lone_skill.mkdir()
        result = svc.write_skill_card(name="lone", action="restore", restore_file=True)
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

    def test_import_skill_under_symlinked_skills_dir(self, temp_db, tmp_path):
        """~/.claude/skills を dotfiles へのリンクで置く構成でも、Claude Code が読む場所を指せば取り込める。"""
        real = tmp_path / "dotfiles" / "skills" / "deploy"
        real.mkdir(parents=True)
        (real / "SKILL.md").write_text("---\nname: deploy\ndescription: デプロイ手順\n---\n本文\n", encoding="utf-8")
        claude = tmp_path / "home" / ".claude"
        claude.mkdir(parents=True)
        os.symlink(tmp_path / "dotfiles" / "skills", claude / "skills")

        result = _import("deploy", claude / "skills" / "deploy")

        assert result["card"]["kind"] == "skill"
        assert _card_row("deploy")["source_path"] == str(real.resolve())

    def test_import_rule_under_symlinked_rules_dir(self, temp_db, tmp_path):
        real = tmp_path / "dotfiles" / "rules"
        real.mkdir(parents=True)
        (real / "style.md").write_text("# 書き方\n本文\n", encoding="utf-8")
        claude = tmp_path / "home" / ".claude"
        claude.mkdir(parents=True)
        os.symlink(real, claude / "rules")

        result = _import("style", claude / "rules" / "style.md", summary="書き方のルール")

        assert result["card"]["kind"] == "rule"
        assert _card_row("style")["source_path"] == str((real / "style.md").resolve())

    def test_symlinked_skill_dir_itself_is_still_rejected(self, temp_db, tmp_path):
        real = tmp_path / "elsewhere" / "deploy"
        real.mkdir(parents=True)
        (real / "SKILL.md").write_text("x", encoding="utf-8")
        skills = tmp_path / ".claude" / "skills"
        skills.mkdir(parents=True)
        os.symlink(real, skills / "deploy")

        result = _import("deploy", skills / "deploy")

        assert result["error"]["code"] == "FILE_ERROR"

    def test_symlinked_skill_dir_via_skill_md_is_still_rejected(self, temp_db, tmp_path):
        """SKILL.md を指しても、その親（skill のディレクトリ）がリンクなら扱わない。"""
        real = tmp_path / "elsewhere" / "deploy"
        real.mkdir(parents=True)
        (real / "SKILL.md").write_text("x", encoding="utf-8")
        skills = tmp_path / ".claude" / "skills"
        skills.mkdir(parents=True)
        os.symlink(real, skills / "deploy")

        result = _import("deploy", skills / "deploy" / "SKILL.md")

        assert result["error"]["code"] == "FILE_ERROR"
        assert _card_row("deploy") is None

    def test_dotdot_through_symlink_does_not_count_as_under_rules(self, temp_db, tmp_path):
        """rules の下のリンクを '..' で抜けた先は、字面が rules の下に見えても扱わない。"""
        outside = tmp_path / "outside"
        (outside / "inner").mkdir(parents=True)
        (outside / "secret.md").write_text("# 外\n", encoding="utf-8")
        rules = tmp_path / ".claude" / "rules"
        rules.mkdir(parents=True)
        os.symlink(outside / "inner", rules / "link")

        result = _import("secret", str(rules / "link") + "/../secret.md", summary="外のファイル")

        assert result["error"]["code"] == "FILE_ERROR"
        assert (outside / "secret.md").exists()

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


class TestImportEdgeCases:
    def test_block_scalar_description_is_read_as_text(self, temp_db, tmp_path):
        d = tmp_path / ".claude" / "skills" / "folded"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(
            "---\nname: folded\ndescription: >-\n  長い説明の\n  続き\n---\n本文\n", encoding="utf-8"
        )
        assert _import("folded", d)["card"]["summary"] == "長い説明の 続き"

    def test_retire_refused_when_skill_has_helper_files(self, temp_db, skill_dir):
        result = _import("old-skill", skill_dir, retire_file=True)
        assert result["error"]["code"] == "VALIDATION_ERROR"
        assert "helper.sh" in result["error"]["message"]
        assert skill_dir.exists()
        assert svc.get_skill_cards()["cards"] == []

    def test_retire_failure_after_create_returns_card_with_warning(self, temp_db, lone_skill):
        # 退避先が既に埋まっていて移せない
        blocker = Path(temp_db).parent / svc.ARCHIVE_DIRNAME / "lone" / "lone"
        blocker.mkdir(parents=True)
        result = _import("lone", lone_skill, retire_file=True)
        assert result["ok"]
        assert "退避できず" in result["warning"]
        assert result["card"]["archived_path"] is None
        assert (lone_skill / "SKILL.md").exists()

    def test_archive_inside_git_worktree_keeps_file_and_archives_card(self, temp_db, tmp_path):
        repo = tmp_path / "repo"
        rule = repo / ".claude" / "rules" / "team.md"
        rule.parent.mkdir(parents=True)
        (repo / ".git").mkdir()
        rule.write_text("ルール\n", encoding="utf-8")
        assert _import("team", rule, summary="チームの作業")["ok"]
        result = svc.write_skill_card(name="team", action="archive")
        # ファイルは動かさず、カードのアーカイブはやり遂げて警告を返す
        assert result["ok"]
        assert result["card"]["status"] == "archived"
        assert result["card"]["archived_path"] is None
        assert "git" in result["warning"]
        assert rule.exists()

    def test_archive_when_source_already_gone_only_changes_status(self, temp_db, lone_skill):
        _import("lone", lone_skill)
        (lone_skill / "SKILL.md").unlink()
        lone_skill.rmdir()
        card = svc.write_skill_card(name="lone", action="archive")["card"]
        assert card["status"] == "archived"
        assert card["archived_path"] is None

    def test_db_failure_during_archive_puts_file_back(self, temp_db, lone_skill):
        _import("lone", lone_skill)
        with pytest.MonkeyPatch.context() as mp:
            _fail_card_updates(mp)
            result = svc.write_skill_card(name="lone", action="archive")
        assert result["error"]["code"] == "DATABASE_ERROR"
        assert (lone_skill / "SKILL.md").exists()
        assert svc.get_skill_cards(name="lone")["cards"][0]["status"] == "active"

    def test_db_failure_during_restore_file_moves_file_back_to_archive(self, temp_db, lone_skill):
        _import("lone", lone_skill)
        archived = Path(svc.write_skill_card(name="lone", action="archive")["card"]["archived_path"])
        with pytest.MonkeyPatch.context() as mp:
            _fail_card_updates(mp)
            result = svc.write_skill_card(name="lone", action="restore", restore_file=True)
        assert result["error"]["code"] == "DATABASE_ERROR"
        assert not lone_skill.exists()
        assert archived.exists()

    def test_same_source_path_cannot_back_two_cards(self, temp_db, lone_skill):
        # 取り込み前の確認をすり抜けた同時呼び出しでも、2枚目は一意制約で DUPLICATE になり資材も残らない
        assert _import("lone", lone_skill)["ok"]
        before = _count_materials()
        result = svc._insert_card(
            name="lone-2", title="二枚目", summary="同じファイル", body="本文", kind="skill",
            triggers={"keywords": ["移行"]}, tags=["domain:calm"], origin="file", source_path=str(lone_skill),
        )
        assert result["error"]["code"] == "DUPLICATE"
        assert _count_materials() == before

    def test_archive_mid_move_failure_keeps_card_active(self, temp_db, lone_skill, monkeypatch):
        _import("lone", lone_skill)

        def broken_move(src, dst):
            raise OSError("disk full")

        monkeypatch.setattr(svc.shutil, "move", broken_move)
        result = svc.write_skill_card(name="lone", action="archive")
        assert result["error"]["code"] == "FILE_ERROR"
        assert svc.get_skill_cards(name="lone")["cards"][0]["status"] == "active"

    def test_query_treats_percent_literally(self, temp_db):
        _create("plain", summary="普通の説明")
        _create("pct", title="割合の手順", summary="100%出すとき", triggers={"keywords": ["割合"]})
        assert [c["name"] for c in svc.get_skill_cards(query="%")["cards"]] == ["pct"]
