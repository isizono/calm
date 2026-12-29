"""hooks/hooks.json の配線を実装から導出した期待値と突き合わせる lint テスト。

「ロジックは正しいが hooks.json に未登録で発火しない」という配線バグ
(sanitize_tool_result_hook.py / sanitize_backfill_hook.py が該当) は、フック
関数自体の単体テストでは検出できない。hooks.json は文書ではなく Claude Code
harness が読むランタイム契約そのものであるため、実装 (各フックスクリプトの
モジュール docstring 冒頭 `"<Event> hook: ..."`) から期待される登録イベントを
機械的に導出し、hooks.json の実際の登録内容と突き合わせる。
"""
import ast
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_HOOKS_DIR = _PROJECT_ROOT / "hooks"
_HOOKS_JSON_PATH = _HOOKS_DIR / "hooks.json"
_CODEX_HOOKS_JSON_PATH = _PROJECT_ROOT / ".codex" / "hooks.json"

# Codex CLIのhookイベント一覧（codex-rs/hooks/src/lib.rs HOOK_EVENT_NAMES）に
# 存在しないイベント。Codex側登録（.codex/hooks.json）の期待値導出から除外する。
# PostToolUseFailure: Codexのhooks.jsonスキーマ（codex-rs/config/src/hook_config.rs
# HookEventsToml）に対応キーが無く、登録しても未知キーとして無視され発火しない
# （codex-cli 0.149.0で確認。#608, #610）。
# SubagentStart・SubagentStop: 手伝い役が動いている印を付ける・消すために使う。印は入力の agent_id ごとに持つが、
# Codexの道具の前の入力には agent_id が無く、持つ印ができない。
_CODEX_UNSUPPORTED_EVENTS = {"MessageDisplay", "PostToolUseFailure", "SubagentStart", "SubagentStop"}

# イベント自体はCodexに存在するが、スクリプトが依存するハーネス機構が
# Codexに無いため、Codex側登録の期待値導出から除外するスクリプト。
# ask_answer_rewake_hook.py: 待機中のhookがidleのセッションを起こす機構
# (asyncRewake)がCodexに無く、登録しても回答を知らせられない。
# absent_ask_hook.py / absent_ask_session_end_hook.py: 同じくasyncRewakeで
# 返事待ちを見張る仕組みで、Codexでは待つことも起こすこともできない。
# idle_sweep_hook.py: 同じくasyncRewakeで放置を見張ってセッションを起こす
# 仕組みで、Codexでは待つことも起こすこともできない。
# sanitize_backfill_hook.py: Codexのrollout recorderは書き込みハンドルを
# 保持しており、セッション中のrename方式書き換えはappend喪失を起こすことを
# 実機確認済み。登録してもsupports_transcript_rewrite=Falseで即exitする（#613）。
# recorder_session_hook.py: 記録役はtmux + claude CLI（$CLAUDE_PID）前提の
# 機構で、Codex側に対応する仕組みが無い。
# deny_nested_bg_hook.py: 判定対象の `claude agents --json` はClaude Code CLI
# 固有のサブコマンドで、Codexには対応するbg起動・一覧機構が無い。
# agent_identity_hook.py: 入力の agent_id はClaude Code の Agent ツールで起動した
# サブエージェントにだけ付く値で、Codexの入力には無いため注入する対象が生じない。
# deferred_context_hook.py: Codexでは預けずに発話の時点で渡す（user_prompt_submit_hook）。
# human_words_hook.py: 選択肢の画面（AskUserQuestion）で選んだ答えを控える。Codexにこの道具は
# 無い（発話の控えは user_prompt_submit_hook.py が呼ぶので、Codexでも動く）。
_CODEX_UNSUPPORTED_SCRIPTS: set[str] = {
    "human_words_hook.py",
    "ask_answer_rewake_hook.py",
    "absent_ask_hook.py",
    "absent_ask_session_end_hook.py",
    "idle_sweep_hook.py",
    "ask_waiter_hook.py",
    "sanitize_backfill_hook.py",
    "recorder_session_hook.py",
    "deny_nested_bg_hook.py",
    "agent_identity_hook.py",
    "deferred_context_hook.py",
    # Codexの質問の道具（request_user_input）でPreToolUseが動くか確かめられていない。Codexでは
    # 返事の終わりの照らし合わせ（stop_hook.py）だけが働く
    "ask_recheck_hook.py",
    # CodexのWeb検索でPreToolUseが動くか確かめられていない
    "research_nudge_hook.py",
}

# hooks/ 配下のスクリプトが自身の担当イベントを宣言する規約:
# モジュール docstring 冒頭が `"<Event> hook: ..."` の形。
_DECLARED_EVENT_PATTERN = re.compile(r"^(\w+) hook:")
_COMMAND_SCRIPT_PATTERN = re.compile(r"hooks/(\S+\.py)")


def _load_hooks_json() -> dict:
    return json.loads(_HOOKS_JSON_PATH.read_text(encoding="utf-8"))


def _registered_scripts_by_event(hooks_json_path: Path = _HOOKS_JSON_PATH) -> dict[str, list[str]]:
    """hooks.json の各イベントに登録されているスクリプトのファイル名一覧を返す。

    Claude Code側 (exec form: command="uv", スクリプトパスはargsの要素) と
    Codex側 (shell form: command文字列にスクリプトパスを含む) の両方を扱うため、
    command と args を連結してから正規表現を当てる。
    """
    data = json.loads(hooks_json_path.read_text(encoding="utf-8"))
    result: dict[str, list[str]] = {}
    for event_name, matcher_blocks in data.get("hooks", {}).items():
        scripts: list[str] = []
        for block in matcher_blocks:
            for entry in block.get("hooks", []):
                haystack = " ".join([entry.get("command", ""), *entry.get("args", [])])
                scripts.extend(_COMMAND_SCRIPT_PATTERN.findall(haystack))
        result[event_name] = scripts
    return result


def _declared_event(script_path: Path) -> str | None:
    """script_path の docstring 冒頭が宣言する担当イベント名を返す。

    規約に従わないヘルパーモジュール (hooks.json に直接登録される想定でない
    もの) は None を返す。
    """
    doc = ast.get_docstring(ast.parse(script_path.read_text(encoding="utf-8")))
    if not doc:
        return None
    m = _DECLARED_EVENT_PATTERN.match(doc)
    return m.group(1) if m else None


def _declaring_hook_scripts() -> list[Path]:
    scripts = []
    for path in sorted(_HOOKS_DIR.glob("*.py")):
        if _declared_event(path) is not None:
            scripts.append(path)
    return scripts


_DECLARING_SCRIPTS = _declaring_hook_scripts()


class TestHooksJsonScriptExistence:
    """hooks.json が参照するコマンドが実在スクリプトを指すことの構造smoke。"""

    def test_all_referenced_scripts_exist_on_disk(self):
        registered = _registered_scripts_by_event()
        missing = [
            script
            for scripts in registered.values()
            for script in scripts
            if not (_HOOKS_DIR / script).exists()
        ]
        assert missing == []


def _all_claude_hook_entries() -> list[tuple[str, int, dict]]:
    data = _load_hooks_json()
    entries: list[tuple[str, int, dict]] = []
    for event_name, matcher_blocks in data.get("hooks", {}).items():
        for block in matcher_blocks:
            for idx, entry in enumerate(block.get("hooks", [])):
                entries.append((event_name, idx, entry))
    return entries


_CLAUDE_HOOK_ENTRIES = _all_claude_hook_entries()
_CLAUDE_HOOK_ENTRY_IDS = [
    f"{event}#{idx}:{(entry.get('args') or [''])[-1]}" for event, idx, entry in _CLAUDE_HOOK_ENTRIES
]


@pytest.mark.parametrize("event_name,idx,entry", _CLAUDE_HOOK_ENTRIES, ids=_CLAUDE_HOOK_ENTRY_IDS)
def test_entry_uses_exec_form_without_shell_metacharacters(event_name, idx, entry):
    """hooks.json の各エントリが exec form (command/args 分離) のままであることを
    保証する。PowerShell 5.1 は `&&` を、pwsh は `exec` をそれぞれ解釈できないため、
    shell form (1本の command 文字列) へ退行すると Windows 上のフックが毎回失敗する。
    """
    assert entry.get("command") == "uv", f"{event_name}#{idx} は command=='uv' の exec form になっていない"
    args = entry.get("args")
    assert args, f"{event_name}#{idx} に args が無い (shell form への退行の疑い)"
    assert "--directory" in args
    assert args[args.index("--directory") + 1] == "${CLAUDE_PLUGIN_ROOT}"
    python_idx = args.index("python")
    assert args[python_idx + 1 : python_idx + 3] == ["-X", "utf8"]
    for token in args:
        assert token not in ("&&", "exec"), f"{event_name}#{idx} にシェル専用トークンが残っている: {token!r}"
        assert not token.startswith("cd "), f"{event_name}#{idx} にシェル専用トークンが残っている: {token!r}"


@pytest.mark.parametrize(
    "script_path", _DECLARING_SCRIPTS, ids=[p.name for p in _DECLARING_SCRIPTS]
)
def test_declared_event_script_is_registered_in_hooks_json(script_path: Path):
    """script_path が docstring で宣言する hook イベントに、hooks.json 上で
    実際に登録されていることを確認する。

    ロジックは正しいのに hooks.json に未登録、という配線バグ (今回の
    sanitize_tool_result_hook.py / sanitize_backfill_hook.py のケース) を、
    今後別のフックが同種の欠陥を持った場合も含めて検知する。
    """
    event = _declared_event(script_path)
    registered = _registered_scripts_by_event()
    assert script_path.name in registered.get(event, [])


def test_deny_nested_bg_hook_matcher_covers_bash_and_powershell():
    """deny_nested_bg_hook.py を登録している matcher が、Bash と PowerShell の
    両方の tool_name に re.fullmatch することを保証する。

    本体側 (deny_nested_bg_hook._SHELL_TOOL_NAMES) は単体テストで守られているが、
    hooks.json 側の matcher が "Bash" 単独に退行しても本体のテストは落ちない。
    退行すると PowerShell ツールからの呼び出しは Claude Code の段階でこの
    フックに届かず、本体の PowerShell 対応が死にコードになる。
    """
    data = _load_hooks_json()
    matchers = [
        block["matcher"]
        for matcher_blocks in data.get("hooks", {}).values()
        for block in matcher_blocks
        if any(
            "deny_nested_bg_hook.py" in " ".join([entry.get("command", ""), *entry.get("args", [])])
            for entry in block.get("hooks", [])
        )
    ]
    assert matchers, "deny_nested_bg_hook.py を登録している matcher ブロックが見つからない"
    for matcher in matchers:
        assert re.fullmatch(matcher, "Bash"), f"matcher {matcher!r} が Bash にマッチしない"
        assert re.fullmatch(matcher, "PowerShell"), f"matcher {matcher!r} が PowerShell にマッチしない"


def _matchers_of(script: str) -> list[str]:
    """hooks.json で script を登録している matcher の一覧を返す。"""
    return [
        block.get("matcher", "*")
        for matcher_blocks in _load_hooks_json().get("hooks", {}).values()
        for block in matcher_blocks
        if any(
            script in " ".join([entry.get("command", ""), *entry.get("args", [])])
            for entry in block.get("hooks", [])
        )
    ]


def _calm_tool_names() -> list[str]:
    """CALM 自身の MCP ツールとして届きうる名前を、preblock_hook の allowlist から導出する。

    claude.ai のコネクタ名は表示名がそのまま入る（`CALM` と付ければ大文字になる）ため、
    コネクタ経由の名前は大文字の形も含める。
    """
    from hooks import preblock_hook

    prefixes = list(preblock_hook.ALLOWLIST_PREFIXES)
    prefixes += [f"mcp__claude_ai_{server.upper()}__" for server in preblock_hook._SERVER_KEYS]
    return [f"{prefix}search" for prefix in prefixes]


@pytest.mark.parametrize("script", ["sanitize_tool_result_hook.py", "agent_identity_hook.py", "deferred_context_hook.py"])
def test_calm_only_hook_matcher_covers_calm_tools_only(script):
    """CALM のツール呼び出しにしか作用しない hook は、matcher も CALM のツールに絞る。

    `*` のままだと Bash・Read・Edit など全ツール呼び出しのたびに hook プロセスが
    起動してすぐ終わるだけになる。絞りすぎると、CALM 自身のツールが届く経路
    （プラグイン・直接登録・claude.ai コネクタ）のどれかで hook が発火しなくなる。
    Claude Code は matcher を正規表現として扱う。
    """
    matchers = _matchers_of(script)
    assert matchers, f"{script} を登録している matcher ブロックが見つからない"
    for matcher in matchers:
        for name in _calm_tool_names():
            assert re.fullmatch(matcher, name), f"matcher {matcher!r} が {name} にマッチしない"
        for name in ("Bash", "Read", "Edit", "mcp__github__create_issue", "mcp__plugin_other_tools__calmness"):
            assert not re.search(matcher, name), f"matcher {matcher!r} が CALM 以外の {name} にマッチする"


def test_stop_notice_hook_matcher_covers_writing_and_paced_reading_tools():
    """hookが間を空けて確かめる読む道具は、matcherに無ければ一度も確かめられない。CALMの道具は応答で届くので含めない。"""
    from hooks.stop_notice_hook import _PACED_TOOLS

    [matcher] = [m for m in _matchers_of("stop_notice_hook.py") if m != "*"]  # "*" は SubagentStart・SubagentStop の登録
    for name in {"Edit", "Write", "MultiEdit", "NotebookEdit", "Bash", "PowerShell"} | _PACED_TOOLS:
        assert re.fullmatch(matcher, name), name
    assert not re.search(matcher, "mcp__plugin_calm_calm__search")


class TestCodexHooksJsonConsistency:
    """.codex/hooks.json (Codex CLI向けのプロジェクト層hook登録) の整合性lint。

    Codex側の登録はClaude Code側 (hooks/hooks.json) と同じ配線契約であり、
    「スクリプトは正しいが未登録で発火しない」という同種の配線バグを持ちうる。
    期待値はClaude Code側の登録内容からCodexに存在しないイベントを除外して
    機械的に導出し、両ファイルの登録が乖離したら検知する。
    """

    def test_all_referenced_scripts_exist_on_disk(self):
        registered = _registered_scripts_by_event(_CODEX_HOOKS_JSON_PATH)
        missing = [
            script
            for scripts in registered.values()
            for script in scripts
            if not (_HOOKS_DIR / script).exists()
        ]
        assert missing == []

    def test_registration_matches_claude_code_minus_unsupported_events(self):
        """イベントごとの登録スクリプト列 (順序含む) がClaude Code側と一致する。

        順序も比較対象に含む: SessionStartはhook_state.py clearが先頭で
        走らないと、前セッションのstateを引き継いだまま各hookが動く。
        """
        claude = _registered_scripts_by_event()
        codex = _registered_scripts_by_event(_CODEX_HOOKS_JSON_PATH)
        expected = {
            event: [s for s in scripts if s not in _CODEX_UNSUPPORTED_SCRIPTS]
            for event, scripts in claude.items()
            if event not in _CODEX_UNSUPPORTED_EVENTS
        }
        # 登録できるスクリプトが1本も残らないイベントは、Codex側にキーごと置かない
        expected = {event: scripts for event, scripts in expected.items() if scripts}
        assert codex == expected


@pytest.mark.parametrize(
    "script_path", _DECLARING_SCRIPTS, ids=[p.name for p in _DECLARING_SCRIPTS]
)
def test_script_module_imports_succeed_under_declared_cwd(script_path: Path):
    """hooks.json の実行コマンド (`uv run --directory ${CLAUDE_PLUGIN_ROOT} python
    hooks/<script>.py`) が想定する cwd = プロジェクトルートで、スクリプトの
    トップレベル import が解決できることを確認する。

    hooks/*.py は `hooks.xxx` / `src.xxx` の絶対 import を使う規約のため、
    プロジェクトルートを sys.path に追加する処理 (`sys.path.insert(0, ...)`)
    を各スクリプト自身が持たないと `ModuleNotFoundError` で起動時に落ちる。
    この種の欠陥は単体テスト (pytest 実行時は既にプロジェクトルートが
    sys.path 上にある) では検出できず、実際に別プロセスとして起動する形で
    しか再現しない。
    """
    relative_path = script_path.relative_to(_PROJECT_ROOT)
    # `python -c` は sys.path[0] が '' (cwd) になり、hooks.json が実際に叩く
    # `python hooks/<script>.py` (sys.path[0] = スクリプトの親ディレクトリ) と
    # sys.path の状態が異なる。sys.path[0] を明示的にスクリプトの親ディレクトリへ
    # 上書きしてから run_path することで、本番と同じ import 解決条件を再現する。
    setup = f"import sys; sys.path[0] = {str(script_path.parent)!r}"
    run = f"import runpy; runpy.run_path({str(relative_path)!r}, run_name='_hooks_json_lint_import_check')"
    result = subprocess.run(
        [sys.executable, "-c", f"{setup}\n{run}"],
        cwd=_PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (
        f"{relative_path} のトップレベル import が cwd={_PROJECT_ROOT} で失敗した:\n"
        f"{result.stderr}"
    )


_CODEX_WRAPPER = _HOOKS_DIR / "codex_run.sh"


def _run_wrapper(script: str, path_dir: Path, home: Path) -> subprocess.CompletedProcess:
    # shは絶対パスで起動し、PATHは指定ディレクトリだけにして実環境のuvの有無に依存させない。
    return subprocess.run(
        ["/bin/sh", str(_CODEX_WRAPPER), script],
        env={"PATH": str(path_dir), "HOME": str(home)},
        capture_output=True,
        text=True,
        timeout=30,
    )


class TestCodexLaunchContract:
    """Codexが.codex配下の登録を起動するときの前提を固定する。"""

    def test_every_codex_hook_goes_through_existing_wrapper(self):
        """全コマンドがラッパーを呼び、引数のスクリプトが実在し、cwd基準の解決に戻っていない。"""
        data = json.loads(_CODEX_HOOKS_JSON_PATH.read_text(encoding="utf-8"))
        commands = [
            h["command"]
            for blocks in data["hooks"].values()
            for block in blocks
            for h in block["hooks"]
        ]
        assert commands
        for command in commands:
            assert _CODEX_WRAPPER.name in command
            assert "git rev-parse" not in command
        registered = _registered_scripts_by_event(_CODEX_HOOKS_JSON_PATH)
        assert sum(len(v) for v in registered.values()) == len(commands)
        assert _CODEX_WRAPPER.exists()

    @pytest.mark.parametrize(
        "script,expects_message",
        [
            ("hooks/user_prompt_submit_hook.py", True),
            ("hooks/preblock_hook.py", False),
        ],
    )
    def test_wrapper_passes_through_without_uv(self, tmp_path, script, expects_message):
        """uvが無いとき、発話をブロックせず(exit 0)、案内はJSONのsystemMessageで出す。"""
        empty_bin = tmp_path / "bin"
        empty_bin.mkdir()
        result = _run_wrapper(script, empty_bin, tmp_path)
        assert result.returncode == 0
        if expects_message:
            assert "uv" in json.loads(result.stdout)["systemMessage"]
        else:
            assert result.stdout == ""

    def test_wrapper_execs_uv_run_with_codex_env(self, tmp_path):
        """uvがあるとき、`uv run python <script>` へ引数をそのまま渡し、CALM_HARNESS=codexとUTF-8を設定し、プラグインルートで実行する(PATHにdirnameが無くても)。"""
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_uv = fake_bin / "uv"
        fake_uv.write_text(
            '#!/bin/sh\necho "$@"\necho "$CALM_HARNESS $PYTHONUTF8"\npwd -P\n', encoding="utf-8"
        )
        fake_uv.chmod(0o755)
        result = _run_wrapper("hooks/stop_hook.py", fake_bin, tmp_path)
        assert result.returncode == 0
        assert result.stdout.splitlines() == [
            "run python hooks/stop_hook.py",
            "codex 1",
            str(_PROJECT_ROOT.resolve()),
        ]

    def test_wrapper_runs_at_plugin_root_when_invoked_by_bare_name(self, tmp_path):
        """$0にスラッシュが無い(hooksディレクトリから相対名で起動)ときも、プラグインルートで実行する。"""
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_uv = fake_bin / "uv"
        fake_uv.write_text('#!/bin/sh\npwd -P\n', encoding="utf-8")
        fake_uv.chmod(0o755)
        result = subprocess.run(
            ["/bin/sh", _CODEX_WRAPPER.name, "hooks/stop_hook.py"],
            cwd=_HOOKS_DIR,
            env={"PATH": str(fake_bin), "HOME": str(tmp_path)},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0
        assert result.stdout.splitlines() == [str(_PROJECT_ROOT.resolve())]

    def test_mcp_declaration_is_consistent_with_manifest(self):
        """マニフェストが指すMCP宣言が実在し、Codexが展開しない${...}を含まず、cwdでプラグインルートを指す。"""
        manifest = json.loads((_PROJECT_ROOT / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
        mcp_path = _PROJECT_ROOT / manifest["mcpServers"]
        assert mcp_path.is_file()
        for server in json.loads(mcp_path.read_text(encoding="utf-8")).values():
            assert not any("${" in a for a in server["args"])
            assert "--directory" not in server["args"]
            assert "cwd" in server
