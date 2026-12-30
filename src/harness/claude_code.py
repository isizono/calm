"""HarnessインターフェースのClaude Code実装。

Claude Codeのhookプロトコル（stdin JSON入力・stdoutへの
`hookSpecificOutput` JSON出力）、transcriptファイル形式（フラットな
`type`/`message.content` のJSONL）、identity解決（HTTPヘッダ / 祖先pid
探索。src/infra/session_identity.py）をHarnessインターフェースに載せる。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any, TextIO

from src.harness.interface import Harness, TranscriptEntry

# Claude Codeのエントリtype → 中間表現kindの対応。ここに無いtypeは
# "other" に落とす（summary等、hookの判定対象にならないエントリ）。
_KIND_BY_TYPE = {
    "user": "user",
    "human": "user",  # 旧形式transcriptの別名
    "assistant": "assistant",
    "system": "system",
}


def read_stdin_text(stream: TextIO | None = None) -> str:
    """標準入力をUTF-8として読む。

    Windows既定のANSIコードページ（cp932等）ではテキストモードの
    sys.stdinがロケールエンコーディングになり、日本語を含むJSON入力が
    化けたりデコードできなかったりする。bufferを経由してUTF-8で読むことで
    OSのロケール設定から独立させる。テストから注入されたTextIO（buffer
    属性を持たないio.StringIO等）はそのまま`.read()`する。
    """
    s = stream if stream is not None else sys.stdin
    buffer = getattr(s, "buffer", None)
    if buffer is None:
        return s.read()
    return buffer.read().decode("utf-8")


def _is_complete_json_line(data: bytes) -> bool:
    """改行の無い末尾断片が、それだけで完結したJSON行かを返す。

    書きかけの行は途中で切れたJSON（閉じ括弧が無い・多バイト文字が割れている）
    になるため、デコードかパースのどちらかで失敗する。
    """
    try:
        json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        return False
    return True


# 末尾から読むときに1回で読む大きさ
_REVERSE_CHUNK_BYTES = 256 * 1024


def _lines_from_end(path: Path) -> Iterator[bytes]:
    """ファイルの行を、末尾から順に返す。使う側が止めれば、その手前は読まない。"""
    with open(path, "rb") as f:
        pos = f.seek(0, os.SEEK_END)
        parts: list[bytes] = []  # 先頭側がまだ読めていない行の断片（後ろにあるものから順）
        while pos > 0:
            size = min(_REVERSE_CHUNK_BYTES, pos)
            pos -= size
            f.seek(pos)
            pieces = f.read(size).split(b"\n")
            if len(pieces) > 1:
                yield b"".join([pieces[-1], *reversed(parts)])
                yield from reversed(pieces[1:-1])
                parts = []
            parts.append(pieces[0])
        yield b"".join(reversed(parts))


class ClaudeCodeHarness(Harness):
    """Claude Code用のHarness実装。

    Args:
        hook_event_name: このhookが処理するイベント名（"SessionStart"等）。
            `hookSpecificOutput` 形式の応答（emit_additional_context /
            emit_permission_decision / emit_updated_tool_output /
            emit_display_content）はClaude Code側がhookEventNameフィールドを
            要求するため、これらを使うhookでは必須。判定系
            （emit_block / emit_approve / emit_empty）しか使わないhookでは
            省略できる
        stdin / stdout: 入出力ストリーム。省略時はsys.stdin / sys.stdout。
            テストからストリームを注入するための引数で、実hookでは
            省略して使う
    """

    def __init__(
        self,
        hook_event_name: str | None = None,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
    ) -> None:
        self._hook_event_name = hook_event_name
        self._stdin = stdin
        self._stdout = stdout

    # ------------------------------------------------------------------
    # 1. hook入出力
    # ------------------------------------------------------------------

    def read_hook_input(self) -> dict:
        raw = read_stdin_text(self._stdin)
        if not raw.strip():
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}

    def _emit(self, payload: dict) -> None:
        # ensure_ascii=True（既定）にする。cp932等のコードページで非ASCII文字を
        # 含むstdoutがUnicodeEncodeErrorになる問題と、2バイト目が0x5Cの文字が
        # JSON解析時に不正なエスケープと誤認される問題の両方を避ける。
        print(json.dumps(payload, ensure_ascii=True), file=self._stdout or sys.stdout)

    def _emit_hook_specific(self, fields: dict) -> None:
        if not self._hook_event_name:
            raise ValueError(
                "hookSpecificOutput形式の応答にはhook_event_nameが必要です。"
                "ClaudeCodeHarness(hook_event_name=...)で生成してください。"
            )
        self._emit(
            {
                "hookSpecificOutput": {
                    "hookEventName": self._hook_event_name,
                    **fields,
                }
            }
        )

    def emit_additional_context(self, text: str) -> None:
        self._emit_hook_specific({"additionalContext": text})

    def emit_permission_decision(self, decision: str, reason: str) -> None:
        self._emit_hook_specific(
            {
                "permissionDecision": decision,
                "permissionDecisionReason": reason,
            }
        )

    def emit_block(self, reason: str) -> None:
        self._emit({"decision": "block", "reason": reason})

    def emit_approve(self, reason: str = "") -> None:
        """停止承認を、decisionフィールドを省略した空応答で出力する。

        Claude Code公式ドキュメントのStop decision controlは `decision` に
        `"block"` のみを定め、承認は省略で表す（"Omit to allow Claude to
        stop"）。Codexも `"block"` 以外を受理しないため、両ハーネス共通の
        実装になる。reasonは応答JSONに載せ先が無いためstderrへ診断用に出す
        （exit 0のstderrはClaude Codeではdebug logのみ、CodexのStop処理では
        参照されず、どちらも動作に影響しない）。
        """
        self._emit({})
        if reason:
            print(f"stop hook approve: {reason}", file=sys.stderr)

    def emit_empty(self) -> None:
        self._emit({})

    def emit_updated_tool_output(self, updated_output: Any) -> bool:
        self._emit_hook_specific({"updatedToolOutput": updated_output})
        return True

    def emit_display_content(self, text: str) -> bool:
        self._emit_hook_specific({"displayContent": text})
        return True

    @property
    def supports_monitor_watch(self) -> bool:
        return True

    @property
    def has_tool_failure_hook(self) -> bool:
        return True

    @property
    def supports_transcript_rewrite(self) -> bool:
        return True

    # ------------------------------------------------------------------
    # 2. transcript読み書き
    # ------------------------------------------------------------------

    @staticmethod
    def to_entry(raw: dict) -> TranscriptEntry:
        """Claude Codeのフラット形式エントリを中間表現へ正規化する。"""
        kind = _KIND_BY_TYPE.get(raw.get("type", ""), "other")
        content = raw.get("message", {}).get("content", [])
        if isinstance(content, str):
            blocks: list[dict] = [{"type": "text", "text": content}]
        elif isinstance(content, list):
            blocks = [b for b in content if isinstance(b, dict)]
        else:
            blocks = []
        return TranscriptEntry(
            kind=kind,
            content=blocks,
            is_meta=bool(raw.get("isMeta")),
            raw=raw,
        )

    def read_transcript_entries(self, path: str) -> list[TranscriptEntry]:
        entries, _, _ = self.read_transcript_entries_from_offset(path, 0)
        return entries

    def read_transcript_entries_from_offset(
        self, path: str, offset: int
    ) -> tuple[list[TranscriptEntry], int, bool]:
        if not path:
            # 空文字のPathはカレントディレクトリを指すので、存在確認では弾けない。
            # 読んだ位置は進めも戻しもしない（次にパスが届いたとき続きから読む）
            return [], offset, False
        p = Path(path).expanduser()
        if not p.exists():
            return [], 0, False

        file_size = p.stat().st_size
        offset_reset = offset > file_size
        if offset_reset:
            offset = 0

        with open(p, "rb") as f:
            f.seek(offset)
            data = f.read()

        # 最後の改行より後ろはappend途中の書きかけ行かもしれない。オフセットに
        # 含めると行が完成した後も二度と読まれないため、JSONとして完結している
        # （改行だけ未着の）場合を除き、次回の差分読みに残す。
        last_nl = data.rfind(b"\n")
        tail = data[last_nl + 1 :]
        if tail.strip() and not _is_complete_json_line(tail):
            data = data[: last_nl + 1]
        new_offset = offset + len(data)

        entries = [entry for line in data.split(b"\n") if (entry := self._parse_line(line)) is not None]
        return entries, new_offset, offset_reset

    def iter_transcript_entries_reversed(self, path: str) -> Iterator[TranscriptEntry]:
        p = Path(path).expanduser() if path else None
        if p is None or not p.exists():
            return
        for line in _lines_from_end(p):
            entry = self._parse_line(line)
            if entry is not None:
                yield entry

    def _parse_line(self, line: bytes) -> TranscriptEntry | None:
        """transcript 1行をエントリにする。JSONのオブジェクトでなければNone。

        行の区切りは改行だけにする（str.splitlinesは、JSONの文字列にそのまま入る
        U+2028等でも行を割る）。知らない形で正規化できない行は kind="other" にする。
        ここで例外を出すと、読んだ位置が進まず、以後のhookが毎回同じ行で止まる。
        """
        text = line.decode("utf-8", errors="replace").strip()
        if not text:
            return None
        try:
            raw = json.loads(text)
        except (ValueError, RecursionError):
            return None
        if not isinstance(raw, dict):
            return None
        try:
            return self.to_entry(raw)
        except Exception:
            return TranscriptEntry(kind="other", content=[], raw=raw)

    def rewrite_transcript_entry(self, path: str, entry: TranscriptEntry) -> bool:
        # Claude Codeのtranscriptエントリはuuidフィールドで同定する。
        uuid = entry.raw.get("uuid")
        if not uuid:
            return False
        p = Path(path).expanduser()
        if not p.exists():
            return False

        original = p.read_text(encoding="utf-8")
        lines = original.splitlines()
        replaced = False
        out: list[str] = []
        for line in lines:
            stripped = line.strip()
            if not replaced and stripped:
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    obj = None
                if isinstance(obj, dict) and obj.get("uuid") == uuid:
                    out.append(json.dumps(entry.raw, ensure_ascii=False))
                    replaced = True
                    continue
            out.append(line)

        if not replaced:
            return False

        new_text = "\n".join(out)
        if original.endswith("\n"):
            new_text += "\n"

        fd, tmp_path = tempfile.mkstemp(dir=str(p.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(new_text)
            os.replace(tmp_path, p)
        except OSError:
            Path(tmp_path).unlink(missing_ok=True)
            raise
        return True

    # ------------------------------------------------------------------
    # 3. プロセス識別
    # ------------------------------------------------------------------

    def resolve_session_identity(self) -> str | None:
        # hookプロセスはMCPリクエストコンテキストを持たないため、
        # get_caller_session_id()は通常Noneを返し、祖先pid探索へ
        # フォールバックする（既存hookと同じ解決順）。
        from src.infra.session_identity import (
            get_caller_session_id,
            resolve_identity_by_ancestry,
        )

        return get_caller_session_id() or resolve_identity_by_ancestry()
