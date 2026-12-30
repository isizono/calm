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


def test_instructions_do_not_depend_on_beta_features(monkeypatch):
    """指示文はMCPサーバーの起動時に一度だけ作られ、各セッションのCALM_BETAとずれうる。
    だから自動askのようなベータ機能の有無で文面を変えず、機能に触れない書き方にする。"""
    from src.main import build_instructions

    monkeypatch.delenv("CALM_BETA", raising=False)
    off = build_instructions()
    monkeypatch.setenv("CALM_BETA", "absent-ask,idle-sweep")
    assert build_instructions() == off


def test_hooks_name_registered_beta_features():
    from hooks import absent_ask_hook, idle_sweep_hook
    from src.services import checkin_notices_service

    for module in (absent_ask_hook, idle_sweep_hook):
        assert module.BETA_FEATURE in beta.BETA_FEATURES
    assert checkin_notices_service.IMPROVEMENT_NOTES_BETA_FEATURE in beta.BETA_FEATURES


def test_misspelled_feature_is_reported_with_the_near_name(monkeypatch):
    monkeypatch.setenv("CALM_BETA", "panes,recoder,zzz")

    notice = beta.unknown_feature_notice()

    assert "recoder（recorder のことか）" in notice
    assert "zzz" in notice
    assert "panes" not in notice


def test_known_features_need_no_notice(monkeypatch):
    monkeypatch.setenv("CALM_BETA", "panes, Recorder")

    assert beta.unknown_feature_notice() is None


@pytest.mark.parametrize("source", ["startup", "compact"])
def test_session_start_reports_the_misspelled_feature(monkeypatch, source):
    from hooks import session_start_hook

    monkeypatch.setenv("CALM_BETA", "recoder")

    assert beta.unknown_feature_notice() in session_start_hook.build_context(None, source, None)
