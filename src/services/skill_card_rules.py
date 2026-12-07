"""手順カードの配達条件（triggers）の検証と、発話との照合スコア。

hook（hooks/skill_card_hook.py）とサービス（skill_card_service）の両方から読む。
hook の起動コストを抑えるため、標準ライブラリ以外は import しない。

照合は文字どおりの一致から始める（埋め込みは使わない）。スコアは次の掛け算:

    (語の当たり + 場所の当たり) × 使われ方の重み

- 語の当たり: triggers.keywords のうち発話に含まれる語の数。1語で 0.7、
  1語増えるごとに 0.2 足し、1.0 で頭打ち。語が1つも無いときは、タイトルの
  3文字組のうち発話にも出る割合が TITLE_OVERLAP_MIN 以上なら、その割合の半分
- 場所の当たり: triggers.repos / triggers.paths を持つカードは、作業場所が
  合わなければ配達しない。合えば SCOPE_BONUS を足す
- 使われ方の重み: 0.5 + (開いた回数+k)/(見出しだけ届けた回数+2k)（k=PRIOR_STRENGTH）。
  新しいカードは 1.0、届けても開かれないカードは下がり、よく開かれるカードは上がる。
  1語だけで当たるカードは、開かれないまま4回届くと閾値を割って届かなくなる

triggers.exclude の語が発話にあれば配達しない。比較の前に発話・語とも NFKC で
正規化し小文字にそろえる。英数字だけの語は単語の切れ目で、日本語を含む語は
部分一致で照合する。
"""
from __future__ import annotations

import os
import re
import unicodedata

KEYWORDS_MAX = 12
KEYWORD_MIN_LEN = 2
KEYWORD_MAX_LEN = 40
SCOPE_ITEMS_MAX = 8

KEYWORD_FIRST_HIT = 0.7
KEYWORD_EXTRA_HIT = 0.2
TITLE_OVERLAP_MIN = 0.5
SCOPE_BONUS = 0.15
PRIOR_STRENGTH = 4
DELIVER_THRESHOLD = 0.6
# 本文ごと届ける（開かせない）スコアの下限
INLINE_THRESHOLD = 1.0

_ALLOWED_KEYS = ("keywords", "exclude", "repos", "paths")


def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).lower()


_ASCII_WORD = re.compile(r"[a-z0-9][a-z0-9 ._-]*")


def contains_word(text_norm: str, word: str) -> bool:
    """normalize 済みの text に word が出るか。英数字だけの語は単語の切れ目で照合する

    （"pr" が "prompt" に当たる、のような英字の部分一致を避ける）。
    日本語を含む語は部分一致で見る（日本語は単語を空白で区切らないため）。
    """
    w = normalize(word)
    if _ASCII_WORD.fullmatch(w):
        return re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", text_norm) is not None
    return w in text_norm


def _trigrams(text: str) -> set[str]:
    compact = "".join(text.split())
    return {compact[i : i + 3] for i in range(len(compact) - 2)}


def _str_list(value, key: str, *, max_items: int, min_len: int = 1, max_len: int = 200) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"triggers.{key} は文字列の配列にしてください")
    items = [v.strip() for v in value if v.strip()]
    if len(items) > max_items:
        raise ValueError(f"triggers.{key} は{max_items}個までです")
    for v in items:
        if not (min_len <= len(v) <= max_len):
            raise ValueError(f"triggers.{key} の各要素は{min_len}〜{max_len}字です: {v!r}")
    return items


def validate_triggers(triggers) -> dict:
    """triggers を検証し、保存する形（空のキーは落とす）に整える。不正なら ValueError。

    keywords は1つ以上必須（配達条件の無い常時配達のカードは作らせない）。
    """
    if not isinstance(triggers, dict):
        raise ValueError("triggers は {\"keywords\": [...]} の形のオブジェクトにしてください")
    unknown = sorted(set(triggers) - set(_ALLOWED_KEYS))
    if unknown:
        raise ValueError(f"triggers に使えないキーがあります: {unknown}（使えるのは {list(_ALLOWED_KEYS)}）")
    keywords = _str_list(
        triggers.get("keywords"), "keywords",
        max_items=KEYWORDS_MAX, min_len=KEYWORD_MIN_LEN, max_len=KEYWORD_MAX_LEN,
    )
    if not keywords:
        raise ValueError("triggers.keywords に、このカードが要る発話に出る語を1つ以上入れてください")
    exclude = _str_list(
        triggers.get("exclude"), "exclude",
        max_items=KEYWORDS_MAX, min_len=KEYWORD_MIN_LEN, max_len=KEYWORD_MAX_LEN,
    )
    repos = _str_list(triggers.get("repos"), "repos", max_items=SCOPE_ITEMS_MAX)
    for repo in repos:
        if repo.count("/") != 1 or repo.startswith("/") or repo.endswith("/"):
            raise ValueError(f"triggers.repos は owner/name の形にしてください: {repo!r}")
    paths = _str_list(triggers.get("paths"), "paths", max_items=SCOPE_ITEMS_MAX)
    result: dict = {"keywords": keywords}
    if exclude:
        result["exclude"] = exclude
    if repos:
        result["repos"] = repos
    if paths:
        result["paths"] = paths
    return result


def _path_matches(cwd: str, prefixes: list[str]) -> bool:
    cwd_norm = os.path.normpath(cwd)
    for prefix in prefixes:
        p = os.path.normpath(os.path.expanduser(prefix))
        if cwd_norm == p or cwd_norm.startswith(p.rstrip(os.sep) + os.sep):
            return True
    return False


def scope_matches(triggers: dict, *, cwd: str | None, repo_of) -> bool | None:
    """場所の条件。条件が無ければ None、合えば True、合わなければ False。

    repo_of は cwd から "owner/name" を返す関数（git を呼ぶので、repos を持つ
    カードがあるときだけ呼ぶ）。
    """
    repos = triggers.get("repos") or []
    paths = triggers.get("paths") or []
    if not repos and not paths:
        return None
    if not cwd:
        return False
    if paths and _path_matches(cwd, paths):
        return True
    if repos:
        repo = repo_of(cwd)
        if repo is not None and repo.lower() in {r.lower() for r in repos}:
            return True
    return False


def usage_weight(delivered_count: int, opened_count: int) -> float:
    return 0.5 + (opened_count + PRIOR_STRENGTH) / (delivered_count + 2 * PRIOR_STRENGTH)


def lexical_score(prompt_norm: str, *, keywords: list[str], title: str) -> float:
    hits = sum(1 for kw in keywords if contains_word(prompt_norm, kw))
    if hits:
        return min(1.0, KEYWORD_FIRST_HIT + KEYWORD_EXTRA_HIT * (hits - 1))
    title_tri = _trigrams(normalize(title))
    if not title_tri:
        return 0.0
    overlap = len(title_tri & _trigrams(prompt_norm)) / len(title_tri)
    return overlap / 2 if overlap >= TITLE_OVERLAP_MIN else 0.0


def score_card(
    prompt_norm: str,
    *,
    triggers: dict,
    title: str,
    delivered_count: int,
    opened_count: int,
    cwd: str | None,
    repo_of,
) -> float:
    """発話（normalize済み）に対するカードのスコア。配達しないときは 0.0。"""
    if any(contains_word(prompt_norm, word) for word in triggers.get("exclude") or []):
        return 0.0
    scope = scope_matches(triggers, cwd=cwd, repo_of=repo_of)
    if scope is False:
        return 0.0
    lexical = lexical_score(prompt_norm, keywords=triggers.get("keywords") or [], title=title)
    if lexical == 0.0:
        return 0.0
    bonus = SCOPE_BONUS if scope else 0.0
    return (lexical + bonus) * usage_weight(delivered_count, opened_count)
