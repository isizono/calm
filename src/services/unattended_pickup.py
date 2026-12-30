"""誰も片づけない回答と掲示板の返事を、記録だけをするClaudeに渡す。

回答は、待っている窓（Claude Codeのセッション）が起きて片づける
（hooks/ask_waiter_hook.py）。窓が1つも無い・起きなかった・起きた窓が片づけなかった
ときは誰も拾わないので、回答から15分たっても残っていれば、サーバーが `claude -p` を
1回だけ起動する。起動するClaudeに渡すのはCALMの記録の道具だけで、ファイルも
コマンドも触れない。CALMの記録のうちできることも、サーバー側で絞る（record_only.py）。

見回りはしない。回答か返事の保存・セッションの終了・サーバーの起動のたびに残りを数え、
次に期限が来る時刻のタイマーを1本だけ持つ。1件の起動は1回まで、1日に渡すのは
MAX_ITEMS_PER_DAY件までで、片づかなかった件は引き取りの印を外し、次に開いた窓が拾う。
起動に失敗したらBACKOFF_SECONDSのあいだ起動しない。`claude` が無い環境では何もしない。
`CALM_UNATTENDED_PICKUP=0` で止められる。
"""

from __future__ import annotations

import calendar
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from hooks import ask_wake
from hooks.hook_state import HookState
from src.db import get_connection
from src.handling_table import amount
from src.infra.session_identity import RECORD_ONLY_ENV
from src.services import recorder_launcher_service, session_ledger_service
from src.services.board_service import OPEN_QUESTION_SQL

logger = logging.getLogger(__name__)

ENABLE_ENV = "CALM_UNATTENDED_PICKUP"
# 回答からこの時間は、待っている窓に任せる
DELAY_SECONDS = amount("unattended_delay_minutes") * 60
# 引き取った窓が片づけるのを待つ時間
CLAIM_FRESH_SECONDS = 10 * 60
RUN_TIMEOUT_SECONDS = 10 * 60
# これより古い回答は拾わない
PICKUP_DAYS = amount("pickup_days")
MAX_PER_RUN = 10
MAX_ITEMS_PER_DAY = amount("unattended_per_day")
BACKOFF_SECONDS = 60 * 60
# 窓と取り合って負けたときに数え直すまでの時間
RETRY_SECONDS = 60
MODEL = "sonnet"
# 引き取りの印の持ち主。DONE_OWNERは、記録することが無いと確かめ終えた掲示板の返事
OWNER = "unattended"
DONE_OWNER = "unattended:done"

INSTRUCTIONS_PATH = Path("hooks") / "unattended_pickup_instructions.md"
# 記録に要る道具だけ。これ以外は --permission-mode dontAsk で断られる
ALLOWED_TOOLS = (
    "search", "find_answers", "get_by_ids", "get_asks", "get_activities", "get_topics",
    "get_decisions", "get_logs", "add_decisions", "resolve_ask", "update_activity",
)
# 呼び出し元の会話の中にいると誤解させる変数は、起動するClaudeに引き継がない
# 渡した件を読むか書くかした道具。searchだけで終わった実行は、件を見ていないので成功にしない
_HANDLING_TOOLS = ("get_by_ids", "get_asks", "get_logs", "add_decisions", "resolve_ask")
_STRIPPED_ENV = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PID",
                 "CLAUDE_PLUGIN_ROOT", "CLAUDE_PROJECT_DIR")

_lock = threading.Lock()
# 数え直しは1本ずつ（同時に走ると同じ件を二重に引き取る）
_evaluating = threading.Lock()
_timer: threading.Timer | None = None
_running = False
_enabled = False
_blocked_until = 0.0


def enable() -> None:
    """長く動くサーバーが起動時に呼ぶ。呼ばれるまで notify() は何もしない。"""
    global _enabled
    if os.environ.get(ENABLE_ENV) == "0":
        return
    _enabled = True
    # この仕組みを入れる前の回答は拾わない（起点を今にする）
    ask_wake.pickup_since(time.time(), OWNER)
    notify()


def notify() -> None:
    """残りを数え直す。呼び出し元を待たせず、失敗も返さない。"""
    if _enabled:
        _arm(0)


def busy() -> bool:
    """起動の予定か実行中のものがある（サーバーを自動停止させないために見る）。"""
    with _lock:
        return _running or _timer is not None or _evaluating.locked()


def _arm(delay: float) -> None:
    global _timer
    with _lock:
        if _timer is not None:
            _timer.cancel()
        _timer = threading.Timer(delay, _evaluate)
        _timer.daemon = True
        _timer.start()


def _claude_path() -> str | None:
    return shutil.which("claude")


def _calm_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _marker(kind: str, item_id: int) -> Path:
    return ask_wake._dir("unattended_done") / f"{kind}-{item_id}"


def _claim(kind: str, item_id: int) -> tuple[str, float] | None:
    """引き取りの印の (持ち主, 付いた時刻)。無ければNone。"""
    path = ask_wake._claim_path(item_id, kind)
    try:
        return path.read_text(encoding="utf-8"), path.stat().st_mtime
    except OSError:
        return None


def is_being_handled(ask_id: int) -> bool:
    """回答を、起きた窓か記録役が今片づけているところか（引き取ったまま動かない印は数えない）。"""
    claim = _claim("ask", ask_id)
    return claim is not None and time.time() - claim[1] < CLAIM_FRESH_SECONDS


def _drop_claim(kind: str, item_id: int) -> None:
    try:
        ask_wake._claim_path(item_id, kind).unlink(missing_ok=True)
    except OSError:
        pass
    if kind == "ask":
        ask_wake.forget_idle_claim(item_id)


def _epoch(stamp: str) -> float:
    return calendar.timegm(time.strptime(stamp[:19], "%Y-%m-%d %H:%M:%S"))


def _unsettled(conn, pickup_from: float) -> list[tuple[str, int, float]]:
    """片づいていない回答と返事の (種類, id, 保存された時刻)。"""
    since = f"datetime('now', '-{PICKUP_DAYS} days')"
    asks = conn.execute(
        f"""
        SELECT id, answered_at FROM asks
         WHERE status = 'answered' AND triage IS NULL AND kind = 'ask'
           AND answered_at >= {since} AND answered_at >= datetime(?, 'unixepoch')
         ORDER BY id
        """,
        (int(pickup_from),),
    ).fetchall()
    replies = conn.execute(
        f"""
        SELECT p.id, p.created_at
          FROM board_replies r
          JOIN board_questions q ON q.log_id = r.question_log_id
          JOIN discussion_logs p ON p.id = r.log_id
         WHERE {OPEN_QUESTION_SQL} AND p.retracted_at IS NULL AND r.delivered_session_id IS NULL
           AND p.created_at >= {since} AND p.created_at >= datetime(?, 'unixepoch')
         ORDER BY p.id
        """,
        (int(pickup_from),),
    ).fetchall()
    return [("ask", r[0], _epoch(r[1])) for r in asks] + [("board", r[0], _epoch(r[1])) for r in replies]


def _takeable_at(conn, kind: str, saved_at: float, claim: tuple[str, float] | None) -> float | None:
    """記録役が引き取ってよくなる時刻。窓に任せきる件はNone。"""
    ready_at = saved_at + DELAY_SECONDS
    if claim and not session_ledger_service.is_cli_session_gone(conn, claim[0]):
        if kind == "board":
            # 返事は起きた窓が読んだら片づき（問いは開いたままでよい）
            return None
        ready_at = max(ready_at, claim[1] + CLAIM_FRESH_SECONDS)
    return ready_at


def _handed_over_today(now: float) -> list[float]:
    """この24時間に記録役へ渡した件の、渡した時刻。"""
    times = []
    for marker in ask_wake._dir("unattended_done").iterdir():
        try:
            at = marker.stat().st_mtime
        except OSError:
            continue
        if now - at < 86400:
            times.append(at)
    return times


def _plan(now: float) -> tuple[list[tuple[str, int, float]], float | None]:
    """今渡す件(種類, id, 保存された時刻)と、次に数え直す時刻。"""
    pickup_from = ask_wake.pickup_since(now, OWNER)
    due: list[tuple[str, int, float]] = []
    later: list[float] = []
    conn = get_connection()
    try:
        for kind, item_id, saved_at in _unsettled(conn, pickup_from):
            claim = _claim(kind, item_id)
            if claim and claim[0] == DONE_OWNER:
                continue
            if claim and claim[0] == OWNER:
                # 起動した側が後始末の前に落ちた印は、期限を過ぎたら外して窓に返す
                if now - claim[1] >= RUN_TIMEOUT_SECONDS:
                    _drop_claim(kind, item_id)
                else:
                    later.append(claim[1] + RUN_TIMEOUT_SECONDS)
                continue
            if _marker(kind, item_id).exists():
                continue
            if kind == "board" and ask_wake.was_read(item_id):
                continue
            ready_at = _takeable_at(conn, kind, saved_at, claim)
            if ready_at is None:
                continue
            if ready_at <= now:
                due.append((kind, item_id, saved_at))
            else:
                later.append(ready_at)
    finally:
        conn.close()
    if due:
        today = _handed_over_today(now)
        room = max(0, MAX_ITEMS_PER_DAY - len(today))
        if room == 0:
            later.append(min(today) + 86400)
        due = due[:min(room, MAX_PER_RUN)]
    return due, min(later, default=None)


def _evaluate() -> None:
    global _timer, _running
    with _evaluating:
        with _lock:
            _timer = None
            if _running:
                # 実行が終わったときに数え直す
                return
        try:
            if _claude_path() is None:
                return
            now = time.time()
            if now < _blocked_until:
                _arm(_blocked_until - now)
                return
            due, next_at = _plan(now)
            taken = [(kind, item_id) for kind, item_id, saved_at in due if _take(kind, item_id, saved_at)]
            if taken:
                with _lock:
                    _running = True
                threading.Thread(target=_run, args=(taken,), daemon=True).start()
            elif due:
                _arm(RETRY_SECONDS)
            elif next_at is not None:
                _arm(max(1.0, next_at - now))
        except Exception:  # noqa: BLE001
            logger.warning("unattended pickup failed", exc_info=True)


def _take(kind: str, item_id: int, saved_at: float) -> bool:
    """渡した印と引き取りの印を取る。ほかのサーバーや窓に先を越されたらFalse。"""
    marker = _marker(kind, item_id)
    try:
        # 排他作成。同じDBを見るサーバーが2つ同時に数えても、渡すのは1つだけ
        os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return False
    claim = _claim(kind, item_id)
    if claim:
        conn = get_connection()
        try:
            ready_at = _takeable_at(conn, kind, saved_at, claim)
        finally:
            conn.close()
        # 数えた後に窓が引き取った
        if ready_at is None or ready_at > time.time():
            marker.unlink(missing_ok=True)
            return False
        _drop_claim(kind, item_id)
    if not ask_wake.claim(item_id, OWNER, kind):
        marker.unlink(missing_ok=True)
        return False
    return True


def build_prompt(items: list[tuple[str, int]]) -> str:
    asks = [i for kind, i in items if kind == "ask"]
    replies = [i for kind, i in items if kind == "board"]
    lines = ["次の件は回答が届いたまま誰も片づけていない。指示のとおり記録してください。"]
    if asks:
        lines.append(f"回答済みのask: {', '.join(map(str, asks))}")
    if replies:
        lines.append(f"掲示板の返事(log): {', '.join(map(str, replies))}")
    return "\n".join(lines)


def build_command(claude: str, run_dir: Path, calm_root: Path) -> list[str]:
    config = recorder_launcher_service.build_mcp_config(calm_root)
    # launcherがこの値を見て、サーバーに「記録だけの呼び出し」と伝える
    config["mcpServers"]["calm"].setdefault("env", {})[RECORD_ONLY_ENV] = "1"
    mcp = run_dir / "mcp.json"
    mcp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    return [
        claude, "-p",
        "--model", MODEL,
        # ユーザーの設定・CLAUDE.md・プラグインのhookを読ませない
        "--setting-sources", "",
        "--strict-mcp-config", "--mcp-config", str(mcp),
        "--tools", "",
        "--allowedTools",
        ",".join(f"{recorder_launcher_service.MCP_TOOL_PREFIX}{name}" for name in ALLOWED_TOOLS),
        "--permission-mode", "dontAsk",
        "--no-session-persistence",
        "--output-format", "stream-json", "--verbose",
        # 引数で本文を渡すと、Windowsのclaude.cmdは1行目で切る
        "--append-system-prompt-file", str(calm_root / INSTRUCTIONS_PATH),
    ]


def _calm_answered(stdout: str) -> bool:
    """渡した件を扱うCALMの道具が、1回でもエラーでない結果を返したか。

    CALMに繋がらなくてもclaudeは正常に終わるので、終了コードだけでは分からない。
    """
    handling = {recorder_launcher_service.MCP_TOOL_PREFIX + name for name in _HANDLING_TOOLS}
    called: set[str] = set()
    for line in stdout.splitlines():
        try:
            content = json.loads(line)["message"]["content"]
            for block in content:
                if block.get("type") == "tool_use":
                    if block["name"] in handling:
                        called.add(block["id"])
                elif block.get("type") == "tool_result":
                    if block.get("tool_use_id") in called and not block.get("is_error"):
                        return True
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return False


def _launch(items: list[tuple[str, int]]) -> bool:
    """記録役を1回動かし、CALMを使って正常に終わればTrue。出力はlast.logに残す。"""
    claude = _claude_path()
    if claude is None:
        return False
    calm_root = _calm_root()
    run_dir = HookState.BASE_DIR / "unattended_runs"
    run_dir.mkdir(parents=True, exist_ok=True)
    # recorder_runs配下のcwdは、CALMのhookが読み込まれても記録役として何もしない
    cwd = recorder_launcher_service.recorder_cwd()
    cwd.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        build_command(claude, run_dir, calm_root),
        input=build_prompt(items),
        cwd=cwd,
        env={k: v for k, v in os.environ.items() if k not in _STRIPPED_ENV},
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=RUN_TIMEOUT_SECONDS,
    )
    (run_dir / "last.log").write_text(
        f"items={items}\nexit={result.returncode}\n{result.stdout}\n{result.stderr}", encoding="utf-8"
    )
    return result.returncode == 0 and _calm_answered(result.stdout)


def _run(items: list[tuple[str, int]]) -> None:
    global _running, _blocked_until
    ok = False
    try:
        logger.info("unattended pickup: launching claude for %s", items)
        ok = _launch(items)
    except Exception:  # noqa: BLE001
        logger.warning("unattended pickup: claude did not finish", exc_info=True)
    if not ok:
        # 未ログイン・使用量の上限などで落ちる間に、残りの件の1回を使い切らない
        _blocked_until = time.time() + BACKOFF_SECONDS
    try:
        _give_back(items, ok)
    finally:
        with _lock:
            _running = False
        notify()


def _give_back(items: list[tuple[str, int]], ok: bool) -> None:
    """片づかなかった件の印を外し、次に開いた窓が拾えるようにする。"""
    conn = get_connection()
    try:
        left = {(kind, item_id) for kind, item_id, _ in _unsettled(conn, 0)}
    finally:
        conn.close()
    for kind, item_id in items:
        if (kind, item_id) not in left:
            continue
        if kind == "board" and ok:
            # 返事は、問いを閉じずに「記録することは無い」で終わってよい
            ask_wake._claim_path(item_id, kind).write_text(DONE_OWNER, encoding="utf-8")
        else:
            _drop_claim(kind, item_id)
