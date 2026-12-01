"""記録役の指示文と実際のMCPツール仕様の整合性lint。

記録役はツールのスキーマを読み込まずに呼ぶため、指示文が必須引数の唯一の情報源になる。
"""
from pathlib import Path

import pytest

from tests.helpers import all_tool_schemas

_INSTRUCTIONS = Path(__file__).resolve().parents[2] / "hooks" / "recorder_instructions.md"


@pytest.mark.parametrize("tool", ["add_logs", "add_material", "add_relation"])
def test_recording_tool_required_args_are_listed(tool):
    # ツールの項目は「- `ツール名`」で始まる箇条書き1行
    items = [
        line
        for line in _INSTRUCTIONS.read_text(encoding="utf-8").splitlines()
        if line.lstrip().startswith(f"- `{tool}`")
    ]
    assert len(items) == 1

    required = all_tool_schemas()[tool]["required"]
    missing = [name for name in required if f"`{name}`" not in items[0]]
    assert not missing
