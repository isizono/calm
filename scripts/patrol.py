"""見回りの1段目を1回動かすCLI（定期ジョブ用）。

手元で動いているCALMサーバーの止まり方の一覧を読み、理由がまだ書かれていない「ただ触られて
いない」作業を、OpenAI互換のチャットAPI（LAN内のllama-serverなど）で分類して理由を書き置く。
何を見て何を書くかは src/cli/patrol.py を参照。サーバーの起動はしない。

LLMの宛先は --llm-url か環境変数 CALM_PATROL_LLM_URL（例: http://192.0.2.10:8080）。
無ければ分類を待っている件数を数えるだけで終わる。最初にLLMの機械へ数秒でつながるかを確かめ、
つながらなければすぐ終わる。分類の途中でLLMにつながらないと分かった時点でも
その回の分類をやめる（それまでに書いた分は残る。残りは次の回で拾い直す）。

同じ回に、共有意識（セッションの目印・突き合わせ・知らせ）が黙って壊れていないかも確かめる。
直近24時間にツールを呼んだlauncherのセッションがあるのに目印が1つも無いランタイム、書き込み・
突き合わせ・届けの失敗、作業フォルダを読めない回が過半数のランタイムを挙げる（LLMは使わない。
規則は src/services/shared_awareness_health.py）。挙がった異常は出力に書き、--dry-run でなければ
CALMのシグナル（machine_error）にも書く。

使い方:
    uv run python scripts/patrol.py --dry-run            # 分類だけして書かない
    uv run python scripts/patrol.py                      # 分類して書く

終了コード: 0=回った（LLMに届かなかった回・読んだ後に動いた作業を飛ばした回・共有意識の異常を
挙げた回も含む） / 1=分類か書き込みに失敗した作業がある、または共有意識を確かめられなかった /
2=止まり方の一覧を読めない（サーバーにつながらない・サーバーがエラーを返した）か、引数の誤り
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from src.cli import patrol  # noqa: E402
from src.cli.core.client import DEFAULT_URL  # noqa: E402
from src.cli.core.client import CalmClient as WorkClient  # noqa: E402
from src.cli.core.client import CalmError as BoardError  # noqa: E402

_LLM_URL_ENV = "CALM_PATROL_LLM_URL"
_LLM_MODEL_ENV = "CALM_PATROL_LLM_MODEL"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--url", default=DEFAULT_URL, help="CALMサーバー")
    parser.add_argument("--llm-url", default=os.environ.get(_LLM_URL_ENV), help=f"既定は ${_LLM_URL_ENV}")
    parser.add_argument("--llm-model", default=os.environ.get(_LLM_MODEL_ENV), help=f"既定は ${_LLM_MODEL_ENV}")
    parser.add_argument("--limit", type=int, default=patrol.DEFAULT_LIMIT, help="1回に分類する件数")
    parser.add_argument("--include-backlog", action="store_true",
                        help="orchが振るのを待っていない未着手（人が決める積み残し）も分類する")
    parser.add_argument("--dry-run", action="store_true", help="分類だけして書かない")
    return parser.parse_args(argv)


def format_outcome(outcome: patrol.Outcome, llm_url: str | None, dry_run: bool) -> list[str]:
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    head = f"{stamp} 分類待ち{outcome.targets}件"
    if llm_url is None:
        return [head + " LLMの宛先が無いので数えただけ"]
    head += f" 分類{len(outcome.classified)}件" + ("（書いていない）" if dry_run else "")
    if outcome.skipped:
        head += f" 飛ばした{len(outcome.skipped)}件"
    if outcome.failed:
        head += f" 失敗{len(outcome.failed)}件"
    if outcome.llm_unreachable is not None:
        head += f" LLMに届かない: {outcome.llm_unreachable}"
    lines = [head]
    lines += [f"  #{c['id']} {c['category']} ({c['holder']}) {c['reason']}" for c in outcome.classified]
    lines += [f"  #{k['id']} 飛ばした: {k['why']}" for k in outcome.skipped]
    lines += [f"  #{f['id']} 失敗: {f['why']}" for f in outcome.failed]
    return lines


def format_health(health: patrol.HealthOutcome, dry_run: bool) -> list[str]:
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if health.error is not None:
        return [f"{stamp} 共有意識を確かめられなかった: {health.error}"]
    seen = "、".join(
        f"{r['harness']} launcher{r.get('launcher_sessions', 0)}・リモート{r.get('remote_sessions', 0)}"
        for r in health.runtimes
        if r.get("launcher_sessions") or r.get("remote_sessions")
    ) or "なし"
    head = f"{stamp} 共有意識: 24時間に動いたセッション {seen}"
    if not health.alarms:
        return [head + " 異常なし"]
    head += f" 異常{len(health.alarms)}件" + ("（シグナルに書いていない）" if dry_run else "")
    lines = [head]
    for alarm in health.alarms:
        lines.append(f"  [{alarm.get('kind')}] {alarm.get('summary')}")
        lines.append(f"    {alarm.get('detail')}")
    lines += [f"  シグナルに書かなかった（直近に片付け済み）: {w['summary']}" for w in health.signals if w.get("skipped")]
    return lines


def main(argv: list[str] | None = None, api: patrol.BoardApi | None = None, llm: patrol.Llm | None = None) -> int:
    """api・llmはテストで差し替えるための引数。"""
    args = parse_args(argv)
    if args.limit < 1:
        print("--limit は1以上", file=sys.stderr)
        return 2
    llm_url = args.llm_url or None
    if llm is None and llm_url:
        llm = patrol.ChatLlm(llm_url, model=args.llm_model)
    elif llm is not None and llm_url is None:
        llm_url = "(テスト)"
    api = api or WorkClient(args.url)
    try:
        outcome = patrol.run(
            api, llm, include_backlog=args.include_backlog, limit=args.limit, dry_run=args.dry_run,
        )
    except BoardError as e:
        print(f"止まり方の一覧を読めなかった: {e}", file=sys.stderr)
        return 2
    print("\n".join(format_outcome(outcome, llm_url, args.dry_run)))
    health = patrol.check_shared_awareness(api, dry_run=args.dry_run)
    print("\n".join(format_health(health, args.dry_run)), file=sys.stderr if health.error else sys.stdout)
    return 1 if outcome.failed or health.error is not None else 0


if __name__ == "__main__":
    sys.exit(main())
