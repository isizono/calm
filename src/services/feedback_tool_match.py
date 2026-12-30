"""conditionのtool（正規表現）をツール名に当てる照合を、別プロセスで行う。

重い正規表現は re が GIL を握ったまま返らず、サーバーの中で動かすと全ての窓が止まるため、
時間を切って止められるようにしている。
標準ライブラリだけで書く（別プロセスの起動を軽く保つため）。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from src.services.feedback_rules import tool_matches

_PROJECT_ROOT = Path(__file__).resolve().parents[2]

TIMEOUT_SEC = 5


def _run(patterns: list[str], name: str) -> list[str]:
    """このモジュールを別プロセスで動かして結果を返す。時間切れは TimeoutExpired、ほかの失敗は OSError。"""
    done = subprocess.run(
        [sys.executable, "-m", __name__], cwd=_PROJECT_ROOT,
        input=json.dumps({"tools": patterns, "name": name}).encode(),
        capture_output=True, timeout=TIMEOUT_SEC, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if done.returncode != 0:
        raise OSError(done.stderr.decode(errors="replace")[-500:])
    return json.loads(done.stdout)


def run_tool_matches(tools: list[str], name: str) -> set[str]:
    """conditionのtoolのうち、ツール名nameに当たるもの。当てられなければ、文字どおりの一致だけ。"""
    literal = {t for t in tools if t == name}
    patterns = sorted({t for t in tools if re.escape(t) != t})
    if not patterns:
        return literal
    try:
        return literal | set(_run(patterns, name))
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        print(f"feedback_tool_match.py: tool patterns not matched: {e}", file=sys.stderr)
        return literal


if __name__ == "__main__":
    request = json.loads(sys.stdin.buffer.read())
    json.dump([t for t in request["tools"] if tool_matches(t, request["name"])], sys.stdout)
