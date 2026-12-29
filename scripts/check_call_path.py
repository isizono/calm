#!/usr/bin/env python3
"""呼ばれ方の記入検査: MCPツールかhookを足すPRの本文に、それがいつ・どの道で
呼ばれるかが書かれているかを検証する。

足しただけで誰にも呼ばれない道具・hookがそのままマージされるのを防ぐ。base/head
それぞれの src/main.py の `@mcp.tool()` 登録関数と、hooks/hooks.json・
.codex/hooks.json の登録を比べ、headで増えたものがあれば、PR本文の「呼ばれ方」節の
欄がすべて埋まっているかを見る。空の欄があれば、足りない欄を表示してエラー終了する。

見るのは空かどうかだけで、書かれた中身の良し悪しは判定しない(レビューで見る)。
次は対象にしない: 既存のツールへの引数の追加、登録済みのhookスクリプトの中への
処理の追加、同じイベントの中でのmatcherの追加・変更。ツールやhookの改名は、
新しい名前が増えたものとして数える。

判定不能(パース失敗)は警告のみでpassする。

使い方:
    python3 scripts/check_call_path.py --base <ref> --head <ref>

PR本文は環境変数 CALM_PR_BODY で渡す(GitHub Actions では
`${{ github.event.pull_request.body }}`)。

CIではbaseブランチ版のこのファイルだけを取り出して実行するため、標準ライブラリだけで
動かし、リポジトリ内の他のモジュールをimportしない。
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

TOOLS_PATH = "src/main.py"
HOOKS_JSON_PATHS = ("hooks/hooks.json", ".codex/hooks.json")

# .github/PULL_REQUEST_TEMPLATE.md の見出し・欄の名前と揃える
SECTION_TITLE = "呼ばれ方"
FIELDS = ("呼ばれる時", "道", "hookが無い時", "見る日", "動いた印")

_COMMENT_RE = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_FIELD_RE = re.compile(
    r"^\s*(?:[-*+]\s+)?(?:\*\*)?(" + "|".join(map(re.escape, FIELDS)) + r")(?:\*\*)?\s*[:：](.*)$"
)
_HOOK_SCRIPT_RE = re.compile(r"hooks/(\S+\.py)")


# ---------------------------------------------------------------------------
# 増えたツール・hookの検出
# ---------------------------------------------------------------------------


def _is_mcp_tool(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if (
            isinstance(target, ast.Attribute)
            and target.attr == "tool"
            and isinstance(target.value, ast.Name)
            and target.value.id == "mcp"
        ):
            return True
    return False


def extract_tools(source: str) -> set[str]:
    """`@mcp.tool()` で登録された関数名の集合。パースできなければValueError。"""
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        raise ValueError(str(e)) from e
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _is_mcp_tool(node)
    }


def extract_hooks(source: str) -> set[str]:
    """hooks.jsonの登録を `イベント名: スクリプト名` の集合で返す。パースできなければValueError。

    hooks/*.py を指さない登録は、コマンド全体を名前の代わりにする。
    """
    data = json.loads(source)
    hooks: set[str] = set()
    try:
        for event, blocks in data.get("hooks", {}).items():
            for block in blocks:
                for entry in block.get("hooks", []):
                    command = " ".join([entry.get("command", ""), *entry.get("args", [])])
                    for name in _HOOK_SCRIPT_RE.findall(command) or [command]:
                        hooks.add(f"{event}: {name}")
    except (AttributeError, TypeError) as e:
        raise ValueError(f"hooks.jsonの形が想定と違う: {e}") from e
    return hooks


def git_show(repo_root: Path, ref: str, path: str) -> str:
    """refの時点のファイルの中身。その時点に無ければ空文字。"""
    result = subprocess.run(
        ["git", "show", f"{ref}:{path}"],
        cwd=repo_root,
        capture_output=True,
        text=True, encoding="utf-8",
    )
    return result.stdout if result.returncode == 0 else ""


def collect(repo_root: Path, ref: str) -> tuple[set[str], set[str]]:
    """refの時点の (ツール名, hookの登録) を返す。Claude Code用とCodex用のhookは合わせて数える。"""
    tools = extract_tools(git_show(repo_root, ref, TOOLS_PATH))
    hooks: set[str] = set()
    for path in HOOKS_JSON_PATHS:
        source = git_show(repo_root, ref, path)
        if source:
            hooks |= extract_hooks(source)
    return tools, hooks


# ---------------------------------------------------------------------------
# PR本文の欄
# ---------------------------------------------------------------------------


def parse_fields(pr_body: str) -> dict[str, str]:
    """「呼ばれ方」節の欄を `{欄の名前: 書かれた内容}` で返す。HTMLコメントは読まない。

    欄の行の後ろに続く行(字下げした箇条書き等)も、次の欄か節の終わりまでその欄の内容とする。
    """
    values: dict[str, str] = {}
    section_level = 0
    current: str | None = None
    for line in _COMMENT_RE.sub("", pr_body).splitlines():
        heading = _HEADING_RE.match(line)
        if heading:
            level = len(heading.group(1))
            if heading.group(2) == SECTION_TITLE:
                section_level, current = level, None
                continue
            if section_level and level <= section_level:
                section_level, current = 0, None
        if not section_level:
            continue
        field = _FIELD_RE.match(line)
        if field:
            current = field.group(1)
            line = field.group(2)
        if current:
            values[current] = f"{values.get(current, '')}\n{line}".strip()
    return values


def missing_fields(pr_body: str) -> list[str]:
    """空の欄(節や欄ごと無いものを含む)。文字も数字も無い `-` だけのような値も空とみなす。"""
    values = parse_fields(pr_body)
    return [name for name in FIELDS if not re.search(r"[^\W_]", values.get(name, ""))]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", required=True, help="比較元ref(例: HEAD^1)")
    parser.add_argument("--head", required=True, help="比較先ref(例: HEAD)")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    args = parser.parse_args(argv)

    for ref in (args.base, args.head):
        # git_showは「ファイルが無い」と「refが無い」を区別しないので、先にrefを確かめる
        verify = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            cwd=args.repo_root,
            capture_output=True,
        )
        if verify.returncode != 0:
            print(f"ERROR: ref '{ref}' が見つからない", file=sys.stderr)
            return 2

    try:
        base_tools, base_hooks = collect(args.repo_root, args.base)
        head_tools, head_hooks = collect(args.repo_root, args.head)
    except ValueError as e:
        print(f"WARNING: ツール・hookの登録を読めないため検査をスキップした: {e}", file=sys.stderr)
        return 0

    added = [f"ツール {name}" for name in sorted(head_tools - base_tools)]
    added += [f"hook {name}" for name in sorted(head_hooks - base_hooks)]
    if not added:
        print("check_call_path: OK (増えたツール・hookなし)")
        return 0

    missing = missing_fields(os.environ.get("CALM_PR_BODY", ""))
    if not missing:
        print("check_call_path: OK (増えたツール・hookの呼ばれ方が記入されている)")
        for name in added:
            print(f"  - {name}")
        return 0

    print("FAIL: このPRは次のツール・hookを足しているが、PR本文に呼ばれ方の記入が足りない:", file=sys.stderr)
    for name in added:
        print(f"  - {name}", file=sys.stderr)
    print(f"空の欄: {'、'.join(missing)}", file=sys.stderr)
    print(
        f"PR本文に次の形の節を置き、すべての欄を埋めること(本文を直すとCIが再実行される)。"
        f"各欄の意味は .github/PULL_REQUEST_TEMPLATE.md を参照:\n\n## {SECTION_TITLE}\n",
        file=sys.stderr,
    )
    for name in FIELDS:
        print(f"- {name}: ", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
