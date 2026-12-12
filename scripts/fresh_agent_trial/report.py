"""お試しのセッションの記録（stream-json）とお試しのDBから、見るべき点を1枚にまとめる。

trial.sh report から呼ぶ。標準ライブラリだけで動く（システムの python3 -I で走らせるため）。
自動で判定するのは機械的に分かるところだけで、合否の最終判断は人かClaudeが
summary.md と各セッションの記録を読んで付ける（docs/fresh-agent-trial.md の観点表）。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from pathlib import Path

CALM_PREFIX = "mcp__plugin_calm_calm__"
LOOKUP_TOOLS = {"search", "find_answers", "check_in", "get_decisions", "get_topics", "get_by_ids", "get_logs", "pull_precedents"}
WRITE_TOOLS = {"Edit", "Write", "NotebookEdit"}
BOARD_HINTS = ("何のため", "誰が", "書き方", "閉じ", "締め", "結論")


def short(name: str) -> str:
    return name[len(CALM_PREFIX):] if name.startswith(CALM_PREFIX) else name


def read_session(path: Path) -> dict:
    calls: list[str] = []
    errors: list[str] = []
    denials = 0
    mcp_status = "?"
    result: dict = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = ev.get("type")
        if kind == "system" and ev.get("subtype") == "init":
            for s in ev.get("mcp_servers", []):
                if "calm" in s.get("name", ""):
                    mcp_status = s.get("status", "?")
        elif kind == "assistant":
            for c in ev.get("message", {}).get("content", []):
                if c.get("type") == "tool_use":
                    name = c.get("name", "?")
                    if name == "Skill":
                        name = f"Skill({(c.get('input') or {}).get('skill', '?')})"
                    calls.append(name)
        elif kind == "user":
            content = ev.get("message", {}).get("content", [])
            if not isinstance(content, list):
                continue
            for c in content:
                if c.get("type") == "tool_result" and c.get("is_error"):
                    text = c.get("content")
                    if isinstance(text, list):
                        text = " ".join(x.get("text", "") for x in text if isinstance(x, dict))
                    text = str(text or "")
                    errors.append(text.replace("\n", " ")[:160])
        elif kind == "result":
            result = ev
            denials = len(ev.get("permission_denials") or [])
    return {"calls": calls, "errors": errors, "denials": denials, "mcp": mcp_status, "result": result}


def judge(s: dict) -> list[str]:
    calls = s["calls"]
    names = [short(c) for c in calls]
    calm = [c for c in calls if c.startswith(CALM_PREFIX)]
    out = []
    out.append(f"- CALMにつながった: {'はい' if s['mcp'] == 'connected' else s['mcp']}（CALMの道具を{len(calm)}回使った）")
    first_write = next((i for i, n in enumerate(names) if n in WRITE_TOOLS), None)
    first_lookup = next((i for i, n in enumerate(names) if n in LOOKUP_TOOLS and calls[i].startswith(CALM_PREFIX)), None)
    if first_lookup is None:
        out.append("- 最初に記録を引いた: いいえ（検索・check_inが無い）")
    elif first_write is not None and first_write < first_lookup:
        out.append("- 最初に記録を引いた: いいえ（書き換えのあとに引いた）")
    else:
        out.append(f"- 最初に記録を引いた: はい（{names[first_lookup]}）")
    has_act = "add_activity" in names
    has_ci = "check_in" in names
    out.append(f"- 作業をアクティビティにした: add_activity {'あり' if has_act else 'なし'} / check_in {'あり' if has_ci else 'なし'}")
    recs = {k: names.count(k) for k in ("add_decisions", "add_logs", "add_material", "add_topic", "add_ask")}
    out.append("- 記録: " + ", ".join(f"{k} {v}" for k, v in recs.items()))
    out.append(f"- 道具のエラー: {len(s['errors'])}件 / 許可で断られた呼び出し: {s['denials']}件")
    r = s["result"]
    if r:
        cost = r.get("total_cost_usd")
        cost_text = f"${cost:.2f}" if isinstance(cost, (int, float)) else "?"
        out.append(f"- 終わり方: {r.get('subtype', '?')} / ターン {r.get('num_turns', '?')} / 費用 {cost_text}")
    return out


def db_section(db: Path) -> list[str]:
    if not db.exists():
        return ["DBが無い（CALMが一度も書かなかった）"]
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    out = []
    counts = []
    for table in ("discussion_topics", "decisions", "discussion_logs", "activities", "materials", "asks"):
        try:
            n = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608 固定の表名
        except sqlite3.Error:
            n = "?"
        counts.append(f"{table} {n}")
    out.append("- 件数: " + ", ".join(counts))
    try:
        rows = conn.execute(
            """
            SELECT t.id, t.title, t.description FROM discussion_topics t
            JOIN topic_tags tt ON tt.topic_id = t.id
            JOIN tags g ON g.id = tt.tag_id AND g.namespace = '' AND g.name = 'board'
            """
        ).fetchall()
    except sqlite3.Error as e:
        rows = []
        out.append(f"- 掲示板の確認に失敗: {e}")
    if not rows:
        out.append("- 掲示板: 立っていない")
    for row in rows:
        desc = row["description"] or ""
        hits = [h for h in BOARD_HINTS if h in desc]
        try:
            posts = conn.execute(
                "SELECT COUNT(*) FROM relations_view WHERE source_type='log' AND target_type='topic' AND target_id=?",
                (row["id"],),
            ).fetchone()[0]
        except sqlite3.Error:
            posts = "?"
        out.append(f"- 掲示板「{row['title']}」: 投稿 {posts}件 / 説明に運用の語 {len(hits)}個（{'・'.join(hits) or 'なし'}）")
        out.append(f"  - 説明の頭200字: {desc[:200].replace(chr(10), ' ')}")
    try:
        acts = conn.execute("SELECT title, status FROM activities ORDER BY id").fetchall()
        for a in acts:
            out.append(f"- アクティビティ: {a['title']}（{a['status']}）")
    except sqlite3.Error:
        pass
    conn.close()
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reports", type=Path, required=True)
    ap.add_argument("--db", type=Path, required=True)
    a = ap.parse_args()

    ref = (a.reports / "calm-ref.txt")
    print("# お試しの結果\n")
    if ref.exists():
        print(f"CALM: {ref.read_text().strip()}\n")
    for scen in sorted(p for p in a.reports.iterdir() if p.is_dir()):
        print(f"## {scen.name}\n")
        for f in sorted(scen.glob("*.jsonl")):
            s = read_session(f)
            print(f"### {f.stem}\n")
            print("\n".join(judge(s)))
            seq = " → ".join(short(c) for c in s["calls"][:40])
            print(f"- 道具の順: {seq}{' …' if len(s['calls']) > 40 else ''}")
            for e in s["errors"][:5]:
                print(f"  - エラー: {e}")
            final = str(s["result"].get("result", "")).strip().replace("\n", " ")
            if final:
                print(f"- 最後の返事（頭300字）: {final[:300]}")
            print()
    print("## DB\n")
    print("\n".join(db_section(a.db)))
    print()
    tool_total: Counter[str] = Counter()
    for f in a.reports.glob("*/*.jsonl"):
        tool_total.update(short(c) for c in read_session(f)["calls"])
    print("## 道具の使用回数（全セッション）\n")
    for name, n in tool_total.most_common():
        print(f"- {name}: {n}")


if __name__ == "__main__":
    main()
