"""hooks/ が mypy の型チェック対象に入っていて、型エラーが無いことを確かめる。"""

import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_hooks_are_in_mypy_and_type_clean():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    files = config["tool"]["mypy"]["files"]
    assert "hooks" in files, "mypy files must include hooks"

    result = subprocess.run(
        [sys.executable, "-m", "mypy", "hooks", "--explicit-package-bases", "--ignore-missing-imports"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
