"""Stop hook: 返事待ちのまま人が戻らないとき、応答末尾の依頼欄をaskにする。

応答の最後に依頼欄（`## 依頼` 等の見出しか `依頼:` で始まる行から末尾まで）が
あれば、asyncRewakeで裏に残って待つ。CALM_ABSENT_ASK_MINUTES（既定15分）の間
このセッションに人の発話が来なければ、依頼欄の文をそのままaskにして積み、
回答が来たらセッションを起こす（exit 2）。

- 本文中の質問は拾わない。依頼欄だけを使う（応答の途中の疑問文や状況報告を
  askにしてしまうと、人の受け箱が業務報告で埋まるため）
- askはcheck_in中の作業（完了していないもの）を止めるaskとして積む。check_in先が
  無いセッションでは作らない
- 次のStop・人の発話（UserPromptSubmit）・SessionStartのclearで世代
  （absent_ask_gen）が変わったら、何もせず抜ける
- セッションが先に終わった（CLAUDE_PIDが消えた）ら、その時点で通知なしのaskにする。
  /exit等でhookごと止められた場合は absent_ask_session_end_hook.py が同じことをする
- 同じセッションが前に自動で作ってまだ開いているaskは、新しいaskを作るときに取り下げる
- 人がセッションに戻って発話したら、開いている自動askを取り下げる（on_user_returned）
- 待ち時間0は無効。サブエージェント・無人実行・リモート接続では動かない

想定外の例外はすべて握って exit 0 にする（誤って起こさないことを優先する）。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

import filelock

_project_root = Path(__file__).resolve().parents[1]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from hooks.hook_state import HookState
from hooks.remote_mode import is_remote_connection
from src.env_compat import env_get
from src.harness import select_harness
from src.infra.lock_file import is_process_alive

DEFAULT_MINUTES = 15
POLL_INTERVAL_SECONDS = 15
# ask_answer_rewake_hook.pyと同じ理由で、hooks.jsonのtimeout(86400)より先に自分から終わる
WAIT_LIMIT_SECONDS = 86400 - 300

AUTO_ASK_TAG = "stop-escalation"
QUESTION_MAX_LEN = 500
CONTEXT_MESSAGE_MAX_LEN = 6000

_KEYWORDS = r"(?:依頼|お願い|確認のお願い|ご確認のお願い)"
# 見出しだけの行: `## 依頼` / `**依頼**` / `【依頼】` / `依頼:`（後ろが空）
_HEADING_RE = re.compile(
    rf"^\s*(?:#{{1,6}}\s*{_KEYWORDS}\s*[:：]?|\*\*{_KEYWORDS}\s*[:：]?\*\*\s*[:：]?|【{_KEYWORDS}】\s*[:：]?|{_KEYWORDS}\s*[:：])\s*$"
)
# 見出しと本文が1行: `依頼: ○○` / `**依頼**: ○○` / `**依頼:** ○○`
_INLINE_RE = re.compile(
    rf"^\s*(?:\*\*)?{_KEYWORDS}\s*(?:\*\*)?\s*[:：]\s*(?:\*\*\s*)?(\S.*)$"
)

_ANSWERED_TEMPLATE = (
    "CALM: 返事待ちの依頼から自動で作ったask #{id} に回答がありました(status: {status})。"
    "get_asks(ids=[{id}], status=null) で回答を読み、回答に沿って作業を続けてください。"
    "答えを決定として残すなら add_decisions の item に resolves=[get_asksのgoal_conditionsにある条件id] "
    "を付けて記録し、残さないなら resolve_ask(action='triage', verdict='dismiss', dismiss_reason=...) で閉じてください。"
)

USER_RETURNED_REASON = "ユーザーがセッションに戻って直接やりとりしたため取り下げ"
SUPERSEDED_REASON = "同じセッションの新しい依頼で置き換えたため取り下げ"


def threshold_minutes() -> int:
    raw = env_get("CALM_ABSENT_ASK_MINUTES", str(DEFAULT_MINUTES))
    try:
        return int(str(raw).strip())
    except ValueError:
        return DEFAULT_MINUTES


def extract_request(message: str | None) -> str | None:
    """応答の依頼欄（最後に現れた依頼見出しから末尾まで）を返す。無ければNone。"""
    if not message:
        return None
    lines = message.splitlines()
    for idx in range(len(lines) - 1, -1, -1):
        line = lines[idx]
        if _HEADING_RE.match(line):
            body = "\n".join(lines[idx + 1:]).strip()
            return body or None
        m = _INLINE_RE.match(line)
        if m:
            body = "\n".join([m.group(1), *lines[idx + 1:]]).strip()
            return body or None
    return None


def last_assistant_text(transcript_path: str | None) -> str | None:
    """transcriptの末尾から、最後の人の発話より後にある最後のassistantの文を返す。"""
    if not transcript_path:
        return None
    try:
        raw_lines = Path(transcript_path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for raw in reversed(raw_lines):
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        etype = entry.get("type")
        content = (entry.get("message") or {}).get("content")
        if etype == "user":
            is_prompt = isinstance(content, str) or (
                isinstance(content, list)
                and any(isinstance(c, dict) and c.get("type") == "text" for c in content)
            )
            if is_prompt:
                return None
            continue
        if etype != "assistant":
            continue
        if isinstance(content, str) and content.strip():
            return content
        if isinstance(content, list):
            parts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
            text = "\n".join(p for p in parts if p)
            if text.strip():
                return text
    return None


def _claim_lock(session_id: str) -> filelock.BaseFileLock:
    lock_dir = HookState.BASE_DIR / "absent_ask"
    lock_dir.mkdir(parents=True, exist_ok=True)
    return filelock.FileLock(str(lock_dir / f"{session_id.replace('/', '_')}.lock"), timeout=10)


def create_auto_ask(session_id: str, gen: str, *, notify: bool) -> int | None:
    """待っていた依頼（世代genのもの）をaskにする。作ったaskのidを返す。

    同じ依頼を二度askにしないよう、ロックの中で保留中の依頼を取り出してから作る
    （Stopで待っているhookとSessionEndのhookが同時に来ることがある）。
    """
    state = HookState(session_id)
    with _claim_lock(session_id):
        pending = state.get_absent_ask_pending()
        if not pending or pending.get("gen") != gen:
            return None
        state.clear_absent_ask_pending()

    activity_id = state.get_checked_in_activity()
    if activity_id is None:
        return None

    from src.db import get_connection
    from src.services import ask_service
    from src.services.tag_service import get_entity_tags

    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT title, status FROM activities WHERE id = ?", (activity_id,)
        ).fetchone()
        if row is None or row["status"] == "completed":
            return None
        activity_title = row["title"]
        tags = [
            t for t in get_entity_tags(conn, "activity_tags", "activity_id", activity_id)
            if t.startswith("domain:")
        ]
    finally:
        conn.close()
    if not tags:
        return None

    for old_id in state.get_absent_ask_ids():
        ask_service.withdraw_ask(old_id, SUPERSEDED_REASON, session_id=session_id)
        state.remove_tracked_ask_ids([old_id])
    state.set_absent_ask_ids([])

    request = pending["request"]
    question = request if len(request) <= QUESTION_MAX_LEN else request[: QUESTION_MAX_LEN - 1] + "…"
    message = pending.get("message") or ""
    if len(message) > CONTEXT_MESSAGE_MAX_LEN:
        message = "…" + message[-(CONTEXT_MESSAGE_MAX_LEN - 1):]
    waited = "セッションが終わった" if not notify else f"{pending.get('minutes', DEFAULT_MINUTES)}分返事が無かった"
    context = (
        f"{waited}ため、セッションの最後の応答の依頼欄から自動で作ったask。\n"
        f"作業: {activity_title}\n"
        f"作業場所: {pending.get('cwd') or '不明'}\n\n"
        f"最後の応答:\n{message}"
    )
    result = ask_service.add_ask(
        question,
        blocks=[activity_id],
        tags=[*tags, AUTO_ASK_TAG],
        context=context,
        session_id=session_id,
        notify=notify,
    )
    if "error" in result:
        return None
    ask_id = result["id"]
    state.set_absent_ask_ids([ask_id])
    if notify:
        # 待っているこのhookが途切れても、次の発話・SessionStartの一覧で知らせられるように
        state.add_tracked_ask_ids([ask_id])
    return ask_id


def on_user_returned(session_id: str) -> None:
    """人がこのセッションで発話したときに呼ぶ（UserPromptSubmit）。

    待っている依頼を取り消し、すでに作った自動askが開いていれば取り下げる。
    """
    state = HookState(session_id)
    state.clear_absent_ask_gen()
    state.clear_absent_ask_pending()
    ids = state.get_absent_ask_ids()
    if not ids:
        return
    state.set_absent_ask_ids([])
    if is_remote_connection():
        return
    from src.services import ask_service

    for ask_id in ids:
        ask_service.withdraw_ask(ask_id, USER_RETURNED_REASON, session_id=session_id)
    state.remove_tracked_ask_ids(ids)


def _read_int_env(name: str) -> int | None:
    raw = os.environ.get(name)
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _ask_status(ask_id: int) -> str | None:
    import sqlite3

    from src.db import get_db_path

    try:
        conn = sqlite3.connect(f"file:{get_db_path()}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute("SELECT status FROM asks WHERE id = ?", (ask_id,)).fetchone()
        return row[0] if row else "missing"
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _wait(session_id: str, gen: str, minutes: int, *, sleep, now) -> int:
    state = HookState(session_id)
    claude_pid = _read_int_env("CLAUDE_PID")
    start = now()

    # 1. 人が戻るのを待つ
    while True:
        if state.get_absent_ask_gen() != gen:
            return 0
        if claude_pid is not None and not is_process_alive(claude_pid):
            create_auto_ask(session_id, gen, notify=False)
            return 0
        if now() - start >= minutes * 60:
            break
        sleep(POLL_INTERVAL_SECONDS)

    ask_id = create_auto_ask(session_id, gen, notify=True)
    if ask_id is None:
        return 0

    # 2. 回答を待つ（世代が変わっても待つ。人が戻ればon_user_returnedが取り下げる）
    while True:
        if claude_pid is not None and not is_process_alive(claude_pid):
            return 0
        status = _ask_status(ask_id)
        if status in ("answered", "promoted", "dismissed"):
            state.remove_tracked_ask_ids([ask_id])
            state.set_absent_ask_ids([a for a in state.get_absent_ask_ids() if a != ask_id])
            sys.stderr.write(_ANSWERED_TEMPLATE.format(id=ask_id, status=status) + "\n")
            return 2
        if status not in (None, "open"):
            return 0
        if now() - start > WAIT_LIMIT_SECONDS:
            return 0
        sleep(POLL_INTERVAL_SECONDS)


def main(*, sleep=time.sleep, now=time.time) -> int:
    try:
        if os.environ.get("HOOK_STATE_DIR"):
            HookState.BASE_DIR = Path(os.environ["HOOK_STATE_DIR"])

        data = select_harness(hook_event_name="Stop").read_hook_input()
        session_id = data.get("session_id")
        if not session_id or data.get("agent_type"):
            return 0
        if os.environ.get("CLAUDE_CODE_SESSION_ATTENDED") == "0":
            return 0
        minutes = threshold_minutes()
        if minutes <= 0:
            return 0

        state = HookState(session_id)
        # このStopより前に待っていたhookは、依頼欄の有無にかかわらずここで降りる
        gen = uuid.uuid4().hex
        state.set_absent_ask_gen(gen)
        state.clear_absent_ask_pending()

        if is_remote_connection():
            return 0
        message = data.get("last_assistant_message") or last_assistant_text(
            data.get("transcript_path")
        )
        request = extract_request(message)
        if not request:
            return 0

        state.set_absent_ask_pending(
            {
                "gen": gen,
                "request": request,
                "message": message or "",
                "cwd": data.get("cwd") or os.getcwd(),
                "minutes": minutes,
            }
        )
        return _wait(session_id, gen, minutes, sleep=sleep, now=now)
    except Exception:
        return 0


if __name__ == "__main__":
    sys.exit(main())
