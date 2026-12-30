"""手元のhookは依存を入れていないPythonで動くので、条件の表も標準ライブラリだけで読めることを別プロセスで見る。"""
import subprocess
import sys
from pathlib import Path

from src.handling_table import ROWS

_ROOT = Path(__file__).resolve().parents[2]


def test_hooks_can_import_the_table_without_third_party_packages():
    code = "import sys; sys.path.insert(0, sys.argv[1]); import src.handling_table as t; print(len(t.ROWS))"
    out = subprocess.run([sys.executable, "-S", "-c", code, str(_ROOT)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0 and int(out.stdout) == len(ROWS), out.stderr
