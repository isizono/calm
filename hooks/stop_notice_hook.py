"""PreToolUse hook（書き換えの道具と読む道具）: この窓が入っている作業に届いた、人の止める指示を1回だけ見せる。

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

読む道具（_PACED_TOOLS）の前でも同じ物を見せる。書き換えずに長く調べる窓に、調べ終える前に届けるため。
読む道具は続けて何度も呼ばれるので、前に確かめてから _PACE_SEC たったときだけDBを見る。書き換えの道具の
前では毎回見る。止める指示は読む道具でも拒否の形で見せる。見せるのは1回だけなので、読む前に文脈として
弱く見せると、その後の書き換えを止める機会が無くなる。

手伝い役（サブエージェント）の道具の前では、その窓の作業に効いている止める指示を、親の1回の届けを使わずに
手伝い役ごとに1回見せる（main_for_agent）。DBには書かず、見せた印は手伝い役ごとの状態ファイルに持つ。その
ファイルの更新時刻は、止めた窓自身の手伝い役が動いているかをサーバーが見るのにも使い、SubagentStart で作り、SubagentStop で消す。

届いた後の続き（範囲を絞った・取り下げた・再開した、相手の返事）は、拒否せず文脈として見せる。前に見せた範囲が
別の範囲や全部に変わったときだけは、新しく止める所があるので拒否の形で見せる。

Codex にも登録している（.codex/hooks.json）。Codex は読むのも書くのもシェル（名前は Bash）か apply_patch
なので、区別せず毎回見る。Codex の rollout には message.id が無く、同じ応答の呼び出しを見分けられないので、
止める指示で拒否するのは最初の1回だけにする。

書き換えの呼び出しなら、そのファイルのあるgitの作業ツリーも控える（hooks/touched_folders.py）。
拒否しなかった書き換えは、最後の記録の後の書き換えとして数える（hooks/write_tally.py）。

この窓が読んだ決定が、読んだ後に置き換え・取り下げ・移し替えられた知らせも同じ口で見せる（文脈を足すだけ）。
読んだ決定の控えはサーバーのメモリにしか無いので、手元のサーバーに聞く。サーバーがいなければ何も出さない。
手伝い役の道具の前では聞かない。
"""
from __future__ import annotations

import contextlib
import os
import pathlib
import sqlite3
import sys
import time
from collections.abc import Callable

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

from hooks import touched_folders  # noqa: E402
from hooks.hook_db_path import resolve_db_path  # noqa: E402
from hooks.hook_state import HookState  # noqa: E402
from hooks.remote_mode import is_remote_connection  # noqa: E402
from src.env_compat import env_get  # noqa: E402
from src.handling_table import amount  # noqa: E402
from src.harness import CodexHarness, select_harness  # noqa: E402

# 間を空けて確かめる、読むだけの道具（hooks/hooks.json の matcher と揃える）
_PACED_TOOLS = frozenset({"Read", "Grep", "Glob", "WebFetch", "WebSearch"})
_PACE_SEC = amount("stop_pace_seconds")

# この会話の台帳の行と、今入っている作業（stop_notice_service.current_window と同じ選び方）
_OWN = """
WITH own AS (SELECT session_id, last_checkin_activity_id AS act, last_checkin_at, ended_at FROM sessions
             WHERE cli_session_id = ?),
     cur AS (SELECT act FROM own WHERE act IS NOT NULL ORDER BY ended_at IS NULL DESC, last_checkin_at DESC LIMIT 1)
"""
_UNDELIVERED = (
    # 作業に宛てた、人の止める指示と、人の声の決定で置かれた相手宛ての警告
    f"""{_OWN}
    SELECT 1 FROM warnings w
    WHERE w.activity_id = (SELECT act FROM cur) AND w.role = 'partner' AND w.human_voice = 1
      AND w.delivered_at IS NULL AND w.replied_at IS NULL AND w.obsolete_at IS NULL
      AND (w.session_id IS NULL OR w.session_id NOT IN (SELECT session_id FROM own))
    LIMIT 1
    """,
    # 止める知らせの続き（受けた窓への範囲・取り下げ・再開と、止めた窓への返事）
    f"""{_OWN}
    SELECT 1 FROM stop_notices n JOIN warnings w ON w.id = n.warning_id
    WHERE w.role = 'partner'
      AND (n.update_kind IS NOT NULL AND n.update_seen_at IS NULL
             AND n.update_at >= datetime('now', '-{amount("stop_followup_days")} days')
             AND w.delivered_session_id IN (SELECT session_id FROM own)
           OR w.replied_at IS NOT NULL AND n.reply_seen_at IS NULL AND w.replied_at >= datetime('now', '-{amount("stop_followup_days")} days')
             AND w.session_id IN (SELECT session_id FROM own))
    LIMIT 1
    """,
)
# 手伝い役に見せるかもしれない止める指示
_AGENT_STOPS = (
    f"""{_OWN}
    SELECT 1 FROM warnings w
    WHERE (w.activity_id = (SELECT act FROM cur) OR w.role = 'writer' AND w.session_id IN (SELECT session_id FROM own))
      AND w.human_words IS NOT NULL
      AND w.created_at >= datetime('now', '-{amount("stop_agent_days")} days')
    LIMIT 1
    """,
)


def _any_row(queries: tuple[str, ...], cli_session_id: str) -> bool:
    """重い import の前に、読み取り専用で見るべき行があるかだけを見る。"""
    db = resolve_db_path()
    if not os.path.exists(db):
        return False
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
    try:
        for query in queries:
            try:
                if conn.execute(query, (cli_session_id,)).fetchone() is not None:
                    return True
            except sqlite3.Error:
                continue
    finally:
        conn.close()
    return False


def _has_undelivered(cli_session_id: str) -> bool:
    return _any_row(_UNDELIVERED, cli_session_id)


def take_items(cli_session_id: str | None) -> tuple[list[dict], str | None, bool]:
    """この会話に届いていない止める指示と相手宛ての警告、止める知らせの続きの文を取り、届けた印を付けて返す。
    3つ目は、人の止める指示（範囲が変わった知らせを含む）があるか。"""
    if not cli_session_id or is_remote_connection() or not _has_undelivered(cli_session_id):
        return [], None, False
    from src.db import get_connection
    from src.services import stop_notice_service, warning_service

    items: list[dict] = []
    with contextlib.closing(get_connection(load_vec=False)) as conn:
        # 読む道具は並べて呼ばれ、hookも同時に走る。同じ行を2つの呼び出しに出さないよう、読む前に書き込みの番を取る
        conn.execute("BEGIN IMMEDIATE")
        own = [r[0] for r in conn.execute("SELECT session_id FROM sessions WHERE cli_session_id = ?", (cli_session_id,))]
        window = stop_notice_service.current_window(conn, cli_session_id)
        if window is not None:
            items = [
                it for it in warning_service.pending_for_session(conn, window[0])
                if not it["delivered"] and it["role"] == "partner" and it.get("sender_session_id") not in own
            ]
            warning_service.mark_items_delivered(conn, items, window[0])
        followups, changed = stop_notice_service.take_followups(conn, own)
        conn.commit()
    return items, followups, changed or any(it.get("human_words") is not None for it in items)


def _render(items: list[dict], followups: str | None) -> str | None:
    from src.services import warning_service

    return "\n".join(t for t in (warning_service.render(items) if items else None, followups) if t) or None


def take(cli_session_id: str | None) -> str | None:
    """この会話に届いていない止める指示と、その続きを取り、届けた印を付けて文を返す。無ければ None。"""
    items, followups, _ = take_items(cli_session_id)
    return _render(items, followups) if items or followups else None


def _agent_notice(cli_session_id: str, state: HookState, seen: dict) -> tuple[str | None, bool]:
    """手伝い役に見せる文と、拒否するか。見せた印を seen に付けて残す。"""
    shown: dict = seen["shown"]
    if is_remote_connection() or not (shown or _any_row(_AGENT_STOPS, cli_session_id)):
        return None, False
    from src.db import get_connection
    from src.services import stop_notice_service

    with contextlib.closing(get_connection(load_vec=False)) as conn:
        active = {str(k): v for k, v in stop_notice_service.stops_for_agent(conn, cli_session_id, seen["first"]).items()}
        gone = {str(i) for i in stop_notice_service.ended_for_agent(conn, [int(i) for i in shown if i not in active])}
    # 範囲がまだ返っていないのと「全部」は同じ（どちらも全部が止まる）
    scopes = {i: it["scope"] if stop_notice_service.is_limited(it["scope"]) else "" for i, it in active.items()}
    fresh = [i for i in active if i not in shown]
    changed = [i for i in shown if i in active and shown[i] != scopes[i]]
    widened = [i for i in changed if shown[i]]
    if not (fresh or changed or gone):
        return None, False
    lines = [stop_notice_service.render_for_agent(active[i]) for i in fresh]
    lines += [stop_notice_service.render_agent_change(active[i], widened=i in widened) for i in changed]
    if gone and not fresh:
        lines.append(stop_notice_service.render_agent_change(None))
    seen["shown"] = {**{i: s for i, s in shown.items() if i not in gone}, **scopes}
    with contextlib.suppress(OSError):
        state.set_agent_seen(seen)
    return "\n".join(lines), bool(fresh or widened)


_PREMISE_TIMEOUT_SEC = amount("premise_wait_seconds")
# サーバーが時間内に返さなかった後、書き換えのたびに待たされないよう、この間は聞かない
_PREMISE_PAUSE_SEC = amount("premise_pause_seconds")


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
DENY_HEAD = "これは道具の故障ではなく、人の指示です。人の言葉を届けるために、この呼び出しを1回だけ止めました。\n"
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


def _tool_use_ids(entry: dict) -> set[str | None]:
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


def _due(state: HookState, tool_name: str | None) -> bool:
    """この呼び出しの前で確かめるか。読む道具は前に確かめてから _PACE_SEC たったときだけ。確かめるなら時刻を書く。

    時刻は間を空けるためだけの物なので、読み書きできなくても（Windowsで並んだhookが同じファイルを開いた瞬間など）
    確かめる側に倒す。ここで落ちると、書き換えの前の止める指示まで届かない。
    """
    now = time.time()
    try:
        if tool_name in _PACED_TOOLS and 0 <= now - state.get_warning_checked_at() < _PACE_SEC:
            return False
        state.set_warning_checked_at(now)
    except OSError as e:
        print(f"stop_notice_hook.py clock error: {e!r}", file=sys.stderr)
    return True


def _note_folder(data: dict) -> None:
    """書き換える場所を控える（launcherが目印にする）。控えられなくても、止める指示は届ける。"""
    try:
        touched_folders.note(data)
    except Exception as e:
        print(f"stop_notice_hook.py folder error: {e!r}", file=sys.stderr)


def _agent_transcript(data: dict, agent_id: str) -> str | None:
    """手伝い役自身の会話の記録。入力の transcript_path は親のもので、手伝い役の呼び出しは載らない。"""
    parent, session = data.get("transcript_path"), data.get("session_id")
    if not parent or not session:
        return None
    path = pathlib.Path(parent).parent / session / "subagents" / f"agent-{agent_id}.jsonl"
    return str(path) if path.is_file() else None


def _emit(
    harness, state: HookState | None, data: dict, text: str | None, stop: bool,
    more: Callable[[], str | None] = lambda: None,
) -> bool:
    """見せる文を出し、この呼び出しを拒否したらTrue。stop は人の止める指示を含むか。出す文が無ければ、拒否した呼び出しと同じ応答の残りかだけを見る。

    more は、拒否しないと決まってから取りに行く文（取ると知らせ済みになるので、拒否する呼び出しでは取らない）。
    """
    if text is None:
        denied = state.get_stop_notice_denied() if state else None
        if denied and _same_response(denied, data):
            harness.emit_permission_decision("deny", SIBLING_DENY)
            return True
        if denied:
            assert state is not None  # denied は state からしか読まれない
            state.clear_stop_notice_denied()
        if added := more():
            harness.emit_additional_context(added)
        else:
            harness.emit_empty()
        return False
    if stop and env_get("CALM_STOP_NOTICE_MODE", "deny").lower() == "deny":
        offset = _transcript_size(data.get("transcript_path"))
        if state and data.get("tool_use_id") and offset is not None and not isinstance(harness, CodexHarness):
            state.set_stop_notice_denied(
                {
                    "tool_use_id": data["tool_use_id"],
                    "transcript_path": data["transcript_path"],
                    "offset": offset,
                    "at": time.time(),
                }
            )
        harness.emit_permission_decision("deny", DENY_HEAD + text)
        return True
    # 拒否するのは人の止める指示だけ（相手宛ての警告と、止める知らせの続きは文脈を足すだけ）
    harness.emit_additional_context("\n".join(t for t in (text, more()) if t))
    return False


def main_for_agent(harness, data: dict) -> bool:
    """手伝い役の呼び出し。親の窓の届けた印・時刻・拒否の印には触らない。"""
    cli_session_id, agent_id = data.get("session_id"), data.get("agent_id")
    if not cli_session_id or not isinstance(agent_id, str) or not agent_id:
        harness.emit_empty()
        return False
    state = HookState(cli_session_id).for_agent(agent_id)
    if data.get("hook_event_name") == "SubagentStop":
        state.clear_agent_seen()
        harness.emit_empty()
        return False
    if data.get("hook_event_name") == "SubagentStart":
        # 最初の道具を使う前に止められた手伝い役も、止める前から動いていたと分かるように始まりを書く
        state.set_agent_seen({"first": time.time(), "shown": {}})
        harness.emit_empty()
        return False
    seen = state.get_agent_seen() or {"first": time.time()}
    seen["shown"] = seen["shown"] if isinstance(seen.get("shown"), dict) else {}
    # 書くたびに更新時刻が進み、動いている印になる。書けなくても、止める指示は届ける
    with contextlib.suppress(OSError):
        state.set_agent_seen(seen)
    if not _due(state, data.get("tool_name")):
        harness.emit_empty()
        return False
    text, stop = _agent_notice(cli_session_id, state, seen)
    return _emit(harness, state, {**data, "transcript_path": _agent_transcript(data, agent_id)}, text, stop)


def main() -> None:
    harness = select_harness(hook_event_name="PreToolUse")
    data = None
    try:
        data = harness.read_hook_input()
        if os.environ.get("HOOK_STATE_DIR"):
            HookState.BASE_DIR = pathlib.Path(os.environ["HOOK_STATE_DIR"])
        if data:
            _note_folder(data)
        if _notify(harness, data):
            return
    except Exception as e:
        print(f"stop_notice_hook.py error: {e!r}", file=sys.stderr)
        harness.emit_empty()
    if not data:
        return
    try:
        from hooks import write_tally

        write_tally.count(data)
    except Exception as e:
        print(f"stop_notice_hook.py write tally error: {e!r}", file=sys.stderr)


def _notify(harness, data: dict) -> bool:
    """届いていない止める指示・警告があれば見せる。この呼び出しを拒否したらTrue。"""
    if data and (data.get("agent_type") or data.get("agent_id")):
        return main_for_agent(harness, data)
    if not data or data.get("hook_event_name") in ("SubagentStart", "SubagentStop"):
        harness.emit_empty()
        return False
    cli_session_id = data.get("session_id")
    state = HookState(cli_session_id) if cli_session_id else None
    if state and not _due(state, data.get("tool_name")):
        harness.emit_empty()
        return False
    items, followups, stop = take_items(cli_session_id)
    text = _render(items, followups) if items or followups else None
    return _emit(harness, state, data, text, stop, lambda: take_premise_changes(cli_session_id))


if __name__ == "__main__":
    main()
