"""scripts/check_fix_check.py の、題・差分・本文の見分け。"""
from pathlib import Path

import pytest

from scripts.check_fix_check import has_new_check, is_waived, needs_check

_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(("title", "path", "expected"), [
    ("fix: 直す", "src/a.py", True),
    ("fix(search)!: 直す", "hooks/a.py", True),
    ("Fix： 直す", "skills/man/SKILL.md", True),
    ("feat: 足す", "src/a.py", False),
    ("fixtureを整理", "src/a.py", False),
    ("fix: テストを直す", "tests/unit/test_a.py", False),
    ("fix: 確かめ方の文を直す", "src/fix_checks/a.yaml", False),
])
def test_only_fixes_that_reach_users_need_a_check(title, path, expected):
    assert needs_check(title, {path: "M"}) is expected


@pytest.mark.parametrize(("path", "status", "expected"), [
    ("src/fix_checks/a.yaml", "A", True),
    ("src/fix_checks/a.yaml", "M", False),
    ("src/fix_checks/a.yaml", "D", False),
    ("src/fix_checks/a.md", "A", False),
    ("src/a.yaml", "A", False),
])
def test_only_a_newly_added_file_counts(path, status, expected):
    assert has_new_check({path: status}) is expected


@pytest.mark.parametrize(("body", "expected"), [
    ("x\n[no-fix-check: ログにしか出ない]\n", True),
    ("- [no-fix-check: 理由]", True),
    ("[no-fix-check: ]", False),
    ("<!-- \n[no-fix-check: 理由]\n -->", False),
    ("", False),
])
def test_waiver_needs_a_reason(body, expected):
    assert is_waived(body) is expected


def test_the_template_itself_does_not_waive():
    assert not is_waived((_ROOT / ".github/PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8"))
