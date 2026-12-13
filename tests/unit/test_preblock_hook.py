"""preblock_hook.py の単体テスト。

PreToolUse hook の入出力 (stdin から event JSON 受領、stdout に
permissionDecision JSON 出力 or 空 dict 出力) と、各補助関数の挙動を検証する。

検証対象:
- _scan_text_for_literals: 1 文字列内の code / fullword 検出、エスケープ無視
- _scan_tool_input: dict / list 再帰スキャン、field path 保持
- _is_allowed: allowlist 判定 (prefix / exact match)
- _is_in_calm_project: pyproject.toml 上方向探索
- main: stdin event → block / pass 判定の総合フロー
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

# hooks ディレクトリを sys.path に通して直接 import 可能にする
_HOOKS_DIR = Path(__file__).resolve().parents[2] / "hooks"
if str(_HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(_HOOKS_DIR))

import preblock_hook  # type: ignore  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_signal_db(temp_db):
    """block経路がguard_block signalをDBへ書くため、ファイル内の全テストで
    DISCUSSION_DB_PATHを一時DBへ固定する（本番DBへの書き込み事故を防ぐ）。"""
    return temp_db


def _code_ref(type_code: str, n: int) -> str:
    """`\\M#123`等のcode形式リテラルを組み立てる(本テストファイル自身への編集が
    preblock_hookのリテラル検出に誤爆しないよう、文字列結合で構築する)。"""
    return f"{type_code}#{n}"


# ---------------------------------------------------------------------------
# _scan_text_for_literals
# ---------------------------------------------------------------------------


class TestScanTextForLiterals:
    def test_code_form_detected(self):
        assert preblock_hook._scan_text_for_literals("see M#1") == ["M#1"]

    def test_fullword_form_detected(self):
        assert preblock_hook._scan_text_for_literals("see log #1") == ["log #1"]

    def test_case_insensitive_fullword(self):
        assert preblock_hook._scan_text_for_literals("LOG #1 Log #2") == [
            "LOG #1",
            "Log #2",
        ]

    def test_mixed_code_and_fullword(self):
        result = preblock_hook._scan_text_for_literals("M#1 and log #2")
        assert "M#1" in result
        assert "log #2" in result

    def test_lowercase_code_not_matched(self):
        assert preblock_hook._scan_text_for_literals("m#1 is junk") == []

    def test_escape_code_not_matched(self):
        assert preblock_hook._scan_text_for_literals("\\M#1 is literal") == []

    def test_escape_fullword_not_matched(self):
        assert preblock_hook._scan_text_for_literals("\\log #1 is literal") == []

    def test_escape_fullword_hash_omitted_not_matched(self):
        # `#` 省略形式 (`\log 1`) も `#` ありと同じ経路でエスケープ扱いされる。
        assert preblock_hook._scan_text_for_literals("\\log 1 is literal") == []

    def test_double_backslash_code_not_matched(self):
        # `\\M#1` (`\` 2 個) は converter で i=1 のエスケープが効き全体スキップになるため、
        # hook も block しないでなければ UX が converter と食い違う。
        assert preblock_hook._scan_text_for_literals("\\\\M#1 is literal") == []

    def test_double_backslash_fullword_not_matched(self):
        # `\\log #1` (`\` 2 個) も同様。
        assert preblock_hook._scan_text_for_literals("\\\\log #1 is literal") == []

    def test_single_backslash_then_unrelated_char_does_not_consume_following_literal(self):
        # converter は `\` 直後が TYPE_CODE / fullword のリテラル形でない限り
        # `\` を単なる文字として残す。hook も同様で、後続の `M#1` を盲目的に
        # 食わずに通常リテラルとして検出する。
        result = preblock_hook._scan_text_for_literals("\\x M#1")
        assert result == ["M#1"]

    def test_word_boundary_blog_not_match(self):
        assert preblock_hook._scan_text_for_literals("blog #1 was published") == []

    def test_word_boundary_trailing_alnum_not_match(self):
        assert preblock_hook._scan_text_for_literals("M#1abc is junk") == []

    def test_slash_preceded_code_now_detected(self):
        # RAW_CITE_CODE_PATTERN の lookbehind から `/` が除外されたため、
        # スラッシュ直後の ID (path 末尾や URL 末尾等) も検出対象になる。
        # 旧パターンではこの `/` が識別子の一部とみなされ非マッチだった。
        assert preblock_hook._scan_text_for_literals("see path/M#123 here") == [
            "M#123"
        ]
        assert preblock_hook._scan_text_for_literals(
            "https://x.example/M#1"
        ) == ["M#1"]

    def test_range_notation_captured_as_single_literal(self):
        # `(?:-(\d+))?` の追加により、範囲表記は終端まで含めた1つの literal として
        # 検出される (旧パターンでは `M#201` のみが検出され `-203` は残っていた)。
        assert preblock_hook._scan_text_for_literals("range M#201-203 here") == [
            "M#201-203"
        ]

    def test_slash_preceded_fullword_now_detected(self):
        # RAW_CITE_FULLWORD_PATTERN の lookbehind から `/` が除外されたため、
        # スラッシュ直後の fullword ID (path 末尾や URL 末尾等) も検出対象になる。
        # 旧パターンではこの `/` が識別子の一部とみなされ非マッチだった。
        sharp = chr(35)
        literal = "log " + sharp + "123"
        assert preblock_hook._scan_text_for_literals("see path/" + literal + " here") == [
            literal
        ]
        assert preblock_hook._scan_text_for_literals(
            "https://x.example/" + literal
        ) == [literal]

    def test_range_notation_fullword_captured_as_single_literal(self):
        # `(?:-(\d+))?` の追加により、fullword の範囲表記も終端まで含めた1つの
        # literal として検出される。
        sharp = chr(35)
        literal = "material " + sharp + "201-203"
        assert preblock_hook._scan_text_for_literals("range " + literal + " here") == [
            literal
        ]

    def test_empty_string(self):
        assert preblock_hook._scan_text_for_literals("") == []

    def test_redirect_to_log_file_not_matched(self):
        # 実際に観測された誤検知パターン: stderr を拡張子 log のファイルへ
        # リダイレクトするシェルコマンドが、拡張子境界 + fd 番号リダイレクトの
        # 組み合わせで内部 ID リテラルと誤認されないことを確認する。
        word = "log"
        command = "pytest > output." + word + " 2>&1"
        assert preblock_hook._scan_text_for_literals(command) == []


# ---------------------------------------------------------------------------
# _scan_tool_input
# ---------------------------------------------------------------------------


class TestScanToolInput:
    def test_top_level_string_value(self):
        # root は dict 想定だが string 単独でも walk は耐える
        result = preblock_hook._scan_tool_input({"command": "echo M#1"})
        assert result == [{"match": "M#1", "field": "command"}]

    def test_nested_dict(self):
        result = preblock_hook._scan_tool_input(
            {"outer": {"inner": "see log #1"}}
        )
        assert result == [{"match": "log #1", "field": "outer.inner"}]

    def test_list_value(self):
        result = preblock_hook._scan_tool_input(
            {"args": ["echo M#1", "echo D#2"]}
        )
        assert {"match": "M#1", "field": "args[0]"} in result
        assert {"match": "D#2", "field": "args[1]"} in result

    def test_multiple_matches_in_one_field(self):
        result = preblock_hook._scan_tool_input(
            {"command": "echo M#1 and D#2"}
        )
        fields = {(r["match"], r["field"]) for r in result}
        assert ("M#1", "command") in fields
        assert ("D#2", "command") in fields

    def test_no_match_returns_empty(self):
        assert preblock_hook._scan_tool_input({"command": "echo hello"}) == []

    def test_non_string_values_ignored(self):
        result = preblock_hook._scan_tool_input(
            {"timeout": 30, "force": True, "tags": None}
        )
        assert result == []


# ---------------------------------------------------------------------------
# _is_allowed
# ---------------------------------------------------------------------------


class TestIsAllowed:
    @pytest.mark.parametrize(
        "tool_name",
        [
            "Read",
            "Grep",
            "Glob",
            "WebFetch",
            "WebSearch",
            "Agent",
            "Task",
            "Workflow",
            "TaskCreate",
            "TaskGet",
            "TaskUpdate",
            "TaskList",
            "TaskStop",
            "TaskOutput",
            "Skill",
            "ToolSearch",
            "ScheduleWakeup",
            "EnterPlanMode",
            "ExitPlanMode",
            "Monitor",
            "NotebookEdit",
            "PushNotification",
        ],
    )
    def test_exact_match_allowed(self, tool_name):
        assert preblock_hook._is_allowed(tool_name) is True

    def test_calm_mcp_prefix_allowed(self):
        # ローカルプラグイン経由prefix
        assert preblock_hook._is_allowed("mcp__plugin_calm_calm__search")
        assert preblock_hook._is_allowed("mcp__plugin_calm_calm__add_logs")

    def test_calm_remote_mcp_prefix_allowed(self):
        # リモート接続経由prefix。リモートMCP経由でもCALM自身のツール呼び出しが
        # 誤ってblock対象にならないことを確認する。
        assert preblock_hook._is_allowed("mcp__claude_ai_calm__search")
        assert preblock_hook._is_allowed("mcp__claude_ai_calm__add_logs")

    def test_legacy_cc_memory_mcp_prefix_allowed(self):
        # 旧名 (cc-memory) prefix も allowlist に残す。プラグイン識別子・MCPサーバー
        # キーの改名が未反映の接続経路から呼ばれても誤blockしないことを確認する。
        assert preblock_hook._is_allowed(
            "mcp__plugin_claude-code-memory_cc-memory__search"
        )
        assert preblock_hook._is_allowed("mcp__claude_ai_cc-memory__add_logs")

    @pytest.mark.parametrize(
        "tool_name",
        [
            # プラグイン名だけ改名済み・サーバーキーが旧名のまま。plugin.json が
            # 先に calm へ改名されてから .mcp.json のキーが追随するまでの期間、
            # およびキー改名後にプラグインキャッシュ再生成・セッション再接続が
            # 済むまでの期間、ローカルプラグイン経由の tool 名はこの形になる
            "mcp__plugin_calm_cc-memory__search",
            "mcp__plugin_calm_cc-memory__add_decisions",
            # 逆の組み合わせ (サーバーキーだけ先に追随した場合)
            "mcp__plugin_claude-code-memory_calm__search",
            "mcp__plugin_claude-code-memory_calm__add_decisions",
        ],
    )
    def test_transitional_plugin_and_server_key_combination_allowed(self, tool_name):
        """プラグイン名とサーバーキーの改名タイミングがずれた過渡形も素通しする。

        両者は別ファイル (.claude-plugin/plugin.json と .mcp.json) で定義され、
        反映タイミングもずれるため、新旧の組み合わせ4通りすべてが実在しうる。
        allowlist から漏れると、内部 ID を含む CALM 自身の正当な呼び出しが
        漏出扱いで deny される。
        """
        assert preblock_hook._is_allowed(tool_name) is True

    @pytest.mark.parametrize(
        "tool_name",
        [
            # プラグインを通さず直接登録したサーバー（Codex の MCP 設定、
            # Claude Code の claude mcp add）からの tool 名
            "mcp__calm__add_decisions",
            "mcp__cc-memory__add_logs",
            # claude.ai のコネクタ名を大文字で付けた場合
            "mcp__claude_ai_CALM__add_decisions",
        ],
    )
    def test_direct_server_and_uppercase_connector_allowed(self, tool_name):
        assert preblock_hook._is_allowed(tool_name) is True

    @pytest.mark.parametrize(
        "tool_name",
        [
            # 名前に calm / cc-memory を含むだけの別サーバーは素通ししない。
            # 前方一致を保つことで、素通し対象を既知の識別子の組み合わせに限る
            "mcp__other_calm__search",
            "mcp__plugin_other_calm-fork__search",
            "mcp__claude_ai_calm-fork__search",
            "mcp__calm-fork__search",
            "mcp__calmx__search",
            # サーバー名が "calm_" の別サーバー（前置きの直後が "_" になる）
            "mcp__calm___search",
            "mcp__claude_ai_calm___search",
        ],
    )
    def test_lookalike_server_names_not_allowed(self, tool_name):
        assert preblock_hook._is_allowed(tool_name) is False

    @pytest.mark.parametrize(
        "tool_name",
        [
            "Bash",
            "Edit",
            "Write",
            "MultiEdit",
            "SendMessage",
            "TodoWrite",
            "mcp__other_namespace__something",
        ],
    )
    def test_block_target_not_allowed(self, tool_name):
        assert preblock_hook._is_allowed(tool_name) is False


# ---------------------------------------------------------------------------
# _is_in_calm_project
# ---------------------------------------------------------------------------


class TestIsInCalmProject:
    def test_pyproject_with_calm_name(self, tmp_path, monkeypatch):
        # 実プロジェクトの現行 name
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "calm"\n'
        )
        monkeypatch.chdir(tmp_path)
        assert preblock_hook._is_in_calm_project() is True

    def test_pyproject_with_cc_memory_name(self, tmp_path, monkeypatch):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "cc-memory"\n'
        )
        monkeypatch.chdir(tmp_path)
        assert preblock_hook._is_in_calm_project() is True

    def test_pyproject_with_claude_code_memory_name(self, tmp_path, monkeypatch):
        # 旧 name "claude-code-memory" も calm project として受理されること
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "claude-code-memory"\n'
        )
        monkeypatch.chdir(tmp_path)
        assert preblock_hook._is_in_calm_project() is True

    def test_pyproject_with_literal_string(self, tmp_path, monkeypatch):
        # TOML literal string (single quotes) も同様に受理される
        (tmp_path / "pyproject.toml").write_text(
            "[project]\nname = 'cc-memory'\n"
        )
        monkeypatch.chdir(tmp_path)
        assert preblock_hook._is_in_calm_project() is True

    def test_pyproject_with_claude_code_memory_literal_string(self, tmp_path, monkeypatch):
        # claude-code-memory も literal string (single quotes) で受理される
        (tmp_path / "pyproject.toml").write_text(
            "[project]\nname = 'claude-code-memory'\n"
        )
        monkeypatch.chdir(tmp_path)
        assert preblock_hook._is_in_calm_project() is True

    def test_pyproject_with_other_name(self, tmp_path, monkeypatch):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "other-project"\n'
        )
        monkeypatch.chdir(tmp_path)
        assert preblock_hook._is_in_calm_project() is False

    def test_pyproject_with_name_only_in_comment(self, tmp_path, monkeypatch):
        # コメント行に `name = "cc-memory"` があっても [project].name は別ならば False
        (tmp_path / "pyproject.toml").write_text(
            '[project]\n# name = "cc-memory"\nname = "other-project"\n'
        )
        monkeypatch.chdir(tmp_path)
        assert preblock_hook._is_in_calm_project() is False

    def test_pyproject_with_name_in_other_table(self, tmp_path, monkeypatch):
        # 別 table の name が "cc-memory" でも [project].name でなければ False
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "other-project"\n\n'
            '[tool.foo]\nname = "cc-memory"\n'
        )
        monkeypatch.chdir(tmp_path)
        assert preblock_hook._is_in_calm_project() is False

    def test_pyproject_without_project_table(self, tmp_path, monkeypatch):
        # [project] table が無ければ False (defensive)
        (tmp_path / "pyproject.toml").write_text(
            '[tool.foo]\nname = "cc-memory"\n'
        )
        monkeypatch.chdir(tmp_path)
        assert preblock_hook._is_in_calm_project() is False

    def test_pyproject_invalid_toml(self, tmp_path, monkeypatch):
        # 壊れた TOML はパース失敗 → False
        (tmp_path / "pyproject.toml").write_text("this is = = not toml [[[\n")
        monkeypatch.chdir(tmp_path)
        assert preblock_hook._is_in_calm_project() is False

    def test_no_pyproject_in_tree(self, tmp_path, monkeypatch):
        # tmp_path 配下に pyproject.toml がない
        subdir = tmp_path / "sub"
        subdir.mkdir()
        monkeypatch.chdir(subdir)
        # tmp_path 上にも pyproject.toml がないことを保証するため、
        # macOS / Linux の / までさかのぼると別の pyproject に当たる可能性があるが、
        # その場合は calm ではないという結果になる (False) のでテスト目的的は OK
        result = preblock_hook._is_in_calm_project()
        assert result is False

    def test_pyproject_found_in_parent(self, tmp_path, monkeypatch):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "cc-memory"\n'
        )
        subdir = tmp_path / "src" / "deep" / "path"
        subdir.mkdir(parents=True)
        monkeypatch.chdir(subdir)
        assert preblock_hook._is_in_calm_project() is True


# ---------------------------------------------------------------------------
# main フロー (block 判定 + log 記録)
# ---------------------------------------------------------------------------


def _run_main_with_event(event: dict, capsys) -> dict:
    """stdin に event を流して main() を呼び、stdout 出力を dict として返す。"""
    sys.stdin = io.StringIO(json.dumps(event))
    try:
        preblock_hook.main()
    finally:
        sys.stdin = sys.__stdin__
    captured = capsys.readouterr()
    text = captured.out.strip()
    if not text or text == "{}":
        return {}
    return json.loads(text)


@pytest.fixture
def calm_cwd(tmp_path, monkeypatch):
    """calm project 内っぽい cwd を用意する fixture。"""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "calm"\n'
    )
    monkeypatch.chdir(tmp_path)
    # opt-out 環境変数は明示的に消しておく
    monkeypatch.delenv("CALM_LEAK_GUARD", raising=False)
    # log path を tmp 配下に逃がして home 汚染を防ぐ
    log_path = tmp_path / "log" / "preblock_hook.jsonl"
    monkeypatch.setattr(preblock_hook, "LOG_PATH", log_path)
    return tmp_path, log_path


class TestMainBlockFlow:
    def test_empty_stdin_passes_through(self, capsys, calm_cwd):
        sys.stdin = io.StringIO("")
        try:
            preblock_hook.main()
        finally:
            sys.stdin = sys.__stdin__
        assert capsys.readouterr().out.strip() == "{}"

    def test_clean_input_passes_through(self, capsys, calm_cwd):
        out = _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "echo hello"},
                "session_id": "s1",
            },
            capsys,
        )
        assert out == {}

    def test_code_literal_in_bash_blocks(self, capsys, calm_cwd):
        out = _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "echo M#123 hello"},
                "session_id": "s1",
            },
            capsys,
        )
        spec = out["hookSpecificOutput"]
        assert spec["hookEventName"] == "PreToolUse"
        assert spec["permissionDecision"] == "deny"
        assert "M#123" in spec["permissionDecisionReason"]

    def test_fullword_literal_in_write_blocks(self, capsys, calm_cwd):
        out = _run_main_with_event(
            {
                "tool_name": "Write",
                "tool_input": {
                    "file_path": "/tmp/x.md",
                    "content": "see log #45 in docs",
                },
                "session_id": "s1",
            },
            capsys,
        )
        spec = out["hookSpecificOutput"]
        assert spec["permissionDecision"] == "deny"
        assert "log #45" in spec["permissionDecisionReason"]

    def test_escape_not_blocked(self, capsys, calm_cwd):
        out = _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "echo \\M#123 literal"},
                "session_id": "s1",
            },
            capsys,
        )
        assert out == {}

    def test_double_backslash_code_not_blocked(self, capsys, calm_cwd):
        # `\\M#1` (`\` 2 個) は converter ではエスケープ扱いで sanitize されるため、
        # hook 側も block してはいけない (UX 整合)。
        out = _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "echo \\\\M#1 literal"},
                "session_id": "s1",
            },
            capsys,
        )
        assert out == {}

    def test_double_backslash_fullword_not_blocked(self, capsys, calm_cwd):
        out = _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "echo \\\\log #1 literal"},
                "session_id": "s1",
            },
            capsys,
        )
        assert out == {}

    def test_plain_literal_still_blocks_regression(self, capsys, calm_cwd):
        # backslash なしの素の `M#1` は引き続き block する (regression 防止)。
        out = _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "echo M#1 leak"},
                "session_id": "s1",
            },
            capsys,
        )
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "M#1" in out["hookSpecificOutput"]["permissionDecisionReason"]

    def test_slash_preceded_code_blocks(self, capsys, calm_cwd):
        # 前方 lookbehind から `/` が外れたことで、path/URL 直後の ID も
        # 新たに block 対象になる (旧実装ではこのケースは非マッチで通過していた)。
        out = _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "echo path/M#123 leak"},
                "session_id": "s1",
            },
            capsys,
        )
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "M#123" in out["hookSpecificOutput"]["permissionDecisionReason"]

    def test_range_notation_blocks_with_full_range_in_reason(self, capsys, calm_cwd):
        # 範囲表記の終端まで含めた文字列が matched_literals (deny reason) に載る。
        out = _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "echo M#201-203 leak"},
                "session_id": "s1",
            },
            capsys,
        )
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "M#201-203" in out["hookSpecificOutput"]["permissionDecisionReason"]

    def test_slash_preceded_fullword_blocks(self, capsys, calm_cwd):
        # 前方 lookbehind から `/` が外れたことで、path/URL 直後の fullword ID も
        # 新たに block 対象になる (旧実装ではこのケースは非マッチで通過していた)。
        sharp = chr(35)
        literal = "log " + sharp + "123"
        out = _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "echo path/" + literal + " leak"},
                "session_id": "s1",
            },
            capsys,
        )
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert literal in out["hookSpecificOutput"]["permissionDecisionReason"]

    def test_range_notation_fullword_blocks_with_full_range_in_reason(self, capsys, calm_cwd):
        # fullword の範囲表記も終端まで含めた文字列が matched_literals (deny reason) に載る。
        sharp = chr(35)
        literal = "material " + sharp + "201-203"
        out = _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "echo " + literal + " leak"},
                "session_id": "s1",
            },
            capsys,
        )
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert literal in out["hookSpecificOutput"]["permissionDecisionReason"]

    def test_allowlist_tool_passes_through(self, capsys, calm_cwd):
        # CALM MCP は scan されない
        out = _run_main_with_event(
            {
                "tool_name": "mcp__plugin_calm_calm__search",
                "tool_input": {"keyword": "D#123"},
                "session_id": "s1",
            },
            capsys,
        )
        assert out == {}

    def test_allowlist_remote_tool_passes_through(self, capsys, calm_cwd):
        # CALM MCP (リモート接続経由prefix) も scan されない
        sharp = chr(35)
        out = _run_main_with_event(
            {
                "tool_name": "mcp__claude_ai_calm__search",
                "tool_input": {"keyword": "D" + sharp + "123"},
                "session_id": "s1",
            },
            capsys,
        )
        assert out == {}

    def test_allowlist_read_passes_through(self, capsys, calm_cwd):
        out = _run_main_with_event(
            {
                "tool_name": "Read",
                "tool_input": {"file_path": "/tmp/M#1.md"},
                "session_id": "s1",
            },
            capsys,
        )
        assert out == {}

    def test_agent_tool_passes_through_with_id_literals(
        self, capsys, calm_cwd
    ):
        # Agent SA spawn 時の prompt に素の内部 ID リテラルが含まれても block しない。
        # リテラル文字列を直接書くとこのファイル自体が hook で読み書き拒否されるため、
        # 動的に組み立てる。
        sharp = chr(35)
        prompt = (
            "review A" + sharp + "1175, D" + sharp + "2654, "
            "M" + sharp + "508 and log " + sharp + "42"
        )
        out = _run_main_with_event(
            {
                "tool_name": "Agent",
                "tool_input": {
                    "description": "Investigate",
                    "prompt": prompt,
                },
                "session_id": "s1",
            },
            capsys,
        )
        assert out == {}

    def test_task_tool_passes_through_with_id_literals(
        self, capsys, calm_cwd
    ):
        # Task SA spawn 時も Agent と同様に prompt 内の内部 ID は委譲先への文脈伝達。
        # リテラル文字列を直接書くとこのファイル自体が hook で読み書き拒否されるため、
        # 動的に組み立てる。
        sharp = chr(35)
        prompt = "review M" + sharp + "508 context"
        out = _run_main_with_event(
            {
                "tool_name": "Task",
                "tool_input": {
                    "description": "Investigate",
                    "prompt": prompt,
                },
                "session_id": "s1",
            },
            capsys,
        )
        assert out == {}

    def test_workflow_tool_passes_through_with_id_literals(
        self, capsys, calm_cwd
    ):
        # Workflow tool は script 内で agent() を呼ぶ。script / args に内部 ID が含まれても
        # サブ workflow / agent への文脈委譲として正当 (Agent / Task と同じ扱い)。
        # リテラル文字列を直接書くとこのファイル自体が hook で読み書き拒否されるため、
        # 動的に組み立てる。
        sharp = chr(35)
        script = (
            "agent('review A" + sharp + "1175 and D" + sharp + "2654')"
        )
        out = _run_main_with_event(
            {
                "tool_name": "Workflow",
                "tool_input": {
                    "script": script,
                },
                "session_id": "s1",
            },
            capsys,
        )
        assert out == {}

    def test_allowlist_skips_project_check_io(
        self, capsys, calm_cwd, monkeypatch
    ):
        # allowlist tool では _is_in_calm_project が呼ばれないこと
        # (頻出 tool で pyproject.toml の読み直しを避ける最適化)
        call_count = {"n": 0}

        def _spy() -> bool:
            call_count["n"] += 1
            return True

        monkeypatch.setattr(preblock_hook, "_is_in_calm_project", _spy)
        _run_main_with_event(
            {
                "tool_name": "Read",
                "tool_input": {"file_path": "/tmp/x.md"},
                "session_id": "s1",
            },
            capsys,
        )
        assert call_count["n"] == 0

    def test_opt_out_env_var_passes_through(
        self, capsys, calm_cwd, monkeypatch
    ):
        monkeypatch.setenv("CALM_LEAK_GUARD", "off")
        out = _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "echo M#1 leak"},
                "session_id": "s1",
            },
            capsys,
        )
        assert out == {}

    def test_opt_out_case_insensitive(self, capsys, calm_cwd, monkeypatch):
        monkeypatch.setenv("CALM_LEAK_GUARD", "OFF")
        out = _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "echo M#1 leak"},
                "session_id": "s1",
            },
            capsys,
        )
        assert out == {}

    def test_opt_out_other_values_do_not_skip(
        self, capsys, calm_cwd, monkeypatch
    ):
        # "on" / "1" / "true" などは opt-out ではない
        monkeypatch.setenv("CALM_LEAK_GUARD", "on")
        out = _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "echo M#1 leak"},
                "session_id": "s1",
            },
            capsys,
        )
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_non_calm_project_passes_through(
        self, capsys, tmp_path, monkeypatch
    ):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "other-project"\n'
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("CALM_LEAK_GUARD", raising=False)
        out = _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "echo M#1 leak"},
                "session_id": "s1",
            },
            capsys,
        )
        assert out == {}


class TestLogEventFields:
    def test_log_written_with_required_fields(self, capsys, calm_cwd):
        _, log_path = calm_cwd
        _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "echo M#123 and log #45"},
                "session_id": "session-xyz",
            },
            capsys,
        )
        assert log_path.exists()
        lines = log_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        rec = json.loads(lines[0])
        assert rec["tool_name"] == "Bash"
        assert rec["decision"] == "block"
        assert "M#123" in rec["matches"]
        assert "log #45" in rec["matches"]
        assert rec["tool_input_field"] == ["command"]
        assert rec["cwd"] == str(calm_cwd[0])
        assert rec["session_id"] == "session-xyz"
        assert "timestamp" in rec

    def test_log_field_for_nested_dict(self, capsys, calm_cwd):
        _, log_path = calm_cwd
        _run_main_with_event(
            {
                "tool_name": "Write",
                "tool_input": {
                    "file_path": "/tmp/x.md",
                    "content": "see log #1 here",
                },
                "session_id": "s1",
            },
            capsys,
        )
        rec = json.loads(log_path.read_text(encoding="utf-8").splitlines()[0])
        assert "content" in rec["tool_input_field"]

    def test_no_log_when_clean(self, capsys, calm_cwd):
        _, log_path = calm_cwd
        _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "echo hello"},
                "session_id": "s1",
            },
            capsys,
        )
        assert not log_path.exists()

    def test_log_write_failure_is_silent(
        self, capsys, calm_cwd, monkeypatch
    ):
        # LOG_PATH の親に書き込み権限がない状況を疑似的に再現するため、
        # _log_event 内の open を強制的に失敗させる
        def boom(*a, **kw):
            raise OSError("disk full")

        monkeypatch.setattr(preblock_hook.pathlib.Path, "mkdir", boom)

        out = _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "echo M#1"},
                "session_id": "s1",
            },
            capsys,
        )
        # block 動作は継続している
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


class TestMainExceptionSignal:
    def test_unhandled_exception_records_machine_error_signal(
        self, capsys, calm_cwd, monkeypatch, temp_db
    ):
        """main()のtry内で捕捉されない例外が発生しても素通し + signal記録される。"""
        def boom(*a, **kw):
            raise RuntimeError("scan boom")

        monkeypatch.setattr(preblock_hook, "_scan_tool_input", boom)

        out = _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "echo hello"},
                "session_id": "s1",
            },
            capsys,
        )
        # hook自体の不具合で全toolを止めないため素通しのまま
        assert out == {}


class TestMainGuardBlockSignal:
    def test_block_records_guard_block_signal(self, capsys, calm_cwd):
        from src.db import get_connection

        _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": f"echo {_code_ref('M', 123)}"},
                "session_id": "s1",
            },
            capsys,
        )

        conn = get_connection()
        try:
            row = conn.execute("SELECT * FROM signal_events WHERE kind = 'guard_block'").fetchone()
        finally:
            conn.close()
        assert row is not None
        assert row["source"] == "hook:preblock"
        assert row["status"] == "new"

    def test_block_dedupes_same_rule_type_across_different_literals(self, capsys, calm_cwd):
        """異なるリテラル・異なるtool/sessionでも、同じ規則の種類(code形式)なら1行に畳む。"""
        from src.db import get_connection

        _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": f"echo {_code_ref('M', 1)}"},
                "session_id": "s1",
            },
            capsys,
        )
        _run_main_with_event(
            {
                "tool_name": "Write",
                "tool_input": {"file_path": "/tmp/x", "content": f"see {_code_ref('D', 999)}"},
                "session_id": "s2",
            },
            capsys,
        )

        conn = get_connection()
        try:
            rows = conn.execute("SELECT * FROM signal_events WHERE kind = 'guard_block'").fetchall()
        finally:
            conn.close()
        assert len(rows) == 1
        assert rows[0]["occurrence_count"] == 2

    def test_block_signal_failure_does_not_change_decision(
        self, capsys, calm_cwd, monkeypatch, tmp_path
    ):
        """guard_block記録が失敗しても、deny判定・速度には影響しない(fail-open)。

        try_capture_guard_block は get_connection() を経由せず独自に接続するため、
        DBを開けない状況を src.db.get_db_path の差し替えで再現する
        (test_signal_capture.py の never_raises 系テストと同じ手段)。
        """
        import src.db as db

        unreachable = tmp_path / "nonexistent_dir" / "db.sqlite"
        monkeypatch.setattr(db, "get_db_path", lambda: str(unreachable))

        out = _run_main_with_event(
            {
                "tool_name": "Bash",
                "tool_input": {"command": f"echo {_code_ref('M', 123)}"},
                "session_id": "s1",
            },
            capsys,
        )
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
