"""askを裁く手元のボード（端末で動くTUI）。

動いているCALMサーバーの /api/asks 系HTTP API（docs/asks-dashboard-api.md）だけを
使い、DBは直接開かない。起動は ``uv run --directory <calmのチェックアウト> python -m src.ask_board``。
使い方は docs/ask-board.md。
"""
