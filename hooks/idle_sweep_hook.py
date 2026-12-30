"""Stop hook: 人の発話が途絶えたまましばらく経ったら、セッションを起こしてsync-memoryで掃かせる。

終わり際の掃除（sync-memory）は「作業の区切り・窓口を閉じる前・ユーザーが離れる前」に
AIが自分で回す決まりだが、Remote Controlのように開きっぱなしで終わりの無いセッション
では、その「終わり際」が来ないまま放置されることが多い。このhookはasyncRewakeで裏に
残り、CALM_IDLE_SWEEP_MINUTES（既定30分）の間このセッションに次のStopも発話も
来なければ、stderrに固定文言を書いてexit 2で返し、セッションを起こして
`sync-memory --minimal --silent` を回させる（記録だけして、人に見える文章は出さない。
人が戻ったときに会話の末尾が掃除の報告だと、選択待ちなどで止まっているセッションが
終わったように見えるため）。起こした文言とツール呼び出しの表示は画面に残る。
記録役（scripts/recorder.py）が付いているセッションでは `--recorder` を足し、記録役が
既に書いたログ・資材を書き直させず、記録役が退避した決定事項の候補を閉じさせる。

- 最後の人の発話より後にsync-memoryを回していれば待たない（掃くものが無い）
- 同じ人の発話に対しては1回しか起こさない。起こしたセッションがsync-memoryを
  回さずに止まっても、次の人の発話までは起こし直さない
- 次のStop・発話（UserPromptSubmit）・SessionStartで世代（idle_sweep_gen）が変わったら、
  何もせず抜ける。世代はClaude Codeのプロセス（CLAUDE_PID）単位で持つので、/clearで
  session_idが変わっても古いhookは降りる（CLAUDE_PIDが無い環境ではsession_id単位に
  戻るので、/clear後の古いhookは降りない）
- 世代が変わらないままtranscriptに発話か応答が書き足されたら（ターンが動いた）降りる
- セッションが終わった（CLAUDE_PIDが消えた）ら何もしない
- 待ち時間0は無効。ベータ機能 idle-sweep を CALM_BETA で有効にしていなければ動かない。
  サブエージェント・無人実行では動かない
- transcriptは1行ずつ読み、全体をメモリに載せない（長時間待つプロセスのため）

DBには触れない（掃除そのものは起こされたセッションがsync-memoryのMCP呼び出しで行う）
ため、リモート接続でも動く。想定外の例外はすべて握って exit 0 にする（誤って
起こさないことを優先する）。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

_project_root = Path(__file__).resolve().parents[1]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from hooks.hook_state import HookState
from hooks.hook_transcript import _extract_user_content_text, is_user_message
from hooks.recorder_marker import is_recorder_attached
from hooks.turn_origin import is_nonhuman_turn
from src.env_compat import env_get
from src.handling_table import amount
from src.harness import select_harness
from src.harness.claude_code import ClaudeCodeHarness
from src.infra.lock_file import is_process_alive

DEFAULT_MINUTES = amount("idle_sweep_minutes")
POLL_INTERVAL_SECONDS = 30
# ask_answer_rewake_hook.pyと同じ理由で、hooks.jsonのtimeout(86400)より先に自分から終わる
WAIT_LIMIT_SECONDS = amount("wait_limit_seconds")

SKILL_NAME = "sync-memory"
_SWEEP_COMMAND_RE = re.compile(r"<command-name>/?(?:[\w-]+:)?sync-memory</command-name>")
# 起こしたときの文言。自分で起こしたターンを人の発話と数えないための目印も兼ねる
SWEEP_MARKER = "CALM: しばらくやりとりが無いので"
_SWEEP_FLAGS = "--minimal --silent"
# 記録役が付いているセッションでは、記録役が書いた分を書き直させず、記録役が閉じられない
# 決定事項の候補を閉じさせる（sync-memory skillの「記録役が付いているとき」）
RECORDER_FLAG = "--recorder"
_SWEEP_TEMPLATE = (
    SWEEP_MARKER
    + "（{minutes}分）、ここまでの会話の取りこぼしを掃いてください。"
    "sync-memory skillを `{flags}` で回してください。記録はいつも通り行い、"
    "完了報告・ふりかえりを含め文章は一切書かずに止まってください。"
    "人が戻ったとき、会話の末尾が掃除の報告だと作業が終わったように見えるためです。"
    "ほかの作業は始めず、ユーザーへの質問もしないでください。"
)


# この機能のベータ名（src/beta.py の BETA_FEATURES）
BETA_FEATURE = "idle-sweep"


def threshold_minutes() -> int:
    """掃除に起こすまでの分数。0以下なら起こさない。ベータ機能 idle-sweep が無効なら0。"""
    # hookは発話ごとに起動するので、サーバー側の部品は使う関数の中で読み込む
    from src import beta

    if not beta.is_enabled(BETA_FEATURE):
        return 0
    raw = env_get("CALM_IDLE_SWEEP_MINUTES", str(DEFAULT_MINUTES))
    try:
        return int(str(raw).strip())
    except ValueError:
        return DEFAULT_MINUTES


def _is_sweep_call(block: dict) -> bool:
    if block.get("type") != "tool_use" or block.get("name") != "Skill":
        return False
    tool_input = block.get("input")
    if not isinstance(tool_input, dict):
        return False
    # 入力のキー名はClaude Codeの版で skill / command の2通りがある
    name = tool_input.get("skill") or tool_input.get("command") or ""
    return SKILL_NAME in str(name)


def _iter_raw(path: str, offset: int = 0):
    """transcriptをoffsetから1行ずつJSONで返す（全体をメモリに載せない）。"""
    with open(Path(path).expanduser(), "rb") as f:
        f.seek(offset)
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except ValueError:
                continue
            if isinstance(raw, dict):
                yield raw


_LOCAL_COMMAND_RE = re.compile(r"<command-name>|<local-command-")


def _is_turn_entry(raw: dict) -> bool:
    """人の発話かassistantの応答か（ターンが動いたしるし）。

    圧縮の要約と、/model・/compactのようにモデルを動かさないローカルコマンドの
    入出力は数えない（数えると、人が待っている間に打っただけで待ちが降りてしまい、
    次のStopが来ないため掃除が回らない）。モデルを動かすコマンドはassistantの応答が
    続くので、そちらで数える。
    """
    if raw.get("isSidechain") or raw.get("isMeta") or raw.get("isCompactSummary"):
        return False
    kind = raw.get("type")
    if kind == "assistant":
        return True
    if kind != "user":
        return False
    content = (raw.get("message") or {}).get("content")
    if isinstance(content, str):
        return not _LOCAL_COMMAND_RE.search(content)
    if isinstance(content, list):
        texts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        return not any(_LOCAL_COMMAND_RE.search(t) for t in texts)
    return True


def _ends_turn(raw: dict | None) -> bool:
    """ターンの最後の記録が、tool_useを含まないassistantの応答か。"""
    if raw is None or raw.get("type") != "assistant":
        return False
    content = (raw.get("message") or {}).get("content")
    if isinstance(content, list):
        return not any(isinstance(b, dict) and b.get("type") == "tool_use" for b in content)
    return True


def _entry_epoch(raw: dict) -> float | None:
    ts = raw.get("timestamp")
    if not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def scan_transcript(raws) -> tuple[str | None, bool]:
    """transcriptを1回なめて、(掃くべき人の発話の識別子, ターンが終わっているか)を返す。

    掃くべき発話: 最後の人の発話より後にsync-memoryの呼び出し（Skillツールか
    `/sync-memory` の入力）があれば、掃くものは無いとみなしNone。サブエージェントの
    報告・他セッションからのメッセージ・圧縮の要約・このhook自身が起こしたターンは
    人の発話に数えない。

    ターンが終わっているか: 最後のターンの記録がtool_useを含まないassistantの応答か。
    非同期に起動したこのhookが動き出すまでに、待ち行列の次の発話がもう処理され
    始めていることがあり、そのときは最後が人の発話かtool_useになる。
    """
    last_human: str | None = None
    last_turn: dict | None = None
    for idx, raw in enumerate(raws):
        if _is_turn_entry(raw):
            last_turn = raw
        if raw.get("isSidechain"):
            continue
        entry = ClaudeCodeHarness.to_entry(raw)
        if entry.kind == "assistant":
            if any(_is_sweep_call(b) for b in entry.content):
                last_human = None
            continue
        if not is_user_message(entry):
            continue
        text = _extract_user_content_text(entry)
        if _SWEEP_COMMAND_RE.search(text):
            last_human = None
            continue
        if raw.get("isCompactSummary") or SWEEP_MARKER in text or is_nonhuman_turn(text):
            continue
        last_human = str(raw.get("uuid") or raw.get("timestamp") or f"line-{idx}")
    return last_human, _ends_turn(last_turn)


def pending_human_turn(raws) -> str | None:
    """掃くべき人の発話の識別子（scan_transcriptの前半）。"""
    return scan_transcript(raws)[0]


def _transcript_moved(path: str, offset: int, since: float | None = None) -> bool:
    """offsetより後に、人の発話かassistantの応答が書き足されたか。

    Stopの時点でまだtranscriptに書かれていなかった最後の応答を、ターンが動いた
    しるしと取り違えないよう、sinceより前の時刻が付いた記録は数えない。
    """
    try:
        if Path(path).expanduser().stat().st_size <= offset:
            return False
        for raw in _iter_raw(path, offset):
            if not _is_turn_entry(raw):
                continue
            epoch = _entry_epoch(raw) if since is not None else None
            if epoch is not None and since is not None and epoch < since:
                continue
            return True
        return False
    except OSError:
        return True


def _read_int_env(name: str) -> int | None:
    raw = os.environ.get(name)
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _wait(session_id: str, gen: str, key: str, minutes: int, transcript_path: str, offset: int,
          *, sleep, now, since: float | None = None) -> int:
    state = HookState(session_id)
    gen_state = HookState(HookState.idle_sweep_owner(session_id))
    claude_pid = _read_int_env("CLAUDE_PID")
    start = now()
    while True:
        if gen_state.get_idle_sweep_gen() != gen:
            return 0
        if claude_pid is not None and not is_process_alive(claude_pid):
            return 0
        # 次の発話がUserPromptSubmitより先に処理された・Stopがblockされて作業が続いた
        # など、世代が変わらないままターンが動くことがある。transcriptが動いたら降りる
        if _transcript_moved(transcript_path, offset, since):
            return 0
        elapsed = now() - start
        if elapsed >= minutes * 60:
            break
        if elapsed > WAIT_LIMIT_SECONDS:
            return 0
        sleep(POLL_INTERVAL_SECONDS)

    if gen_state.get_idle_sweep_gen() != gen or _transcript_moved(transcript_path, offset, since):
        return 0
    gen_state.clear_idle_sweep_gen()
    state.set_idle_sweep_fired(key)
    flags = _SWEEP_FLAGS + (" " + RECORDER_FLAG if is_recorder_attached(session_id) else "")
    sys.stderr.write(_SWEEP_TEMPLATE.format(minutes=minutes, flags=flags) + "\n")
    return 2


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

        # このStopより前に待っていたhookは、掃除の要否にかかわらずここで降りる
        gen = uuid.uuid4().hex
        gen_state = HookState(HookState.idle_sweep_owner(session_id))
        gen_state.set_idle_sweep_gen(gen)
        code = 0
        try:
            transcript_path = data.get("transcript_path")
            path = Path(transcript_path).expanduser() if transcript_path else None
            if not transcript_path or path is None or not path.exists():
                return 0
            since = time.time()
            offset = path.stat().st_size
            key, ended = scan_transcript(_iter_raw(transcript_path))
            if not ended or key is None or HookState(session_id).get_idle_sweep_fired() == key:
                return 0
            code = _wait(
                session_id, gen, key, minutes, transcript_path, offset, sleep=sleep, now=now, since=since
            )
            return code
        finally:
            # 待たずに抜けた・待ちを降りたときも、自分の世代が残っていれば消す。
            # プロセス単位の世代ファイルはclear_sessionの対象外なので、残すと溜まる
            if gen_state.get_idle_sweep_gen() == gen:
                gen_state.clear_idle_sweep_gen()
    except Exception:
        return 0


if __name__ == "__main__":
    sys.exit(main())
