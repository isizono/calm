#!/usr/bin/env python3
"""Claude Codeのtranscriptから、CALMの使われ方を日ごとに集計する。

標準ライブラリだけで動く単体スクリプト(Python 3.9以上)。リポジトリの他のコードは
importしないので、このファイル1つをコピーして任意の場所で実行できる。

出力には会話の本文・題名・作業ディレクトリ・セッションidを含めない。
数え方と限界は docs/usage-metrics.md を参照。

Usage:
    python3 usage_metrics.py [--days N] [--label NAME] [--out-dir DIR] [--projects-dir DIR]
                             [--remote-log FILE] [--per-session]
                             [--post-material ID --calm-url URL [--post-title TITLE]]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import tempfile
import urllib.request
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

ROUTE_PREFIXES = {
    "plugin": "mcp__plugin_calm_calm__",
    "connector": "mcp__claude_ai_calm__",
    "direct": "mcp__calm__",
}
ROUTES = tuple(ROUTE_PREFIXES)
# これらを1回でも呼んだセッションを、作業を始めた(check-in済み)とみなす
CHECKIN_TOOLS = ("check_in", "add_activity")
# 記録役(裏で会話を記録するClaude)はこの末尾の作業ディレクトリで起動する
RECORDER_CWD_SUFFIX = "recorder_runs/_cwd"
KINDS = {"interactive": "対話", "noninteractive": "非対話", "recorder": "記録役"}
DEFAULT_DAYS = 3
FIRST_RUN_DAYS = 30
SUMMARY_TABLE_DAYS = 60
DEFAULT_POST_TITLE = "CALM利用状況の日次集計"
DEFAULT_CALM_URL = "http://127.0.0.1:52837/mcp"


def split_tool_name(name: str) -> tuple[str, str] | None:
    """CALMのツール名なら (経路, 短い名前) を返す。"""
    for route, prefix in ROUTE_PREFIXES.items():
        if name.startswith(prefix):
            return route, name[len(prefix) :]
    return None


def _local_date(timestamp: str, tz: tzinfo | None) -> date:
    parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    return parsed.astimezone(tz).date()


def _first_timestamp(path: Path) -> str:
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            match = re.search(r'"timestamp":"([^"]+)"', line)
            if match:
                return match.group(1)
    return ""


def _is_human_input(row: dict[str, Any]) -> bool:
    origin = row.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else None
    if row.get("turnOrigin") != "human" and kind != "human":
        return False
    content = (row.get("message") or {}).get("content")
    if isinstance(content, list):
        content = "".join(c.get("text", "") for c in content if isinstance(c, dict))
    # ローカルコマンドの出力は人間の入力として印が付くことがある
    return not str(content).lstrip().startswith("<local-command-stdout>")


class Scan:
    """transcript全体を読んだ結果。日付はローカル日付。"""

    def __init__(self) -> None:
        # (session, date, route, 短い名前, サブエージェントか)
        self.calls: list[tuple[str, date, str, str, bool]] = []
        self.turns: list[tuple[str, date]] = []
        self.active: dict[date, set[str]] = {}
        self.unattended: set[str] = set()  # bg と claude -p / SDK
        self.recorder: set[str] = set()
        self.bad_lines = 0

    def first_turn(self) -> dict[str, date]:
        first: dict[str, date] = {}
        for sid, day in self.turns:
            if sid not in self.unattended and sid not in self.recorder:
                first[sid] = min(day, first.get(sid, day))
        return first


def scan_transcripts(projects_dir: Path, tz: tzinfo | None = None) -> Scan:
    scan = Scan()
    seen_rows: set[str] = set()
    seen_calls: set[str] = set()
    # resume・forkで履歴が新しいファイルに写るため、古いファイルから読んで先に見た行を採る
    files = sorted(
        projects_dir.rglob("*.jsonl"),
        key=lambda p: (_first_timestamp(p), p.stat().st_mtime, str(p)),
    )
    for path in files:
        in_subagent_dir = "subagents" in path.relative_to(projects_dir).parts
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                    if row.get("type") not in ("user", "assistant"):
                        continue
                    _read_row(scan, row, in_subagent_dir, tz, seen_rows, seen_calls)
                except (ValueError, KeyError, TypeError, AttributeError):
                    scan.bad_lines += 1
    return scan


def _read_row(
    scan: Scan,
    row: dict[str, Any],
    in_subagent_dir: bool,
    tz: tzinfo | None,
    seen_rows: set[str],
    seen_calls: set[str],
) -> None:
    sid = row["sessionId"]
    day = _local_date(row["timestamp"], tz)
    uuid = row.get("uuid")
    if uuid:
        if uuid in seen_rows:
            return
        seen_rows.add(uuid)
    is_sub = in_subagent_dir or bool(row.get("isSidechain"))
    scan.active.setdefault(day, set()).add(sid)
    if row.get("sessionKind") == "bg" or str(row.get("entrypoint", "")).startswith("sdk"):
        scan.unattended.add(sid)
    if str(row.get("cwd", "")).replace("\\", "/").endswith(RECORDER_CWD_SUFFIX):
        scan.recorder.add(sid)
    if row["type"] == "user":
        if not is_sub and _is_human_input(row):
            scan.turns.append((sid, day))
        return
    content = row["message"]["content"]
    if not isinstance(content, list):
        return
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        split = split_tool_name(block.get("name", ""))
        if split is None or block["id"] in seen_calls:
            continue
        seen_calls.add(block["id"])
        scan.calls.append((sid, day, split[0], split[1], is_sub))


def _route_counts(calls: list[tuple[str, date, str, str, bool]]) -> dict[str, dict[str, int]]:
    return {
        route: {
            "calls": sum(1 for c in calls if c[2] == route),
            **{tool: sum(1 for c in calls if c[2] == route and c[3] == tool) for tool in CHECKIN_TOOLS},
            "sessions": len({c[0] for c in calls if c[2] == route}),
        }
        for route in ROUTES
    }


def build_rows(scan: Scan, dates: list[date], label: str, today: date) -> dict[str, dict[str, Any]]:
    """指定日のうち、transcriptに活動がある日の行を作る。"""
    first_turn = scan.first_turn()
    first_check_in: dict[str, date] = {}
    for sid, day, _route, short, is_sub in scan.calls:
        if short in CHECKIN_TOOLS and not is_sub:
            first_check_in[sid] = min(day, first_check_in.get(sid, day))

    rows: dict[str, dict[str, Any]] = {}
    for day in dates:
        active = scan.active.get(day)
        if not active:
            continue
        # その日までに人間の入力があったかで決める(後日の入力で過去の行が変わらない)
        interactive = {s for s in active if s in first_turn and first_turn[s] <= day}
        recorder = active & scan.recorder
        noninteractive = active - interactive - recorder
        calls = [c for c in scan.calls if c[1] == day]
        main_interactive = [c for c in calls if not c[4] and c[0] in interactive]
        per_session = [sum(1 for c in main_interactive if c[0] == s) for s in interactive]
        checked = sum(1 for s in interactive if s in first_check_in and first_check_in[s] <= day)
        rows[day.isoformat()] = {
            "date": day.isoformat(),
            "label": label,
            "sessions": {
                "interactive": len(interactive),
                "noninteractive": len(noninteractive),
                "recorder": len(recorder),
            },
            "human_turns": sum(1 for s, d in scan.turns if d == day and s in interactive),
            "interactive": _route_counts(main_interactive),
            "noninteractive": _route_counts([c for c in calls if c[0] in noninteractive]),
            "recorder": _route_counts([c for c in calls if c[0] in recorder]),
            "all": _route_counts(calls),
            "subagent": _route_counts([c for c in calls if c[4]]),
            "interactive_checkin_ratio": round(checked / len(interactive), 3) if interactive else None,
            "interactive_calls_median": statistics.median(per_session) if per_session else None,
            "bad_lines": scan.bad_lines,
            "remote_log_calls": None,
            "partial": day >= today,
        }
    return rows


def _weight(row: dict[str, Any]) -> int:
    """transcriptが消えると減る量の合計。再計算で減った行は採らないための比較に使う。"""
    return (
        sum(row["sessions"].values())
        + row["human_turns"]
        + sum(r["calls"] for r in row["all"].values())
    )


def merge_rows(
    old: dict[str, dict[str, Any]], new: dict[str, dict[str, Any]], today: date
) -> dict[str, dict[str, Any]]:
    merged = dict(old)
    for key, row in new.items():
        previous = merged.get(key)
        if previous is None:
            merged[key] = row
        elif _weight(row) >= _weight(previous):
            merged[key] = {**row, "remote_log_calls": previous.get("remote_log_calls")}
    for key, row in merged.items():
        if key < today.isoformat():
            row["partial"] = False
    return merged


def _empty_row(day: date, label: str) -> dict[str, Any]:
    return {
        "date": day.isoformat(),
        "label": label,
        "sessions": {kind: 0 for kind in KINDS},
        "human_turns": 0,
        "interactive": _route_counts([]),
        "noninteractive": _route_counts([]),
        "recorder": _route_counts([]),
        "all": _route_counts([]),
        "subagent": _route_counts([]),
        "interactive_checkin_ratio": None,
        "interactive_calls_median": None,
        "bad_lines": 0,
        "remote_log_calls": None,
        "partial": True,
    }


def read_remote_log(path: Path, state: dict[str, int] | None) -> tuple[int | None, dict[str, int]]:
    """前回位置から後の CallToolRequest 行数と新しい状態を返す。

    ログの行に日付が無いのでバイト位置の差分で数える。初回は現在の末尾を基準にするだけで
    件数は返さない(None)。ログが入れ替わったか縮んだら先頭から数える。
    """
    with path.open("rb") as handle:
        stat = os.fstat(handle.fileno())
        if state is None:
            return None, {"inode": stat.st_ino, "offset": stat.st_size}
        offset = state["offset"]
        if state["inode"] != stat.st_ino or stat.st_size < offset:
            offset = 0
        handle.seek(offset)
        count = 0
        for line in handle:
            if not line.endswith(b"\n"):
                break  # 書きかけの行は次回に回す
            offset += len(line)
            count += b"CallToolRequest" in line
    return count, {"inode": stat.st_ino, "offset": offset}


def _atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(tmp, path)


def load_rows(path: Path) -> dict[str, dict[str, Any]]:
    # 壊れた行があれば例外で止める(読み飛ばすと書き戻しで過去の集計が消える)
    if not path.exists():
        return {}
    rows: dict[str, dict[str, Any]] = {}
    for number, line in enumerate(path.read_bytes().splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line.decode("utf-8"))
            date.fromisoformat(row["date"])
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"{path} の{number}行目が壊れている") from exc
        rows[row["date"]] = row
    return rows


def load_remote_state(path: Path) -> dict[str, int] | None:
    """前回の読み取り位置。まだ無ければNone、読めない内容ならValueError。"""
    if not path.exists():
        return None
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or not all(
        isinstance(state.get(key), int) and state[key] >= 0 for key in ("inode", "offset")
    ):
        raise ValueError("inode か offset が無いか不正")
    return state


def _ratio_lines(rows: list[dict[str, Any]], key: str) -> str:
    totals = {route: sum(r[key][route]["calls"] for r in rows) for route in ROUTES}
    total = sum(totals.values())
    if not total:
        return "呼び出しなし"
    return " / ".join(f"{route} {n / total:.0%}({n}件)" for route, n in totals.items())


def _period_section(title: str, rows: list[dict[str, Any]]) -> list[str]:
    turns = sum(r["human_turns"] for r in rows)
    return [
        f"## {title}",
        "",
        f"- 対話セッション本体の経路別比率: {_ratio_lines(rows, 'interactive')}",
        f"- 全体(非対話・記録役・サブエージェント込み)の経路別比率: {_ratio_lines(rows, 'all')}",
        f"  - 非対話: {_ratio_lines(rows, 'noninteractive')}",
        f"  - 記録役: {_ratio_lines(rows, 'recorder')}",
        f"- 人間ターン数: {turns}",
        "",
    ]


def render_summary(rows: dict[str, dict[str, Any]], label: str, today: date) -> str:
    ordered = [rows[key] for key in sorted(rows)]
    week_start = (today - timedelta(days=6)).isoformat()
    lines = [
        f"# CALM利用状況の日次集計({label})",
        "",
        "Claude Codeのtranscriptから数えた、CALMツールの呼び出し回数の日ごとの集計。",
        "",
        *_period_section("直近7日", [r for r in ordered if r["date"] >= week_start]),
        *_period_section("全期間", ordered),
        f"## 日ごと(新しい順、最大{SUMMARY_TABLE_DAYS}日)",
        "",
        "呼び出しの欄は plugin/connector/direct の順。",
        "",
        "| 日付 | 対話 | 非対話 | 記録役 | 人間ターン | 対話本体の呼び出し | 対話本体のcheck_in |"
        " 対話本体のadd_activity | 非対話の呼び出し | 記録役の呼び出し | 全体の呼び出し |"
        " うちサブエージェント | check-inあり割合 | 呼び出し中央値 | リモートログ |",
        "|" + "---|" * 15,
    ]
    for row in reversed(ordered[-SUMMARY_TABLE_DAYS:]):

        def per_route(key: str, field: str = "calls", row: dict[str, Any] = row) -> str:
            return "/".join(str(row[key][route][field]) for route in ROUTES)

        ratio = row["interactive_checkin_ratio"]
        cells = [
            row["date"] + (" (途中)" if row["partial"] else ""),
            *(row["sessions"][kind] for kind in KINDS),
            row["human_turns"],
            per_route("interactive"),
            per_route("interactive", "check_in"),
            per_route("interactive", "add_activity"),
            per_route("noninteractive"),
            per_route("recorder"),
            per_route("all"),
            per_route("subagent"),
            "-" if ratio is None else f"{ratio:.0%}",
            "-" if row["interactive_calls_median"] is None else row["interactive_calls_median"],
            "-" if row["remote_log_calls"] is None else row["remote_log_calls"],
        ]
        lines.append("| " + " | ".join(str(c) for c in cells) + " |")
    lines += [
        "",
        "## 読み方と限界",
        "",
        "- plugin はローカルのプラグイン、connector は claude.ai のコネクタ、direct は claude mcp add の直接登録。",
        "- 対話は人間の入力があるセッション。bg・claude -p・SDKは入力があっても非対話に数える。",
        "- 記録役は、裏で会話を記録するために起動されるセッション。対話にも非対話にも含めない。",
        "- check-inありは、check_in か add_activity を1回以上呼んだ対話セッション。",
        "- 遡って数えた期間は、削除済みのtranscriptの分だけ少ない。",
        "- 割り込みの発話の多くはtranscriptに入力行が残らず、人間ターンに数えられない。",
        "- リモートログはサーバーが受けた呼び出し行数で、実行した日に計上する。"
        "Claude Codeのconnector経由の分とも重なる。",
        "- claude.aiのWeb・スマホからの利用はtranscriptに出ない。",
        "",
    ]
    return "\n".join(lines)


class CalmError(RuntimeError):
    pass


class CalmClient:
    """ローカルCALMサーバーのMCPエンドポイントを呼ぶ最小のHTTPクライアント。"""

    def __init__(self, url: str) -> None:
        self.url = url
        self.session_id: str | None = None
        self.next_id = 0
        # 環境のプロキシ設定をループバックに適用させない
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "usage-metrics", "version": "1"},
            },
        )
        self._rpc("notifications/initialized", None, notify=True)

    def _rpc(self, method: str, params: dict[str, Any] | None, notify: bool = False) -> dict[str, Any]:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if not notify:
            self.next_id += 1
            message["id"] = self.next_id
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        request = urllib.request.Request(self.url, json.dumps(message).encode(), headers)
        with self.opener.open(request, timeout=60) as response:
            self.session_id = response.headers.get("Mcp-Session-Id") or self.session_id
            body = response.read().decode("utf-8")
            is_sse = "text/event-stream" in response.headers.get("Content-Type", "")
        if notify:
            return {}
        payloads = (
            [line[5:] for line in body.splitlines() if line.startswith("data:")] if is_sse else [body]
        )
        for payload in payloads:
            reply = json.loads(payload)
            if reply.get("id") == message["id"]:
                if "error" in reply:
                    raise CalmError(f"{method}: {reply['error']}")
                return reply["result"]
        raise CalmError(f"{method}: 応答がない")

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = self._rpc("tools/call", {"name": name, "arguments": arguments})
        text = "".join(c.get("text", "") for c in result.get("content", []))
        if result.get("isError"):
            raise CalmError(f"{name}: {text[:300]}")
        data = result.get("structuredContent")
        if data is None:
            data = json.loads(text)
        if "error" in data:
            raise CalmError(f"{name}: {data['error']}")
        return data


def post_material(url: str, material_id: int, title: str, content: str) -> None:
    """資材1本の本文を置き換える。題名が想定と違えば書かない。"""
    client = CalmClient(url)
    found = client.call_tool("get_by_ids", {"items": [{"type": "material", "id": material_id}]})
    results = found.get("results") or [{}]
    actual = (results[0].get("data") or {}).get("title")
    if actual != title:
        raise CalmError(f"資材の題名が想定と違うので書かない(想定: {title!r}、実際: {actual!r})")
    client.call_tool(
        "update_material", {"material_id": material_id, "content": content, "mode": "overwrite"}
    )


def _print_per_session(scan: Scan, dates: list[date]) -> None:
    window = set(dates)
    first_turn = scan.first_turn()
    sessions = sorted(set().union(*(scan.active.get(d, set()) for d in window)))
    print("session  kind  turns  " + "  ".join(ROUTES) + "  check-in  subagent")
    for sid in sessions:
        calls = [c for c in scan.calls if c[0] == sid and c[1] in window]
        main = [c for c in calls if not c[4]]
        print(
            sid[:8],
            "recorder" if sid in scan.recorder else "interactive" if sid in first_turn else "noninteractive",
            sum(1 for s, d in scan.turns if s == sid and d in window),
            *(sum(1 for c in main if c[2] == route) for route in ROUTES),
            sum(1 for c in main if c[3] in CHECKIN_TOOLS),
            len(calls) - len(main),
            sep="  ",
        )


def _label(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise argparse.ArgumentTypeError("ラベルは英数字・_・- のみ")
    return value


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("1以上を指定する")
    return number


def main(argv: list[str] | None = None, *, now: datetime | None = None, tz: tzinfo | None = None) -> int:
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--projects-dir", type=Path, default=config_dir / "projects")
    parser.add_argument("--out-dir", type=Path, default=Path.home() / ".local" / "share" / "calm-usage")
    parser.add_argument("--label", type=_label, default="local")
    parser.add_argument("--days", type=_positive, help=f"計算し直す日数(既定{DEFAULT_DAYS}、初回は{FIRST_RUN_DAYS})")
    parser.add_argument("--remote-log", type=Path)
    parser.add_argument("--per-session", action="store_true")
    parser.add_argument("--post-material", type=int, metavar="ID")
    parser.add_argument("--calm-url", default=DEFAULT_CALM_URL)
    parser.add_argument("--post-title", default=DEFAULT_POST_TITLE)
    args = parser.parse_args(argv)

    if not args.projects_dir.is_dir():
        print(f"transcriptの置き場所がない: {args.projects_dir}", file=sys.stderr)
        return 1
    today = (now or datetime.now(timezone.utc)).astimezone(tz).date()  # noqa: UP017 (Python 3.9)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    daily_path = args.out_dir / f"daily-{args.label}.jsonl"
    try:
        old = load_rows(daily_path)
    except ValueError as exc:
        print(f"{exc}。何も書き換えずに終了する", file=sys.stderr)
        return 1

    days = args.days or (DEFAULT_DAYS if old else FIRST_RUN_DAYS)
    start = today - timedelta(days=days - 1)
    if old:
        # 実行できなかった日があれば、最後に記録した日まで遡って埋める
        start = min(start, date.fromisoformat(max(old)))
    dates = [start + timedelta(days=i) for i in range((today - start).days + 1)]

    scan = scan_transcripts(args.projects_dir, tz)
    rows = merge_rows(old, build_rows(scan, dates, args.label, today), today)

    state_path = args.out_dir / f"remote-log-state-{args.label}.json"
    state = None
    failed = False
    if args.remote_log:
        try:
            previous = load_remote_state(state_path)
        except (OSError, ValueError):
            print(f"{state_path} を読めないので、リモートログの基準を置き直す", file=sys.stderr)
            previous = None
            failed = True
        try:
            count, state = read_remote_log(args.remote_log, previous)
        except OSError as exc:
            print(f"リモートログを読めない: {exc.strerror}", file=sys.stderr)
            failed = True
        else:
            if count is not None:
                row = rows.setdefault(today.isoformat(), _empty_row(today, args.label))
                row["remote_log_calls"] = (row["remote_log_calls"] or 0) + count

    summary = render_summary(rows, args.label, today)
    _atomic_write(
        daily_path,
        "".join(json.dumps(rows[key], ensure_ascii=False) + "\n" for key in sorted(rows)),
    )
    if state is not None:
        _atomic_write(state_path, json.dumps(state))
    _atomic_write(args.out_dir / f"summary-{args.label}.md", summary)
    print(f"{len(dates)}日分を計算し直した。記録は{len(rows)}日分。読めない行: {scan.bad_lines}")
    if args.per_session:
        _print_per_session(scan, dates)

    if args.post_material is not None:
        try:
            post_material(args.calm_url, args.post_material, args.post_title, summary)
        except (CalmError, OSError, ValueError, KeyError) as exc:
            print(f"資材への書き込みに失敗: {exc}", file=sys.stderr)
            return 2
        print("資材を更新した")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
