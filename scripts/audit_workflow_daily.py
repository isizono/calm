"""audit_workflow を1回呼び、検出の要約を標準出力に書くCLI（日次ジョブ用）。

稼働中のローカルMCPサーバーをHTTPで呼ぶ。サービスを直接呼ばないのは、サーバーの無い機械で
動かしたときに空のDBを新しく作ってしまうのを避けるため。サーバーの起動もしない。

実例（askの本文など）はログに残さないよう、件数と理由だけを書く。

使い方:
    uv run python scripts/audit_workflow_daily.py            # 見るだけ
    uv run python scripts/audit_workflow_daily.py --record   # 結果を資材とsignalに残す

終了コード: 0=点検できた / 1=ツールがエラーを返した、または結果を保存できなかった /
2=サーバーにつながらない、または古い版で audit_workflow が無い
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from fastmcp import Client  # noqa: E402

from src.http_config import HTTP_HOST, HTTP_PORT  # noqa: E402

DEFAULT_URL = f"http://{HTTP_HOST}:{HTTP_PORT}/mcp"
_TOOL = "audit_workflow"
_TIMEOUT_SEC = 120


async def _call(target: Any, days: int, record: bool) -> dict:
    async with Client(target, timeout=_TIMEOUT_SEC) as client:
        if _TOOL not in {tool.name for tool in await client.list_tools()}:
            raise ConnectionError(f"サーバーに {_TOOL} が無い（古い版で動いている）")
        result = await client.call_tool(_TOOL, {"days": days, "record": record})
    if not isinstance(result.structured_content, dict):
        raise ConnectionError("サーバーの応答を読めない")
    return result.structured_content


def _format(result: dict) -> list[str]:
    window = result["window"]
    lines = [f"{result['generated_at']} UTC 窓{window['days']}日 検出{len(result['findings'])}件"]
    for f in result["findings"]:
        delta = "前回なし" if f["delta_vs_last"] is None else f"{f['delta_vs_last']:+d}"
        lines.append(f"  [{f['severity']}] {f['detector']} {f['count']}件 ({delta}) {f['why']}")
    lines += [f"  [skip] {s['detector']}: {s['reason']}" for s in result["skipped"]]
    recorded = result.get("recorded")
    if recorded is not None and "error" not in recorded:
        lines.append(f"  記録した（signal {len(recorded['signals'])}件）")
    return lines


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--record", action="store_true", help="結果を資材とsignalに残す")
    parser.add_argument("--url", default=DEFAULT_URL)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, target: Any = None) -> int:
    """targetはテストで接続先（FastMCPのインスタンス）を差し替えるための引数。"""
    args = parse_args(argv)

    try:
        result = asyncio.run(_call(target or args.url, args.days, args.record))
    except Exception as e:
        print(f"audit_workflow を呼べなかった: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    if "error" in result:
        print(f"audit_workflow がエラーを返した: {result['error']}", file=sys.stderr)
        return 1
    print("\n".join(_format(result)))
    if args.record and "error" in result.get("recorded", {"error": None}):
        print(f"結果を保存できなかった: {result.get('recorded')}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
