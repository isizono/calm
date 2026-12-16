"""前の作業ボードの起動口。TUIの一覧タブを開く（``python -m src.cli --tab list`` と同じ）。"""
from __future__ import annotations

import sys

from src.cli.forward import forward


def main(argv: list[str] | None = None) -> int:
    return forward("list", "python -m src.work_board", argv)


if __name__ == "__main__":
    sys.exit(main())
