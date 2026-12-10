"""hooks/session_start_hook.py の改善案の案内セクション（ベータ improvement-notes）のテスト

ベータの有効・無効、予算、リモート接続でも出る（DBを開かない）ことを見る。
"""

import pytest

from hooks import session_start_hook
from src import config

_NOTES = session_start_hook._IMPROVEMENT_NOTES_TEXT


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in (
        "CALM_BETA",
        "CCM_BETA",
        "CC_MEMORY_BETA",
        "CALM_URL",
        "CCM_URL",
        "CC_MEMORY_URL",
    ):
        monkeypatch.delenv(name, raising=False)


def _build() -> str:
    return session_start_hook._build_improvement_notes_section(None)


def test_not_shown_without_beta():
    assert _build() == ""


def test_not_shown_when_only_another_beta_is_enabled(monkeypatch):
    monkeypatch.setenv("CALM_BETA", "absent-ask,panes")
    assert _build() == ""


def test_shown_when_enabled(monkeypatch):
    monkeypatch.setenv(
        "CALM_BETA", f"panes,{session_start_hook.IMPROVEMENT_NOTES_BETA_FEATURE}"
    )
    assert _build() == _NOTES
    assert _NOTES.endswith("\n")


def test_fits_declared_budget():
    section = next(
        s for s in session_start_hook._SECTIONS if s.name == "improvement_notes"
    )
    assert section.budget_chars == config.INJECTION_BUDGET_IMPROVEMENT_NOTES_CHARS
    assert len(_NOTES) <= section.budget_chars


def test_remote_enabled_shows_after_notice_without_opening_db(monkeypatch):
    monkeypatch.setenv("CALM_URL", "https://calm.example.invalid/mcp")
    monkeypatch.setenv("CALM_BETA", session_start_hook.IMPROVEMENT_NOTES_BETA_FEATURE)

    def _no_db():
        raise AssertionError("リモート接続でローカルDBを開いた")

    monkeypatch.setattr(session_start_hook, "get_connection", _no_db)

    context = session_start_hook._build_session_context()

    assert context.startswith(session_start_hook._REMOTE_NOTICE + _NOTES)


def test_remote_disabled_shows_nothing(monkeypatch):
    monkeypatch.setenv("CALM_URL", "https://calm.example.invalid/mcp")
    monkeypatch.setattr(
        session_start_hook, "get_connection", lambda: pytest.fail("DBを開いた")
    )

    assert _NOTES not in session_start_hook._build_session_context()
