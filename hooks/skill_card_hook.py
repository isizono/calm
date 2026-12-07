"""UserPromptSubmit hook: 手順カードの配達。

人間の発話を、有効な手順カードの配達条件（src/services/skill_card_rules.py）と
照合し、当たったカードをそのターンだけ届ける。届けるのは見出し（タイトルと
一行の説明と開き方）で、スコアが高く本文が短いカードだけ本文ごと届ける。
何も当たらなければ何も出さない（文脈を使わない）。

ベータ機能 skill-cards（CALM_BETA）が有効なときだけ動く。次のときも何も出さない:
リモート接続（CALM_URL。カードはリモートのDBにある）、サブエージェント発、
人間の発話でないターン（中継・通知）、DBに繋がらないとき。

同じセッションでは、同じカードを REDELIVER_AFTER_PROMPTS 回の発話のあいだ
届け直さない。本文ごと届けたカードは、そのセッションでは届け直さない。

他のDB書き込みhookと同じく src.db を経由せず sqlite3 を直接使い、想定外の例外は
握って何も出さずに終える（hook の不具合で発話を止めないため）。
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path

_project_root = Path(__file__).resolve().parents[1]
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from hooks.remote_mode import is_remote_connection  # noqa: E402
from hooks.turn_origin import is_nonhuman_turn  # noqa: E402
from src.beta import is_enabled  # noqa: E402
from src.env_compat import env_get  # noqa: E402
from src.harness import select_harness  # noqa: E402
from src.services.feedback_rules import origin_repo  # noqa: E402
from src.services.skill_card_rules import (  # noqa: E402
    DELIVER_THRESHOLD,
    INLINE_THRESHOLD,
    normalize,
    score_card,
)

BETA_FEATURE = "skill-cards"
DEFAULT_DB_PATH = Path.home() / ".claude" / ".claude-code-memory" / "discussion.db"

MAX_SHOWN = 2
BUDGET_CHARS = 1200
INLINE_BODY_MAX_CHARS = 600
REDELIVER_AFTER_PROMPTS = 10
# 配達記録・セッションの通し番号を残す日数（再配達間隔の判定にしか使わない）
RETENTION_DAYS = 30


def _connect() -> sqlite3.Connection | None:
    if is_remote_connection():
        return None
    try:
        conn = sqlite3.connect(env_get("CALM_DB_PATH", str(DEFAULT_DB_PATH)), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn
    except sqlite3.Error:
        return None


def _current_prompt_seq(conn: sqlite3.Connection, session_id: str) -> int:
    """この発話の通し番号（まだ書かない）。"""
    row = conn.execute(
        "SELECT prompt_seq FROM skill_card_sessions WHERE session_id = ?", (session_id,)
    ).fetchone()
    return (row["prompt_seq"] if row else 0) + 1


def _bump_prompt_seq(conn: sqlite3.Connection, session_id: str) -> int:
    """通し番号をSQL側で1つ進め、進めた後の番号を返す（同じセッションの発話が並んでも重ならない）。"""
    row = conn.execute(
        """INSERT INTO skill_card_sessions (session_id, prompt_seq) VALUES (?, 1)
           ON CONFLICT (session_id) DO UPDATE SET
               prompt_seq = prompt_seq + 1, updated_at = CURRENT_TIMESTAMP
           RETURNING prompt_seq""",
        (session_id,),
    ).fetchone()
    return int(row["prompt_seq"])


def _blocked_card_ids(conn: sqlite3.Connection, session_id: str, prompt_seq: int) -> set[int]:
    rows = conn.execute(
        "SELECT card_id, MAX(prompt_seq) AS last_seq, MAX(mode = 'inline') AS inlined "
        "FROM skill_card_deliveries WHERE session_id = ? GROUP BY card_id",
        (session_id,),
    ).fetchall()
    return {
        r["card_id"] for r in rows
        if r["inlined"] or prompt_seq - r["last_seq"] < REDELIVER_AFTER_PROMPTS
    }


# タグとして読まれうる「完全なタグ」の始まりを潰す。対象は次のどちらか:
# - 包みに使っている system-reminder（名前1語でも、閉じ・開きとも）
# - 名前に - _ : のどれかを含み、> まで書き切ったタグ（system-reminder・task-notification・
#   function_calls・名前空間付きのタグなど、ハーネスや道具が使う形）。属性は name="..." の形だけ数える
# 比較（`x<max_len and y>0`）や、名前に区切りの無い `<branch>`・`List<String>` は崩さない。
# 名前に区切りがある書きかけのプレースホルダ（`<my_var>`）は潰れる（安全側に倒す）
_TAG_START = re.compile(
    r"<(?=/?system-reminder\b)"
    r"|<(?=/?[A-Za-z][\w.]*[-_:][\w.:-]*(?:\s+[\w:-]+=\"[^\"]*\")*\s*/?>)",
    re.IGNORECASE,
)


def _escape(text: str) -> str:
    """配達文の中で、カードの文字列がタグとして働かないよう、その始まりの < を &lt; にする。

    本文は外部ファイルから取り込めるので、包みの閉じタグに限らず開きタグも潰す。
    get_skill_cards で開いた本文には掛けない（配達文だけ）。
    """
    return _TAG_START.sub("&lt;", text)


def _render(card: sqlite3.Row, inline: bool) -> str:
    head = f"- 〈{_escape(card['title'])}〉{_escape(card['summary'])}"
    if inline:
        return f"{head}\n  本文:\n{_escape(card['body'])}"
    return f"{head}（全文は get_skill_cards(name=\"{card['name']}\")）"


def select_cards(conn: sqlite3.Connection, prompt: str, *, cwd: str | None, blocked: set[int]) -> list[tuple[sqlite3.Row, bool, str]]:
    """届けるカードを (行, 本文ごとか, 出す文字列) の並びで返す。スコアの高い順。"""
    rows = conn.execute(
        "SELECT c.id, c.name, c.summary, c.triggers_json, c.delivered_count, c.opened_count, "
        "m.title AS title, m.content AS body "
        "FROM skill_cards c JOIN materials m ON m.id = c.material_id "
        "WHERE c.status = 'active' AND m.retracted_at IS NULL"
    ).fetchall()
    prompt_norm = normalize(prompt)
    scored: list[tuple[float, sqlite3.Row]] = []
    for row in rows:
        if row["id"] in blocked:
            continue
        try:
            triggers = json.loads(row["triggers_json"])
            score = score_card(
                prompt_norm,
                triggers=triggers,
                delivered_count=row["delivered_count"],
                opened_count=row["opened_count"],
                cwd=cwd,
                repo_of=origin_repo,
            )
        except Exception as e:  # 壊れたカードは飛ばし、他は続ける
            print(f"skill_card_hook.py: skip card {row['name']}: {e}", file=sys.stderr)
            continue
        if score >= DELIVER_THRESHOLD:
            scored.append((score, row))
    scored.sort(key=lambda pair: (-pair[0], pair[1]["id"]))

    shown: list[tuple[sqlite3.Row, bool, str]] = []
    total = 0
    for score, row in scored:
        if len(shown) >= MAX_SHOWN:
            break
        inline = score >= INLINE_THRESHOLD and len(row["body"]) <= INLINE_BODY_MAX_CHARS
        text = _render(row, inline)
        if inline and total + len(text) > BUDGET_CHARS:
            inline, text = False, _render(row, False)
        if total + len(text) > BUDGET_CHARS:
            break
        shown.append((row, inline, text))
        total += len(text)
    return shown


def _record(conn: sqlite3.Connection, session_id: str, prompt_seq: int, shown) -> None:
    for row, inline, _text in shown:
        conn.execute(
            "INSERT INTO skill_card_deliveries (session_id, card_id, prompt_seq, mode) VALUES (?, ?, ?, ?)",
            (session_id, row["id"], prompt_seq, "inline" if inline else "pointer"),
        )
        counter = "inlined_count" if inline else "delivered_count"
        conn.execute(
            f"UPDATE skill_cards SET {counter} = {counter} + 1, last_delivered_at = CURRENT_TIMESTAMP WHERE id = ?",
            (row["id"],),
        )


def _prune(conn: sqlite3.Connection) -> None:
    conn.execute(
        "DELETE FROM skill_card_deliveries WHERE created_at < datetime('now', ?)", (f"-{RETENTION_DAYS} days",)
    )
    conn.execute(
        "DELETE FROM skill_card_sessions WHERE updated_at < datetime('now', ?)", (f"-{RETENTION_DAYS} days",)
    )


def handle(harness, event: dict) -> None:
    session_id = event.get("session_id") or ""
    prompt = event.get("prompt")
    if (
        not session_id
        or not isinstance(prompt, str)
        or not prompt.strip()
        or event.get("agent_type")
        or is_nonhuman_turn(prompt)
        or not is_enabled(BETA_FEATURE)
    ):
        harness.emit_empty()
        return
    conn = _connect()
    if conn is None:
        harness.emit_empty()
        return
    try:
        if conn.execute("SELECT 1 FROM skill_cards WHERE status = 'active' LIMIT 1").fetchone() is None:
            harness.emit_empty()
            return
        # 照合（repos の判定で git を呼ぶことがある）は読むだけで済ませ、書き込みは最後に短く行う。
        # 照合に使う番号は見込みで、記録には書き込み時に確定した番号を使う
        prompt_seq = _current_prompt_seq(conn, session_id)
        cwd = event.get("cwd") if isinstance(event.get("cwd"), str) else None
        shown = select_cards(conn, prompt, cwd=cwd, blocked=_blocked_card_ids(conn, session_id, prompt_seq))
        prompt_seq = _bump_prompt_seq(conn, session_id)
        _record(conn, session_id, prompt_seq, shown)
        if prompt_seq % 50 == 1:
            _prune(conn)
        conn.commit()
        if not shown:
            harness.emit_empty()
            return
        body = "この発話に関係しそうな手順カード（使わないなら無視してよい）:\n" + "\n".join(
            text for _, _, text in shown
        )
        harness.emit_additional_context(f"<system-reminder>{body}</system-reminder>")
    except sqlite3.Error:
        harness.emit_empty()
    finally:
        conn.close()


def main() -> None:
    harness = select_harness()
    try:
        event = harness.read_hook_input()
        harness = select_harness(hook_event_name=event.get("hook_event_name") or "")
        if event.get("hook_event_name") != "UserPromptSubmit":
            harness.emit_empty()
            return
        handle(harness, event)
    except Exception as e:
        print(f"skill_card_hook.py error: {e}", file=sys.stderr)
        harness.emit_empty()


if __name__ == "__main__":
    main()
