"""呼び出し元セッションの安定 identity 解決。

fastmcp の `ctx.session_id` は ephemeral な値であり、calm server の再起動の
たびに（stateless HTTP ではリクエストごとに）切り替わる。add_ask/resolve_ask（要求元の
記録）、get_sessions/set_session_alias（並行セッション表示）、check_in
（セッション別名レジストリ更新）はいずれも server 再起動をまたいで安定した
識別子を必要とする。

launcher.py（src/launcher.py）は Claude Code セッション（正確には launcher
プロセス）ごとに 1 度だけ発行する UUID を既に保持しており、この値を
X-Calm-Bridge-Session-Id ヘッダとして全 MCP リクエストに同梱する。
本モジュールはこのヘッダを優先的に読み、呼び出し元の識別子を解決する。
改名前の旧ヘッダ X-CC-Memory-Bridge-Session-Id も受理する（改名前の launcher が
接続したままの移行期間用）。

hook プロセスは Claude Code CLI が直接
起動する独立プロセスであり、MCP リクエストコンテキスト自体を持たないため
上記ヘッダ方式では identity を解決できない。一方で launcher プロセスと hook
プロセスは、どちらも hooks.json / .mcp.json の起動経路（uv ラッパー1枚を
挟んで spawn される）を通るため、直近2ホップ以内に同じ Claude Code CLI
本体プロセスが現れる。端末ホストプロセス（iTermServer・tmux サーバ等）は
CLI プロセスより上の階層にしか現れないため、この2ホップの窓に含まれない。

本モジュールはこの構造を使い、launcher が自身の祖先 pid チェーンを登録して
おいたファイルと、hook 側で計算した自分の祖先 pid チェーンの、双方の直近
2ホップ同士の交差で「同じ Claude Code CLI 配下の launcher」を探す
（`resolve_identity_by_ancestry`）。窓の外にしか共通祖先を持たない候補は
別セッションとみなし、窓内に交差する候補が1件も無ければ None を返す
（fail-close。曖昧な状況で「最も近い候補」を推定で返すことはしない）。
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from pathlib import Path

import psutil

from src.infra import cli_session
from src.infra.lock_file import is_process_alive

logger = logging.getLogger(__name__)

BRIDGE_SESSION_HEADER = "x-calm-bridge-session-id"
# 改名前の旧ヘッダ名。改名前のコードで起動した launcher は新しいサーバーに接続
# し直しても旧ヘッダしか送らないため、新ヘッダが無いときのフォールバックとして読む。
LEGACY_BRIDGE_SESSION_HEADER = "x-cc-memory-bridge-session-id"
# 記録だけを許す呼び出し（誰も片づけない回答を記録するClaude）の目印。launcherが
# この環境変数を見てヘッダを足し、サーバーはできる操作を絞る（src/services/record_only.py）
RECORD_ONLY_ENV = "CALM_RECORD_ONLY"
RECORD_ONLY_HEADER = "x-calm-record-only"
# 従来の初期化（initialize）で張ったstreamable HTTPの接続でクライアントが毎回送る、
# 接続ごとのセッションID。
MCP_SESSION_HEADER = "mcp-session-id"

# launcher 側の登録ファイル生成（register_launcher_session）が祖先 pid チェーンを
# さかのぼる最大段数。resolve_cli_session（`~/.claude/sessions/<pid>.json` を
# 持つ CLI 自身の pid を候補チェーンから探す）が、spawn 経路の wrapper 段数が
# 増えても CLI 本体の pid を記録し損なわないための余裕（マージン）。CLI より
# 上の端末ホストプロセス（iTermServer / tmux サーバ等）は `~/.claude/sessions/`
# にファイルを書かないため、この深さ自体が端末ホストへ到達する必要はない
# （届いた場合も診断用の副次的な情報として使えるだけ）。
_MAX_ANCESTOR_DEPTH = 5

# hook 側の解決（resolve_identity_by_ancestry）が候補と交差を取る窓の幅。
# hook / launcher とも「wrapper(uv) 1枚 + Claude Code CLI 本体」で2ホップ以内に
# CLI 本体が入る、という hooks.json / .mcp.json の起動経路に由来する値であり、
# 上記の記録深度とは独立の定数にする。端末ホスト（iTermServer / tmux サーバ等）
# は CLI より上にしか現れないため、この窓の交差は「同じ CLI の子孫」の場合に
# 限られる。spawn 経路に wrapper を足す変更をしたら要見直し。
_CLI_HOP_WINDOW = 2

# 祖先プロセスのうち Codex CLI 本体とみなす実行ファイル名（basename）。
# Homebrew 版・npm 版の native バイナリは `codex`、旧 npm 版は
# `codex-<target triple>`（例: codex-aarch64-apple-darwin）。Linux の
# `ps -o comm=` は15文字で切り詰めるため、triple の途中で切れた形も受理する。
# 同梱ヘルパー（codex-code-mode-host 等）は CLI 本体ではないので除外する。
_CODEX_PROCESS_NAME_RE = re.compile(r"^codex(-(x86_64|aarch64|arm64)-.*)?$")
_CLAUDE_PROCESS_NAME = "claude"

HARNESS_CLAUDE_CODE = "claude_code"
HARNESS_CODEX = "codex"

_REGISTRATION_PREFIX = "launcher-"
_REGISTRATION_SUFFIX = ".json"

# 登録ファイルの置き場を決める環境変数・既定パス。稼働中の launcher プロセスが
# 旧コードのままこの値でファイルを読み書きするため、名前・既定値ともに変更禁止。
_STATE_DIR_ENV = "RELAY_STATE_DIR"


def _sessions_dir() -> Path:
    """launcher プロセス登録ファイル（launcher-<pid>.json）の置き場。"""
    raw = os.environ.get(_STATE_DIR_ENV)
    state_dir = Path(raw).expanduser() if raw else Path.home() / ".cc-memory" / "relay"
    return state_dir / "sessions"


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ephemeral_session_id() -> str | None:
    """MCP context から呼び出しセッションの session_id を取得する（ephemeral）。

    MCP のツール実行コンテキスト外（テスト等）では None を返す。
    """
    try:
        from fastmcp.server.dependencies import get_context

        return get_context().session_id
    except RuntimeError:
        return None


def _in_http_request() -> bool:
    """HTTPのリクエストを処理している最中かを返す。"""
    try:
        from fastmcp.server.dependencies import get_http_request

        get_http_request()
    except Exception:
        return False
    return True


def get_caller_session_id() -> str | None:
    """呼び出し元の識別子を解決する。

    launcher.py 経由（X-Calm-Bridge-Session-Id ヘッダ、無ければ旧名の
    X-CC-Memory-Bridge-Session-Id ヘッダ）の呼び出しは、
    calm server の再起動をまたいで不変な識別子を返す。
    ヘッダを付けない HTTP の呼び出し元（コネクタ・直接接続）は、従来の
    初期化で張った接続の Mcp-Session-Id を返し、それも無ければ None を返す。
    2026-07-28 のプロトコルや stateless の接続では ctx.session_id が
    リクエストごとに変わり、識別子として使えないため。
    HTTP リクエストの外からの呼び出し（stdio・メモリ内の接続・テスト）は
    ctx.session_id（ephemeral）にフォールバックする。
    """
    if not _in_http_request():
        # HTTPリクエストの外（stdio・メモリ内の接続・テスト）は、接続ごとに1つの値になる
        return _ephemeral_session_id()

    bridge_id = get_bridge_session_id()
    if bridge_id:
        return bridge_id

    try:
        from fastmcp.server.dependencies import get_http_headers

        headers = get_http_headers(include={MCP_SESSION_HEADER})
    except Exception:
        return None
    # 起動器を通らないHTTPの呼び出し元（コネクタ・プラグイン無しの直接接続）。
    # 従来の初期化で張った接続にはセッションIDがあり、接続の間は変わらない。
    # 2026-07-28のプロトコルやstatelessの接続には無く、ctx.session_idは
    # リクエストごとに変わるため、識別子無しとして扱う（記録・重複除けをしない）。
    negotiated = headers.get(MCP_SESSION_HEADER)
    if isinstance(negotiated, str) and negotiated.strip():
        return negotiated.strip()
    return None


def get_caller_ledger_identity() -> tuple[str, str] | None:
    """セッション台帳(sessions)の行に使う呼び出し元の識別子と、その種類(id_kind)。

    launcherのヘッダがあれば (それ, 'bridge')、無ければ従来の初期化で張った
    接続の Mcp-Session-Id で (それ, 'ephemeral') を返す。どちらも無い、または
    HTTPリクエストの外（stdio・メモリ内の接続・テスト）なら None（台帳に載せない）。
    識別子の値は get_caller_session_id() と同じ（台帳の行をそれで引けるように）。

    1回のツール呼び出しの中で複数の middleware が呼ぶので、解決した結果はそのHTTP
    リクエストの scope に覚えておき、2回目からはヘッダーを読み直さない。
    """
    if not _in_http_request():
        return None
    scope = _current_request_scope()
    if scope is not None:
        cached = scope.get(_LEDGER_IDENTITY_SCOPE_KEY, _UNRESOLVED)
        if cached is not _UNRESOLVED:
            return cached
    identity = _resolve_ledger_identity()
    if scope is not None:
        scope[_LEDGER_IDENTITY_SCOPE_KEY] = identity
    return identity


# get_caller_ledger_identity の結果を覚えておく、HTTPリクエストの scope のキー
_LEDGER_IDENTITY_SCOPE_KEY = "calm.ledger_identity"
_UNRESOLVED = object()


def _current_request_scope() -> dict | None:
    try:
        from fastmcp.server.dependencies import get_http_request

        scope = get_http_request().scope
    except Exception:
        return None
    return scope if isinstance(scope, dict) else None


def _resolve_ledger_identity() -> tuple[str, str] | None:
    bridge_id = get_bridge_session_id()
    if bridge_id:
        return bridge_id, "bridge"
    try:
        from fastmcp.server.dependencies import get_http_headers

        headers = get_http_headers(include={MCP_SESSION_HEADER})
    except Exception:
        return None
    negotiated = headers.get(MCP_SESSION_HEADER)
    if isinstance(negotiated, str) and negotiated.strip():
        return negotiated.strip(), "ephemeral"
    return None


def get_bridge_session_id() -> str | None:
    """launcherがヘッダで送る識別子。ヘッダを送らない呼び出し元ならNone。"""
    try:
        from fastmcp.server.dependencies import get_http_headers

        headers = get_http_headers()
    except Exception:
        return None

    for header in (BRIDGE_SESSION_HEADER, LEGACY_BRIDGE_SESSION_HEADER):
        stable_id = headers.get(header)
        if isinstance(stable_id, str) and stable_id.strip():
            return stable_id.strip()
    return None


def is_unidentified_http_caller() -> bool:
    """起動器を通らないHTTPの接続（コネクタなど。hookも無く、窓を見分けられない）からの呼び出しかを返す。"""
    return _in_http_request() and get_bridge_session_id() is None


def is_record_only_caller() -> bool:
    """記録だけを許す呼び出しかを返す。"""
    try:
        from fastmcp.server.dependencies import get_http_headers

        return get_http_headers().get(RECORD_ONLY_HEADER) == "1"
    except Exception:
        return False


# サブエージェント内のCALM呼び出しに PreToolUse hook（hooks/agent_identity_hook.py）が足す引数名。
# hook 側は標準ライブラリだけで書くため同じ文字列を持つ。値の一致は
# tests/unit/test_agent_identity_hook.py で固定する。
AGENT_ID_ARG = "_calm_agent_id"
AGENT_ID_MAX_LEN = 128

_current_agent_id: ContextVar[str | None] = ContextVar("calm_current_agent_id", default=None)


def current_agent_id() -> str | None:
    """このツール呼び出しを行ったサブエージェントの識別子。親からの呼び出しならNone。"""
    return _current_agent_id.get()


def set_current_agent_id(agent_id: str | None) -> Token[str | None]:
    return _current_agent_id.set(agent_id)


# 預かった記録を送り直す間だけ使う呼び出し元の印。窓ごとに1回だけ出す物の既出管理を、書いた窓のものと分ける
RESEND_AGENT_ID = "resend"
RESEND_SUBAGENT_ID = "resend-subagent"


def is_main_window_call() -> bool:
    """サブエージェントでなく窓そのものの呼び出しか。窓が書いて預けた記録の送り直しも、窓の呼び出しとして数える。"""
    return current_agent_id() in (None, RESEND_AGENT_ID)


def reset_current_agent_id(token: Token[str | None]) -> None:
    _current_agent_id.reset(token)


_DELIVERY_KEY_AGENT_SEP = "#"


def delivery_key(session_id: str | None) -> str | None:
    """既出管理（注入済みタグ・check_in初回・差分通知の既読位置・検索の提示済み）のキー。

    サブエージェントからの呼び出しは、親の恒久識別子に識別子を連結した別キーになる。
    これにより、親が受け取り済みの取扱注意をサブエージェントが再配達されず、
    サブエージェントの呼び出しが親の既読位置を動かすこともない。session_idがNone
    （識別できない呼び出し）のときはNoneを返し、記録しない契約を保つ。
    """
    if session_id is None:
        return None
    agent = current_agent_id()
    return session_id if agent is None else f"{session_id}{_DELIVERY_KEY_AGENT_SEP}{agent}"


def evict_for_new_key(store: dict, limit: int) -> None:
    """既出管理の辞書に新しいキーを入れる前に、上限未満まで古いキーを消す。

    サブエージェントのキー（delivery_key参照）が含まれていれば、その最古のものから
    先に消す。親のキーは、サブエージェントのキーが無くなった後にだけ最古から消す。
    サブエージェントの呼び出しが親のエントリを先に押し出さないための処理。
    呼び出し側は対象の辞書のロックを保持してから呼ぶこと。
    """
    while len(store) >= limit:
        victim = next(
            (key for key in store if _DELIVERY_KEY_AGENT_SEP in key),
            next(iter(store)),
        )
        del store[victim]


def _get_ppid(pid: int) -> int | None:
    """指定 pid の親 pid を取得する。

    標準ライブラリには移植可能な ppid 取得手段が無いため psutil に頼る
    （`ps` と異なり Windows でも同じ呼び出しで動く）。プロセス消滅・権限不足等は
    すべて None（呼び出し側は祖先探索を打ち切るだけで例外にはしない）。
    """
    try:
        return psutil.Process(pid).ppid()
    except psutil.Error:
        return None


def ancestor_pids(pid: int, max_depth: int = _MAX_ANCESTOR_DEPTH) -> list[int]:
    """指定 pid から直近の親を先頭に、最大 max_depth 段の祖先 pid リストを返す。

    pid 1（launchd/init）はほぼ全プロセスの祖先チェーンに現れる普遍的な値で、
    これを含めると無関係なプロセス同士が「共通の祖先を持つ」と誤判定される
    ため、意図的にリストへ含めない（1 に到達した時点で探索を打ち切る）。
    """
    result: list[int] = []
    current = pid
    for _ in range(max_depth):
        ppid = _get_ppid(current)
        if ppid is None or ppid <= 1:
            break
        result.append(ppid)
        current = ppid
    return result


def _get_process_name(pid: int) -> str | None:
    """`ps` 経由で指定 pid の実行ファイル名（basename）を取得する。

    取得できない場合（プロセス消滅・`ps` 不在・タイムアウト等）は None。
    """
    try:
        result = subprocess.run(
            ["ps", "-o", "comm=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    raw = result.stdout.strip()
    return os.path.basename(raw) or None


def detect_harness_by_ancestry(pids: list[int]) -> str | None:
    """自分に近い順の祖先 pid 列から、最も近いエージェント CLI の種別を返す。

    Claude Code の Bash ツールから `codex exec` を起動するような入れ子構成では、
    Codex が起動した launcher の祖先に Codex 本体と、その外側の Claude Code
    本体の両方が現れる。launcher を直接 spawn したのは近い側の CLI なので、
    列を先頭から見て最初に見つかった CLI を採用する。

    - Claude Code: `~/.claude/sessions/<pid>.json` が読めるか、実行ファイル名が
      `claude`（session file の書き出し前でも判定できるようにする）
    - Codex: 実行ファイル名が `_CODEX_PROCESS_NAME_RE` に一致

    どちらも見つからなければ None（判定不能）。
    """
    for pid in pids:
        harness = _classify_agent_cli(pid)
        if harness is not None:
            return harness
    return None


def _classify_agent_cli(pid: int) -> str | None:
    """pid がエージェント CLI 本体ならその種別、そうでなければ None。"""
    if cli_session.read_cli_session(pid) is not None:
        return HARNESS_CLAUDE_CODE
    name = _get_process_name(pid)
    if name is None:
        return None
    if name == _CLAUDE_PROCESS_NAME:
        return HARNESS_CLAUDE_CODE
    if _CODEX_PROCESS_NAME_RE.match(name):
        return HARNESS_CODEX
    return None


def nearest_agent_cli_pid(pids: list[int]) -> int | None:
    """自分に近い順の祖先 pid 列から、最も近いエージェント CLI 本体の pid を返す。"""
    return next((p for p in pids if _classify_agent_cli(p) is not None), None)


def _registration_path(pid: int) -> Path:
    return _sessions_dir() / f"{_REGISTRATION_PREFIX}{pid}{_REGISTRATION_SUFFIX}"


def _gc_stale_launcher_registrations() -> None:
    """sessions dir 配下の登録ファイルのうち、pid が生存していないものを削除する。

    起動のたびに launcher が呼ぶ想定。壊れた JSON・想定外の型のファイルも
    ここで一掃する（読み側 resolve_identity_by_ancestry を単純に保つため）。
    """
    sessions_dir = _sessions_dir()
    if not sessions_dir.exists():
        return
    for path in sessions_dir.glob(f"{_REGISTRATION_PREFIX}*{_REGISTRATION_SUFFIX}"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            path.unlink(missing_ok=True)
            continue
        pid = data.get("pid") if isinstance(data, dict) else None
        if not isinstance(pid, int) or not is_process_alive(pid):
            path.unlink(missing_ok=True)


def register_launcher_session(
    session_id: str, pid: int | None = None, harness: str | None = None
) -> Path | None:
    """launcher 起動時に自身の登録ファイルを書く。

    `harness` には launcher を起動したエージェント CLI の種別を記録する。
    省略時は祖先 pid チェーンから判定する（`detect_harness_by_ancestry`）。
    判定できなければ null を書く。`resolve_cli_session` はこの値を見て、
    Codex 配下の launcher を外側の Claude Code セッションへ解決しない。

    書込前に stale な登録ファイル（プロセスが生存していないもの）を GC する。
    書込に失敗しても例外は投げず None を返す（ファイル書込は launcher の
    stdio ブリッジ本体には影響させない、ベストエフォートの付帯機能のため）。
    """
    pid = pid if pid is not None else os.getpid()
    try:
        _gc_stale_launcher_registrations()
        sessions_dir = _sessions_dir()
        sessions_dir.mkdir(parents=True, exist_ok=True)
        ancestors = ancestor_pids(pid)
        if harness is None:
            harness = detect_harness_by_ancestry(ancestors)
        payload = {
            "session_id": session_id,
            "pid": pid,
            "ancestor_pids": ancestors,
            "harness": harness,
            "created_at": _now_iso(),
        }
        # mkstemp は既定で 0600 を作るため、同一 dir 上の atomic rename で
        # その権限のまま最終パスへ収める。
        fd, tmp_path_str = tempfile.mkstemp(
            dir=str(sessions_dir), prefix=".launcher-", suffix=".json.tmp"
        )
        tmp_path = Path(tmp_path_str)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            path = _registration_path(pid)
            os.replace(tmp_path, path)
            return path
        except OSError:
            tmp_path.unlink(missing_ok=True)
            raise
    except OSError as e:
        logger.warning(f"Failed to write launcher session registration: {e}")
        return None


def unregister_launcher_session(pid: int | None = None) -> None:
    """launcher 終了時に自身の登録ファイルを削除する（存在しなくても無害）。"""
    pid = pid if pid is not None else os.getpid()
    try:
        _registration_path(pid).unlink(missing_ok=True)
    except OSError as e:
        logger.warning(f"Failed to remove launcher session registration: {e}")


def _load_registration(path: Path) -> dict | None:
    """登録ファイルを読み込み、型・生存確認を通ったデータのみ返す。

    壊れた JSON・想定外の型・pid が死んでいる登録は None（呼び出し側は
    候補から除外するだけで探索は打ち切らない）。
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    session_id = data.get("session_id")
    launcher_pid = data.get("pid")
    ancestors = data.get("ancestor_pids")
    if not isinstance(session_id, str) or not session_id:
        return None
    if not isinstance(ancestors, list):
        return None
    if not isinstance(launcher_pid, int) or not is_process_alive(launcher_pid):
        return None
    return data


def resolve_identity_by_ancestry(pid: int | None = None) -> str | None:
    """自プロセスの祖先 pid チェーンから、同じ Claude Code CLI プロセスを
    親に持つ launcher の identity（session_id）を解決する。

    MCP リクエストコンテキストを持たない呼び出し元（hook 等）
    専用のフォールバック経路。get_caller_session_id() のヘッダ/ctx.session_id
    経路が使えるコンテキスト（実際の MCP ツール呼び出し）では、そちらが
    launcher とは別プロセス（calm HTTP server）で動くため祖先チェーンに
    意味がなく、本関数を使ってはならない。

    判定は「共通祖先の有無」ではなく「双方の直近 _CLI_HOP_WINDOW ホップ
    同士の交差」で行う。端末ホストプロセス（iTermServer・tmux サーバ等）は
    普遍的な祖先になりうるが、CLI プロセスより上の階層にしか現れないため
    窓の外になり、交差判定に影響しない。

    窓内に交差する候補が1件も無い場合（登録ファイル不在・別セッションしか
    無い・生存 launcher なし等）は None を返す（fail-close。安全側の候補を
    推定で返すことはしない。呼び出し元は None を安全に扱い、次のターンで
    再解決を試みる）。
    複数の登録ファイルが窓内で交差する場合（同じ CLI 配下での launcher
    世代交代）は created_at が新しい方を採用する。
    """
    pid = pid if pid is not None else os.getpid()
    own_near = ancestor_pids(pid, max_depth=_CLI_HOP_WINDOW)
    if not own_near:
        return None
    own_near_set = set(own_near)

    sessions_dir = _sessions_dir()
    if not sessions_dir.exists():
        return None

    eligible: list[tuple[str, str]] = []
    for path in sessions_dir.glob(f"{_REGISTRATION_PREFIX}*{_REGISTRATION_SUFFIX}"):
        data = _load_registration(path)
        if data is None:
            continue
        chain = data["ancestor_pids"]
        if not (own_near_set & set(chain[:_CLI_HOP_WINDOW])):
            continue
        eligible.append((str(data.get("created_at", "")), data["session_id"]))

    if not eligible:
        return None  # fail-close。「最も近い候補を推定で返す」はしない
    eligible.sort(key=lambda c: c[0], reverse=True)
    return eligible[0][1]


def find_launcher_registration(session_id: str) -> dict | None:
    """bridge session id に対応する launcher 登録ファイルの中身を返す。

    生存していない launcher の登録は無視する（GC は register 側
    （`_gc_stale_launcher_registrations`）が担うが、読み側でも同じ判定を
    行い stale な登録を掴まないようにする）。壊れた JSON・想定外の型の
    ファイルは skip する（一致件数を判定できないだけで、探索は打ち切らない）。
    """
    sessions_dir = _sessions_dir()
    if not sessions_dir.exists():
        return None
    for path in sessions_dir.glob(f"{_REGISTRATION_PREFIX}*{_REGISTRATION_SUFFIX}"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        if data.get("session_id") != session_id:
            continue
        pid = data.get("pid")
        if not isinstance(pid, int) or not is_process_alive(pid):
            continue
        return data
    return None


def resolve_cli_session(session_id: str) -> dict | None:
    """bridge session id から、その呼び出し元 Claude Code CLI プロセスの
    表示情報（name / cli_session_id / cwd / cli_status）を解決する。

    calm の HTTP server は全セッション共有かつ CLI から detach された
    プロセスであり、自身の祖先 pid には呼び出し元 CLI が現れない。そのため
    server 自身の ppid は辿らず、launcher が起動時に記録した祖先 pid チェーン
    （`register_launcher_session` が書く `ancestor_pids`）を経由して解決する。

    launcher 登録の `harness` が codex の場合は None を返す。Claude Code の
    Bash ツールから `codex exec` を起動した入れ子構成では、Codex 側 launcher の
    祖先チェーンの先に外側の Claude Code 本体が現れるため、そのまま辿ると
    Codex のセッションが親の Claude Code セッションとして解決されてしまう。
    Codex の会話識別子（thread id）をここで解決する手段は無いため、推定で
    外側の CLI を返さず解決不能として扱う（fail-close）。`harness` を持たない
    旧 launcher の登録は従来通り祖先チェーンで解決する。

    解決できない場合は None を返す（例外は投げない）。
    """
    entry = find_launcher_registration(session_id)
    if entry is None:
        return None
    if entry.get("harness") == HARNESS_CODEX:
        return None
    launcher_pid = entry.get("pid")
    if not isinstance(launcher_pid, int):
        return None
    ancestors = entry.get("ancestor_pids")
    ancestors = ancestors if isinstance(ancestors, list) else []
    candidate_pids = [launcher_pid] + [p for p in ancestors if isinstance(p, int)]
    return cli_session.find_cli_session(candidate_pids)


__all__ = [
    "BRIDGE_SESSION_HEADER",
    "LEGACY_BRIDGE_SESSION_HEADER",
    "get_caller_session_id",
    "ancestor_pids",
    "detect_harness_by_ancestry",
    "HARNESS_CLAUDE_CODE",
    "HARNESS_CODEX",
    "register_launcher_session",
    "unregister_launcher_session",
    "resolve_identity_by_ancestry",
    "find_launcher_registration",
    "resolve_cli_session",
]
