"""端末から使うCALMの道具（TUIと見回り）。

TUIは動いているCALMサーバーのHTTP API（/api/board・/api/asks 系・/api/activities 系）だけを使い、
DBは直接開かない。起動は ``uv run --directory <calmのチェックアウト> python -m src.cli``。
使い方は docs/tui.md。
"""
