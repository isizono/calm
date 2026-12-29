"""CodexHarness（src/harness/codex.py）とselect_harnessの契約テスト。

Codexのhookプロトコルとの差分（Stop応答のapprove表現・未サポート系統）と、
rollout形式transcriptの中間表現への正規化を契約として検証する。
rolloutのフィクスチャ構造はCodex CLI 0.149.0の実rolloutファイルから
採取した形（`{timestamp, ordinal, type, payload}` / item_completedの
UserMessage・AgentMessage・McpToolCall）に基づく。
"""
import io
import json

import pytest

from hooks.hook_transcript import extract_events, extract_last_activity_id
from src.harness import ClaudeCodeHarness, CodexHarness, select_harness


def _make(hook_event_name: str | None = None):
    stdout = io.StringIO()
    harness = CodexHarness(
        hook_event_name=hook_event_name, stdin=io.StringIO(""), stdout=stdout
    )
    return harness, stdout


# ---------------------------------------------------------------------------
# rolloutフィクスチャ
# ---------------------------------------------------------------------------


def _rollout_item(item: dict, ordinal: int = 0) -> dict:
    return {
        "timestamp": "2026-08-25T14:14:22.000Z",
        "ordinal": ordinal,
        "type": "event_msg",
        "payload": {"type": "item_completed", "item": item},
    }


def _user_item(text: str) -> dict:
    return {"type": "UserMessage", "id": "item_u", "content": [{"type": "text", "text": text}]}


def _agent_item(text: str) -> dict:
    return {"type": "AgentMessage", "id": "item_a", "content": [{"type": "text", "text": text}]}


def _mcp_item(server: str, tool: str, arguments, result=None, call_id: str = "exec-1") -> dict:
    return {
        "type": "McpToolCall",
        "id": call_id,
        "server": server,
        "tool": tool,
        "arguments": arguments,
        "status": "completed",
        "result": result,
    }


def _injected_user_response_item() -> dict:
    """rolloutのresponse_itemに現れる機械注入のuser roleエントリ。

    Codexは環境コンテキスト等をrole=userのresponse_itemとして注入するが、
    item_completed側にUserMessage itemは生成されない。turn境界の誤検出を
    防ぐため、正規化はこれをuser扱いしてはならない。
    """
    return {
        "timestamp": "2026-08-25T14:14:22.000Z",
        "ordinal": 5,
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "<environment_context>...</environment_context>"}],
        },
    }


def _write_jsonl(path, entries):
    path.write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# 1. hook入出力の差分
# ---------------------------------------------------------------------------


class TestEmitDiffs:
    def test_approveは空応答で出力しreasonを載せない(self):
        harness, stdout = _make()
        harness.emit_approve("ブロック上限に達しました")
        assert json.loads(stdout.getvalue()) == {}

    def test_approveはClaude_Codeと同じ実装を使う(self):
        """Stop応答の承認表現（decision省略）は両ハーネス共通で、上書きしない。"""
        assert CodexHarness.emit_approve is ClaudeCodeHarness.emit_approve

    def test_blockはClaude_Codeと同形式(self):
        harness, stdout = _make()
        harness.emit_block("check_inしてください")
        assert json.loads(stdout.getvalue()) == {
            "decision": "block",
            "reason": "check_inしてください",
        }

    def test_updated_tool_outputは何も出力せずFalse(self):
        harness, stdout = _make(hook_event_name="PostToolUse")
        assert harness.emit_updated_tool_output({"content": []}) is False
        assert stdout.getvalue() == ""

    def test_display_contentは何も出力せずFalse(self):
        harness, stdout = _make(hook_event_name="MessageDisplay")
        assert harness.emit_display_content("M#1") is False
        assert stdout.getvalue() == ""

    def test_monitor_watchをサポートしない(self):
        harness, _ = _make()
        assert harness.supports_monitor_watch is False

    def test_transcript_rewriteをサポートしない(self):
        harness, _ = _make()
        assert harness.supports_transcript_rewrite is False

    def test_ツール失敗のhookイベントが無い(self):
        harness, _ = _make()
        assert harness.has_tool_failure_hook is False
        assert ClaudeCodeHarness().has_tool_failure_hook is True

    def test_additional_contextは継承したhookSpecificOutput形式(self):
        harness, stdout = _make(hook_event_name="SessionStart")
        harness.emit_additional_context("文脈")
        assert json.loads(stdout.getvalue()) == {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": "文脈",
            }
        }


# ---------------------------------------------------------------------------
# 2. rollout正規化
# ---------------------------------------------------------------------------


class TestRolloutNormalization:
    def test_item_completedの3種を正規化する(self, tmp_path):
        transcript = tmp_path / "rollout.jsonl"
        _write_jsonl(
            transcript,
            [
                {"timestamp": "t", "ordinal": 0, "type": "session_meta", "payload": {"id": "s"}},
                _rollout_item(_user_item("こんにちは"), 1),
                _rollout_item(_agent_item("応答します"), 2),
                _rollout_item(
                    _mcp_item("calm", "check_in", {"activity_id": 7}, call_id="exec-9"), 3
                ),
            ],
        )
        harness = CodexHarness()

        entries = harness.read_transcript_entries(str(transcript))

        assert [e.kind for e in entries] == ["other", "user", "assistant", "assistant"]
        assert entries[1].content == [{"type": "text", "text": "こんにちは"}]
        assert entries[2].content == [{"type": "text", "text": "応答します"}]
        # McpToolCallはClaude形式のtool_use + tool_result blockに合成される
        assert entries[3].content[0] == {
            "type": "tool_use",
            "id": "exec-9",
            "name": "mcp__calm__check_in",
            "input": {"activity_id": 7},
        }
        assert entries[3].content[1]["type"] == "tool_result"
        assert entries[3].content[1]["tool_use_id"] == "exec-9"
        # rawはrollout行の無加工
        assert entries[1].raw["type"] == "event_msg"

    def test_機械注入のuser_response_itemはuser扱いしない(self, tmp_path):
        transcript = tmp_path / "rollout.jsonl"
        _write_jsonl(
            transcript,
            [
                _injected_user_response_item(),
                _rollout_item(_user_item("実プロンプト"), 9),
            ],
        )
        harness = CodexHarness()

        entries = harness.read_transcript_entries(str(transcript))

        assert [e.kind for e in entries] == ["other", "user"]

    def test_arguments文字列はdictへパースする(self, tmp_path):
        transcript = tmp_path / "rollout.jsonl"
        _write_jsonl(
            transcript,
            [_rollout_item(_mcp_item("calm", "check_in", '{"activity_id": 3}'))],
        )
        harness = CodexHarness()

        entries = harness.read_transcript_entries(str(transcript))

        assert entries[0].content[0]["input"] == {"activity_id": 3}

    def test_mcp_resultのcontentはtool_resultへ引き継がれる(self, tmp_path):
        result = {"content": [{"type": "text", "text": '{"activity_id": 42}'}]}
        transcript = tmp_path / "rollout.jsonl"
        _write_jsonl(
            transcript,
            [_rollout_item(_mcp_item("calm", "add_activity", {"title": "t"}, result))],
        )
        harness = CodexHarness()

        entries = harness.read_transcript_entries(str(transcript))

        assert entries[0].content[1]["content"] == [
            {"type": "text", "text": '{"activity_id": 42}'}
        ]

    def test_rewrite_transcript_entryは未サポートでFalse(self, tmp_path):
        transcript = tmp_path / "rollout.jsonl"
        _write_jsonl(transcript, [_rollout_item(_user_item("a"))])
        before = transcript.read_text(encoding="utf-8")
        harness = CodexHarness()
        entry = harness.read_transcript_entries(str(transcript))[0]

        assert harness.rewrite_transcript_entry(str(transcript), entry) is False
        assert transcript.read_text(encoding="utf-8") == before

    def test_resolve_session_identityはClaude_Code実装を継承する(self):
        """CodexもMCPサーバー・hookを同じCLIプロセスから直接spawnするため、
        祖先pid交差によるidentity解決がそのまま成立する（#614実機確認済み）。
        独自overrideが無い（=継承している）ことの配線lint。解決ロジック自体の
        検証はrelay identity側のテストに委ねる（test_harness.pyと同方針）。
        """
        assert (
            CodexHarness.resolve_session_identity
            is ClaudeCodeHarness.resolve_session_identity
        )


# ---------------------------------------------------------------------------
# 3. extract_eventsとの結合（turn計数・calmツール検出）
# ---------------------------------------------------------------------------


class TestRolloutEventExtraction:
    def test_turn計数とcheck_in検出がrolloutで機能する(self, tmp_path):
        result = {"content": [{"type": "text", "text": '{"status": "ok"}'}]}
        transcript = tmp_path / "rollout.jsonl"
        _write_jsonl(
            transcript,
            [
                {"timestamp": "t", "ordinal": 0, "type": "session_meta", "payload": {}},
                _injected_user_response_item(),
                _rollout_item(_user_item("1ターン目"), 1),
                _rollout_item(
                    _mcp_item("calm", "check_in", {"activity_id": 7}, result), 2
                ),
                _rollout_item(_agent_item("done"), 3),
                _rollout_item(_user_item("2ターン目"), 4),
            ],
        )
        harness = CodexHarness()
        entries = harness.read_transcript_entries(str(transcript))

        events, current_turn = extract_events(entries, 0)

        # 機械注入はturnを進めない
        assert current_turn == 2
        tool_events = [e for e in events if e["e"] == "tool"]
        assert tool_events == [
            {"e": "tool", "name": "check_in", "turn": 1, "activity_id": 7, "ts": "2026-08-25T14:14:22.000Z"}
        ]

    def test_add_activityのresultからactivity_idを抽出できる(self, tmp_path):
        result = {"content": [{"type": "text", "text": '{"activity_id": 99}'}]}
        transcript = tmp_path / "rollout.jsonl"
        _write_jsonl(
            transcript,
            [
                _rollout_item(_user_item("作って"), 0),
                _rollout_item(
                    _mcp_item("calm", "add_activity", {"title": "新規"}, result), 1
                ),
            ],
        )
        harness = CodexHarness()
        entries = harness.read_transcript_entries(str(transcript))

        assert extract_last_activity_id(entries) == 99


# ---------------------------------------------------------------------------
# 4. select_harness
# ---------------------------------------------------------------------------


class TestSelectHarness:
    def test_env未設定はClaudeCodeHarness(self, monkeypatch):
        for name in ("CALM_HARNESS", "CCM_HARNESS", "CC_MEMORY_HARNESS"):
            monkeypatch.delenv(name, raising=False)
        harness = select_harness(hook_event_name="Stop")
        assert type(harness) is ClaudeCodeHarness

    def test_codex指定はCodexHarness(self, monkeypatch):
        monkeypatch.setenv("CALM_HARNESS", "codex")
        harness = select_harness(hook_event_name="Stop")
        assert type(harness) is CodexHarness

    def test_未知値はClaudeCodeHarnessにフォールバック(self, monkeypatch):
        monkeypatch.setenv("CALM_HARNESS", "unknown-harness")
        harness = select_harness()
        assert type(harness) is ClaudeCodeHarness


# ---------------------------------------------------------------------------
# コマンド・ファイルの書き換え・失敗（形はCodexの公開ソースのprotocol/src/items.rsに合わせる）
# ---------------------------------------------------------------------------


def _command_item(command: list[str], **overrides) -> dict:
    return {
        "type": "CommandExecution", "id": "call-1", "command": command, "cwd": "/repo", "parsed_cmd": [],
        "source": "agent", "status": "completed", "aggregated_output": "ok\n", "exit_code": 0, **overrides,
    }


def _patch_item(*paths: str, **overrides) -> dict:
    return {
        "type": "FileChange", "id": "patch-1", "status": "completed", "stdout": "Success", "stderr": "",
        "changes": {p: {"type": "update", "unified_diff": "@@", "move_path": None} for p in paths}, **overrides,
    }


def _tool_output(text, type_: str = "custom_tool_call_output") -> dict:
    return {"timestamp": "t", "type": "response_item", "payload": {"type": type_, "call_id": "c1", "output": text}}


def _blocks(raw: dict) -> list[dict]:
    return CodexHarness.to_entry(raw).content


class TestToolItems:
    @pytest.mark.parametrize(("argv", "script"), [
        (["/bin/bash", "-lc", "ls | head"], "ls | head"),
        ([r"C:\pwsh\pwsh.exe", "-NoProfile", "-Command", "dir"], "dir"),
        ([r"C:\Windows\System32\cmd.exe", "/c", "dir"], "dir"),
        (["python", "-c", "print(1)"], "python -c 'print(1)'"),
        (["git", "status"], "git status"),
    ])
    def test_コマンドはシェルの起動引数を外してBashになる(self, argv, script):
        call, result = _blocks(_rollout_item(_command_item(argv)))
        assert (call["name"], call["input"]) == ("Bash", {"command": script})
        assert (result["tool_use_id"], "is_error" in result) == (call["id"], False)

    def test_失敗したコマンドは終了コードと出力を持つ(self):
        _, result = _blocks(_rollout_item(_command_item(
            ["bash", "-lc", "x"], status="failed", exit_code=127, aggregated_output="x: not found")))
        assert result["is_error"] is True
        assert result["content"] == [{"type": "text", "text": "Exit code 127\nx: not found"}]

    @pytest.mark.parametrize("overrides", [
        {"source": "user_shell"}, {"source": "unified_exec_interaction"}, {"status": "in_progress"},
    ])
    def test_エージェントの終わった呼び出しでないコマンドは読まない(self, overrides):
        assert CodexHarness.to_entry(_rollout_item(_command_item(["bash", "-lc", "x"], **overrides))).kind == "other"

    def test_パッチは書き換えたファイルを全部持つ(self):
        call, result = _blocks(_rollout_item(_patch_item("/r/b.py", "/r/a.py")))
        assert (call["name"], call["input"]) == (
            "apply_patch", {"file_path": "/r/a.py", "file_paths": ["/r/a.py", "/r/b.py"]})
        assert "is_error" not in result

    @pytest.mark.parametrize("output", [
        "apply_patch verification failed: no match", [{"type": "input_text", "text": "apply_patch verification failed: no match"}],
    ])
    @pytest.mark.parametrize("type_", ["custom_tool_call_output", "function_call_output"])
    def test_適用前に断られたパッチは失敗として読む(self, output, type_):
        call, result = _blocks(_tool_output(output, type_))
        assert (call["name"], result["is_error"]) == ("apply_patch", True)
        assert result["content"][0]["text"].endswith("no match")

    def test_ほかのツールの返事は読まない(self):
        assert CodexHarness.to_entry(_tool_output("Exit code: 1\napply_patch verification failed")).kind == "other"

    def test_失敗したMCPの呼び出しはエラー文を持つ(self):
        item = {**_mcp_item("s", "t", {}), "status": "failed", "error": {"message": "timed out"}}
        _, result = _blocks(_rollout_item(item))
        assert (result["is_error"], result["content"]) == (True, [{"type": "text", "text": "timed out"}])


class TestFileWriteEvents:
    @staticmethod
    def _events(*items: dict) -> list[str]:
        return [e["e"] for e in extract_events([CodexHarness.to_entry(_rollout_item(i)) for i in items], 1)[0]]

    def test_書き換えの印が付く(self):
        assert self._events(_patch_item("/r/a.py")) == ["file_write"]
        assert self._events(_command_item(["bash", "-lc", "sed -i s/a/b/ a.py"])) == ["file_write"]
        assert self._events(_command_item(["bash", "-lc", "cat a.py"])) == []

    @pytest.mark.parametrize("status", ["failed", "declined"])
    def test_通らなかった書き換えには付かない(self, status):
        assert self._events(_patch_item("/r/a.py", status=status)) == []

    def test_全部がclaudeディレクトリの下のときだけ数えない(self):
        assert self._events(_patch_item("/h/.claude/a.md", "/h/.claude/b.md")) == []
        assert self._events(_patch_item("/h/.claude/a.md", "/r/b.py")) == ["file_write"]

    def test_失敗したcheck_inはcheck_in済みと数えない(self):
        item = {**_mcp_item("calm", "check_in", {"activity_id": 1}), "status": "failed", "error": {"message": "x"}}
        assert self._events(item) == []
