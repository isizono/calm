"""PreToolUse hook（書き換えの道具）: この窓が入っている作業に届いた、人の止める指示を1回だけ見せる。

止める指示は src/services/stop_notice_service.py が warnings の行（human_words 付き）として置く。
CALMを呼ばずに書き換えを続ける窓にも届くよう、書き換えの道具の前で見せる。見せ方は
CALM_STOP_NOTICE_MODE で切り替える: deny（既定。その1回の道具を拒否して理由として見せる）／context
（文脈を足すだけで道具は動く）。どちらも見せた行に届けた印を付け、2度目は出さない。
拒否の形で拒否したときは、同じ応答に並んだ残りの呼び出しも拒否する。窓は1つの応答に書き換えを並べ、
拒否の文はその応答の呼び出しが全部終わってから読むので、残りを通すと止める指示を読む前に書き換わる。
同じ応答かは transcript の message.id で見分ける（入力に message.id は無く、tool_use_id から引く）。
Stop hook（hooks/stop_hook.py）も、届く前にターンを終えようとした窓へ同じ take() で1回だけ見せる。
UserPromptSubmit hook も、止まっている間に届いた分を、人が次に話したときに同じ take() で見せる。

人の声の決定で置かれた相手宛ての警告（人の言葉の無い partner の行）も、まだ届いていなければ同じ口で
1回だけ見せる。CALMの道具の応答（warning_middleware）でしか届かないと、CALMを呼ばずに書き換えて終える窓に
届かない。こちらは返事を求める警告なので、拒否の形でも拒否せず文脈を足すだけにする。

この窓が読んだ決定が、読んだ後に置き換え・取り下げ・移し替えられた知らせも同じ口で見せる（文脈を足すだけ）。
読んだ決定の控えはサーバーのメモリにしか無いので、手元のサーバーに聞く。サーバーがいなければ何も出さない。
"""
from __future__ import annotations

import contextlib
import os
import pathlib
import sqlite3
import sys
import time

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

from hooks.hook_db_path import resolve_db_path  # noqa: E402
from hooks.hook_state import HookState  # noqa: E402
from hooks.remote_mode import is_remote_connection  # noqa: E402
from src.env_compat import env_get  # noqa: E402
from src.harness import select_harness  # noqa: E402

_UNDELIVERED = (
    # 作業に宛てた行
    """
    SELECT 1 FROM sessions s JOIN warnings w ON w.activity_id = s.last_checkin_activity_id
    WHERE s.cli_session_id = ? AND s.ended_at IS NULL
      AND w.human_words IS NOT NULL AND w.delivered_at IS NULL AND w.replied_at IS NULL AND w.obsolete_at IS NULL
      AND (w.session_id IS NULL OR w.session_id != s.session_id)
    LIMIT 1
    """,
    # 作業に宛てた、人の言葉の無い相手宛ての警告
    """
    SELECT 1 FROM sessions s JOIN warnings w ON w.activity_id = s.last_checkin_activity_id
    WHERE s.cli_session_id = ? AND s.ended_at IS NULL
      AND w.role = 'partner' AND w.human_voice = 1 AND w.human_words IS NULL
      AND w.delivered_at IS NULL AND w.replied_at IS NULL AND w.obsolete_at IS NULL
      AND (w.session_id IS NULL OR w.session_id != s.session_id)
    LIMIT 1
    """,
)


def _has_undelivered(cli_session_id: str) -> bool:
    """重い import の前に、読み取り専用で届けるべき行があるかだけを見る。"""
    db = resolve_db_path()
    if not os.path.exists(db):
        return False
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
    try:
        for query in _UNDELIVERED:
            try:
                if conn.execute(query, (cli_session_id,)).fetchone() is not None:
                    return True
            except sqlite3.Error:
                continue
    finally:
        conn.close()
    return False


def take_items(cli_session_id: str | None) -> list[dict]:
    """この会話に届いていない止める指示と相手宛ての警告を取り、届けた印を付けて返す。無ければ空。"""
    if not cli_session_id or is_remote_connection() or not _has_undelivered(cli_session_id):
        return []
    from src.db import get_connection
    from src.services import warning_service

    items: list[dict] = []
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        sids = [
            r[0]
            for r in conn.execute(
                "SELECT session_id FROM sessions WHERE cli_session_id = ? AND ended_at IS NULL", (cli_session_id,)
            )
        ]
        for sid in sids:
            fresh = [
                it for it in warning_service.pending_for_session(conn, sid)
                if not it["delivered"] and (it.get("human_words") is not None or it.get("role") == "partner")
            ]
            warning_service.mark_items_delivered(conn, fresh, sid)
            items.extend(fresh)
        conn.commit()
    return items


def take(cli_session_id: str | None) -> str | None:
    """この会話に届いていない止める指示を取り、届けた印を付けて文を返す。無ければ None。"""
    from src.services import warning_service

    items = take_items(cli_session_id)
    return warning_service.render(items) if items else None


_PREMISE_TIMEOUT_SEC = 1
# サーバーが時間内に返さなかった後、書き換えのたびに待たされないよう、この間は聞かない
_PREMISE_PAUSE_SEC = 60


def take_premise_changes(cli_session_id: str | None) -> str | None:
    """この会話の窓が読んだ決定の、まだ知らせていない変化の文をサーバーから取る。無ければ None。

    待つのをやめた後にサーバーが知らせ済みにすると、誰も見ないまま消える。待つ期限を渡し、過ぎていたら
    サーバーは何も取り出さない。
    """
    if not cli_session_id or is_remote_connection():
        return None
    state = HookState(cli_session_id)
    if time.time() - state.get_premise_timeout_at() < _PREMISE_PAUSE_SEC:
        return None
    import http.client
    import json
    import urllib.request

    from src.http_config import HTTP_HOST, HTTP_PORT
    from src.infra.loopback_http import NO_PROXY_OPENER

    request = urllib.request.Request(
        f"http://{HTTP_HOST}:{HTTP_PORT}/session/premise-changes",
        data=json.dumps(
            {"cli_session_id": cli_session_id, "deadline": time.time() + _PREMISE_TIMEOUT_SEC}
        ).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with NO_PROXY_OPENER.open(request, timeout=_PREMISE_TIMEOUT_SEC) as response:
            answer = json.load(response)
    except (OSError, ValueError, http.client.HTTPException) as e:
        # つなぐ途中の時間切れは URLError に包まれて届く
        if isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError):
            state.set_premise_timeout_at(time.time())
        return None
    text = answer.get("text") if isinstance(answer, dict) else None
    return text if isinstance(text, str) else None


# 拒否の文は窓に「PreToolUse:Edit hook error: …」の見出しで出るので、頭で故障ではないと言う
DENY_HEAD = "これは道具の故障ではなく、人の指示です。人の言葉を届けるために、この書き換えを1回だけ止めました。\n"
SIBLING_DENY = (
    "これも道具の故障ではなく、人の指示です。この応答で先に止めた呼び出しと同じ理由で、この呼び出しも止めました。"
    "先に止めた呼び出しの結果にある人の言葉を読んでから、続けるかを決めてください。"
)
# transcript が書かれない作りに変わっても、拒否し続けないための上限
_SIBLING_DENY_MAX_SEC = 60


def _transcript_size(path: str | None) -> int | None:
    try:
        return os.path.getsize(path) if path else None
    except OSError:
        return None


_TAIL_BYTES = 4 * 1024 * 1024


def _tail_entries(path: str, offset: int) -> list[dict]:
    """拒否した時点の少し前から後ろの transcript の行。拒否した呼び出しの行は拒否の前に書かれていることがある。"""
    import json

    start = max(0, offset - _TAIL_BYTES)
    with open(path, "rb") as f:
        f.seek(start)
        lines = f.read().splitlines()
    if start:
        lines = lines[1:]
    entries = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def _tool_use_ids(entry: dict) -> set[str]:
    content = (entry.get("message") or {}).get("content")
    if entry.get("type") != "assistant" or not isinstance(content, list):
        return set()
    return {b.get("id") for b in content if isinstance(b, dict) and b.get("type") == "tool_use"}


def _same_response(denied: dict, data: dict) -> bool:
    """この呼び出しが、拒否した呼び出しと同じ応答に並んだものか。

    Claude Code は transcript を少し遅れてまとめて書くので、呼び出しの行がまだ無いことがある。
    両方の行があれば message.id で比べる。この呼び出しの行がまだ無ければ、拒否した呼び出しの後に
    次の応答が始まった跡（新しい API 呼び出し・別の message.id の行）が無い間は同じ応答とみなす。
    """
    denied_id = denied.get("tool_use_id")
    if data.get("transcript_path") != denied.get("transcript_path") or data.get("tool_use_id") == denied_id:
        return False
    if time.time() - denied.get("at", 0) > _SIBLING_DENY_MAX_SEC:
        return False
    try:
        entries = _tail_entries(denied["transcript_path"], denied["offset"])
    except (OSError, KeyError, TypeError):
        return False
    denied_msg = this_msg = None
    new_response = False
    for entry in entries:
        ids = _tool_use_ids(entry)
        msg = (entry.get("message") or {}).get("id")
        if denied_id in ids:
            denied_msg = msg
        elif denied_msg is not None and (entry.get("type") == "api-request" or (entry.get("type") == "assistant" and msg and msg != denied_msg)):
            new_response = True
        if data.get("tool_use_id") in ids:
            this_msg = msg
    if denied_msg is None:
        return True
    if this_msg is not None:
        return this_msg == denied_msg
    return not new_response


def main() -> None:
    harness = select_harness(hook_event_name="PreToolUse")
    try:
        data = harness.read_hook_input()
        # サブエージェントの道具では出さない（宛先は作業に入っている親の窓）
        if not data or data.get("agent_type"):
            harness.emit_empty()
            return
        cli_session_id = data.get("session_id")
        if os.environ.get("HOOK_STATE_DIR"):
            HookState.BASE_DIR = pathlib.Path(os.environ["HOOK_STATE_DIR"])
        state = HookState(cli_session_id) if cli_session_id else None
        items = take_items(cli_session_id)
        if not items:
            denied = state.get_stop_notice_denied() if state else None
            if denied and _same_response(denied, data):
                harness.emit_permission_decision("deny", SIBLING_DENY)
                return
            if denied:
                state.clear_stop_notice_denied()
            changes = take_premise_changes(cli_session_id)
            if changes:
                harness.emit_additional_context(changes)
            else:
                harness.emit_empty()
            return
        from src.services import warning_service

        text = warning_service.render(items)
        # 拒否するのは人の止める指示だけ（相手宛ての警告は文脈を足すだけ）
        deny = any(it.get("human_words") is not None for it in items)
        if deny and env_get("CALM_STOP_NOTICE_MODE", "deny").lower() == "deny":
            offset = _transcript_size(data.get("transcript_path"))
            if state and data.get("tool_use_id") and offset is not None:
                state.set_stop_notice_denied(
                    {
                        "tool_use_id": data["tool_use_id"],
                        "transcript_path": data["transcript_path"],
                        "offset": offset,
                        "at": time.time(),
                    }
                )
            harness.emit_permission_decision("deny", DENY_HEAD + text)
        else:
            changes = take_premise_changes(cli_session_id)
            harness.emit_additional_context(f"{text}\n{changes}" if changes else text)
    except Exception as e:
        print(f"stop_notice_hook.py error: {e!r}", file=sys.stderr)
        harness.emit_empty()


if __name__ == "__main__":
    main()
