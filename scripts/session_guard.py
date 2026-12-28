"""手元のClaude Codeセッションが、CALMに作業と状態を残しているかを保証する見張り。

Duetが仕事を振ったセッション（Mac miniのRemote Controlセッション等）について、
次を突き合わせ、ずれを見つけたら直せるものは直し、直せないものはCALMに残す。

- 生きているセッション（`claude agents --json`）
- CALMのsessions表（どのセッションがどのアクティビティにcheck_inしたか）
- アクティビティの状態（in_progressのまま担当が消えていないか）
- 記録係（recorder）の目印とcursor（ついているか・進んでいるか）

見つけるずれ:
    unregistered      生きているのにCALMにつながっていない（hookが動いていない）
    ended_while_alive プロセスは生きているのに、CALMの行が全部終了扱いになっている
    unbound           つながっているのに、どのアクティビティにもcheck_inしていない
    recorder_missing  作業中のセッションに記録係がついていない（ベータのrecorderが有効なときだけ見る）
    recorder_stalled  記録係はついているが、transcriptが伸びているのにcursorが進まない
    orphan_in_progress in_progressのアクティビティを担当していたセッションが全部終わっている

見る対象は、プロセスが生きているセッションだけ。`claude agents` に残っていてもpidの無い
控え（昔のbackground）は数えない。「作業中」は、`claude agents` の状態がbusy/workingか、
transcriptが直近に書かれたかで決める（sessions表のlast_tool_call_atは埋まっていないので使わない）。

直し方（--apply のときだけ）:
    recorder_missing  → 記録係を起動する（--ensure-recorder のときだけ。ベータのrecorderが無効なら起動しない）
    recorder_stalled  → 記録係を立て直す
    orphan_in_progress → 止まり理由「担当のセッションが終わっている」をClaudeの手で付ける
    unregistered/ended_while_alive/unbound → 直せないので、前回と違うときだけCALMにログを残す

前回の結果（state/session_guard/last.json）は --apply のときだけ書く。見るだけの実行で
書くと、次の --apply が「前回と同じ」と見て報告を残さなくなるため。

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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# 判定のしきい値（分）
UNBOUND_GRACE_MIN = 10  # 起動からこれだけ経ってもcheck_inが無ければunbound
ACTIVE_WINDOW_MIN = 30  # 直近これだけの間にtranscriptが書かれていれば「作業中」
PID_REUSE_SLACK_SEC = (
    300  # 起動時刻よりこれ以上前に心拍が止まった行は、同じpidの別プロセスとみなす
)
BUSY_STATES = {"busy", "working"}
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
    state: str | None = None  # claude agents の状態（busy/idle/working/blocked 等）


@dataclass
class RecorderState:
    attached: bool
    cursor_offset: int | None
    cursor_mtime: float | None
    transcript_size: int | None
    transcript_mtime: float | None = None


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
        dt = dt.replace(tzinfo=UTC)  # CALMはUTCで持つ
    return dt.timestamp()


def _candidate_rows(live: LiveSession, rows: list[dict]) -> list[dict]:
    """生きているセッションに当たるCALMのsessions行を全部集める。

    1つのプロセスに行が何本もできる（MCPのつなぎ直しのたびに作られ、古い行は終了扱いになる）。
    check_inは終了扱いになった古い行に残っていることがあるので、終了済みの行も捨てない。
    同じpidでも、このプロセスの起動より前に心拍が止まった行は別プロセス（pidの使い回し）なので外す。
    """
    out = []
    for r in rows:
        hit = (live.pid and r.get("cli_pid") == live.pid) or live.session_id in (
            r.get("cli_session_id"),
            r.get("session_id"),
        )
        if not hit:
            continue
        hb = _parse_ts(r.get("last_heartbeat_at"))
        if (
            live.started_at
            and hb is not None
            and hb < live.started_at - PID_REUSE_SLACK_SEC
        ):
            continue
        out.append(r)
    return out


# 終了理由ごとの見立て。stale_on_startup・ttlは心拍が届けばサーバーが行を戻すので、
# 戻らずに残っているなら、その窓からCALMへの心拍が止まっている。
_ENDED_CAUSE = {
    "unregister": "CALMとのつなぎが閉じた",
    "superseded": "同じ会話を名乗る別の起動器（窓から打った起こし直しスクリプトが立てたものなど）に置き換えられた",
    "ttl": "心拍が途切れて期限切れ",
    "stale_on_startup": "サーバーの起動し直しで閉じ、その後の心拍が来ていない",
}


def _ended_cause(rows: list[dict], now: float) -> str:
    """窓が作業していた行の終了理由と最後の心拍から、直し方の見立てを一文にする。

    作業していた行は、道具を最後に呼んだ時刻がいちばん新しい行。窓の中から
    起こし直しスクリプトを打つと、同じ会話を名乗る起動器の行が立って作業中の
    行をsupersededで閉じ、自分は1秒足らずでunregisterで終わる。終了時刻が
    いちばん新しい行を取ると、その短い行の理由を拾ってしまう。道具を呼んだ
    行が無いときだけ、終了時刻がいちばん新しい行を使う。
    """
    called = [r for r in rows if _parse_ts(r.get("last_tool_call_at"))]
    if called:
        last = max(
            called,
            key=lambda r: (
                _parse_ts(r.get("last_tool_call_at")) or 0,
                _parse_ts(r.get("last_heartbeat_at")) or 0,
            ),
        )
    else:
        last = max(rows, key=lambda r: _parse_ts(r.get("ended_at")) or 0)
    reason = last.get("ended_reason") or "不明"
    beat = max((_parse_ts(r.get("last_heartbeat_at")) or 0) for r in rows)
    beat_txt = f"、最後の心拍は{int((now - beat) / 3600)}時間前" if beat else "、心拍の記録なし"
    cause = _ENDED_CAUSE.get(reason, reason)
    if reason == "superseded":
        fix = (
            "置き換えた側が終わっても元の行は戻らない。窓から道具は呼べるが、宛先や生存の数え上げから外れる。"
            "その窓で /mcp からcalmをつなぎ直せば新しい行が立つ"
        )
    else:
        fix = "その窓のCALMは切れているので、/mcp からcalmをつなぎ直せば戻る"
    return f"終了理由: {cause}（{reason}{beat_txt}）。{fix}"


def _bound_row(rows: list[dict]) -> dict | None:
    """check_inの済んだ行のうち、いちばん新しくcheck_inしたもの。"""
    bound = [r for r in rows if r.get("last_checkin_activity_id") is not None]
    if not bound:
        return None
    return max(
        bound,
        key=lambda r: (
            _parse_ts(r.get("last_checkin_at")) or 0,
            _parse_ts(r.get("last_heartbeat_at")) or 0,
        ),
    )


def assess(
    live: list[LiveSession],
    calm_sessions: list[dict],
    in_progress: list[dict],
    recorders: dict[str, RecorderState],
    now: float,
    *,
    is_recorder_cwd=lambda cwd: False,
    live_pids: set[int] | None = None,
    recorder_enabled: bool = False,
) -> list[Finding]:
    findings: list[Finding] = []
    workers = [
        s
        for s in live
        if not is_recorder_cwd(s.cwd)
        and s.pid  # pidの無い控えは動いていない
        and (live_pids is None or s.pid in live_pids)
    ]
    bound_live_activity: dict[int, list[str]] = {}

    for s in workers:
        rows = _candidate_rows(s, calm_sessions)
        age_min = (now - s.started_at) / 60 if s.started_at else None
        past_grace = age_min is None or age_min >= UNBOUND_GRACE_MIN
        if not rows:
            if past_grace:
                findings.append(
                    Finding(
                        "unregistered",
                        session_id=s.session_id,
                        detail=f"cwd={s.cwd} pid={s.pid}: CALMのsessions表に行が無い（hookが動いていない）",
                    )
                )
            continue
        if past_grace and all(r.get("ended_at") for r in rows):
            findings.append(
                Finding(
                    "ended_while_alive",
                    session_id=s.session_id,
                    detail=(
                        f"cwd={s.cwd} pid={s.pid}: プロセスは生きているのに、CALMの行{len(rows)}本が全部終了扱い"
                        f"（get_sessionsに出ない）。{_ended_cause(rows, now)}"
                    ),
                )
            )
        row = _bound_row(rows)
        activity_id = row.get("last_checkin_activity_id") if row else None
        rec = recorders.get(s.session_id)
        wrote_at = rec.transcript_mtime if rec else None
        active = (s.state or "").lower() in BUSY_STATES or (
            wrote_at is not None and (now - wrote_at) / 60 <= ACTIVE_WINDOW_MIN
        )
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
        if not active or not recorder_enabled:
            continue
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
        alive = [
            r for r in rows if live_pids is not None and r.get("cli_pid") in live_pids
        ]
        if alive:
            continue
        last = max(
            [
                _parse_ts(a.get("last_heartbeat_at")) or 0,
                _parse_ts(a.get("updated_at")) or 0,
            ]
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
        ["claude", "agents", "--json"],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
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
                state=row.get("state") or row.get("status"),
            )
        )
    return live


def _db_path() -> str:
    from hooks.hook_db_path import resolve_db_path

    return resolve_db_path()


def load_calm_rows(
    db_path: str, live_pids: set[int] | None = None
) -> tuple[list[dict], list[dict]]:
    """sessions表は、終わっていない行・7日以内に終わった行に加え、生きているpidの行を古さを問わず読む。

    長く開いている窓は、check_inした行が何日も前に終了扱いになっていることがある。
    """
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    pids = sorted(int(p) for p in (live_pids or set()))
    pid_clause = f" or cli_pid in ({','.join('?' * len(pids))})" if pids else ""
    try:
        sessions = [
            dict(r)
            for r in conn.execute(
                "select session_id, cli_session_id, cli_pid, cwd, last_heartbeat_at, last_tool_call_at,"
                " last_checkin_activity_id, last_checkin_at, ended_at, ended_reason from sessions"
                " where ended_at is null or ended_at >= datetime('now','-7 days')"
                + pid_clause,
                pids,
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
    """記録係の状態と、各セッションのtranscriptの大きさ・最終書き込み時刻。"""
    from hooks.recorder_marker import is_recorder_attached
    from hooks.recorder_watch import run_dir_for

    states: dict[str, RecorderState] = {}
    projects = Path.home() / ".claude" / "projects"
    for s in live:
        run_dir = run_dir_for(s.session_id)
        cursor_path = run_dir / "cursor.json"
        offset = mtime = size = wrote = None
        if cursor_path.exists():
            try:
                offset = int(
                    json.loads(cursor_path.read_text(encoding="utf-8")).get(
                        "byte_offset"
                    )
                    or 0
                )
                mtime = cursor_path.stat().st_mtime
            except (OSError, ValueError, json.JSONDecodeError):
                pass
        matches = list(projects.glob(f"*/{s.session_id}.jsonl"))
        if matches:
            newest = max(matches, key=lambda m: m.stat().st_mtime)
            st = newest.stat()
            size, wrote = st.st_size, st.st_mtime
        states[s.session_id] = RecorderState(
            attached=is_recorder_attached(s.session_id),
            cursor_offset=offset,
            cursor_mtime=mtime,
            transcript_size=size,
            transcript_mtime=wrote,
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


def recorder_beta_on() -> bool:
    """ベータのrecorderが有効か。

    launchd等から起動すると Claude Code の settings.json の env が渡らないので、
    環境変数に CALM_BETA が無ければ ~/.claude/settings.json の env も見る。
    """
    from src.beta import BETA_ENV, is_enabled
    from src.env_compat import env_get

    if env_get(BETA_ENV) is not None:
        return is_enabled("recorder")
    try:
        settings = json.loads(
            (Path.home() / ".claude" / "settings.json").read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        return False
    raw = str((settings.get("env") or {}).get(BETA_ENV) or "")
    return "recorder" in {name.strip().lower() for name in raw.split(",")}


def apply_fixes(
    findings: list[Finding],
    *,
    url: str,
    ensure_recorder: bool,
    recorder_enabled: bool = False,
) -> list[dict]:
    from src.services import recorder_launcher_service as rl

    done: list[dict] = []
    for f in findings:
        try:
            if f.fix in ("recorder_start", "recorder_restart") and not recorder_enabled:
                continue  # ベータが無効なら記録係は起動しない（念のため。判定側でも出さない）
            if f.fix == "recorder_start" and ensure_recorder:
                r = rl.start(
                    calm_root=_PROJECT_ROOT,
                    session_id=f.session_id,
                    pid=f.extra.get("pid"),
                )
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


def report_to_calm(
    findings: list[Finding], fixes: list[dict], *, url: str, topic_id: int
) -> None:
    lines = [f"- [{f.kind}] {f.detail}" for f in findings]
    lines += [
        f"- 直した: {d['key']} → {d.get('result') or d.get('error')}" for d in fixes
    ]
    content = "セッション見張りの結果（前回から変わった）\n\n" + (
        "\n".join(lines) or "- ずれ無し"
    )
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
    p.add_argument(
        "--apply", action="store_true", help="直せるずれを直す（既定は見るだけ）"
    )
    p.add_argument(
        "--ensure-recorder",
        action="store_true",
        help="記録係がついていない作業中セッションに起動する",
    )
    p.add_argument(
        "--report-topic", type=int, help="前回と違うときにログを残すトピック"
    )
    p.add_argument("--url", default=f"http://{HTTP_HOST}:{HTTP_PORT}/mcp")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

    from hooks.recorder_marker import is_recorder_cwd

    now = time.time()
    live = load_live_sessions()
    agent_pids = {int(s.pid) for s in live if s.pid and _pid_alive(s.pid)}
    sessions, acts = load_calm_rows(_db_path(), agent_pids)
    recorders = load_recorders(live)
    live_pids = agent_pids | {
        int(r["cli_pid"])
        for r in sessions
        if r.get("cli_pid") and _pid_alive(r["cli_pid"])
    }
    recorder_enabled = recorder_beta_on()
    findings = assess(
        live,
        sessions,
        acts,
        recorders,
        now,
        is_recorder_cwd=is_recorder_cwd,
        live_pids=live_pids,
        recorder_enabled=recorder_enabled,
    )
    fixes = (
        apply_fixes(
            findings,
            url=args.url,
            ensure_recorder=args.ensure_recorder,
            recorder_enabled=recorder_enabled,
        )
        if args.apply
        else []
    )

    state_path = _state_dir() / "last.json"
    prev_keys: set[str] = set()
    if state_path.exists():
        try:
            prev_keys = set(
                json.loads(state_path.read_text(encoding="utf-8")).get("keys", [])
            )
        except (OSError, json.JSONDecodeError):
            pass
    keys = sorted(f.key() for f in findings)
    changed = set(keys) != prev_keys
    snapshot = {
        "at": datetime.now(UTC).isoformat(),
        "live": len(live),
        "running": len([s for s in live if s.pid and s.pid in live_pids]),
        "recorder_beta": recorder_enabled,
        "keys": keys,
        "findings": [asdict(f) for f in findings],
        "fixes": fixes,
    }
    if args.apply:  # 見るだけの実行では前回の結果を書き換えない
        state_path.write_text(
            json.dumps(snapshot, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        if changed and args.report_topic:
            report_to_calm(findings, fixes, url=args.url, topic_id=args.report_topic)

    if args.json:
        print(json.dumps(snapshot, ensure_ascii=False, indent=1))
    else:
        print(
            f"一覧のセッション{len(live)}（動いているもの{snapshot['running']}） / ずれ{len(findings)}件 / "
            f"直した{len(fixes)}件 / 記録係のベータ{'有効' if recorder_enabled else '無効（記録係は見ない）'}"
        )
        for f in findings:
            print(f"  [{f.kind}] {f.session_id or ''} {f.activity_id or ''} {f.detail}")
        for d in fixes:
            print(f"  直した {d['key']}: {d.get('result') or d.get('error')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
