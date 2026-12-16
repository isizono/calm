"""前のaskボードの起動口。TUIのaskタブを開く（``python -m src.cli --tab ask`` と同じ）。"""
from __future__ import annotations

import sys

from src.cli.forward import forward


def main(argv: list[str] | None = None) -> int:
    return forward("ask", "python -m src.ask_board", argv)


if __name__ == "__main__":
    sys.exit(main())
