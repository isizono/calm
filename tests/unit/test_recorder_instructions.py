"""記録役の指示文と実際のMCPツール仕様の整合性lint。

記録役はツールのスキーマを読み込まずに呼ぶため、指示文が必須引数の唯一の情報源になる。
"""
from pathlib import Path

from tests.helpers import all_tool_schemas

_INSTRUCTIONS = Path(__file__).resolve().parents[2] / "hooks" / "recorder_instructions.md"


def test_add_material_required_args_are_listed():
    lines = [
        line
        for line in _INSTRUCTIONS.read_text(encoding="utf-8").splitlines()
        if "`add_material` の必須引数" in line
    ]
    assert len(lines) == 1

    required = all_tool_schemas()["add_material"]["required"]
    missing = [name for name in required if f"`{name}`" not in lines[0]]
    assert not missing
