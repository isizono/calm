"""会話がファイルを書き換えたgitの作業ツリーを、会話ごとに手元へ控える。

launcher（src/infra/workspace_marks.py）が読み、そのブランチと変更中のファイルを目印にする。エージェントCLIのプロセスの作業フォルダだけを見ると、gitの外（ホームなど）で開いた窓や、
開いた場所と違う作業ツリーで書き換える窓には目印が付かない。

控えるのは書き換えの呼び出しだけ。読んだだけのリポジトリを控えると、そこにある他人の書きかけの
ファイルまで、この窓が変更中だと知らせてしまう。控えはこの機械の状態ファイルに置き、サーバーへは送らない。
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

from hooks.hook_state import HookState
from hooks.hook_transcript import is_file_write

# 控えておく作業ツリーの数と、最後に書き換えてから覚えておく時間
FOLDERS_MAX = 4
KEEP_SEC = 24 * 3600
# 同じ作業ツリーの時刻は、この秒数に1回だけ書き直す（書き換えのたびにファイルを書かない）
_REWRITE_SEC = 300

_ARG = r"""("[^"\n]+"|'[^'\n]+'|[^\s;&|()<>"']+)"""
_CD_RE = re.compile(rf"(?:^|[;&|(\n])\s*(?:cd|pushd)\s+{_ARG}")
_GIT_DIR_RE = re.compile(rf"\bgit\s+-C\s+{_ARG}")
_GIT_WRITE_RE = re.compile(r"""\bgit\s+(?:-[cC]\s+(?:"[^"\n]+"|'[^'\n]+'|\S+)\s+)*(?:add|commit|apply|mv|rm)\b""")
_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.MULTILINE)


def _unquote(arg: str) -> str:
    return arg[1:-1] if arg[:1] in "\"'" else arg


def _git_root(path: str, base: str | None) -> str | None:
    """pathを含むgitの作業ツリーの一番上。gitの外なら None（gitは起動せず、.git があるかだけを見る）。"""
    path = os.path.expanduser(path)
    if "$" in path or "`" in path:
        return None
    if not os.path.isabs(path):
        if not base or not os.path.isabs(base):
            return None
        path = os.path.join(base, path)
    path = os.path.normpath(path)
    while not os.path.exists(os.path.join(path, ".git")):
        parent = os.path.dirname(path)
        if parent == path:
            return None
        path = parent
    return path


def folders_of(data: dict) -> list[str]:
    """この道具の呼び出しが書き換えるファイルのある、gitの作業ツリーの一番上。書き換えでなければ空。"""
    tool, tool_input, cwd = data.get("tool_name"), data.get("tool_input"), data.get("cwd")
    if not isinstance(tool_input, dict):
        return []
    cwd = cwd if isinstance(cwd, str) else None
    command = tool_input.get("command")
    if isinstance(command, str):
        targets = [os.path.dirname(p.strip()) or "." for p in _PATCH_FILE_RE.findall(command)]
        if not targets and (is_file_write("Bash", tool_input) or _GIT_WRITE_RE.search(command)):
            targets = [_unquote(a) for a in (*_CD_RE.findall(command), *_GIT_DIR_RE.findall(command))] or ["."]
    elif is_file_write(tool, tool_input):
        path = tool_input.get("file_path") or tool_input.get("notebook_path")
        targets = [os.path.dirname(path) or "."] if isinstance(path, str) and path else []
    else:
        return []
    found = (_git_root(t, cwd) for t in targets)
    return list(dict.fromkeys(f for f in found if f))


def note(data: dict) -> None:
    """書き換えの呼び出しなら、その作業ツリーを控える。サブエージェントの分は親の会話に入る。"""
    session_id = data.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return
    folders = folders_of(data)
    if not folders:
        return
    state, now = HookState(session_id), int(time.time())
    known = state.get_touched_folders()
    if all(0 <= now - known.get(f, 0) < _REWRITE_SEC for f in folders):
        return
    known.update(dict.fromkeys(folders, now))
    newest = sorted(known.items(), key=lambda kv: -kv[1])[:FOLDERS_MAX]
    state.set_touched_folders(dict(newest))


def read(session_id: str) -> list[str]:
    """最近 KEEP_SEC の間に書き換えた作業ツリー（新しい順）。"""
    if os.environ.get("HOOK_STATE_DIR"):
        HookState.BASE_DIR = Path(os.environ["HOOK_STATE_DIR"])
    known, now = HookState(session_id).get_touched_folders(), time.time()
    return [f for f, at in sorted(known.items(), key=lambda kv: -kv[1]) if now - at < KEEP_SEC]
