#!/usr/bin/env python3
"""直しの確かめ方の検査: 不具合を直すPRが、直しの動いた跡の確かめ方を版に同梱しているかを検証する。

直しが版に入っても、使っている人の手元で動いたかは分からない。CALMは src/fix_checks/<名前>.yaml を
版と一緒に配り、版が変わった後に作業を開いたClaudeへ渡して確かめさせる(src/services/fix_check_service.py)。

題が `fix:` で始まり、src/・hooks/・skills/ を変えるPRに、足したファイルが1つも無ければエラー終了する。
手元の記録では確かめられない直しは、PR本文の `[no-fix-check: 理由]` の行で外せる。

見るのはファイルが足されたかだけで、中身の形は tests/unit/test_fix_check_files.py が、良し悪しはレビューで見る。

使い方:
    python3 scripts/check_fix_check.py --base <ref> --head <ref>

PRの題と本文は環境変数 CALM_PR_TITLE・CALM_PR_BODY で渡す。CIではbaseブランチ版のこのファイルだけを
取り出して実行するため、標準ライブラリだけで動かし、リポジトリ内の他のモジュールをimportしない。
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

CHECKS_DIR = "src/fix_checks/"
SHIPPED_DIRS = ("src/", "hooks/", "skills/")

_FIX_TITLE_RE = re.compile(r"^\s*fix(?:\([^)]*\))?!?\s*[:：]", re.IGNORECASE)
_COMMENT_RE = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_WAIVER_RE = re.compile(r"^\s*(?:[-*+]\s+)?\[no-fix-check\s*[:：]\s*[^\]\s][^\]]*\]", re.MULTILINE)


def needs_check(title: str, changed: dict[str, str]) -> bool:
    """changedは {パス: gitの変更の種類}。直しのPRで、利用者に届くものを変えているか。"""
    return bool(_FIX_TITLE_RE.match(title)) and any(
        path.startswith(SHIPPED_DIRS) and not path.startswith(CHECKS_DIR) for path in changed
    )


def has_new_check(changed: dict[str, str]) -> bool:
    """既にあるファイルの書き換えは数えない。確かめ済みの名前は、利用者にもう一度出ないため。"""
    return any(
        status == "A" and path.startswith(CHECKS_DIR) and path.endswith(".yaml") for path, status in changed.items()
    )


def is_waived(pr_body: str) -> bool:
    """HTMLコメントの中(雛形の説明文)は読まない。"""
    return bool(_WAIVER_RE.search(_COMMENT_RE.sub("", pr_body)))


def changed_files(repo_root: Path, base: str, head: str) -> dict[str, str]:
    result = subprocess.run(
        ["git", "diff", "--name-status", "--no-renames", "-z", base, head],
        cwd=repo_root, capture_output=True, text=True, encoding="utf-8", check=True,
    )
    parts = result.stdout.split("\0")
    return dict(zip(parts[1::2], parts[0::2], strict=False))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", required=True, help="比較元ref(例: HEAD^1)")
    parser.add_argument("--head", required=True, help="比較先ref(例: HEAD)")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    args = parser.parse_args(argv)

    try:
        changed = changed_files(args.repo_root, args.base, args.head)
    except subprocess.CalledProcessError as e:
        print(f"ERROR: 差分を読めない: {e.stderr.strip()}", file=sys.stderr)
        return 2

    if not needs_check(os.environ.get("CALM_PR_TITLE", ""), changed):
        print("check_fix_check: OK (利用者に届く直しのPRではない)")
        return 0
    if has_new_check(changed):
        print("check_fix_check: OK (確かめ方が同梱されている)")
        return 0
    if is_waived(os.environ.get("CALM_PR_BODY", "")):
        print("check_fix_check: OK (確かめ方を同梱しない理由が書かれている)")
        return 0

    print(
        "FAIL: 不具合を直すPRだが、直しが動いたかの確かめ方が同梱されていない。\n"
        f"{CHECKS_DIR}<英語の名前>.yaml を1つ足し、次の3項目を書くこと(書き方は CONTRIBUTING.md):\n\n"
        "fixes: 何が直るか\ntrace: どの記録・応答に何があれば動いたと言えるか\ntry: 跡が無いときに1回だけ試す手順\n\n"
        "手元の記録や応答では確かめられない直しなら、PR本文に [no-fix-check: 理由] の行を書く"
        "(本文を直すとCIが再実行される)。",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
