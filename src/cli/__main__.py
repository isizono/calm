"""TUIの起動口。

``python -m src.cli [--tab now|graph|ask|list] [--url URL] [--list] [--here] [--ascii]``
"""
from __future__ import annotations

import argparse
import locale
import logging
import os
import signal
import sys
from pathlib import Path

from src.cli.core.client import DEFAULT_URL, CalmClient, CalmError
from src.cli.core.model import Snapshot, stop_label
from src.cli.core.server_keeper import REPO_ROOT, ServerKeeper, installed_plugin_root
from src.cli.core.text import plain, summarize, truncate
from src.cli.core.work import VIEW_LABELS, ListState
from src.cli.core.workview import row_line

URL_ENV = "CALM_TUI_URL"
# 前の作業ボード・askボードの環境変数も読む（どちらかを設定していた人がそのまま使えるように）
FALLBACK_URL_ENVS = ("CALM_ASK_BOARD_URL", "CALM_WORK_BOARD_URL")
TABS = ("now", "graph", "ask", "list")


def default_url() -> str:
    for name in (URL_ENV, *FALLBACK_URL_ENVS):
        value = os.environ.get(name)
        if value:
            return value
    return DEFAULT_URL


def installed_cli_root(repo_root: Path) -> Path | None:
    """プラグインとしてインストール済みの版のルート。そちらで動かすべきときだけ返す。

    gitチェックアウト等から起動されても、本番に配備されているのはプラグインのインストール先
    なので、TUIもそちらの版で動かす。インストール先が無い・同じ場所・venvが無い・まだこの
    TUIを含まない古い版、ならNone。
    """
    installed = installed_plugin_root(repo_root)
    if installed is None or installed.resolve() == repo_root.resolve():
        return None
    if not (installed / "src" / "cli" / "__main__.py").exists():
        return None
    return installed


def build_parser(prog: str = "python -m src.cli") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description="CALMの作業・グラフ・askを1つの画面で見て答える")
    parser.add_argument("--tab", choices=TABS, default="now", help="最初に開くタブ")
    parser.add_argument(
        "--url",
        default=default_url(),
        help=f"CALMサーバーのURL（既定: 環境変数 {URL_ENV} か {DEFAULT_URL}）",
    )
    parser.add_argument("--list", action="store_true", help="画面を開かず、そのタブの中身を文字で出して終わる")
    parser.add_argument("--ascii", action="store_true", help="幅のずれる記号を英数記号にする（罫線や◐が崩れる端末向け）")
    parser.add_argument(
        "--here",
        action="store_true",
        help="プラグインのインストール先に切り替えず、このチェックアウトのまま動かす（開発用）",
    )
    return parser


def print_list(client: CalmClient, tab: str, width: int = 110) -> int:
    """タブの中身を文字で出す。端末の無い所で中身を確かめる用。"""
    data = client.snapshot(include_resting=False)
    snapshot = Snapshot(data)
    if tab == "list":
        state = ListState()
        state.set_board(data)
        print(f"{VIEW_LABELS[state.view]}: {len(state.rows)}件")
        for row in state.rows:
            print(plain(row_line(state.items[row.id], width, labels=state.kind_labels)).rstrip())
        return 0
    if tab == "ask":
        print(f"回答待ち: {snapshot.ask_counts.get('open', len(snapshot.asks))}件")
        for ask in snapshot.asks:
            unblocks = ask.get("unblocks") or 0
            tail = f"  ⇢{unblocks}" if unblocks else ""
            print(f"#{ask.get('id_raw')}  {truncate(summarize(str(ask.get('question') or '')), width - 20)}{tail}")
        return 0
    if tab == "graph":
        orchs = snapshot.orchs()
        print(f"統合: {len(orchs)}件")
        for orch in orchs:
            chain = "".join(c.text for c in snapshot.chain(orch["id"]))
            print(f"#{orch['id']}  {truncate(str(orch.get('title') or ''), 40)}  {chain}")
        return 0
    queue = snapshot.home_queue()
    print(f"あなたの番: {len(queue)}件")
    for q in queue:
        tail = f"  ⇢{q.unblocks}" if q.unblocks else ""
        print(f"  {truncate(q.title, width - 20)}{tail}")
    stuck = snapshot.stuck_elsewhere()
    print(f"Claude・外部の番で止まってる: {len(stuck)}件")
    for act in stuck:
        print(f"  #{act['id']}  {truncate(str(act.get('title') or ''), 40)}  {stop_label(act)}")
    return 0


def _exit_on_signal(signum: int, frame: object) -> None:
    raise SystemExit(128 + signum)


def main(argv: list[str] | None = None, *, prog: str = "python -m src.cli") -> int:
    raw_args = sys.argv[1:] if argv is None else argv
    args = build_parser(prog).parse_args(raw_args)
    if not args.here:
        installed = installed_cli_root(REPO_ROOT)
        if installed is not None:
            python = str(installed / ".venv" / "bin" / "python")
            os.chdir(installed)
            os.execv(python, [python, "-m", "src.cli", "--here", *raw_args])
    locale.setlocale(locale.LC_ALL, "")
    # サーバーを起こすlauncherのログが画面を汚さないよう、どこにも出さない
    logging.getLogger().addHandler(logging.NullHandler())
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if not args.list and not interactive:
        print("端末で起動して（中身だけなら --list）", file=sys.stderr)
        return 2
    # 端末ごと閉じられた（SIGHUP）ときも、後片付け（登録の解除）を通して終わる
    for name in ("SIGHUP", "SIGTERM"):
        signum = getattr(signal, name, None)
        if signum is not None:
            signal.signal(signum, _exit_on_signal)
    keeper = ServerKeeper(args.url, name="tui")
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
    client = CalmClient(args.url, recover=keeper.ensure)
    keeper.start()
    try:
        if args.list:
            try:
                return print_list(client, args.tab)
            except CalmError as e:
                print(str(e), file=sys.stderr)
                return 1
        from src.cli.tui import app

        app.run(client, tab=args.tab, ascii=args.ascii)
        return 0
    finally:
        keeper.stop()


if __name__ == "__main__":
    sys.exit(main())
