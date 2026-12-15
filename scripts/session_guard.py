"""手元のClaude Codeセッションが、CALMに作業と状態を残しているかを保証する見張り。

Duetが仕事を振ったセッション（Mac miniのRemote Controlセッション等）について、
次を突き合わせ、ずれを見つけたら直せるものは直し、直せないものはCALMに残す。

- 生きているセッション（`claude agents --json`）
- CALMのsessions表（どのセッションがどのアクティビティにcheck_inしたか）
- アクティビティの状態（in_progressのまま担当が消えていないか）
- 記録係（recorder）の目印とcursor（ついているか・進んでいるか）

見つけるずれ:
    unregistered      生きているのにCALMにつながっていない（hookが動いていない）
    unbound           つながっているのに、どのアクティビティにもcheck_inしていない
    recorder_missing  作業中のセッションに記録係がついていない
    recorder_stalled  記録係はついているが、transcriptが伸びているのにcursorが進まない
    orphan_in_progress in_progressのアクティビティを担当していたセッションが全部終わっている

直し方（--apply のときだけ）:
    recorder_missing  → 記録係を起動する（--ensure-recorder のときだけ）
    recorder_stalled  → 記録係を立て直す
    orphan_in_progress → 止まり理由「担当のセッションが終わっている」をClaudeの手で付ける
    unregistered/unbound → 直せないので、前回と違うときだけCALMにログを残す

手元専用（Duetの運用スクリプト）。製品には入れない。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# 判定のしきい値（分）
UNBOUND_GRACE_MIN = 10  # 起動からこれだけ経ってもcheck_inが無ければunbound
ACTIVE_WINDOW_MIN = 30  # 直近これだけの間にツール呼び出しがあれば「作業中」
STALL_MIN = 20  # cursorがこれだけ動かず、transcriptが伸びていればstalled
STALL_BYTES = 20_000  # 記録済み位置からの伸びがこれを超えたらstalled候補
ORPHAN_MIN = 120  # 担当セッションが消えてからこれだけ経ったin_progressはorphan

ORPHAN_STOP_REASON = "担当のセッションが終わっている（見張りが検出）"


# ---------------------------------------------------------------------------
# データ
# ---------------------------------------------------------------------------


@dataclass
class LiveSession:
    session_id: str
    pid: int | None
    cwd: str | None
    started_at: float | None  # epoch秒
    kind: str | None = None


@dataclass
class RecorderState:
    attached: bool
    cursor_offset: int | None
    cursor_mtime: float | None
    transcript_size: int | None


@dataclass
class Finding:
    kind: str
    session_id: str | None = None
    activity_id: int | None = None
    detail: str = ""
    fix: str | None = None  # --applyで行う直し（無ければ報告のみ）
    extra: dict[str, Any] = field(default_factory=dict)

    def key(self) -> str:
        return f"{self.kind}:{self.session_id or ''}:{self.activity_id or ''}"


# ---------------------------------------------------------------------------
# 判定（入出力を持たない。テストはここを叩く）
# ---------------------------------------------------------------------------


def _parse_ts(value: Any) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value) / (1000.0 if value > 1e12 else 1.0)
    text = str(value).replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        try:
            dt = datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)  # CALMはUTCで持つ
    return dt.timestamp()


def _match_row(live: LiveSession, rows: list[dict]) -> dict | None:
    """生きているセッションに当たるCALMのsessions行を探す。pidの一致を優先する。"""
    by_pid = [r for r in rows if live.pid and r.get("cli_pid") == live.pid]
    by_sid = [
        r
        for r in rows
        if live.session_id in (r.get("cli_session_id"), r.get("session_id"))
    ]
    for cand in (by_pid, by_sid):
        if cand:
            return max(cand, key=lambda r: _parse_ts(r.get("last_heartbeat_at")) or 0)
    return None


def assess(
    live: list[LiveSession],
    calm_sessions: list[dict],
    in_progress: list[dict],
    recorders: dict[str, RecorderState],
    now: float,
    *,
    is_recorder_cwd=lambda cwd: False,
    live_pids: set[int] | None = None,
) -> list[Finding]:
    findings: list[Finding] = []
    workers = [s for s in live if not is_recorder_cwd(s.cwd)]
    bound_live_activity: dict[int, list[str]] = {}

    for s in workers:
        row = _match_row(s, calm_sessions)
        age_min = (now - s.started_at) / 60 if s.started_at else None
        if row is None:
            if age_min is None or age_min >= UNBOUND_GRACE_MIN:
                findings.append(
                    Finding(
                        "unregistered",
                        session_id=s.session_id,
                        detail=f"cwd={s.cwd} pid={s.pid}: CALMのsessions表に行が無い（hookが動いていない）",
                    )
                )
            continue
        activity_id = row.get("last_checkin_activity_id")
        last_tool = _parse_ts(row.get("last_tool_call_at")) or _parse_ts(row.get("last_heartbeat_at"))
        active = last_tool is not None and (now - last_tool) / 60 <= ACTIVE_WINDOW_MIN
        if activity_id is None:
            if age_min is None or age_min >= UNBOUND_GRACE_MIN:
                findings.append(
                    Finding(
                        "unbound",
                        session_id=s.session_id,
                        detail=f"cwd={s.cwd}: CALMにはつながっているが、どのアクティビティにもcheck_inしていない",
                    )
                )
            continue
        bound_live_activity.setdefault(int(activity_id), []).append(s.session_id)
        if not active:
            continue
        rec = recorders.get(s.session_id)
        if rec is None or not rec.attached:
            findings.append(
                Finding(
                    "recorder_missing",
                    session_id=s.session_id,
                    activity_id=int(activity_id),
                    detail="作業中だが記録係がついていない",
                    fix="recorder_start",
                    extra={"pid": s.pid},
                )
            )
        elif (
            rec.transcript_size is not None
            and rec.cursor_offset is not None
            and rec.transcript_size - rec.cursor_offset > STALL_BYTES
            and rec.cursor_mtime is not None
            and (now - rec.cursor_mtime) / 60 > STALL_MIN
        ):
            findings.append(
                Finding(
                    "recorder_stalled",
                    session_id=s.session_id,
                    activity_id=int(activity_id),
                    detail=(
                        f"記録係のcursorが{int((now - rec.cursor_mtime) / 60)}分動かず、"
                        f"未記録が{rec.transcript_size - rec.cursor_offset}バイト"
                    ),
                    fix="recorder_restart",
                    extra={"pid": s.pid},
                )
            )

    # in_progressなのに担当が消えたアクティビティ
    holders: dict[int, list[dict]] = {}
    for r in calm_sessions:
        aid = r.get("last_checkin_activity_id")
        if aid is not None:
            holders.setdefault(int(aid), []).append(r)
    for a in in_progress:
        aid = int(a["id"])
        if aid in bound_live_activity:
            continue
        rows = holders.get(aid, [])
        hb_sid = a.get("last_heartbeat_session_id")
        if not rows and not hb_sid:
            continue  # セッションが持ったことの無いアクティビティは見張りの対象外
        if a.get("stop_reason"):
            continue  # 既に止まり理由がある
        alive = [r for r in rows if live_pids is not None and r.get("cli_pid") in live_pids]
        if alive:
            continue
        last = max(
            [_parse_ts(a.get("last_heartbeat_at")) or 0, _parse_ts(a.get("updated_at")) or 0]
            + [_parse_ts(r.get("last_tool_call_at")) or 0 for r in rows]
        )
        if last and (now - last) / 60 >= ORPHAN_MIN:
            findings.append(
                Finding(
                    "orphan_in_progress",
                    activity_id=aid,
                    detail=f"「{a.get('title')}」: in_progressだが担当のセッションが全部終わって{int((now - last) / 3600)}時間",
                    fix="stop_reason",
                )
            )
    return findings


# ---------------------------------------------------------------------------
# 入力の取得
# ---------------------------------------------------------------------------


def load_live_sessions() -> list[LiveSession]:
    out = subprocess.run(
        ["claude", "agents", "--json"], capture_output=True, text=True, timeout=60, check=True
    ).stdout
    data = json.loads(out)
    if isinstance(data, dict):
        data = data.get("agents") or data.get("sessions") or []
    live: list[LiveSession] = []
    for row in data:
        sid = row.get("sessionId") or row.get("session_id")
        if not sid:
            continue
        live.append(
            LiveSession(
                session_id=sid,
                pid=row.get("pid"),
                cwd=row.get("cwd"),
                started_at=_parse_ts(row.get("startedAt") or row.get("started_at")),
                kind=row.get("kind"),
            )
        )
    return live


def _db_path() -> str:
    from hooks.hook_db_path import resolve_db_path

    return resolve_db_path()


def load_calm_rows(db_path: str) -> tuple[list[dict], list[dict]]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        sessions = [
            dict(r)
            for r in conn.execute(
                "select session_id, cli_session_id, cli_pid, cwd, last_heartbeat_at, last_tool_call_at,"
                " last_checkin_activity_id, last_checkin_at, ended_at from sessions"
                " where ended_at is null or ended_at >= datetime('now','-7 days')"
            )
        ]
        acts = [
            dict(r)
            for r in conn.execute(
                "select id, title, status, updated_at, last_heartbeat_at, last_heartbeat_session_id, stop_reason"
                " from activities where status = 'in_progress'"
            )
        ]
    finally:
        conn.close()
    return sessions, acts


def load_recorders(live: list[LiveSession]) -> dict[str, RecorderState]:
    from hooks.recorder_marker import is_recorder_attached
    from hooks.recorder_watch import run_dir_for

    states: dict[str, RecorderState] = {}
    projects = Path.home() / ".claude" / "projects"
    for s in live:
        run_dir = run_dir_for(s.session_id)
        cursor_path = run_dir / "cursor.json"
        offset = mtime = size = None
        if cursor_path.exists():
            try:
                offset = int(json.loads(cursor_path.read_text(encoding="utf-8")).get("byte_offset") or 0)
                mtime = cursor_path.stat().st_mtime
            except (OSError, ValueError, json.JSONDecodeError):
                pass
        matches = list(projects.glob(f"*/{s.session_id}.jsonl"))
        if len(matches) == 1:
            size = matches[0].stat().st_size
        states[s.session_id] = RecorderState(
            attached=is_recorder_attached(s.session_id),
            cursor_offset=offset,
            cursor_mtime=mtime,
            transcript_size=size,
        )
    return states


def _pid_alive(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    return True


# ---------------------------------------------------------------------------
# 直し
# ---------------------------------------------------------------------------


async def _mcp_call(url: str, tool: str, args: dict) -> Any:
    from fastmcp import Client

    async with Client(url, timeout=60) as client:
        result = await client.call_tool(tool, args)
    return result.structured_content


def apply_fixes(findings: list[Finding], *, url: str, ensure_recorder: bool) -> list[dict]:
    from src.services import recorder_launcher_service as rl

    done: list[dict] = []
    for f in findings:
        try:
            if f.fix == "recorder_start" and ensure_recorder:
                r = rl.start(calm_root=_PROJECT_ROOT, session_id=f.session_id, pid=f.extra.get("pid"))
                done.append({"key": f.key(), "result": r})
            elif f.fix == "recorder_restart":
                transcript = rl.resolve_main_transcript(f.session_id, None)
                r = rl.restart(
                    calm_root=_PROJECT_ROOT,
                    main_sid=f.session_id,
                    main_pid=int(f.extra["pid"]),
                    main_transcript=str(transcript),
                )
                done.append({"key": f.key(), "result": r})
            elif f.fix == "stop_reason":
                r = asyncio.run(
                    _mcp_call(
                        url,
                        "update_activity",
                        {
                            "activity_id": f.activity_id,
                            "stop_reason": ORPHAN_STOP_REASON,
                            "stop_holder": "claude",
                        },
                    )
                )
                done.append({"key": f.key(), "result": "stop_reason set" if r else r})
        except Exception as e:  # 1件の失敗で他の直しを止めない
            done.append({"key": f.key(), "error": f"{type(e).__name__}: {e}"})
    return done


def report_to_calm(findings: list[Finding], fixes: list[dict], *, url: str, topic_id: int) -> None:
    lines = [f"- [{f.kind}] {f.detail}" for f in findings]
    lines += [f"- 直した: {d['key']} → {d.get('result') or d.get('error')}" for d in fixes]
    content = "セッション見張りの結果（前回から変わった）\n\n" + ("\n".join(lines) or "- ずれ無し")
    asyncio.run(
        _mcp_call(
            url,
            "add_logs",
            {
                "items": [
                    {
                        "topic_id": topic_id,
                        "title": f"セッション見張り: ずれ{len(findings)}件",
                        "content": content,
                        "tags": ["domain:calm", "session-guard"],
                    }
                ]
            },
        )
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _state_dir() -> Path:
    from hooks.hook_state import HookState

    d = HookState.BASE_DIR / "session_guard"
    d.mkdir(parents=True, exist_ok=True)
    return d


def main(argv: list[str] | None = None) -> int:
    from src.http_config import HTTP_HOST, HTTP_PORT

    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--apply", action="store_true", help="直せるずれを直す（既定は見るだけ）")
    p.add_argument("--ensure-recorder", action="store_true", help="記録係がついていない作業中セッションに起動する")
    p.add_argument("--report-topic", type=int, help="前回と違うときにログを残すトピック")
    p.add_argument("--url", default=f"http://{HTTP_HOST}:{HTTP_PORT}/mcp")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

    from hooks.recorder_marker import is_recorder_cwd

    now = time.time()
    live = load_live_sessions()
    sessions, acts = load_calm_rows(_db_path())
    recorders = load_recorders(live)
    live_pids = {s.pid for s in live if s.pid} | {
        int(r["cli_pid"]) for r in sessions if r.get("cli_pid") and _pid_alive(r["cli_pid"])
    }
    findings = assess(live, sessions, acts, recorders, now, is_recorder_cwd=is_recorder_cwd, live_pids=live_pids)
    fixes = apply_fixes(findings, url=args.url, ensure_recorder=args.ensure_recorder) if args.apply else []

    state_path = _state_dir() / "last.json"
    prev_keys: set[str] = set()
    if state_path.exists():
        try:
            prev_keys = set(json.loads(state_path.read_text(encoding="utf-8")).get("keys", []))
        except (OSError, json.JSONDecodeError):
            pass
    keys = sorted(f.key() for f in findings)
    changed = set(keys) != prev_keys
    snapshot = {
        "at": datetime.now(timezone.utc).isoformat(),
        "live": len(live),
        "keys": keys,
        "findings": [asdict(f) for f in findings],
        "fixes": fixes,
    }
    state_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=1), encoding="utf-8")
    if changed and args.report_topic and args.apply:
        report_to_calm(findings, fixes, url=args.url, topic_id=args.report_topic)

    if args.json:
        print(json.dumps(snapshot, ensure_ascii=False, indent=1))
    else:
        print(f"生きているセッション{len(live)} / ずれ{len(findings)}件 / 直した{len(fixes)}件")
        for f in findings:
            print(f"  [{f.kind}] {f.session_id or ''} {f.activity_id or ''} {f.detail}")
        for d in fixes:
            print(f"  直した {d['key']}: {d.get('result') or d.get('error')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
