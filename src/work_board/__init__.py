"""作業の止まり場所を見る手元のボード（端末で動くTUI）。

動いているCALMサーバーの /api/activities/board 系HTTP API（docs/work-board.md）だけを
使い、DBは直接開かない。起動は ``uv run --directory <calmのチェックアウト> python -m src.work_board``。
"""
