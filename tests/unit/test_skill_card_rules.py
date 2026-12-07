"""src/services/skill_card_rules.py（配達条件の検証と照合スコア）の単体テスト。"""
import pytest

from src.services import skill_card_rules as r


def _score(prompt, triggers, *, delivered=0, opened=0, cwd=None, repo=None):
    return r.score_card(
        r.normalize(prompt),
        triggers=triggers,
        delivered_count=delivered,
        opened_count=opened,
        cwd=cwd,
        repo_of=lambda _cwd: repo,
    )


class TestValidateTriggers:
    def test_keeps_only_nonempty_keys(self):
        assert r.validate_triggers({"keywords": [" デプロイ ", "release"], "exclude": []}) == {
            "keywords": ["デプロイ", "release"]
        }

    def test_keywords_required(self):
        with pytest.raises(ValueError, match="keywords"):
            r.validate_triggers({"repos": ["a/b"]})

    def test_rejects_unknown_key(self):
        with pytest.raises(ValueError, match="使えないキー"):
            r.validate_triggers({"keywords": ["ab"], "regex": "x"})

    def test_rejects_one_char_keyword(self):
        with pytest.raises(ValueError, match="2〜40字"):
            r.validate_triggers({"keywords": ["a"]})

    def test_rejects_too_many_keywords(self):
        with pytest.raises(ValueError, match="12個まで"):
            r.validate_triggers({"keywords": [f"kw{i}" for i in range(13)]})

    def test_rejects_repo_not_owner_name(self):
        with pytest.raises(ValueError, match="owner/name"):
            r.validate_triggers({"keywords": ["ab"], "repos": ["calm"]})


class TestContainsWord:
    def test_ascii_word_needs_boundary(self):
        assert not r.contains_word(r.normalize("look at the prompt"), "pr")
        assert r.contains_word(r.normalize("open a PR please"), "pr")

    def test_japanese_is_substring(self):
        assert r.contains_word(r.normalize("本番デプロイして"), "デプロイ")

    def test_fullwidth_is_normalized(self):
        assert r.contains_word(r.normalize("ＧＩＴＨＵＢに上げて"), "github")


class TestScoreCard:
    def test_one_keyword_hit_reaches_threshold(self):
        assert _score("本番にデプロイして", {"keywords": ["デプロイ"]}) == pytest.approx(r.KEYWORD_FIRST_HIT)
        assert r.KEYWORD_FIRST_HIT >= r.DELIVER_THRESHOLD

    def test_more_hits_score_higher_and_cap_at_one(self):
        two = _score("リリースとデプロイ", {"keywords": ["デプロイ", "リリース"]})
        many = _score("リリースとデプロイのタグ付け手順", {"keywords": ["デプロイ", "リリース", "タグ", "手順"]})
        assert two == pytest.approx(r.KEYWORD_FIRST_HIT + r.KEYWORD_EXTRA_HIT)
        assert many == pytest.approx(1.0)

    def test_no_hit_is_zero(self):
        assert _score("今日の天気は", {"keywords": ["デプロイ"]}) == 0.0

    def test_exclude_wins(self):
        assert _score("デプロイの話はやめて雑談", {"keywords": ["デプロイ"], "exclude": ["雑談"]}) == 0.0

    def test_repo_not_resolved_when_no_keyword_hits(self):
        calls = []
        r.score_card(
            r.normalize("今日の天気"),
            triggers={"keywords": ["デプロイ"], "repos": ["a/b"]},
            delivered_count=0, opened_count=0, cwd="/w",
            repo_of=lambda cwd: calls.append(cwd),
        )
        assert calls == []

    def test_scope_mismatch_blocks(self):
        triggers = {"keywords": ["デプロイ"], "repos": ["isizono/calm"]}
        assert _score("デプロイ", triggers, cwd="/w", repo="other/repo") == 0.0
        assert _score("デプロイ", triggers, cwd=None) == 0.0

    def test_scope_match_adds_bonus(self):
        triggers = {"keywords": ["デプロイ"], "repos": ["isizono/calm"]}
        assert _score("デプロイ", triggers, cwd="/w", repo="Isizono/CALM") == pytest.approx(
            r.KEYWORD_FIRST_HIT + r.SCOPE_BONUS
        )

    def test_path_prefix_matches_subdirectory_only(self):
        triggers = {"keywords": ["デプロイ"], "paths": ["/home/u/calm"]}
        assert _score("デプロイ", triggers, cwd="/home/u/calm/src") > 0
        assert _score("デプロイ", triggers, cwd="/home/u/calm-old") == 0.0

    def test_unopened_deliveries_lower_the_score(self):
        fresh = _score("デプロイ", {"keywords": ["デプロイ"]})
        ignored = _score("デプロイ", {"keywords": ["デプロイ"]}, delivered=8, opened=0)
        used = _score("デプロイ", {"keywords": ["デプロイ"]}, delivered=8, opened=8)
        assert ignored < r.DELIVER_THRESHOLD < fresh < used

    def test_single_keyword_card_survives_a_few_unopened_deliveries(self):
        triggers = {"keywords": ["デプロイ"]}
        assert _score("デプロイ", triggers, delivered=3) >= r.DELIVER_THRESHOLD
        assert _score("デプロイ", triggers, delivered=4) < r.DELIVER_THRESHOLD
