"""版に同梱する直しの確かめ方（src/fix_checks）と、試しの機能の見直し日が、読める形で揃っている。"""
import re
from pathlib import Path

import pytest
import yaml

from src import beta
from src.services.fix_check_service import CHECKS_DIR, FIELDS, read_bundle

_ROOT = Path(__file__).resolve().parents[2]
_FILES = sorted((_ROOT / CHECKS_DIR).iterdir())


@pytest.mark.parametrize("path", _FILES, ids=lambda p: p.name)
def test_each_file_has_exactly_the_three_items(path):
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*\.yaml", path.name)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert set(data) == set(FIELDS)
    for field in FIELDS:
        assert isinstance(data[field], str) and 0 < len(data[field].strip()) <= 300, field


def test_every_file_is_shipped():
    assert set(read_bundle(_ROOT)) == {p.stem for p in _FILES}


def test_every_beta_feature_says_when_it_is_reviewed():
    assert beta.BETA_REVIEW_ON.keys() == beta.BETA_FEATURES.keys()
