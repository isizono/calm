"""作業ボードの起動口。``python -m src.work_board [--url URL] [--view stuck|tree|all] [--list]``"""
from __future__ import annotations

import argparse
import locale
import logging
import os
import signal
import sys
from pathlib import Path

from src.ask_board.server_keeper import REPO_ROOT, ServerKeeper, installed_plugin_root
from src.work_board import render
from src.work_board.client import DEFAULT_URL, BoardError, WorkClient
from src.work_board.state import VIEW_LABELS, VIEW_STUCK, VIEW_TREE, VIEWS, BoardState

URL_ENV = "CALM_WORK_BOARD_URL"


def installed_board_root(repo_root: Path) -> Path | None:
    """プラグインとしてインストール済みの版のルート。そちらで動かすべきときだけ返す（askボードと同じ考え方）。"""
    installed = installed_plugin_root(repo_root)
    if installed is None or installed.resolve() == repo_root.resolve():
        return None
    if not (installed / "src" / "work_board" / "__main__.py").exists():
        return None
    return installed


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m src.work_board", description="作業の止まり場所を見るボード")
    parser.add_argument(
        "--url",
        default=os.environ.get(URL_ENV) or DEFAULT_URL,
        help=f"CALMサーバーのURL（既定: 環境変数 {URL_ENV} か {DEFAULT_URL}）",
    )
    parser.add_argument("--view", choices=VIEWS, default=VIEW_STUCK, help="最初に出す表示")
    parser.add_argument("--resting", action="store_true", help="寝かせ・棚上げの作業も出す")
    parser.add_argument("--list", action="store_true", help="画面を開かず、一覧を文字で出して終わる")
    parser.add_argument(
        "--here",
        action="store_true",
        help="プラグインのインストール先に切り替えず、このチェックアウトのまま動かす（開発用）",
    )
    return parser.parse_args(argv)


def print_list(client: WorkClient, view: str, include_resting: bool, width: int = 110) -> int:
    """一覧を文字で出す。端末の無い所で中身を確かめる用。"""
    state = BoardState(view=view, include_resting=include_resting)
    state.set_board(client.board(include_resting))
    human = f"  本人が答える: {state.human_total}件" if state.human_total is not None else ""
    print(f"{VIEW_LABELS[view]}: {len(state.rows)}件{human}")
    for row in state.rows:
        item = state.items[row.id]
        line = render.row_line(item, row, width, tree=view == VIEW_TREE, labels=state.kind_labels)
        print(render.plain(line).rstrip())
    return 0


def _exit_on_signal(signum: int, frame: object) -> None:
    raise SystemExit(128 + signum)


def main(argv: list[str] | None = None) -> int:
    raw_args = sys.argv[1:] if argv is None else argv
    args = _parse_args(raw_args)
    if not args.here:
        installed = installed_board_root(REPO_ROOT)
        if installed is not None:
            python = str(installed / ".venv" / "bin" / "python")
            os.chdir(installed)
            os.execv(python, [python, "-m", "src.work_board", "--here", *raw_args])
    locale.setlocale(locale.LC_ALL, "")
    logging.getLogger().addHandler(logging.NullHandler())
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if not args.list and not interactive:
        print("端末で起動して（一覧だけなら --list）", file=sys.stderr)
        return 2
    for name in ("SIGHUP", "SIGTERM"):
        signum = getattr(signal, name, None)
        if signum is not None:
            signal.signal(signum, _exit_on_signal)
    keeper = ServerKeeper(args.url, name="work-board")
    if keeper.enabled and not keeper.ensure():
        if keeper.can_start:
            print(f"CALMサーバー（{args.url}）を起こせなかった。少し待ってから読み直して", file=sys.stderr)
        else:
            print(
                f"CALMサーバー（{args.url}）が動いていない。プラグインのインストール先が見つからないので、"
                "ここからは起こさない。Claude Codeを開くとサーバーも起きる",
                file=sys.stderr,
            )
    client = WorkClient(args.url, recover=keeper.ensure)
    keeper.start()
    try:
        if args.list:
            try:
                return print_list(client, args.view, args.resting)
            except BoardError as e:
                print(str(e), file=sys.stderr)
                return 1
        from src.work_board import app

        app.run(client, args.view, args.resting, args.url)
        return 0
    finally:
        keeper.stop()


if __name__ == "__main__":
    sys.exit(main())
