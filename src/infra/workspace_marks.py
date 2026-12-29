"""launcherが、起動元のエージェントCLI（Claude Code・Codex）が触っているgitの作業ツリーから目印を集めて送る。

launcher自身の作業フォルダはプラグインのルートなので使わない。見る場所は次の2つ:

- エージェントCLIの作業フォルダ: 祖先のプロセスから最も近いエージェントCLI本体
  （nearest_agent_cli_pid）を見つけ、その作業フォルダを psutil で読む
- その会話で書き換えた作業ツリー（ConversationFolders）: gitの外で開いた窓や、開いた場所と違う
  作業ツリーで書き換える窓のため。hookが手元に控えた場所と、Codexがツール呼び出しに添える
  作業フォルダのリポジトリを使う

それぞれでgitを短いタイムアウトで呼び、次を集める（marks_protocol の形）。

- origin の owner/name（ローカルのパスは送らない）
- ブランチの名前
- 変更中のファイル: 未コミットの変更（未追跡を含む）と、origin のデフォルトブランチ
  （origin/HEAD、無ければ origin/main）との merge-base 以降にコミットした分。
  リポジトリからの相対パスで最大50件。秘密らしい名前とロックファイルは除く

集めるのは別スレッドで、ツール呼び出しを送るときに（間引いて）頼む。送るのは中身が
変わったとき、接続し直したとき、前に送ってから RESEND_INTERVAL_SEC 経ったとき
（サーバーの再起動で覚えていた値が失われても戻るように）だけ。接続し直したときのほかは、
前に送ってから MIN_SEND_INTERVAL_SEC 空ける。
"""
from __future__ import annotations

import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable

import psutil

from src.config import shared_awareness_excluded_repos
from src.infra import marks_protocol
from src.infra.cli_session import read_cli_session_id
from src.infra.session_identity import ancestor_pids, nearest_agent_cli_pid

logger = logging.getLogger(__name__)

GIT_TIMEOUT_SEC = 2.0
# Windowsでgitを呼ぶたびにコンソールの窓が開かないようにする（CREATE_NO_WINDOW）
_NO_WINDOW_FLAGS = 0x08000000 if sys.platform == "win32" else 0
# 集め直しの間隔の下限（ツール呼び出しのたびにgitを呼ばない）
REFRESH_INTERVAL_SEC = 15.0
# 中身が変わらなくても送り直す間隔
RESEND_INTERVAL_SEC = 600.0
# 前に送ってから次を送るまでの間隔の下限。サーバーは同じ窓の目印を10秒に1回しか書かず、間に届いた分は
# 捨てるので、それより長く空ける（短いと、捨てられた変化を「送った」と覚えて RESEND_INTERVAL_SEC まで送らない）
MIN_SEND_INTERVAL_SEC = 15.0

GitRunner = Callable[[str, list[str]], str | None]


def run_git(cwd: str, args: list[str]) -> str | None:
    """git を短いタイムアウトで呼び、標準出力を返す。失敗・タイムアウトは None。"""
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            # launcherのstdinはMCPの入力なので、子に渡さない
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT_SEC,
            creationflags=_NO_WINDOW_FLAGS,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def _split_z(output: str | None) -> list[str]:
    return [p for p in (output or "").split("\0") if p]


def _status_paths(output: str | None) -> list[str]:
    """`git status --porcelain=v1 -z` の出力からパスを取り出す（名前の変更は新しい方）。"""
    entries = _split_z(output)
    paths: list[str] = []
    i = 0
    while i < len(entries):
        entry = entries[i]
        status, path = entry[:2], entry[3:]
        if path:
            paths.append(path)
        # 名前の変更・複製は、次の要素が元の名前
        i += 2 if ("R" in status or "C" in status) else 1
    return paths


def collect_git_marks(cwd: str, run: GitRunner = run_git) -> dict | None:
    """作業フォルダから repo・branch・files を集める。gitのリポジトリでなければ None。

    origin が無い・形の合わないリポジトリは repo が None（ファイルとブランチも送らない）。
    """
    top = run(cwd, ["rev-parse", "--show-toplevel"])
    if top is None or not top.strip():
        return None
    top = top.strip()
    repo = marks_protocol.repo_from_remote_url(run(top, ["config", "--get", "remote.origin.url"]))
    if repo is None:
        return {"repo": None, "branch": None, "files": []}
    branch_out = run(top, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = branch_out.strip() if branch_out else None

    files = _status_paths(run(top, ["status", "--porcelain=v1", "-z", "--untracked-files=all"]))
    base_out = run(top, ["rev-parse", "--abbrev-ref", "origin/HEAD"])
    base = base_out.strip() if base_out and base_out.strip() else None
    if base is None and run(top, ["rev-parse", "--verify", "--quiet", "origin/main"]) is not None:
        base = "origin/main"
    if base is not None:
        files += _split_z(run(top, ["diff", "--name-only", "-z", f"{base}...HEAD"]))
    return {
        "repo": repo,
        "branch": branch if marks_protocol.is_valid_branch(branch) else None,
        "files": marks_protocol.filter_paths(files),
    }


def _agent_cwd(pid: int) -> str | None:
    try:
        return psutil.Process(pid).cwd()
    except (psutil.Error, OSError):
        return None


_CONVERSATION_ID_RE = re.compile(r"^[\w-]{1,100}$")


class ConversationFolders:
    """このlauncherの会話が書き換えた作業ツリーの場所。

    会話の識別子は、Claude CodeならCLIの会話ファイル、Codexならツール呼び出しの `_meta` で分かる。
    Codexは作業フォルダのリポジトリの場所も `_meta` に添える（1つのプロセスが複数の窓を持つとき、
    プロセスの作業フォルダは窓の場所と違う）。
    """

    def __init__(self, touched: Callable[[str], list[str]] | None = None) -> None:
        self._touched = touched or _read_touched_folders
        self._codex_id: str | None = None
        self._codex_roots: tuple[str, ...] = ()

    def note_call_meta(self, meta: object) -> None:
        if not isinstance(meta, dict):
            return
        session_id = meta.get("sessionId") or meta.get("threadId")
        if isinstance(session_id, str) and _CONVERSATION_ID_RE.match(session_id):
            self._codex_id = session_id
        turn = meta.get("x-codex-turn-metadata")
        workspaces = turn.get("workspaces") if isinstance(turn, dict) else None
        if isinstance(workspaces, dict):
            self._codex_roots = tuple(p for p in workspaces if isinstance(p, str) and os.path.isabs(p))

    def knows_own_folder(self) -> bool:
        """窓の作業フォルダが `_meta` で分かっているか（分かっていればプロセスの作業フォルダは見ない）。"""
        return bool(self._codex_roots)

    def folders(self, agent_pid: int | None) -> list[str]:
        conversation = self._codex_id or (read_cli_session_id(agent_pid) if agent_pid is not None else None)
        touched = self._touched(conversation) if conversation else []
        return list(dict.fromkeys((*touched, *self._codex_roots)))


def _read_touched_folders(conversation_id: str) -> list[str]:
    from hooks import touched_folders

    return touched_folders.read(conversation_id)


class WorkspaceMarks:
    """launcher一つ分の目印の集め役と、送るかどうかの判断。

    header_for_tool_call() はブリッジの送信の経路から呼ばれ、覚えている値を見るだけで
    待たない（集め直しは別スレッドに頼む）。
    """

    def __init__(
        self,
        *,
        harness: Callable[[], str],
        host: Callable[[], str] = socket.gethostname,
        agent_pid: Callable[[], int | None] | None = None,
        agent_cwd: Callable[[int], str | None] = _agent_cwd,
        conversation: ConversationFolders | None = None,
        git: GitRunner = run_git,
        excluded_repos: Callable[[], frozenset[str]] = shared_awareness_excluded_repos,
        clock: Callable[[], float] = time.monotonic,
        background: bool = True,
    ) -> None:
        self._harness = harness
        self._host = host
        self._agent_pid_fn = agent_pid or (lambda: nearest_agent_cli_pid(ancestor_pids(os.getpid())))
        self._agent_cwd = agent_cwd
        self._conversation = conversation or ConversationFolders()
        self._git = git
        self._excluded_repos = excluded_repos
        self._clock = clock
        self._background = background
        self._lock = threading.Lock()
        self._agent_pid: int | None = None
        self._agent_pid_resolved = False
        self._current: dict | None = None
        self._cwd_miss = 0
        # 読めなかった回数の通算。読めない回が続くとヘッダーが毎回同じ中身になり、
        # サーバーが「前と同じ」として数えずに捨てるので、通算を添えて中身を変える
        self._cwd_miss_total = 0
        self._last_sent: str | None = None
        self._last_sent_at: float | None = None
        self._last_refresh_at: float | None = None
        self._refreshing = False

    def refresh(self) -> None:
        """見る場所を読み直して目印を集める（今のスレッドで）。"""
        missed = False
        trees: list[dict] = []
        try:
            if not self._agent_pid_resolved:
                self._agent_pid = self._agent_pid_fn()
                self._agent_pid_resolved = True
            cwd = self._agent_cwd(self._agent_pid) if self._agent_pid is not None else None
            folders = self._conversation_folders()
            if cwd is not None and not self._conversation.knows_own_folder():
                folders.insert(0, cwd)
            missed = cwd is None and not folders
            trees = self._collect(folders)
        except Exception:
            logger.debug("workspace marks refresh failed", exc_info=True)
            missed = True
        first = trees[0] if trees else {"repo": None, "branch": None, "files": []}
        payload = {
            "v": marks_protocol.PROTOCOL_VERSION,
            "harness": self._harness(),
            "host": self._host(),
            **first,
            "others": trees[1 : 1 + marks_protocol.MAX_OTHERS],
        }
        with self._lock:
            self._current = payload
            if missed:
                self._cwd_miss += 1
                self._cwd_miss_total += 1
            self._refreshing = False

    def _conversation_folders(self) -> list[str]:
        # 控えを読めなくても、CLIの作業フォルダの分は送る
        try:
            return self._conversation.folders(self._agent_pid)
        except Exception:
            logger.debug("touched folders unavailable", exc_info=True)
            return []

    def _collect(self, folders: list[str]) -> list[dict]:
        """それぞれの場所の目印。gitの外・目印を出さないリポジトリ・同じ中身は除く。"""
        excluded = self._excluded_repos()
        trees: list[dict] = []
        for folder in folders:
            tree = collect_git_marks(folder, self._git)
            if tree is None or not tree["repo"] or tree in trees:
                continue
            if not marks_protocol.is_repo_excluded(tree["repo"], excluded):
                trees.append(tree)
        return trees

    def note_call_meta(self, meta: object) -> None:
        """ツール呼び出しの `_meta` を覚える（Codexの会話の識別子と作業フォルダ）。"""
        self._conversation.note_call_meta(meta)

    def _request_refresh(self, now: float) -> None:
        with self._lock:
            if self._refreshing:
                return
            if self._last_refresh_at is not None and now - self._last_refresh_at < REFRESH_INTERVAL_SEC:
                return
            self._refreshing = True
            self._last_refresh_at = now
        if self._background:
            threading.Thread(target=self.refresh, name="calm-workspace-marks", daemon=True).start()
        else:
            self.refresh()

    def start(self) -> None:
        """最初の集めを頼む（最初のツール呼び出しに間に合うように）。"""
        self._request_refresh(self._clock())

    def reset_connection(self) -> None:
        """接続し直した。次のツール呼び出しで送り直す。"""
        with self._lock:
            self._last_sent = None

    def header_for_tool_call(self) -> str | None:
        """このツール呼び出しに付けるヘッダーの値。付けないなら None。"""
        now = self._clock()
        self._request_refresh(now)
        with self._lock:
            if self._current is None:
                return None
            if (
                self._last_sent is not None
                and self._last_sent_at is not None
                and now - self._last_sent_at < MIN_SEND_INTERVAL_SEC
            ):
                return None
            payload = {**self._current, "cwd_miss": self._cwd_miss}
            if self._cwd_miss > 0:
                # サーバーは中身を整えるときにこの値を捨てる。ヘッダーの文字列を変えるためだけのもの
                payload["miss_seq"] = self._cwd_miss_total
            key = repr(sorted(self._current.items()))
            due = (
                key != self._last_sent
                or self._cwd_miss > 0
                or self._last_sent_at is None
                or now - self._last_sent_at >= RESEND_INTERVAL_SEC
            )
            if not due:
                return None
            value = marks_protocol.encode_header(payload)
            if value is None:
                return None
            self._last_sent = key
            self._last_sent_at = now
            self._cwd_miss = 0
            return value
