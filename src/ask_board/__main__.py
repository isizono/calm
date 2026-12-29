"""askボードの起動口。``python -m src.ask_board [--url URL] [--view open|triage|recent] [--list]``"""
from __future__ import annotations

import argparse
import locale
import logging
import os
import signal
import sys
from pathlib import Path

from src.ask_board import render
from src.ask_board.client import (
    DEFAULT_URL,
    VIEW_LABELS,
    VIEW_OPEN,
    VIEWS,
    AskBoardError,
    AskClient,
    not_in_inbox,
)
from src.ask_board.server_keeper import REPO_ROOT, ServerKeeper, installed_plugin_root

URL_ENV = "CALM_ASK_BOARD_URL"


def installed_board_root(repo_root: Path) -> Path | None:
    """プラグインとしてインストール済みの版のルート。そちらで動かすべきときだけ返す。

    gitチェックアウト等から起動されても、本番に配備されているのはプラグインの
    インストール先なので、ボードもそちらの版で動かす。インストール先が無い・同じ場所・
    venvが無い・まだボードを含まない古い版、ならNone。
    """
    installed = installed_plugin_root(repo_root)
    if installed is None or installed.resolve() == repo_root.resolve():
        return None
    if not (installed / "src" / "ask_board" / "__main__.py").exists():
        return None
    return installed


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m src.ask_board", description="CALMのaskを裁くボード")
    parser.add_argument(
        "--url",
        default=os.environ.get(URL_ENV) or DEFAULT_URL,
        help=f"CALMサーバーのURL（既定: 環境変数 {URL_ENV} か {DEFAULT_URL}）",
    )
    parser.add_argument("--view", choices=VIEWS, default=VIEW_OPEN, help="最初に出す表示")
    parser.add_argument("--list", action="store_true", help="画面を開かず、一覧を文字で出して終わる")
    parser.add_argument(
        "--here",
        action="store_true",
        help="プラグインのインストール先に切り替えず、このチェックアウトのまま動かす（開発用）",
    )
    return parser.parse_args(argv)


def print_list(client: AskClient, view: str, width: int = 100) -> int:
    """一覧を文字で出す。端末の無い所で中身を確かめる用。"""
    result = client.list_asks(view)
    asks = result.get("asks", [])
    print(f"{VIEW_LABELS[view]}: {result.get('total_count', len(asks))}件")
    if result.get("human_waiting"):
        print(f"本人が答える: {result['human_waiting']['total']}件")
    if missing := render.not_in_inbox_label(not_in_inbox(result)):
        print(missing)
    for ask in asks:
        print(render.list_row(ask, width, show_status=True).lstrip())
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
            os.execv(python, [python, "-m", "src.ask_board", "--here", *raw_args])
    locale.setlocale(locale.LC_ALL, "")
    # サーバーを起こすlauncherのログが画面（curses）を汚さないよう、どこにも出さない
    logging.getLogger().addHandler(logging.NullHandler())
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if not args.list and not interactive:
        print("端末で起動して（一覧だけなら --list）", file=sys.stderr)
        return 2
    # 端末ごと閉じられた（SIGHUP）ときも、後片付け（登録の解除）を通して終わる
    for name in ("SIGHUP", "SIGTERM"):
        signum = getattr(signal, name, None)
        if signum is not None:
            signal.signal(signum, _exit_on_signal)
    keeper = ServerKeeper(args.url)
    if keeper.enabled and not keeper.ensure():
        if keeper.can_start:
            print(f"CALMサーバー（{args.url}）を起こせなかった。少し待ってから読み直して", file=sys.stderr)
        else:
            # 本番DBを開くのは配備された版だけにするため、チェックアウトからは起こさない
            print(
                f"CALMサーバー（{args.url}）が動いていない。プラグインのインストール先が見つからないので、"
                "ここからは起こさない。Claude Codeを開くとサーバーも起きる",
                file=sys.stderr,
            )
    client = AskClient(args.url, recover=keeper.ensure)
    keeper.start()
    try:
        if args.list:
            try:
                return print_list(client, args.view)
            except AskBoardError as e:
                print(str(e), file=sys.stderr)
                return 1
        from src.ask_board import app

        app.run(client, args.view)
        return 0
    finally:
        keeper.stop()


if __name__ == "__main__":
    sys.exit(main())
