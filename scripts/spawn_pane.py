#!/usr/bin/env python3
"""子セッション・相談役を、tmuxの新しいウィンドウに対話セッションとして起こす。

ベータ機能 panes（src/beta.py。CALM_BETAにpanesを入れたときだけ動く）。
子・相談役はペインの対話セッションが正で、バックグラウンド（claude --bg）は
単発の作業役に限る。ペインの子は報告のあとも対話セッションとして残るので、
窓口がSendMessageで続きを頼めるし、人がそのペインで直接話すこともできる。

使い方:
    uv run python scripts/spawn_pane.py --name <ウィンドウ名> --cwd <作業ツリー> \
        --prompt-file <依頼文のファイル> [--model opus]

依頼文は scripts/bg_dispatch.py が作るものをファイルに書いて渡す。起こした
ペインのidをJSONで標準出力に出す。生きているかどうかは、子がcheck_inした
あとはget_sessionsで見る（このスクリプトは起こすだけで、見張らない）。

tmuxの中で動いている窓口からだけ使える（$TMUXが無ければ断る）。起こした
ウィンドウは窓口と同じtmuxセッションに足され、人が切り替えて覗ける。
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

_project_root = Path(__file__).resolve().parents[1]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from src.beta import is_enabled  # noqa: E402

BETA_FEATURE = "panes"
SUBPROCESS_TIMEOUT_SEC = 10.0


def build_pane_command(prompt: str, model: str | None = None) -> str:
    """ペインで実行するシェルコマンド。execでclaude自身をペインの主にする。

    依頼文はClaudeが書くので、人の言葉として控えないよう印を付ける（hooks/human_words_hook.py）。
    """
    parts = ["exec", "env", "CALM_ORDERED_WINDOW=1", "claude"]
    if model:
        parts += ["--model", model]
    parts.append(prompt)
    return shlex.join(parts)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="子セッション・相談役をtmuxのペインで起こす（ベータ機能panes）")
    parser.add_argument("--name", required=True, help="tmuxのウィンドウ名（子の短い名前）")
    parser.add_argument("--cwd", required=True, help="起動するディレクトリ（子の作業ツリー）")
    parser.add_argument("--prompt-file", required=True, help="最初に渡す依頼文のファイル")
    parser.add_argument("--model", default=None, help="claudeに渡す--model（省略時はclaudeの既定）")
    return parser.parse_args(argv)


def _fail(message: str) -> int:
    print(f"エラー: {message}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if not is_enabled(BETA_FEATURE):
        return _fail(
            "ペインで子を起こすのはベータ機能です。CALM_BETAにpanesを入れたときだけ使えます"
            "（docs/setup.mdの「ベータ機能」）。使えないときは、単発の作業ならbgで振ってください"
        )
    if not os.environ.get("TMUX"):
        return _fail("tmuxの中で動いている窓口からだけ使えます")
    if not Path(args.cwd).is_dir():
        return _fail(f"起動するディレクトリがありません: {args.cwd}")
    try:
        prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    except OSError as e:
        return _fail(f"依頼文を読めません: {e}")
    if not prompt.strip():
        return _fail("依頼文が空です")

    try:
        result = subprocess.run(
            [
                "tmux", "new-window", "-d", "-P", "-F", "#{pane_id}",
                "-n", args.name, "-c", args.cwd,
                build_pane_command(prompt, args.model),
            ],
            check=True, capture_output=True, text=True, encoding="utf-8", timeout=SUBPROCESS_TIMEOUT_SEC,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError) as e:
        return _fail(f"tmuxのウィンドウを開けませんでした: {e}")

    print(json.dumps({"pane_id": result.stdout.strip(), "window": args.name}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
