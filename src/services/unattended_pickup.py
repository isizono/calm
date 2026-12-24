"""誰も片づけない回答と掲示板の返事を、記録だけをするClaudeに渡す。

回答は、待っている窓（Claude Codeのセッション）が起きて片づける
（hooks/ask_waiter_hook.py）。窓が1つも無い・起きなかった・起きた窓が片づけなかった
ときは誰も拾わないので、回答から15分たっても残っていれば、サーバーが `claude -p` を
1回だけ起動する。起動するClaudeに渡すのはCALMの記録の道具だけで、ファイルも
コマンドも触れない。

見回りはしない。回答か返事の保存・セッションの終了・サーバーの起動のたびに残りを数え、
次に期限が来る時刻のタイマーを1本だけ持つ。1件の起動は1回までで、片づかなかった件は
引き取りの印を外し、次に開いた窓が拾う。`claude` が無い環境では何もしない。
`CALM_UNATTENDED_PICKUP=0` で止められる。
"""

from __future__ import annotations

import calendar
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
from src.services import recorder_launcher_service, session_ledger_service
from src.services.board_service import OPEN_QUESTION_SQL

logger = logging.getLogger(__name__)

ENABLE_ENV = "CALM_UNATTENDED_PICKUP"
# 回答からこの時間は、待っている窓に任せる
DELAY_SECONDS = 15 * 60
# 引き取った窓が片づけるのを待つ時間
CLAIM_FRESH_SECONDS = 10 * 60
RUN_TIMEOUT_SECONDS = 10 * 60
# これより古い回答は拾わない
PICKUP_DAYS = 7
MAX_PER_RUN = 10
MODEL = "sonnet"
OWNER = "unattended"

INSTRUCTIONS_PATH = Path("hooks") / "unattended_pickup_instructions.md"
# 記録に要る道具だけ。これ以外は --permission-mode dontAsk で断られる
ALLOWED_TOOLS = (
    "search", "find_answers", "get_by_ids", "get_asks", "get_activities", "get_topics",
    "get_decisions", "get_logs", "add_decisions", "add_logs", "resolve_ask",
    "update_activity",
)
# 呼び出し元の会話の中にいると誤解させる変数は、起動するClaudeに引き継がない
_STRIPPED_ENV = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PID",
                 "CLAUDE_PLUGIN_ROOT", "CLAUDE_PROJECT_DIR")

_lock = threading.Lock()
# 数え直しは1本ずつ（同時に走ると同じ件を二重に引き取る）
_evaluating = threading.Lock()
_timer: threading.Timer | None = None
_running = False
_enabled = False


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
         WHERE {OPEN_QUESTION_SQL} AND p.retracted_at IS NULL
           AND p.created_at >= {since} AND p.created_at >= datetime(?, 'unixepoch')
         ORDER BY p.id
        """,
        (int(pickup_from),),
    ).fetchall()
    return [("ask", r[0], _epoch(r[1])) for r in asks] + [("board", r[0], _epoch(r[1])) for r in replies]


def _plan(now: float) -> tuple[list[tuple[str, int]], float | None]:
    """今渡す件と、次に数え直す時刻。"""
    pickup_from = ask_wake.pickup_since(now, OWNER)
    due: list[tuple[str, int]] = []
    later: list[float] = []
    conn = get_connection()
    try:
        for kind, item_id, saved_at in _unsettled(conn, pickup_from):
            claim = _claim(kind, item_id)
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
            ready_at = saved_at + DELAY_SECONDS
            if claim and not session_ledger_service.is_cli_session_gone(conn, claim[0]):
                if kind == "board":
                    # 返事は起きた窓が読んだら片づき（問いは開いたままでよい）
                    continue
                ready_at = max(ready_at, claim[1] + CLAIM_FRESH_SECONDS)
            if ready_at <= now:
                due.append((kind, item_id))
            else:
                later.append(ready_at)
    finally:
        conn.close()
    return due[:MAX_PER_RUN], min(later, default=None)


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
            due, next_at = _plan(now)
            taken = [item for item in due if _take(*item)]
            if taken:
                with _lock:
                    _running = True
                threading.Thread(target=_run, args=(taken,), daemon=True).start()
            elif next_at is not None:
                _arm(max(1.0, next_at - now))
        except Exception:  # noqa: BLE001
            logger.warning("unattended pickup failed", exc_info=True)


def _take(kind: str, item_id: int) -> bool:
    """引き取りの印を取り、渡した印を残す。窓と同時に取りに行って負けたらFalse。"""
    if _marker(kind, item_id).exists():
        return False
    _drop_claim(kind, item_id)
    if not ask_wake.claim(item_id, OWNER, kind):
        return False
    _marker(kind, item_id).touch()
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
    mcp = recorder_launcher_service.write_mcp_json(run_dir, calm_root)
    return [
        claude, "-p",
        "--model", MODEL,
        # ユーザーの設定・プラグインのhookを読ませない
        "--setting-sources", "project",
        "--strict-mcp-config", "--mcp-config", str(mcp),
        "--tools", "",
        "--allowedTools",
        ",".join(f"{recorder_launcher_service.MCP_TOOL_PREFIX}{name}" for name in ALLOWED_TOOLS),
        "--permission-mode", "dontAsk",
        "--no-session-persistence",
        "--append-system-prompt", (calm_root / INSTRUCTIONS_PATH).read_text(encoding="utf-8"),
    ]


def _launch(items: list[tuple[str, int]]) -> bool:
    """記録役を1回動かし、正常に終わればTrue。出力はlast.logに残す。"""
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
    return result.returncode == 0


def _run(items: list[tuple[str, int]]) -> None:
    global _running
    ok = False
    try:
        logger.info("unattended pickup: launching claude for %s", items)
        ok = _launch(items)
    except Exception:  # noqa: BLE001
        logger.warning("unattended pickup: claude did not finish", exc_info=True)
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
        # 返事は、問いを閉じずに「記録することは無い」で終わってよい
        if (kind, item_id) in left and (kind == "ask" or not ok):
            _drop_claim(kind, item_id)
