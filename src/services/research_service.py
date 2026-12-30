"""調べものの要点を途中で残させ、残した結果に見た元と確かめ方を持たせる。

- 途中の促し: 手元のClaude Codeで、Web検索とページ取得を記録を残さずに続けたら、次の呼び出しの前に
  1回だけ促す（hooks/research_nudge_hook.py）。数えるのは表 research_runs
- 結果の欄: 調べた結果の資料に、結論ごとの見た元と確かめ方の行が欠けていれば、書いた応答で1回だけ
  尋ねる（src/middleware/research_middleware.py）
- 古さ: 見た日からの日数を、検索・作業を開く応答・資料の全文に1行で添える。古いから使えないとは決めない

行の書式と読み取りは precedent_pure（正本は docs/precedent-format.md）にある。hook から毎回読み込むので、
重い import を足さない。
"""
from __future__ import annotations

import re
import sqlite3
from datetime import UTC, date, datetime

from src.handling_table import amount
from src.services.precedent_pure import evidence_missing, parse_evidence

# 記録を残さずにこの回数続いたら、次の呼び出しの前に促す
NUDGE_AFTER = amount("research_calls")
# これより間が空いたら別の調べものとして数え直す
GAP_MINUTES = amount("research_gap_minutes")
KEEP_DAYS = 180

NOTICE_KEY = "research_evidence"
FRESHNESS_KEY = "evidence_age"

_FORMAT = "検証:\n- <結論> / <見た元> / <試した か 記事の主張> / <見た日 YYYY-MM-DD>"

_RECENT = f"datetime(last_call_at) >= datetime('now', '-{GAP_MINUTES} minutes')"


def note_web_call(conn: sqlite3.Connection, cli_session_id: str) -> str | None:
    """Web検索・ページ取得を1回数える。ここで促すなら、その文を返す。

    CALMにつながっている会話だけを数える。並んだ呼び出しのhookは同時に走るので、読む前に書き込みの番を取る。
    connは自動コミット（isolation_level=None）で開いたものを渡す。
    """
    if not conn.execute(
        "SELECT 1 FROM sessions WHERE cli_session_id = ? AND ended_at IS NULL", (cli_session_id,)
    ).fetchone():
        return None
    conn.execute("BEGIN IMMEDIATE")
    try:
        run = conn.execute(
            f"SELECT id, calls, nudged_at FROM research_runs WHERE cli_session_id = ? AND saved_at IS NULL AND {_RECENT} "
            "ORDER BY id DESC LIMIT 1",
            (cli_session_id,),
        ).fetchone()
        nudge = None
        if run is None:
            conn.execute(
                "DELETE FROM research_runs WHERE datetime(last_call_at) < datetime('now', ?)", (f"-{KEEP_DAYS} days",)
            )
            conn.execute("INSERT INTO research_runs (cli_session_id) VALUES (?)", (cli_session_id,))
        else:
            run_id, calls, nudged_at = run
            if calls >= NUDGE_AFTER and nudged_at is None:
                nudge = nudge_text(calls)
            conn.execute(
                "UPDATE research_runs SET calls = calls + 1, last_call_at = CURRENT_TIMESTAMP, "
                "nudged_at = CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE nudged_at END WHERE id = ?",
                (nudge is not None, run_id),
            )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return nudge


def nudge_text(calls: int) -> str:
    return (
        f"Web検索とページ取得が{calls}回続き、その間の記録がまだありません。窓が閉じると、ここまで調べたことは"
        "消えて調べ直しになります。次を調べる前に、分かったことを途中のままCALMに残してください（add_material か "
        f"add_logs）。結論ごとに、見た元と確かめ方を次の形で書きます。\n{_FORMAT}\n"
        "続きの作業で使わない、その場で答えて終わる調べものなら、残さず進めてかまいません。この知らせは1回だけです。"
    )


def open_run_calls(conn: sqlite3.Connection, session_id: str | None) -> int:
    """この窓が、記録を残さずに続けている調べものの回数。"""
    row = conn.execute(
        "SELECT r.calls FROM research_runs r JOIN sessions s ON s.cli_session_id = r.cli_session_id "
        f"WHERE s.session_id = ? AND r.saved_at IS NULL AND {_RECENT} ORDER BY r.id DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    return row[0] if row else 0


def mark_saved(conn: sqlite3.Connection, session_id: str | None) -> None:
    """この窓が記録を残した。続いていた調べものを、残った回として閉じる。"""
    conn.execute(
        "UPDATE research_runs SET saved_at = CURRENT_TIMESTAMP WHERE saved_at IS NULL "
        f"AND cli_session_id = (SELECT cli_session_id FROM sessions WHERE session_id = ?) AND {_RECENT}",
        (session_id,),
    )


# 出典の欄が、外の資料を調べた結果だと言っている書き方
_WEB_SOURCE = re.compile(
    r"https?://|web\s*(検索|ページ|サイト|調査|記事)|websearch|webfetch|ウェブ|記事|ブログ|論文|公式(ドキュメント|サイト|文書|ページ)",
    re.IGNORECASE,
)
# リポジトリの中の物（PR・コミット・ファイル）はコードを読んだ結果で、外の資料ではない
_REPO_URL = re.compile(r"https?://[^/\s]+/[^/\s]+/[^/\s]+/(?:-/)?(?:pulls?|merge_requests|commits?|compare|blob|tree|actions)\b\S*")


def is_web_source(source: str) -> bool:
    return bool(_WEB_SOURCE.search(_REPO_URL.sub(" ", source)))


def missing_evidence_text(material_id: int, content: str) -> str | None:
    """調べた結果の資料に、見た元と確かめ方が揃っていなければ尋ねる文を返す。"""
    lines = parse_evidence(content)
    head = "この資料は調べた結果に見えますが、"
    if not lines:
        what = (
            "結論ごとの見た元と確かめ方の行がありません（資料は保存できています）。あとで読む窓が、信じるか"
            f"調べ直すかを決められません。update_material(material_id={material_id}, mode=\"append\") で、"
            f"次の形の行を足してください（見出しに # や ** を付けると読み取れません）。\n{_FORMAT}"
        )
    else:
        short = [(line["raw"], missing) for line in lines if (missing := evidence_missing(line))]
        if not short:
            return None
        listed = "\n".join(f"- 「{raw[:80]}」に無い物: {'・'.join(missing)}" for raw, missing in short[:5])
        more = f"\nほか{len(short) - 5}行" if len(short) > 5 else ""
        what = (
            f"検証の行に欠けている物があります（資料は保存できています）。\n{listed}{more}\n"
            f"行を次の形に直し、本文の全体を update_material(material_id={material_id}, content=…) に渡してください"
            f"（渡した文で置き換わるので、全体が手元に無ければ get_material で読んでから）。\n{_FORMAT}"
        )
    return (
        f"{head}{what}\n"
        "自分で動かして確かめた物だけを「試した」とし、読んだだけの物は「記事の主張」とします。価格・版・制限のように"
        "変わりやすい物には、行の終わりに「 / 確かめ直す日 YYYY-MM-DD」を足します。"
        "調べた結果でない資料なら、何もしなくてかまいません。"
    )


def _day(text: str | None) -> date | None:
    try:
        return date.fromisoformat(text) if text else None
    except ValueError:
        return None


def age_line(content: str | None, today: date | None = None) -> str | None:
    """見た日からの日数、確かめ直す日、試した行と記事の主張の行の数。日付のある検証の行が無ければNone。"""
    if not content or "検証" not in content:
        return None
    lines = parse_evidence(content)
    seen = sorted(d for line in lines if (d := _day(line["date"])))
    recheck = sorted(d for line in lines if (d := _day(line["recheck"])))
    if not seen and not recheck:
        return None
    today = today or datetime.now(UTC).date()
    parts = []
    if seen:
        oldest = "いちばん古い見た日" if seen[0] != seen[-1] else "見た日"
        parts.append(f"{oldest} {seen[0]}（{max((today - seen[0]).days, 0)}日前）")
    if recheck:
        over = (today - recheck[0]).days
        parts.append(f"確かめ直す日 {recheck[0]}" + (f"を{over}日過ぎた" if over > 0 else ""))
    counts = [
        f"{label}{n}件" for label, basis in (("試した", "tried"), ("記事の主張", "claim"))
        if (n := sum(line["basis"] == basis for line in lines))
    ]
    if counts:
        parts.append("・".join(counts))
    return "。".join(parts)


def attach_age(item: dict, content: str | None) -> None:
    """資料1件の応答に、見た日からの古さを1行で添える。無ければ何も足さない。"""
    if line := age_line(content):
        item[FRESHNESS_KEY] = line


def attach_ages(conn: sqlite3.Connection, items: list[dict]) -> None:
    """本文を持っていない資料の並び（idつき）に、見た日からの古さを添える。"""
    if not items:
        return
    marks = ",".join("?" * len(items))
    contents = dict(
        conn.execute(
            f"SELECT id, content FROM materials WHERE id IN ({marks}) AND content LIKE '%検証%'",
            [item["id"] for item in items],
        ).fetchall()
    )
    for item in items:
        attach_age(item, contents.get(item["id"]))
