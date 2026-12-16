"""前の作業ボード・askボードの起動口から、TUIの決まったタブを開く。

前の起動口で使えた --url・--list・--here はそのまま渡す。--view・--resting は前の画面の
表示の選び方なので、受け取るだけで使わない（TUIでは開いてからタブの中で切り替える）。
"""
from __future__ import annotations

import argparse
import sys

from src.cli import __main__ as cli


def forward(tab: str, prog: str, argv: list[str] | None = None) -> int:
    raw = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(prog=prog, description=f"TUI（python -m src.cli）の{tab}タブを開く")
    parser.add_argument("--url", default=None)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--here", action="store_true")
    parser.add_argument("--ascii", action="store_true")
    parser.add_argument("--view", default=None, help="前の画面の名残。受け取るだけで使わない")
    parser.add_argument("--resting", action="store_true", help="前の画面の名残。受け取るだけで使わない")
    args = parser.parse_args(raw)
    forwarded = ["--tab", tab]
    if args.url:
        forwarded += ["--url", args.url]
    for flag in ("list", "here", "ascii"):
        if getattr(args, flag):
            forwarded.append(f"--{flag}")
    return cli.main(forwarded)
