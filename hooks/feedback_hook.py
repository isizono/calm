"""フィードバック機構のhook本体（1ファイルでUserPromptSubmit・PostToolUseFailure・
PreToolUseの3イベントを処理する）。

標準入力JSONの`hook_event_name`で処理を振り分ける。DB接続失敗・feedback_switch未作成・
mode値が不正のいずれも mode='off' 相当としてfail-open（何も出さず終了、blockも
効かない）。他のDB書き込みhook（citation_event_log.py等）と同じ方針で、起動コストを
抑えるため src.db を経由せずsqlite3を直接使う。

例外処理方針: main()全体をtry/exceptで囲み、想定外の例外はすべてharness.emit_empty()
で握って終了する（hook自体の不具合で他のtool実行を止めないため）。保存済みエントリの
条件JSON評価で例外（壊れた正規表現等）が出た場合は、そのエントリだけ評価をスキップし
他のエントリの評価は継続する（_matches内で握る）。

サブエージェント発（agent_type付き）の呼び出しでも、エントリ本文は配達する。
出さないのは、ノート・エントリの書き込みを促す行（手入れの行・bootstrapの促し）
だけである（書き込みを禁止されたサブエージェントには実行できないため）。

配った教訓がその後どうなったか（結末）は、次のツール実行の直前（PreToolUse）に決め、
教訓ごとの回数に足す（_settle_outcomes）。いつ・どの窓に届いたかの履歴は残さない。

配達・押し切りで数えるのは delivered_count・overridden_count だけで、updated_at は
動かさない（updated_at はエントリを書き換えた時刻として残す）。
UserPromptSubmitでは、agent_typeの有無に関わらず、プロンプトが人間の発話でない
ターン（hooks/turn_origin.py参照）のときは発話タイミングの配達を止める。
UserPromptSubmitで届ける同じエントリは、COOLDOWN_TURNS回空くまで再配達しない。

outputタイミング（Claude自身の直前の出力文への照合）もUserPromptSubmitで扱う。
前回照合した位置以降にtranscriptへ追記されたassistantのtextブロックだけを読み、
既読位置（byte_offset）だけをDBに持つ。transcriptの本文は保存しない。人間の
発話でないターン（bg・orchへの通知や中継）にも届ける。サブエージェント発
（agent_type付き）では照合しない。

ツールが失敗したときだけ動くhookイベントが無いハーネス（Codex。
Harness.has_tool_failure_hook）では、UserPromptSubmitとPreToolUseがtranscriptから
前回以降の失敗を読み、ツール失敗の教訓を1手遅れで届ける（_late_failure_section）。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

_project_root = Path(__file__).resolve().parents[1]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from hooks.hook_db_path import resolve_db_path  # noqa: E402
from hooks.remote_mode import is_remote_connection  # noqa: E402
from hooks.turn_origin import is_nonhuman_turn  # noqa: E402
from src.harness import Harness, TranscriptEntry, select_harness  # noqa: E402
from src.services.feedback_rules import (  # noqa: E402
    PENDING_STUMBLES_SQL,
    evaluate_condition,
    maintenance_hint,
)

MAX_SHOWN = 3
UTTERANCE_BUDGET_CHARS = 1000
TOOL_FAIL_BUDGET_CHARS = 600
PRE_TOOL_BUDGET_CHARS = 600
OUTPUT_BUDGET_CHARS = 600
# 同じセッションで同じエントリ（timingがutterance・output）を再配達するまでに空ける
# UserPromptSubmitの回数。同じ話題が続くあいだ毎ターン同じ文が出て、読み飛ばされる
# ようになるのを抑える。1回きりにはしない（圧縮で文脈から消えた後も届くように）。
COOLDOWN_TURNS = 5

# 配った教訓と狙いの違うツール呼び出しがこの回数続いたら、その操作をやめたとみなす
STOPPED_AFTER_CALLS = 5
# 結末が決まらないまま（窓が終わったなど）この日数が過ぎた待ちの行は消す
WAIT_KEEP_DAYS = 1

BOOTSTRAP_MESSAGE = (
    "躓いた・エラーに遭遇したら、get_feedback_entriesで既存を確かめ、"
    "あればadd_feedback_noteでノートを足し、無ければwrite_feedback_entryで"
    "知見を書いてください。"
)


def _resolve_db_path() -> str:
    return resolve_db_path()


def _connect() -> sqlite3.Connection | None:
    """DB接続を試みる。失敗したらNone（呼び出し側でfail-open扱いする）。

    リモート接続（CALM_URL）のときもNone。feedbackの規則はリモートのDBにあり、
    ローカルDBの規則で判定すると別の記録に従って止めてしまう。
    """
    if is_remote_connection():
        return None
    try:
        conn = sqlite3.connect(_resolve_db_path(), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn
    except sqlite3.Error:
        return None


def _mode_on(conn: sqlite3.Connection) -> bool:
    try:
        row = conn.execute("SELECT mode FROM feedback_switch WHERE id = 1").fetchone()
    except sqlite3.Error:
        return False
    return row is not None and row["mode"] == "on"


def _wrap(body: str) -> str:
    return f"<system-reminder>{body}</system-reminder>"


def _fetch_entries(conn: sqlite3.Connection, *, strength: str, timing: str) -> list[sqlite3.Row]:
    # PENDING_STUMBLES_SQLはエイリアス`e`(=feedback_entries)を前提にした相関サブクエリなので、
    # このクエリの`FROM feedback_entries e`は変更しないこと。
    return conn.execute(
        f"SELECT e.*, {PENDING_STUMBLES_SQL} AS pending_stumbles FROM feedback_entries e "
        "WHERE e.strength = ? AND e.timing = ? AND e.deleted_at IS NULL ORDER BY e.id",
        (strength, timing),
    ).fetchall()


def _prompt_key(event: dict) -> str:
    """いまのターンの識別子。Claude Codeはprompt_id、Codexはturn_idで渡す。"""
    return event.get("prompt_id") or event.get("turn_id") or ""


def _matches(entry: sqlite3.Row, **kwargs) -> bool:
    """condition_jsonを評価する。壊れたJSON・不正な正規表現等はこのエントリだけ

    スキップする（Falseとして扱い、他エントリの評価は継続する）。
    """
    try:
        condition = json.loads(entry["condition_json"])
        return evaluate_condition(condition, **kwargs)
    except Exception as e:
        print(f"feedback_hook.py: skip entry {entry['id']} ({entry['name']}): {e}", file=sys.stderr)
        return False


def _turn_marked(conn: sqlite3.Connection, session_id: str, prompt_id: str, entry_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM feedback_turn_marks WHERE session_id = ? AND prompt_id = ? AND entry_id = ?",
        (session_id, prompt_id, entry_id),
    ).fetchone()
    return row is not None


def _select_shown(
    candidates: list[sqlite3.Row], *, budget_chars: int, render
) -> list[tuple[sqlite3.Row, str]]:
    """件数上限(MAX_SHOWN)・字数上限(budget_chars)に収まる分だけ選ぶ。

    candidatesは既に「区切り重複で除外済み」の一覧を渡すこと。1件も入らない字数の
    エントリに当たっても、それより後の(短い)エントリを拾いには行かない
    （件数上限3件と同様、先頭から詰めるだけの単純な規則）。
    """
    shown: list[tuple[sqlite3.Row, str]] = []
    total_len = 0
    for entry in candidates:
        if len(shown) >= MAX_SHOWN:
            break
        text = render(entry)
        if total_len + len(text) > budget_chars:
            break
        shown.append((entry, text))
        total_len += len(text)
    return shown


def _deliver(conn: sqlite3.Connection, session_id: str, prompt_id: str, shown: list[tuple[sqlite3.Row, str]]) -> None:
    for entry, _text in shown:
        conn.execute(
            "UPDATE feedback_entries SET delivered_count = delivered_count + 1 WHERE id = ?",
            (entry["id"],),
        )
        conn.execute(
            "INSERT OR IGNORE INTO feedback_turn_marks (session_id, prompt_id, entry_id) VALUES (?, ?, ?)",
            (session_id, prompt_id, entry["id"]),
        )


# ---------------------------------------------------------------------------
# 配った後の結末
# ---------------------------------------------------------------------------

_COMMAND_PREFIX_RE = re.compile(r"""\s*(?:cd\s+(?:"[^"]*"|'[^']*'|[^\s;&|]+)\s*(?:&&|;|\n)|[A-Za-z_]\w*=(?:"[^"]*"|'[^']*'|\S*)\s+)""")


_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$", re.MULTILINE)


def _patch_subject(tool_input: dict) -> str:
    """apply_patchが書き換えるファイルの名前。実行前の入力（パッチの本文）では相対パス、transcriptの
    記録（file_paths）では絶対パスのことがあるので、ファイル名だけで揃える。"""
    paths = tool_input.get("file_paths")
    if not isinstance(paths, list):
        command = tool_input.get("command")
        paths = _PATCH_FILE_RE.findall(command) if isinstance(command, str) else []
    return "\n".join(sorted(re.split(r"[/\\]", str(path))[-1] for path in paths))


def _target(tool_name, tool_input: dict) -> str:
    """同じことをやり直しているかを比べるための、操作の狙いのハッシュ。

    ファイルを扱うツールはパス、シェルは先頭のcdと環境変数を除いたコマンドの最初の2語、
    ほかはツール名だけで見る。
    """
    if tool_name == "apply_patch":
        return hashlib.sha256(f"{tool_name}\n{_patch_subject(tool_input)}".encode()).hexdigest()
    subject = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
    command = tool_input.get("command")
    if not subject and isinstance(command, str):
        while match := _COMMAND_PREFIX_RE.match(command):
            command = command[match.end():]
        subject = " ".join(w for w in command.split()[:2] if not w.startswith("-"))
    return hashlib.sha256(f"{tool_name}\n{subject}".encode()).hexdigest()


def _window_kind(conn: sqlite3.Connection, event: dict, human_prompt: bool = False) -> str | None:
    """届いた先の窓。human（人と話した窓）/ automatic（サブエージェント・無人実行）/ None（どちらとも言えない）。

    human_prompt: いま処理しているのが人の発話か（台帳にはまだ書かれていないことがある）。
    """
    if event.get("agent_id") or event.get("agent_type"):
        return "automatic"
    row = conn.execute(
        "SELECT MAX(mode = 'headless') AS headless, MAX(last_human_prompt_at) AS spoke FROM sessions "
        "WHERE cli_session_id = ?",
        (event.get("session_id"),),
    ).fetchone()
    if row["headless"] is None:
        return None
    if row["headless"]:
        return "automatic"
    return "human" if human_prompt or row["spoke"] else None


def _note_delivery(
    conn: sqlite3.Connection, key: str, entries: list[sqlite3.Row], event: dict, *,
    human_prompt: bool = False, tool_name: str | None = None, tool_input: dict | None = None,
) -> None:
    """届いた時刻と窓の種類ごとの回数を足し、ツールの呼び出しに結びつく配達は結末を待つ行を置く。

    tool_name・tool_inputは結末を見る呼び出し（このhookが動いた呼び出しとは限らない）。
    列や表がまだ無い（hookだけ先に新しくなった）間は何も残さず、配達はいつもどおり行う。
    """
    if not entries:
        return
    try:
        kind = _window_kind(conn, event, human_prompt)
        conn.executemany(
            "UPDATE feedback_entries SET last_delivered_at = CURRENT_TIMESTAMP, "
            "delivered_human = delivered_human + ?, delivered_automatic = delivered_automatic + ? WHERE id = ?",
            [(kind == "human", kind == "automatic", e["id"]) for e in entries],
        )
        if tool_input is None:
            return
        fingerprint, target = _fingerprint(tool_input), _target(tool_name, tool_input)
        conn.execute(
            "DELETE FROM feedback_outcome_waits WHERE created_at < datetime('now', ?)", (f"-{WAIT_KEEP_DAYS} days",)
        )
        conn.executemany(
            "INSERT OR REPLACE INTO feedback_outcome_waits (session_id, entry_id, fingerprint, target) "
            "VALUES (?, ?, ?, ?)",
            [(key, e["id"], fingerprint, target) for e in entries],
        )
    except sqlite3.OperationalError as e:
        print(f"feedback_hook.py: delivery not noted: {e}", file=sys.stderr)


def _settle_outcomes(conn: sqlite3.Connection, key: str, tool_name, tool_input: dict, hit_ids: set[int]) -> None:
    """同じ窓で結末を待っている配達を、これから実行するツール呼び出しから決めて、教訓の回数に足す。

    - 同じ引数でもう一度: そのまま
    - 狙いは同じで引数が違う: 止める教訓にまた当たるなら そのまま、当たらなければ 直した
    - 狙いの違う呼び出しが続いた: やめた
    """
    try:
        rows = conn.execute(
            "SELECT entry_id, fingerprint, target, later_calls FROM feedback_outcome_waits WHERE session_id = ?", (key,)
        ).fetchall()
        if not rows:
            return
        fingerprint, target = _fingerprint(tool_input), _target(tool_name, tool_input)
        for row in rows:
            if row["fingerprint"] == fingerprint:
                outcome = "unchanged"
            elif row["target"] == target:
                outcome = "unchanged" if row["entry_id"] in hit_ids else "fixed"
            elif row["later_calls"] + 1 >= STOPPED_AFTER_CALLS:
                outcome = "stopped"
            else:
                conn.execute(
                    "UPDATE feedback_outcome_waits SET later_calls = later_calls + 1 WHERE session_id = ? AND entry_id = ?",
                    (key, row["entry_id"]),
                )
                continue
            # 並んで動いたツールのhookが同じ行を二度数えないよう、消せたときだけ足す
            if conn.execute(
                "DELETE FROM feedback_outcome_waits WHERE session_id = ? AND entry_id = ?", (key, row["entry_id"])
            ).rowcount:
                conn.execute(
                    f"UPDATE feedback_entries SET outcome_{outcome} = outcome_{outcome} + 1 WHERE id = ?",
                    (row["entry_id"],),
                )
        conn.commit()
    except sqlite3.OperationalError as e:
        print(f"feedback_hook.py: outcome not recorded: {e}", file=sys.stderr)


def _mark_key(event: dict, session_id: str) -> str:
    """区切り重複の管理キー。サブエージェント発は親と別に数える（同じ区切りで親が受け取れなくなるのを避ける）。"""
    agent_id = event.get("agent_id")
    return f"{session_id}:{agent_id}" if isinstance(agent_id, str) and agent_id else session_id


def _notify_renderer(event: dict):
    """notify配達の1件分を整形する関数を返す。サブエージェント発では手入れの行を付けない。"""
    with_hint = not event.get("agent_type")

    def render(entry: sqlite3.Row) -> str:
        line = f"- {entry['body']}({entry['delivered_count'] + 1}回目)"
        hint = maintenance_hint(entry["delivered_count"] + 1, entry["pending_stumbles"]) if with_hint else ""
        return line + ("\n" + hint if hint else "")

    return render


# ---------------------------------------------------------------------------
# 再配達の間隔（utterance・output）
# ---------------------------------------------------------------------------

# 通し番号だけを進めていて、transcriptをまだ一度も見ていないセッションの既読位置
_TRANSCRIPT_UNSEEN = -1


def _advance_turn(conn: sqlite3.Connection, key: str) -> int:
    """UserPromptSubmitの通し番号を1つ進めて返す。

    エントリやtranscriptの有無に関わらず毎回進める（進まない回があると、間隔が
    空いたはずのエントリが止まったままになる）。
    """
    conn.execute(
        """INSERT INTO feedback_output_cursor (session_id, byte_offset, turn_seq) VALUES (?, ?, 1)
           ON CONFLICT (session_id) DO UPDATE SET
               turn_seq = feedback_output_cursor.turn_seq + 1,
               updated_at = CURRENT_TIMESTAMP""",
        (key, _TRANSCRIPT_UNSEEN),
    )
    return conn.execute(
        "SELECT turn_seq FROM feedback_output_cursor WHERE session_id = ?", (key,)
    ).fetchone()["turn_seq"]


def _cooling_down(conn: sqlite3.Connection, key: str, entry_id: int, turn_seq: int) -> bool:
    row = conn.execute(
        "SELECT last_turn_seq FROM feedback_output_cooldowns WHERE session_id = ? AND entry_id = ?",
        (key, entry_id),
    ).fetchone()
    return row is not None and turn_seq - row["last_turn_seq"] < COOLDOWN_TURNS


def _start_cooldown(conn: sqlite3.Connection, key: str, shown: list[tuple[sqlite3.Row, str]], turn_seq: int) -> None:
    for entry, _text in shown:
        conn.execute(
            """INSERT INTO feedback_output_cooldowns (session_id, entry_id, last_turn_seq) VALUES (?, ?, ?)
               ON CONFLICT (session_id, entry_id) DO UPDATE SET last_turn_seq = excluded.last_turn_seq""",
            (key, entry["id"], turn_seq),
        )


# ---------------------------------------------------------------------------
# output（transcript差分の照合）
# ---------------------------------------------------------------------------


def _read_new_entries(harness: Harness, path: str, offset: int) -> tuple[list[TranscriptEntry], int]:
    """offset以降に追記されたエントリと、新しいoffsetを返す。

    ファイルが読めなければoffsetを動かさず、offsetより小さくなっていれば（差し替え）
    現在の末尾へ位置を取り直して、どちらもエントリは返さない。
    """
    try:
        size = Path(path).stat().st_size
        if offset > size:
            return [], size
        entries, new_offset, _ = harness.read_transcript_entries_from_offset(path, offset)
    except OSError:
        return [], offset
    return entries, new_offset


def _assistant_texts(entries: list[TranscriptEntry]) -> list[str]:
    """assistantのtextブロックの本文。thinking・tool_use・tool_result・userは見ない。"""
    return [
        block["text"]
        for entry in entries if entry.kind == "assistant"
        for block in entry.content if block.get("type") == "text" and isinstance(block.get("text"), str)
    ]


def _output_candidates(
    harness: Harness, conn: sqlite3.Connection, session_id: str, transcript_path: str, turn_seq: int
) -> list[sqlite3.Row]:
    """今回のUserPromptSubmitで届けるoutputエントリを返す。

    既読位置は、エントリの有無・当たりの有無に関わらず毎回進める
    （後からエントリが作られたときに、過去の発言の山へ一斉に当たらないため）。
    初めて見るセッションは現在の末尾から始める（再開したセッションの過去分を
    掘り返さない）。
    """
    seen = conn.execute(
        "SELECT byte_offset FROM feedback_output_cursor WHERE session_id = ?", (session_id,)
    ).fetchone()["byte_offset"]

    entries = _fetch_entries(conn, strength="notify", timing="output")
    if seen == _TRANSCRIPT_UNSEEN or not entries:
        # ponytail: 本文を読まず現在のファイル末尾へ進める。書きかけの行の途中に
        # 着地しうるが、次回その行はJSONとして読めず読み飛ばされるだけで済む。
        try:
            new_offset = Path(transcript_path).stat().st_size
        except OSError:
            new_offset = max(seen, 0)
        texts: list[str] = []
    else:
        new_entries, new_offset = _read_new_entries(harness, transcript_path, seen)
        texts = _assistant_texts(new_entries)

    conn.execute(
        "UPDATE feedback_output_cursor SET byte_offset = ? WHERE session_id = ?", (new_offset, session_id)
    )
    if not texts:
        return []
    return [
        entry for entry in entries
        if not _cooling_down(conn, session_id, entry["id"], turn_seq)
        and any(_matches(entry, timing="output", output_text=text) for text in texts)
    ]


# ---------------------------------------------------------------------------
# 失敗の後追い（ツール失敗のhookイベントが無いハーネス）
# ---------------------------------------------------------------------------


@dataclass
class _Failure:
    tool_name: str
    tool_input: dict
    error_text: str


def _failures(entries: list[TranscriptEntry]) -> list[_Failure]:
    """エントリの中の、失敗したツール呼び出し。実行されなかった（declined）ものは入れない。"""
    calls: dict = {}
    found: list[_Failure] = []
    for entry in entries:
        for block in entry.content:
            if block.get("type") == "tool_use":
                calls[block.get("id")] = block
            elif block.get("type") == "tool_result" and block.get("is_error") is True and not block.get("declined"):
                call = calls.get(block.get("tool_use_id"))
                if call is None:
                    continue
                texts = [b["text"] for b in block.get("content") or [] if isinstance(b.get("text"), str)]
                found.append(_Failure(call["name"], call["input"], "\n".join(texts)))
    return found


def _take_new_failures(harness: Harness, conn: sqlite3.Connection, key: str, transcript_path: str) -> list[_Failure]:
    """前にここを通ってから起きた失敗を取り出し、読んだ位置を進める。

    位置は、自分の文の照合（output）とは進む時が違うので、feedback_output_cursorの
    別の行（キーの末尾に`#tool_fail`）に持つ。初めて見るセッションは現在の末尾から始める。
    並んで動いたツールのhookが同じ失敗を二度取らないよう、位置を進められた側だけが受け取る。
    """
    cursor_key = f"{key}#tool_fail"
    row = conn.execute(
        "SELECT byte_offset FROM feedback_output_cursor WHERE session_id = ?", (cursor_key,)
    ).fetchone()
    if row is None:
        try:
            size = Path(transcript_path).stat().st_size
        except OSError:
            size = 0
        conn.execute(
            "INSERT OR IGNORE INTO feedback_output_cursor (session_id, byte_offset) VALUES (?, ?)", (cursor_key, size)
        )
        return []
    seen = row["byte_offset"]
    entries, new_offset = _read_new_entries(harness, transcript_path, seen)
    if new_offset == seen:
        return []
    taken = conn.execute(
        "UPDATE feedback_output_cursor SET byte_offset = ? WHERE session_id = ? AND byte_offset = ?",
        (new_offset, cursor_key, seen),
    ).rowcount
    return _failures(entries) if taken else []


def _late_failure_section(harness: Harness, conn: sqlite3.Connection, event: dict, session_id: str) -> str:
    """前回以降のツールの失敗に当たる教訓を、注入する文にして返す。無ければ空文字。

    失敗したときだけ動くhookがあるハーネスでは何もしない（_handle_post_tool_use_failureが届ける）。
    配達の数え方・同じターンで1回だけ・促しの出し方は、そちらと揃える。commitは呼び出し側がする。
    """
    transcript_path = event.get("transcript_path")
    if harness.has_tool_failure_hook or not isinstance(transcript_path, str) or not transcript_path:
        return ""
    key, prompt_id = _mark_key(event, session_id), _prompt_key(event)
    failures = _take_new_failures(harness, conn, key, transcript_path)
    if not failures:
        return ""

    matched: dict[int, tuple[sqlite3.Row, _Failure]] = {}
    for entry in _fetch_entries(conn, strength="notify", timing="tool_fail"):
        # 同じ教訓に当たる失敗が続いていたら、いちばん新しい呼び出しで結末を見る
        for failure in reversed(failures):
            if _matches(
                entry, timing="tool_fail", tool_name=failure.tool_name, tool_input=failure.tool_input,
                error_text=failure.error_text, cwd=event.get("cwd"),
            ):
                matched[entry["id"]] = (entry, failure)
                break
    if not matched:
        return BOOTSTRAP_MESSAGE if not event.get("agent_type") and _claim_bootstrap(conn, session_id) else ""

    candidates = [entry for entry, _ in matched.values() if not _turn_marked(conn, key, prompt_id, entry["id"])]
    shown = _select_shown(candidates, budget_chars=TOOL_FAIL_BUDGET_CHARS, render=_notify_renderer(event))
    if not shown:
        return ""
    _deliver(conn, key, prompt_id, shown)
    for entry, _text in shown:
        failure = matched[entry["id"]][1]
        # 中身の分からない呼び出し（適用前に断られたパッチ）は、やり直しと比べられないので結末を待たない
        _note_delivery(
            conn, key, [entry], event, tool_name=failure.tool_name, tool_input=failure.tool_input or None
        )
    return _tool_fail_body(shown)


def _tool_fail_body(shown: list[tuple[sqlite3.Row, str]]) -> str:
    return "直前のツール失敗に関連する過去の躓き:\n" + "\n".join(text for _, text in shown)


# ---------------------------------------------------------------------------
# UserPromptSubmit
# ---------------------------------------------------------------------------


def _handle_user_prompt_submit(harness, event: dict) -> None:
    session_id = event.get("session_id") or ""
    if not session_id:
        harness.emit_empty()
        return
    prompt = event.get("prompt")
    if not isinstance(prompt, str):
        prompt = ""
    nonhuman = is_nonhuman_turn(prompt)
    transcript_path = event.get("transcript_path")
    if not isinstance(transcript_path, str):
        transcript_path = ""
    prompt_id = _prompt_key(event)

    conn = _connect()
    if conn is None:
        harness.emit_empty()
        return
    try:
        if not _mode_on(conn):
            harness.emit_empty()
            return

        key = _mark_key(event, session_id)
        turn_seq = _advance_turn(conn, key)
        shown: list[tuple[sqlite3.Row, str]] = []
        if not nonhuman:
            entries = _fetch_entries(conn, strength="notify", timing="utterance")
            candidates = [
                e for e in entries
                if not _turn_marked(conn, key, prompt_id, e["id"])
                and not _cooling_down(conn, key, e["id"], turn_seq)
                and _matches(e, timing="utterance", prompt_text=prompt)
            ]
            shown = _select_shown(candidates, budget_chars=UTTERANCE_BUDGET_CHARS, render=_notify_renderer(event))

        shown_output: list[tuple[sqlite3.Row, str]] = []
        if transcript_path and not event.get("agent_type"):
            output_candidates = _output_candidates(harness, conn, key, transcript_path, turn_seq)
            shown_output = _select_shown(output_candidates, budget_chars=OUTPUT_BUDGET_CHARS, render=_notify_renderer(event))

        delivered = shown + shown_output
        _deliver(conn, key, prompt_id, delivered)
        _note_delivery(conn, key, [entry for entry, _ in delivered], event, human_prompt=not nonhuman)
        _start_cooldown(conn, key, delivered, turn_seq)
        failure_section = _late_failure_section(harness, conn, event, session_id)
        conn.commit()
        if not shown and not shown_output and not failure_section:
            harness.emit_empty()
            return

        sections = []
        if shown:
            sections.append("過去の躓きから学んだ注意点:\n" + "\n".join(text for _, text in shown))
        if shown_output:
            sections.append("直前の自分の発言に関連する過去の躓き:\n" + "\n".join(text for _, text in shown_output))
        if failure_section:
            sections.append(failure_section)
        harness.emit_additional_context(_wrap("\n".join(sections)))
    except sqlite3.Error:
        harness.emit_empty()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# PostToolUseFailure
# ---------------------------------------------------------------------------


def _extract_error_text(event: dict) -> str:
    """ツール失敗のエラー本文を取り出す。

    フィールド名は複数候補(tool_error/error/tool_response)を順に試す。
    """
    for key in ("tool_error", "error"):
        value = event.get(key)
        if isinstance(value, str) and value:
            return value
    tool_response = event.get("tool_response")
    if isinstance(tool_response, dict):
        for key in ("error", "message"):
            value = tool_response.get(key)
            if isinstance(value, str) and value:
                return value
        return json.dumps(tool_response, ensure_ascii=False)
    if isinstance(tool_response, str):
        return tool_response
    return ""


def _handle_post_tool_use_failure(harness, event: dict) -> None:
    session_id = event.get("session_id") or ""
    if not session_id:
        harness.emit_empty()
        return
    tool_name = event.get("tool_name")
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        tool_input = {}
    error_text = _extract_error_text(event)
    prompt_id = _prompt_key(event)

    conn = _connect()
    if conn is None:
        harness.emit_empty()
        return
    try:
        if not _mode_on(conn):
            harness.emit_empty()
            return

        entries = _fetch_entries(conn, strength="notify", timing="tool_fail")
        matched = [
            e for e in entries
            if _matches(
                e, timing="tool_fail", tool_name=tool_name, tool_input=tool_input,
                error_text=error_text, cwd=event.get("cwd"),
            )
        ]

        if not matched:
            # 条件に当たるエントリが1件も無かった場合のみ、促しを出す
            if not event.get("agent_type") and _claim_bootstrap(conn, session_id):
                conn.commit()
                harness.emit_additional_context(_wrap(BOOTSTRAP_MESSAGE))
            else:
                harness.emit_empty()
            return

        candidates = [e for e in matched if not _turn_marked(conn, _mark_key(event, session_id), prompt_id, e["id"])]
        shown = _select_shown(candidates, budget_chars=TOOL_FAIL_BUDGET_CHARS, render=_notify_renderer(event))

        if shown:
            _deliver(conn, _mark_key(event, session_id), prompt_id, shown)
            _note_delivery(
                conn, _mark_key(event, session_id), [entry for entry, _ in shown], event,
                tool_name=tool_name, tool_input=tool_input,
            )
        conn.commit()

        if shown:
            harness.emit_additional_context(_wrap(_tool_fail_body(shown)))
        else:
            harness.emit_empty()
    except sqlite3.Error:
        harness.emit_empty()
    finally:
        conn.close()


def _claim_bootstrap(conn: sqlite3.Connection, session_id: str) -> bool:
    """促しをまだ出していないセッションならTrueを返し、出したことを残す（セッション1回だけ）。"""
    return conn.execute(
        "INSERT OR IGNORE INTO feedback_bootstrap_seen (session_id) VALUES (?)", (session_id,)
    ).rowcount > 0


# ---------------------------------------------------------------------------
# PreToolUse
# ---------------------------------------------------------------------------


def _fingerprint(tool_input: dict) -> str:
    canonical = json.dumps(tool_input, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _deny_renderer(event: dict):
    """block配達の1件分を整形する関数を返す。サブエージェント発では手入れの行を付けない。"""
    with_hint = not event.get("agent_type")

    def render(entry: sqlite3.Row) -> str:
        line = f"- {entry['body']}"
        hint = (
            maintenance_hint(entry["delivered_count"] + 1, entry["pending_stumbles"], entry["overridden_count"])
            if with_hint else ""
        )
        return line + ("\n" + hint if hint else "")

    return render


def _emit_late_failures(harness: Harness, conn: sqlite3.Connection, event: dict, session_id: str) -> None:
    """止めない呼び出しの応答。前回以降の失敗の教訓があれば添える。

    止めるときは呼ばない（失敗の読んだ位置が進まないので、次のhookで届く）。
    """
    section = _late_failure_section(harness, conn, event, session_id)
    conn.commit()
    if section:
        harness.emit_additional_context(_wrap(section))
    else:
        harness.emit_empty()


def _handle_pre_tool_use(harness, event: dict) -> None:
    session_id = event.get("session_id") or ""
    if not session_id:
        harness.emit_empty()
        return
    tool_name = event.get("tool_name")
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        tool_input = {}

    conn = _connect()
    if conn is None:
        harness.emit_empty()
        return
    try:
        if not _mode_on(conn):
            harness.emit_empty()
            return

        entries = _fetch_entries(conn, strength="block", timing="pre_tool")
        hit = [
            e for e in entries
            if _matches(e, timing="pre_tool", tool_name=tool_name, tool_input=tool_input, cwd=event.get("cwd"))
        ]
        _settle_outcomes(conn, _mark_key(event, session_id), tool_name, tool_input, {e["id"] for e in hit})
        if not hit:
            _emit_late_failures(harness, conn, event, session_id)
            return

        fingerprint = _fingerprint(tool_input)
        blocking: list[sqlite3.Row] = []
        for entry in hit:
            hold = conn.execute(
                "SELECT fingerprint FROM feedback_holds WHERE session_id = ? AND entry_id = ?",
                (session_id, entry["id"]),
            ).fetchone()
            if hold is not None and hold["fingerprint"] == fingerprint:
                # 直前と同じ引数での再実行 = 押し切り。保留を解除して通す。
                conn.execute(
                    "DELETE FROM feedback_holds WHERE session_id = ? AND entry_id = ?",
                    (session_id, entry["id"]),
                )
                conn.execute(
                    "UPDATE feedback_entries SET overridden_count = overridden_count + 1 WHERE id = ?",
                    (entry["id"],),
                )
            else:
                # 初回、または前回と異なる引数での再度の当たり = ブロック対象。
                # 保留は新しい指紋で置き換える(過去の指紋は破棄)。
                blocking.append(entry)
                conn.execute(
                    """INSERT INTO feedback_holds (session_id, entry_id, fingerprint)
                       VALUES (?, ?, ?)
                       ON CONFLICT (session_id, entry_id) DO UPDATE SET
                           fingerprint = excluded.fingerprint,
                           created_at = CURRENT_TIMESTAMP""",
                    (session_id, entry["id"], fingerprint),
                )

        if not blocking:
            _emit_late_failures(harness, conn, event, session_id)
            return

        shown = _select_shown(blocking, budget_chars=PRE_TOOL_BUDGET_CHARS, render=_deny_renderer(event))
        for entry, _text in shown:
            conn.execute(
                "UPDATE feedback_entries SET delivered_count = delivered_count + 1 WHERE id = ?",
                (entry["id"],),
            )
        _note_delivery(
            conn, _mark_key(event, session_id), [entry for entry, _ in shown], event,
            tool_name=tool_name, tool_input=tool_input,
        )
        conn.commit()

        reason = "\n".join(text for _, text in shown)
        harness.emit_permission_decision("deny", reason)
    except sqlite3.Error:
        harness.emit_empty()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# エントリポイント
# ---------------------------------------------------------------------------


def main() -> None:
    reader = select_harness()
    try:
        event = reader.read_hook_input()
    except Exception as e:
        print(f"feedback_hook.py error: {e}", file=sys.stderr)
        reader.emit_empty()
        return

    hook_event_name = event.get("hook_event_name") or ""
    harness = select_harness(hook_event_name=hook_event_name)
    try:
        if hook_event_name == "UserPromptSubmit":
            _handle_user_prompt_submit(harness, event)
        elif hook_event_name == "PostToolUseFailure":
            _handle_post_tool_use_failure(harness, event)
        elif hook_event_name == "PreToolUse":
            _handle_pre_tool_use(harness, event)
        else:
            harness.emit_empty()
    except Exception as e:
        print(f"feedback_hook.py error: {e}", file=sys.stderr)
        harness.emit_empty()


if __name__ == "__main__":
    main()
