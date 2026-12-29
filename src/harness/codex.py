"""HarnessインターフェースのCodex CLI実装。

Codexのhookプロトコルは意図的にClaude Code互換で設計されている
（stdin JSON入力・`hookSpecificOutput`各種フィールドの受理。wireスキーマは
codex-rs/hooks/src/schema.rs）。このためhook入出力はClaudeCodeHarnessを
継承し、Codexに存在しない機構だけを上書きする:

- `updatedToolOutput` / `displayContent` に相当するwireフィールドが無い
  （未サポート系統。False返却）
- transcriptはrolloutファイル（`{timestamp, ordinal, type, payload}` の
  判別union JSONL）で、Claude Codeのフラット形式と全く異なる

## rollout正規化の方針

rolloutには同じ発話が複数の形で記録される（モデル生の `response_item` と、
Codexが整形した `event_msg`/`item_completed` のitemストリーム）。正規化は
**item_completed**を情報源とし、それ以外の行は、下の1つの例外を除いて
kind="other" に落とす:

- `response_item` のuser roleには実発話と機械注入（`<environment_context>`
  等）が混在し、行単体では区別できない。item側の `UserMessage` は実発話
  のみが対象になるため、turn境界の誤検出（Claude Codeの isMeta 相当の
  問題）を構造的に回避できる
- `McpToolCall` itemはserver/tool/arguments/resultを構造化して持つ。
  モデル生の記録はツール呼び出しがJSコード文字列に埋まる形（unified
  exec）になることがあり、名前・引数の機械抽出に適さない

item → 中間表現の対応:

| item.type | kind | content |
|---|---|---|
| UserMessage | user | text block列 |
| AgentMessage | assistant | text block列 |
| McpToolCall | assistant | tool_use block + tool_result block |
| CommandExecution | assistant | 同上（ツール名は`Bash`） |
| FileChange | assistant | 同上（ツール名は`apply_patch`） |

itemの形は、Codexの公開ソース（codex-rs/protocol/src/items.rs）で確かめたもの。
Codexの公式文書は「transcriptの形はhook向けの安定した取り決めではなく、変わりうる」と
している。知らない形の行は kind="other" になり、読み手の側では何も起きない。

item_completedの行がそろうのは、session_metaの `history_mode` が `paginated` の会話だけ
（いまのTUIと `codex exec` が新しく始める会話はこれ）。`legacy` の会話には発話もツールも
この形では書かれないので、読めない。

- ツール名とcommandは、PreToolUse hookが受け取る値に揃える（条件を書く側が
  hookの入力と記録とで書き分けずに済む）。itemのcommandはシェルの起動引数ごと
  入っているので、中のスクリプトだけを取り出す
- CommandExecutionは終わったときに1行で書かれるので、呼び出しと結果を1エントリに
  まとめる。人が自分で打ったコマンド（user_shell）と、動いているコマンドへの入力
  （unified_exec_interaction）は、エージェントの新しい呼び出しではないので落とす
- FileChangeのchangesは順序の無いmapなので、パスは並べ替えてから`file_paths`に入れる
- 失敗（status=failed）と、実行されなかったもの（declined）は `is_error: True` に
  する。declinedは人が断った分を含むので、resultに `declined: True` も付けて
  見分けられるようにする
- 例外: パッチが対象の文に合わない・読めないときは、Codexは適用前に断り、
  FileChange itemを書かない。モデルへの返事（`response_item`）にだけ
  `apply_patch verification failed` で始まる文が残るので、その行は拾う

McpToolCallは `mcp__{server}__{tool}` 形式のツール名でtool_use blockを
合成する。呼び出し側（hook_transcriptのcalmツール判定 `calm__` マーカー・
activity_id抽出）がClaude Code形式と同じコードパスで処理できる。
"""
from __future__ import annotations

import json
import re
import shlex
from typing import Any

from src.harness.claude_code import ClaudeCodeHarness
from src.harness.interface import TranscriptEntry


def _text_blocks(content: Any) -> list[dict]:
    """item.contentのtext系blockを中間表現のtext blockへ変換する。"""
    blocks: list[dict] = []
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []
    for b in content:
        if isinstance(b, dict) and isinstance(b.get("text"), str):
            blocks.append({"type": "text", "text": b["text"]})
    return blocks


def _parse_arguments(arguments: Any) -> dict:
    """McpToolCallのarguments（dictまたはJSON文字列）をdictへ寄せる。"""
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str):
        try:
            parsed = json.loads(arguments)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _result_content(result: Any) -> list[dict]:
    """McpToolCallのresultをtool_result blockのcontent形式へ寄せる。

    MCPのtool結果は `{"content": [{"type": "text", "text": ...}]}` 形式で、
    Claude Codeのtool_result.contentと同構造。dict以外・content欠落は
    文字列化してtext block 1個に落とす。
    """
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        return [b for b in result["content"] if isinstance(b, dict)]
    if result is None:
        return []
    return [{"type": "text", "text": str(result)}]


# このsourceのCommandExecutionは、エージェントの新しいコマンド呼び出しではない
_NOT_AGENT_COMMAND_SOURCES = ("user_shell", "unified_exec_interaction")

_SHELL_NAMES = frozenset({"bash", "zsh", "sh", "powershell", "pwsh", "cmd"})
_SHELL_SCRIPT_FLAGS = frozenset({"-lc", "-c", "-Command", "/c"})

_PATCH_REJECTED_PREFIX = "apply_patch verification failed"


def _command_text(command: Any) -> str:
    """CommandExecutionのcommand（起動引数の列）から、実行したスクリプトを取り出す。

    `["/bin/bash", "-lc", "<スクリプト>"]` のようなシェル越しの起動は中身だけを返し、
    シェルを通さない起動は引数をつなげて返す。
    """
    if isinstance(command, str):
        return command
    if not isinstance(command, list) or not command:
        return ""
    argv = [str(arg) for arg in command]
    shell = re.split(r"[/\\]", argv[0])[-1].lower().removesuffix(".exe")
    if len(argv) >= 3 and shell in _SHELL_NAMES and argv[-2] in _SHELL_SCRIPT_FLAGS:
        return argv[-1]
    return shlex.join(argv)


def _call_content(
    call_id: Any, name: str, tool_input: dict, result: list[dict], status: Any
) -> list[dict]:
    """呼び出し1回分のtool_use block + tool_result blockを組み立てる。"""
    call_id = str(call_id)
    result_block: dict = {"type": "tool_result", "tool_use_id": call_id, "content": result}
    if status in ("failed", "declined"):
        result_block["is_error"] = True
    if status == "declined":
        result_block["declined"] = True
    return [{"type": "tool_use", "id": call_id, "name": name, "input": tool_input}, result_block]


def _command_content(item: dict) -> list[dict]:
    """CommandExecution item → content。エージェントの呼び出しでないものは空。"""
    status = item.get("status")
    if item.get("source") in _NOT_AGENT_COMMAND_SOURCES or status == "in_progress":
        return []
    output = item.get("aggregated_output")
    text = output if isinstance(output, str) else ""
    if status == "failed" and item.get("exit_code") is not None:
        # Claude Codeのツール失敗のエラー文と同じ書き出しにする
        text = f"Exit code {item['exit_code']}\n{text}"
    return _call_content(
        item.get("id", ""), "Bash", {"command": _command_text(item.get("command"))},
        [{"type": "text", "text": text}], status,
    )


def _file_change_content(item: dict) -> list[dict]:
    """FileChange item → content。"""
    changes = item.get("changes")
    paths = sorted(changes) if isinstance(changes, dict) else []
    tool_input = {"file_path": paths[0], "file_paths": paths} if paths else {}
    text = "\n".join(t for t in (item.get("stderr"), item.get("stdout")) if isinstance(t, str) and t)
    return _call_content(
        item.get("id", ""), "apply_patch", tool_input, [{"type": "text", "text": text}], item.get("status"),
    )


def _mcp_call_content(item: dict) -> list[dict]:
    """McpToolCall item → content。"""
    result = item.get("result")
    error = item.get("error")
    if result is None and isinstance(error, dict):
        result = error.get("message")
    return _call_content(
        item.get("id", ""), f"mcp__{item.get('server', '')}__{item.get('tool', '')}",
        _parse_arguments(item.get("arguments")), _result_content(result), item.get("status"),
    )


def _rejected_patch_content(payload: dict) -> list[dict]:
    """適用前に断られたパッチの返事（response_item）→ content。ほかの返事は空。

    どのファイルへのパッチだったかは、この行からは分からないのでinputは空にする。
    """
    if payload.get("type") not in ("custom_tool_call_output", "function_call_output"):
        return []
    blocks = _text_blocks(payload.get("output"))
    if not blocks or not blocks[0]["text"].startswith(_PATCH_REJECTED_PREFIX):
        return []
    return _call_content(payload.get("call_id", ""), "apply_patch", {}, blocks, "failed")


_CALL_CONTENT_BY_ITEM_TYPE = {
    "McpToolCall": _mcp_call_content,
    "CommandExecution": _command_content,
    "FileChange": _file_change_content,
}


class CodexHarness(ClaudeCodeHarness):
    """Codex CLI用のHarness実装。

    hookプロトコルの共通部分（stdin JSON読み・hookSpecificOutput系出力・
    block・approve判定・空応答）はClaudeCodeHarnessをそのまま継承し、Codexに
    存在しない機構だけを上書きする。選択はhook登録側の環境変数
    `CALM_HARNESS=codex`（.codex/hooks.jsonのコマンドに付与）で行う。
    """

    # ------------------------------------------------------------------
    # 1. hook入出力（差分のみ上書き）
    # ------------------------------------------------------------------

    def emit_updated_tool_output(self, updated_output: Any) -> bool:
        """Codexには相当機構が無いため、何も出力せずFalseを返す。"""
        return False

    def emit_display_content(self, text: str) -> bool:
        """Codexには相当機構（表示専用書き換え）が無いため、何も出力せず
        Falseを返す。対応イベント（MessageDisplay相当）自体も存在しない。
        """
        return False

    @property
    def supports_monitor_watch(self) -> bool:
        """CodexにはMonitorツール（イベント駆動の永続監視）が無い。

        バックグラウンド実行のポーリング確認（`/ps`相当）はあるが、
        完了・新着時にモデルを起こす機構が無いため、relay監視の起動指示は
        注入しない（未読の消化指示のみ機能する）。
        """
        return False

    @property
    def has_tool_failure_hook(self) -> bool:
        """CodexにはPostToolUseFailureに当たるhookイベントが無い。

        PostToolUseは0以外で終わったコマンドでも来るが、入力に終了コードが無く
        失敗だったと分からない。失敗したapply_patchとMCPの呼び出しでは来ない。
        """
        return False

    @property
    def supports_transcript_rewrite(self) -> bool:
        """Codexのrolloutはセッション中のファイル差し替えを許容しない。

        実機確認（#613）: rollout recorderは書き込みハンドルを保持して
        おり、セッション中にrename+backup方式（tmp書き込み→os.replace）で
        差し替えると、以降の全appendが孤児化した旧inodeへ書かれて
        サイレントに喪失する（task_complete等がpath上のファイルから消える）。
        """
        return False

    # ------------------------------------------------------------------
    # 2. transcript読み書き
    # ------------------------------------------------------------------

    @staticmethod
    def to_entry(raw: dict) -> TranscriptEntry:
        """rollout 1行を中間表現へ正規化する（方針はモジュールdocstring）。"""
        other = TranscriptEntry(kind="other", content=[], raw=raw)
        payload = raw.get("payload", {})
        if not isinstance(payload, dict):
            return other
        if raw.get("type") == "response_item":
            content = _rejected_patch_content(payload)
            return TranscriptEntry(kind="assistant", content=content, raw=raw) if content else other
        if raw.get("type") != "event_msg" or payload.get("type") != "item_completed":
            return other

        item = payload.get("item", {})
        if not isinstance(item, dict):
            return other
        item_type = item.get("type")

        if item_type == "UserMessage":
            return TranscriptEntry(
                kind="user", content=_text_blocks(item.get("content")), raw=raw
            )
        if item_type == "AgentMessage":
            return TranscriptEntry(
                kind="assistant", content=_text_blocks(item.get("content")), raw=raw
            )
        to_content = _CALL_CONTENT_BY_ITEM_TYPE.get(str(item_type))
        content = to_content(item) if to_content else []
        return TranscriptEntry(kind="assistant", content=content, raw=raw) if content else other

    def rewrite_transcript_entry(self, path: str, entry: TranscriptEntry) -> bool:
        """rolloutの書き戻しは非対応のためFalse（未サポート扱い）。

        セッション中のrename方式書き換えはappend喪失を起こすことを実機で
        確認済み（根拠はsupports_transcript_rewriteのdocstringと #613）。
        """
        return False

    # ------------------------------------------------------------------
    # 3. プロセス識別
    # ------------------------------------------------------------------
    # resolve_session_identityは継承したClaude Code実装をそのまま使う。
    # CodexもMCPサーバー（launcher）とhookプロセスを同じCLIプロセスから
    # 直接spawnするため、launcher登録（token有無に関わらず常に書かれる）と
    # hookプロセス双方の祖先pidチェーンがCLIプロセスで交差し、
    # resolve_identity_by_ancestry()の交差判定が無改修で成立する
    # （実機確認の詳細は #614 を参照）。
