"""check_inのenv.noticesの改善案の案内節（ベータ improvement-notes）のテスト

ベータの有効・無効、予算、check_inの応答に付くことを見る。
"""

import pytest

from src import config
from src.services import checkin_notices_service

_NOTES = checkin_notices_service._IMPROVEMENT_NOTES_TEXT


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
    return checkin_notices_service._build_improvement_notes_section(None)


def test_not_shown_without_beta():
    assert _build() == ""


def test_not_shown_when_only_another_beta_is_enabled(monkeypatch):
    monkeypatch.setenv("CALM_BETA", "absent-ask,panes")
    assert _build() == ""


def test_shown_when_enabled(monkeypatch):
    monkeypatch.setenv(
        "CALM_BETA", f"panes,{checkin_notices_service.IMPROVEMENT_NOTES_BETA_FEATURE}"
    )
    assert _build() == _NOTES
    assert _NOTES.endswith("\n")


def test_fits_declared_budget():
    section = next(
        s for s in checkin_notices_service._NOTICE_SECTIONS if s.name == "improvement_notes"
    )
    assert section.budget_chars == config.INJECTION_BUDGET_IMPROVEMENT_NOTES_CHARS
    assert len(_NOTES) <= section.budget_chars


def test_attached_to_check_in_notices(temp_db, monkeypatch):
    monkeypatch.setenv("CALM_BETA", checkin_notices_service.IMPROVEMENT_NOTES_BETA_FEATURE)
    result = {"anchor": {"activity": {"id_raw": None}}}

    checkin_notices_service.attach_checkin_extras(result)

    assert _NOTES in result["env"]["notices"]
