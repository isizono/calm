"""TUIの起動口。

``python -m src.cli [--tab dashboard|graph|asks|list] [--url URL] [--list] [--here] [--ascii] [--check-mouse]``

前の名前（now・ask）も受け付けて、dashboard・asks として開く。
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
from src.cli.core.graph import board_columns, board_stop
from src.cli.core.model import Snapshot, display_title
from src.cli.core.server_keeper import REPO_ROOT, ServerKeeper, installed_plugin_root
from src.cli.core.text import plain, summarize, truncate
from src.cli.core.work import FOLD_ROW, STALE_DAYS, VIEW_LABELS, ListState
from src.cli.core.workview import row_line

URL_ENV = "CALM_TUI_URL"
# 前の作業ボード・askボードの環境変数も読む（どちらかを設定していた人がそのまま使えるように）
FALLBACK_URL_ENVS = ("CALM_ASK_BOARD_URL", "CALM_WORK_BOARD_URL")
TABS = ("dashboard", "graph", "asks", "list")
# 前のタブ名 → 今のタブ名（前の起動口や手の癖のまま使えるように）
TAB_ALIASES = {"now": "dashboard", "ask": "asks"}


def tab_name(value: str) -> str:
    name = TAB_ALIASES.get(value, value)
    if name not in TABS:
        raise argparse.ArgumentTypeError(f"choose from {', '.join(TABS)}")
    return name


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
    parser.add_argument("--tab", type=tab_name, default="dashboard", metavar="{" + ",".join(TABS) + "}", help="最初に開くタブ")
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
    parser.add_argument(
        "--check-mouse",
        action="store_true",
        help="画面を開かず、この端末からマウスのクリックが届くかを確かめる（クリックが効かないとき用）",
    )
    return parser


def print_list(client: CalmClient, tab: str, width: int = 110) -> int:
    """タブの中身を文字で出す。端末の無い所で中身を確かめる用。"""
    data = client.snapshot(include_resting=False)
    snapshot = Snapshot(data)
    if tab == "list":
        state = ListState()
        state.set_board(data)
        print(f"{VIEW_LABELS[state.view]}: {state.view_count(state.view)}")
        for row in state.rows:
            if row.id == FOLD_ROW:
                print(f"{state.folded} more untouched for {STALE_DAYS}+ days")
                continue
            print(plain(row_line(state.items[row.id], width, labels=state.kind_labels)).rstrip())
        return 0
    if tab == "asks":
        print(f"Open asks: {snapshot.ask_counts.get('open', len(snapshot.asks))}")
        for ask in snapshot.asks:
            print(f"#{ask.get('id_raw')}  {truncate(summarize(str(ask.get('question') or '')), width - 20)}")
        return 0
    if tab == "graph" and not snapshot.integrated:
        recent, old = snapshot.open_work()
        for title, _style, acts in board_columns(snapshot, [a["id"] for a in recent]):
            print(f"{title}: {len(acts)}")
            for act in acts:
                print(f"  #{act['id']}  {truncate(display_title(act, mark=True), 40)}  {board_stop(act)}")
        if old:
            print(f"{len(old)} more untouched for {STALE_DAYS}+ days")
        return 0
    if tab == "graph":
        orchs = snapshot.orchs()
        print(f"Orchestrations: {len(orchs)}")
        for orch in orchs:
            chain = "".join(c.text for c in snapshot.chain(orch["id"]))
            print(f"#{orch['id']}  {truncate(display_title(orch), 40)}  {chain}")
        return 0
    asks = snapshot.your_asks()
    print(f"Asks: {len(asks)}")
    for q in asks:
        print(f"  {truncate(q.title, width - 20)}")
    if not snapshot.integrated:
        recent, old = snapshot.open_work()
        print(f"Work: {len(recent)}")
        for act in recent:
            print(f"  #{act['id']}  {truncate(display_title(act, mark=True), 40)}  {act.get('last_touch_at') or ''}")
        if old:
            print(f"  {len(old)} more untouched for {STALE_DAYS}+ days")
        return 0
    tasks, old_tasks = snapshot.split_tasks()
    print(f"Your tasks: {len(tasks) + len(old_tasks)}")
    for q in tasks:
        print(f"  {truncate(q.title, width - 20)}")
    if old_tasks:
        print(f"  {len(old_tasks)} more waiting for {STALE_DAYS}+ days")
    recent, more = snapshot.standalone_recent()
    print(f"Other work: {len(recent) + more}")
    for act in recent:
        print(f"  #{act['id']}  {truncate(display_title(act, mark=True), 40)}  {act.get('last_touch_at') or ''}")
    return 0


def _exit_on_signal(signum: int, frame: object) -> None:
    raise SystemExit(128 + signum)


def main(argv: list[str] | None = None, *, prog: str = "python -m src.cli") -> int:
    raw_args = sys.argv[1:] if argv is None else argv
    args = build_parser(prog).parse_args(raw_args)
    if args.check_mouse:
        # サーバーにもインストール先の版にも用が無いので、ここで確かめて終わる
        from src.cli.core import mouse_check

        return mouse_check.run()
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
        print("Run this in a terminal (or use --list for plain text)", file=sys.stderr)
        return 2
    # 端末ごと閉じられた（SIGHUP）ときも、後片付け（登録の解除）を通して終わる
    for name in ("SIGHUP", "SIGTERM"):
        signum = getattr(signal, name, None)
        if signum is not None:
            signal.signal(signum, _exit_on_signal)
    keeper = ServerKeeper(args.url, name="tui")
    if keeper.enabled and not keeper.ensure():
        if keeper.can_start:
            print(f"Could not start the CALM server ({args.url}). Wait a moment, then reload", file=sys.stderr)
        else:
            # 本番DBを開くのは配備された版だけにするため、チェックアウトからは起こさない
            print(
                f"The CALM server ({args.url}) is not running. The installed plugin was not found, "
                "so it is not started from here. Opening Claude Code starts the server",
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
