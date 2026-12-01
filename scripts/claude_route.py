#!/usr/bin/env python3
"""層（ルート）を指定してclaudeを起動する。

`claude_route.py simple -- --bg "依頼文"` のように、層の名前と、そのあとに
claudeへ渡す引数を並べる。層のモデルを`--model`で、接続先の環境変数を
`--settings`（本人だけが読めるファイル）で足してからclaudeに置き換わる。
層・設定ファイルの書き方は docs/model-routes.md、層を引く実装は
src/infra/model_routes.py にある。

- `--print`: 起動せず、組み立てたコマンドを1行で出す（確かめる用）
- `--show`: 起動せず、層がどう決まったか（モデル・接続先の変数名・出どころ）をJSONで出す。
  変数の値は出さない（認証トークンが入りうるため）

claudeへ渡す引数に`--model`か`--settings`があると、層の指定と食い違うので起動しない。
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from pathlib import Path

_project_root = Path(__file__).resolve().parents[1]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from hooks.recorder_watch import _write_json_atomic  # noqa: E402
from src.infra.model_routes import (  # noqa: E402
    ModelRouteError,
    Route,
    load_route,
    model_args,
)

# 層ごとの接続先を渡すsettingsファイルの置き場。記録役の実行ディレクトリと同じ
# ~/.claude/.claude-code-memory 配下に置く。
ROUTE_SETTINGS_DIR = Path.home() / ".claude" / ".claude-code-memory" / "model_routes"

_CONFLICTING_FLAGS = ("--model", "--settings")


def _conflicting_flag(claude_args: list[str]) -> str | None:
    for arg in claude_args:
        if arg == "--":
            # claude側の引数の終わり以降はプロンプト等なので見ない
            return None
        for flag in _CONFLICTING_FLAGS:
            if arg == flag or arg.startswith(flag + "="):
                return flag
    return None


def write_route_settings(route: Route, settings_dir: Path | None = None) -> Path | None:
    """接続先の環境変数をsettingsファイルに書き、そのパスを返す。envが空ならNone。

    `_write_json_atomic`はmkstemp経由なので、本人だけが読める権限で書かれる。
    """
    if not route.env:
        return None
    path = (settings_dir or ROUTE_SETTINGS_DIR) / f"{route.name}.settings.json"
    _write_json_atomic(path, {"env": route.env}, indent=2)
    return path


def build_command(route: Route, claude_args: list[str], settings_path: Path | None) -> list[str]:
    command = ["claude", *model_args(route)]
    if settings_path is not None:
        command += ["--settings", str(settings_path)]
    return command + claude_args


def describe(route: Route) -> dict:
    return {
        "route": route.name,
        "model": route.model,
        "env_keys": sorted(route.env),
        "source": route.source,
    }


def _parse_args(argv: list[str] | None) -> tuple[argparse.Namespace, list[str]]:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--" in argv:
        i = argv.index("--")
        own, claude_args = argv[:i], argv[i + 1 :]
    else:
        own, claude_args = argv, []
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("route", help="層の名前（recorder / simple / normal / hard、または設定ファイルに書いた名前）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--print", action="store_true", help="起動せず、組み立てたコマンドを出す")
    mode.add_argument("--show", action="store_true", help="起動せず、層の決まり方をJSONで出す")
    return parser.parse_args(own), claude_args


def main(argv: list[str] | None = None) -> int:
    args, claude_args = _parse_args(argv)
    try:
        route = load_route(args.route)
    except ModelRouteError as e:
        print(f"claude_route: {e}", file=sys.stderr)
        return 2

    if args.show:
        print(json.dumps(describe(route), ensure_ascii=False))
        return 0

    conflict = _conflicting_flag(claude_args)
    if conflict:
        print(
            f"claude_route: claudeへの引数に {conflict} がある。モデルと接続先は層 {route.name!r} の設定で決めるので外す",
            file=sys.stderr,
        )
        return 2

    settings_path = write_route_settings(route)
    command = build_command(route, claude_args, settings_path)
    if args.print:
        print(" ".join(shlex.quote(part) for part in command))
        return 0
    os.execvp(command[0], command)
    return 0  # pragma: no cover  execvpは戻らない


if __name__ == "__main__":
    sys.exit(main())
