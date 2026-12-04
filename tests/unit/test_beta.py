"""ベータ機能のフラグ（src/beta.py）のテスト。"""
import re
from pathlib import Path

import pytest

from src import beta

_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("CALM_BETA", "CCM_BETA", "CC_MEMORY_BETA"):
        monkeypatch.delenv(name, raising=False)


def test_unset_means_every_feature_is_off():
    assert beta.enabled_features() == frozenset()
    assert beta.is_enabled("panes") is False


def test_only_listed_features_are_on(monkeypatch):
    monkeypatch.setenv("CALM_BETA", " Panes , recorder,,")
    assert beta.enabled_features() == frozenset({"panes", "recorder"})
    assert beta.is_enabled("panes") is True
    assert beta.is_enabled("recorder") is True
    assert beta.is_enabled("other") is False


def test_empty_value_turns_nothing_on(monkeypatch):
    monkeypatch.setenv("CALM_BETA", "")
    assert beta.enabled_features() == frozenset()


def test_setup_doc_feature_table_matches_registry():
    """docs/setup.md の「ベータ機能」表の機能名は BETA_FEATURES と一致する。"""
    text = (_ROOT / "docs" / "setup.md").read_text(encoding="utf-8")
    assert "### ベータ機能" in text, "docs/setup.md に「### ベータ機能」の見出しが無い"
    section = text.split("### ベータ機能", 1)[1].split("\n#", 1)[0]
    in_table = set(re.findall(r"^\| `([a-z][a-z0-9-]*)` \|", section, re.MULTILINE))
    assert in_table == set(beta.BETA_FEATURES)
