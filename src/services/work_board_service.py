"""止まり方の一覧: 開いているアクティビティごとに「どこで、誰の手で止まっているか」を決めて返す。

人が端末で作業の止まり場所を見るための読み取り専用サービス（HTTP の
/api/activities/board と /api/board、クライアントは src/cli）。同じ判定をLLM向けに縮めたものを
MCPツール get_work_board でも返す（リモートのコネクタからも読めるように）。DBには書かない。

アクティビティ同士の関係は3種類だけを使う（作業グラフの決定と同じ）:
- 親子: 親のgoalの条件がアクティビティに束縛されていれば、その束縛先が子（orchの親子）
- 依存: activity_dependencies（dependent が dependency の完了を待つ）
- ゴール所属: goal_activities（アクティビティ自身の終了条件）

各アクティビティの止まり方（stop.kind）は、上から順に最初に当たったもの1つにする。

| kind | 意味 | 担い手 |
| --- | --- | --- |
| ask | 止めているopen askがあり、Claudeの条件は残っていない | human |
| human | 自分のgoalに人の条件（actor=human）が開いていて、Claudeの条件は残っていない | human |
| live | heartbeatが生きている（セッションが今触っている） | claude |
| dep | 依存先に未完了がある | 根っこの担い手 |
| external | 自分のgoalに外部の条件が開いている | external |
| close | goalは判定済み（閉じている）なのにアクティビティが開いたまま | claude |
| judge | goalの条件が全部済み・不要で判定だけ残っている、記録に結んだ条件を済みと記すだけ、または閉じた子の条件の判定が残っている | claude |
| children | 子（束縛先のアクティビティ）が開いている | 根っこの担い手 |
| working | in_progressで、最後に触られてからSTALLED_AFTER_HOURS以内 | claude |
| stalled | in_progressのまま、それより長く触られていない | claude |
| unstarted | pendingの子で、開いた親のClaudeの条件に結ばれてUNSTARTED_AFTER_HOURS以上、その後check-inも記録も無い | claude |
| idle | pendingで、まだ誰も着手していない | 親がorchかClaudeの条件が残っていればclaude、親の人の条件に結ばれていればhuman、それ以外はnone |
| halted | 止まっている理由を書いた後に、その窓の心拍が途絶えた | external |
| resting | snoozed / shelved | none |
| done | completed（開いている作業の親・子・依存先として載るだけ） | none |

ask・humanを「作業中」より先に置くのは、Claudeにやることが残っていなければ、セッションが生きていても
人の返事なしには進まないため。Claudeの条件が1つでも開いていれば、人の待ちがあってもClaudeの番として
下の行で決め、人の待ちは stop.human_waits に添える（外部待ちにもしない）。人がやるまで残りも
手を付けられないときは、作業者が理由を人の担い手で書けば人の番になる。残りが外部か未着手の作業を待つ
だけで、Claudeに今できることが無いときも、人の待ちがあれば人の番に戻す（人が答えれば進むため）。

dep・childrenは、依存と親子をたどって行き着いた「根っこ」（それ自身は依存先待ち・子待ちでない、
開いているアクティビティ）を root_causes に返し、担い手は根っこの担い手から決める。Claudeの根っこが
残っていればclaude、無ければhuman、external、noneの順。人の番の子が1件あっても残りが進んでいれば
親は人の番にせず、担い手ごとの根っこの数を root_holders に分けて返す。
「止まっている」の判定はgoal_serviceの判定（open ask・heartbeat途切れ）と
overview_serviceのSTALLED_AFTER_HOURS（12時間）に揃える。
idleの担い手は、開いたorch（`orch`タグか「[統合]」で始まる題）が今も待っている子ならそのorchが振る番なので
claude。親の人の条件に結ばれた子は、人がやる作業なのでhuman。それ以外の、誰も着手していないだけの作業は、
本人が答えることが無いので誰の番でもない（none）。

人の番（holder=human）の作業には、並び順 rank（1から）を付け、上の数件には並べた理由 order_reason を
付ける。並べ方は human_queue が決め、問いのある作業どうしはaskの一覧と同じ順になる（問いが止める作業は、
その問いが止める全部で数える）。急ぎ具合が同じなら、問いのある作業を無い作業より先に出す。
根っこを待つだけの作業は、人が直接手を打てる作業の後に並べる。本人が答える件数 human_waiting も
human_queue が数え、askの一覧・全体の一覧と同じ。

stopには止まり方と並べて次を付ける:
- since: 今の止まり方がいつ始まったかの目安（_classify の注釈）。分からなければNone
- reason_source: 理由の出どころ。記録から導いたなら "derived"、書かれた理由を使ったなら
  書いた主体（"worker"＝作業者・"patrol"＝見回り）
- can_claude_act: Claudeが手を出せるか。書かれた理由を使ったときだけ、その担い手が
  claudeかどうか（true/false）。導いたときはNone（推測しない）

書かれた理由（activitiesのstop_reason・stop_holder・stop_reason_source・stop_reason_at）は、
導いた止まり方がただ触られていないだけのもの（WRITABLE_KINDS: stalled・idle・unstarted・
resting）のときだけ、理由と担い手を置き換える。ask・human・externalなど記録から理由が
言えるものは導いた方が勝つ。書いた後にアクティビティが触られていれば古い理由として使わない
（作業者の理由は、書いた同じターンの終わりにStop hookが打つheartbeatを数えないよう、書いてから
HEARTBEAT_TIMEOUT_MINUTES以内の触りは書いた時と同じとみなす。見回りの理由は一度でも触られれば
古く、今の止まり方が書いた後に始まったときも使わない）。担い手の置き換えは
根っこをたどる前に行うので、この作業を根っこに持つ親の担い手にも効く。
理由を書いた後にその作業を開いていた窓の心拍が途絶えていれば、書いた理由は使わず halted にする
（古い理由は stop.stale_reason に残し、人の番と書いてあったなら reason にもそう出す）。
確かめ方のある理由は、見た結果を書くまで使うので変えない。普通に閉じた窓・心拍の無い窓
（リモート接続など）でも変えない。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import UTC, datetime

from src.config import HEARTBEAT_TIMEOUT_MINUTES
from src.db import get_connection
from src.services import human_queue
from src.services.ask_constants import strip_auto_head
from src.services.ask_handover_service import live_session_rows
from src.services.condition_resolution import UNCONFIRMED_WHERE
from src.services.overview_service import STALLED_AFTER_HOURS
from src.services.tag_service import get_entity_tags_batch

OPEN_STATUSES = ("pending", "in_progress")
_RECORD_BOUND_TYPES = ("decision", "log", "material")
RESTING_STATUSES = ("snoozed", "shelved")

# 止まり方。並びは判定の優先順（上が先）と同じではなく、画面に出す順。
KIND_LABELS = {
    "ask": "人の回答待ち",
    "human": "人の作業待ち",
    "dep": "依存先待ち",
    "external": "外部待ち",
    "halted": "窓が止まった",
    "close": "閉じ忘れ",
    "judge": "判定待ち",
    "children": "子待ち",
    "stalled": "止まってる",
    "unstarted": "振ったが未着手",
    "live": "作業中",
    "working": "進行中",
    "idle": "未着手",
    "resting": "寝かせ",
    "done": "完了",
}
# 「止まっている」とみなす種類（ボードの「止まってる所」に出すもの）
STUCK_KINDS = frozenset(
    {
        "ask", "human", "dep", "external", "halted", "close", "judge", "children", "stalled", "unstarted",
    }
)
# 子が親の条件に結ばれてから、check-inも記録も無いまま何時間たったら「振ったが未着手」とするか
UNSTARTED_AFTER_HOURS = 6
# 理由の出どころ（導いたもの。書かれた理由を使ったときは書いた主体 worker・patrol になる）
REASON_SOURCE_DERIVED = "derived"
REASON_SOURCE_PATROL = "patrol"
# 書かれた理由で置き換えてよい止まり方（ただ触られていないだけで、記録から理由が言えないもの）
WRITABLE_KINDS = frozenset({"stalled", "idle", "unstarted", "resting"})
# 推測で閉じた窓（心拍が途絶えた）の印。普通に閉じた・世代交代した窓は止まったとは言わない
_LOST_SESSION_REASONS = ("ttl", "stale_on_startup")
# 根っこをたどる種類
_CHAINED_KINDS = frozenset({"dep", "children"})
_MAX_ROOT_CAUSES = 5
_DESCRIPTION_LIMIT = 1500
_PROGRESS_LOG_LIMIT = 12
_PROGRESS_EXCERPT = 400
_SCAN_LIMIT = 20000
_PR_URL_RE = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
# ブランチ名は「ブランチ」「branch」「origin/」「checkout -b」などの後ろか、
# よくある接頭辞（feature/ fix/ …）で始まるバッククォートの中だけを拾う（ファイルのパスを拾わないため）
_BRANCH_AFTER_WORD_RE = re.compile(
    r"(?:ブランチ|branch|checkout(?:\s+-b)?|switch(?:\s+-c)?|push(?:\s+-u)?\s+origin)\s*[:：は]?\s*`?"
    r"([A-Za-z0-9][\w.-]*/[\w./-]*[\w-])`?",
    re.IGNORECASE,
)
_BRANCH_BACKTICK_RE = re.compile(r"`((?:feature|feat|fix|hotfix|chore|refactor|docs|test|ci|perf|release)/[\w./-]*[\w-])`")
_FILE_SUFFIX_RE = re.compile(r"\.(?:md|py|ts|tsx|js|json|ya?ml|toml|sql|sh|txt|html|css)$", re.IGNORECASE)


def _parse_time(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return None


def _domains(tags: list[str]) -> list[str]:
    return [t.split(":", 1)[1] for t in tags if t.startswith("domain:")]


def _load_activities(conn: sqlite3.Connection, include_resting: bool) -> dict[int, dict]:
    """開いている（と、望めば寝かせている）アクティビティに、親・子・依存先として
    つながるものを足した集合を読む。つながりで足すのは1段だけ（完了した子の孫は要らない）。"""
    statuses = OPEN_STATUSES + (RESTING_STATUSES if include_resting else ())
    placeholders = ",".join("?" * len(statuses))
    base_ids = {
        r["id"]
        for r in conn.execute(f"SELECT id FROM activities WHERE status IN ({placeholders})", statuses)
    }
    linked: set[int] = set()
    if base_ids:
        id_list = ",".join(str(i) for i in base_ids)
        for r in conn.execute(
            f"""
            SELECT dependency_id AS other FROM activity_dependencies WHERE dependent_id IN ({id_list})
            UNION SELECT dependent_id FROM activity_dependencies WHERE dependency_id IN ({id_list})
            UNION
            SELECT gc.bound_id FROM goal_activities ga
            JOIN goal_conditions gc ON gc.goal_id = ga.goal_id AND gc.bound_type = 'activity'
            WHERE ga.activity_id IN ({id_list})
            UNION
            SELECT ga.activity_id FROM goal_conditions gc
            JOIN goal_activities ga ON ga.goal_id = gc.goal_id
            WHERE gc.bound_type = 'activity' AND gc.bound_id IN ({id_list})
            """
        ):
            linked.add(r["other"])
    all_ids = base_ids | linked
    if not all_ids:
        return {}
    id_list = ",".join(str(i) for i in all_ids)
    rows = conn.execute(
        f"""
        SELECT id, title, description, status, created_at, updated_at, last_heartbeat_at,
               closed_at, closed_by, closed_reason,
               stop_reason, stop_holder, stop_reason_source, stop_reason_at, stop_check_target,
               MAX(updated_at, COALESCE(last_heartbeat_at, '')) AS last_touch_at
        FROM activities WHERE id IN ({id_list})
        """
    ).fetchall()
    return {r["id"]: dict(r) for r in rows}


def _load_goals(conn: sqlite3.Connection, ids: list[int]) -> tuple[dict[int, dict], dict[int, list[int]]]:
    """アクティビティid → そのgoal（条件つき）と、親id → 子id（束縛順）を返す。"""
    if not ids:
        return {}, {}
    id_list = ",".join(str(i) for i in ids)
    goal_rows = conn.execute(
        f"""
        SELECT ga.activity_id, g.id AS goal_id, g.handle, g.statement, g.closed, g.verdict, g.judge_note
        FROM goal_activities ga JOIN goals g ON g.id = ga.goal_id
        WHERE ga.activity_id IN ({id_list})
        """
    ).fetchall()
    goals: dict[int, dict] = {}
    # 1つのgoalを複数のアクティビティが共有できる（set_goalのgoal_id指定）ので、持ち主は複数
    by_goal: dict[int, list[int]] = {}
    for r in goal_rows:
        goals[r["activity_id"]] = {
            "goal_id": r["goal_id"],
            "handle": r["handle"],
            "statement": r["statement"],
            "closed": bool(r["closed"]),
            "verdict": r["verdict"],
            "judge_note": r["judge_note"],
            "conditions": [],
        }
        by_goal.setdefault(r["goal_id"], []).append(r["activity_id"])
    children: dict[int, list[int]] = {}
    if not by_goal:
        return goals, children
    goal_list = ",".join(str(g) for g in by_goal)
    cond_rows = conn.execute(
        f"""
        SELECT gc.id, gc.goal_id, gc.statement, gc.actor, gc.state, gc.note, gc.bound_type, gc.bound_id,
               gc.created_at, gc.updated_at, gc.check_target,
               CASE gc.bound_type
                   WHEN 'activity' THEN (SELECT title FROM activities WHERE id = gc.bound_id)
                   WHEN 'ask' THEN (SELECT question FROM asks WHERE id = gc.bound_id)
               END AS bound_title,
               CASE gc.bound_type
                   WHEN 'activity' THEN (SELECT status FROM activities WHERE id = gc.bound_id)
                   WHEN 'ask' THEN (SELECT status FROM asks WHERE id = gc.bound_id)
               END AS bound_status,
               {UNCONFIRMED_WHERE} AS unconfirmed
        FROM goal_conditions gc
        WHERE gc.goal_id IN ({goal_list})
        ORDER BY gc.id
        """
    ).fetchall()
    for r in cond_rows:
        cond = {
            "id": r["id"],
            "statement": r["statement"],
            "actor": r["actor"],
            "state": r["state"],
            "note": r["note"],
            "bound_type": r["bound_type"],
            "bound_id": r["bound_id"],
            "bound_title": r["bound_title"],
            "bound_status": r["bound_status"],
            "unconfirmed": bool(r["unconfirmed"]),
            "has_check": r["check_target"] is not None,
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        for owner in by_goal[r["goal_id"]]:
            goals[owner]["conditions"].append(dict(cond))
            child = r["bound_id"]
            if r["bound_type"] == "activity" and child is not None and child != owner:
                # 同じ子を束縛する条件が2つあっても、子としては1回だけ数える
                owned = children.setdefault(owner, [])
                if child not in owned:
                    owned.append(child)
    return goals, children


def _load_dependencies(conn: sqlite3.Connection, ids: list[int]) -> list[tuple[int, int, str | None]]:
    """(dependent, dependency, 依存を張った時刻) の並び。"""
    if not ids:
        return []
    id_list = ",".join(str(i) for i in ids)
    return [
        (r["dependent_id"], r["dependency_id"], r["created_at"])
        for r in conn.execute(
            f"""
            SELECT dependent_id, dependency_id, created_at FROM activity_dependencies
            WHERE dependent_id IN ({id_list}) AND dependency_id IN ({id_list})
            ORDER BY dependent_id, dependency_id
            """
        )
    ]


def _load_open_asks(
    conn: sqlite3.Connection, ids: list[int], ranked_asks: dict[int, human_queue.RankedAsk]
) -> dict[int, list[dict]]:
    """作業ごとの、それを止める開いた問い。人に見せる順に並べる。"""
    if not ids:
        return {}
    id_list = ",".join(str(i) for i in ids)
    result: dict[int, list[dict]] = {}
    for r in conn.execute(
        f"""
        SELECT ab.activity_id, k.id, k.question, k.first_seen_at, k.risks, k.due_on, k.occurrence_count
        FROM ask_blocks ab JOIN asks k ON k.id = ab.ask_id
        WHERE ab.activity_id IN ({id_list}) AND k.status = 'open'
        ORDER BY k.id
        """
    ):
        if r["id"] not in ranked_asks:
            continue  # 並べた後に積まれた問い。次に読むときに出る
        result.setdefault(r["activity_id"], []).append(
            {
                "id": r["id"],
                "question": r["question"],
                "first_seen_at": r["first_seen_at"],
                "irreversible": human_queue.is_irreversible(r["risks"]),
                "due_on": r["due_on"],
                "occurrence_count": r["occurrence_count"],
            }
        )
    for rows in result.values():
        rows.sort(key=lambda k: ranked_asks[k["id"]].position)
    return result


def _open_conditions(goal: dict | None, actor: str) -> list[dict]:
    """自分のgoalで、指定の担い手が持っている開いた条件。

    人の条件が回答済みで振り分け前のaskに束縛されていれば、人の手はもう離れている（回答を
    反映するのはClaude）ので数えない。振り分けまで済んだaskに結んだまま開いている条件は、
    開き直された待ちなので数える（全体の一覧・本人が答える件数と同じ線）。記録（decision/log/material）に束縛された条件も、
    記録が書かれた時点で済みと記すのはClaudeの番（goal_serviceの規則10）なので数えない。
    activityに束縛された条件は子として別に扱う。
    """
    if goal is None or goal["closed"]:
        return []
    out = []
    for c in goal["conditions"]:
        if c["state"] != "open" or c["actor"] != actor:
            continue
        if c["bound_type"] == "activity":
            continue
        if c["bound_type"] == "ask" and c["bound_status"] == "answered":
            continue
        if c["bound_type"] in _RECORD_BOUND_TYPES:
            continue
        out.append(c)
    return out


def _cond_time(cond: dict) -> str | None:
    """条件が今の形になった時刻の目安。updated_atは条件を書き換えるたびに進む（状態・担い手・
    束縛だけでなく、状態を変えずにnoteだけ書き換えても進む。checked_atだけの書き込みでは
    進まない）ので、その後の時刻に寄ることがある。無ければ作った時刻。"""
    return cond.get("updated_at") or cond.get("created_at")


def _claude_left(goal: dict | None) -> list[dict]:
    """自分のgoalで、Claudeがまだやることのある開いた条件（子・記録に結んだものも含む）。

    人の答えを待つaskに結んだ条件は、答えが出るまでClaudeには進められないので数えない。
    """
    if goal is None or goal["closed"]:
        return []
    return [
        c for c in goal["conditions"]
        if c["state"] == "open" and c["actor"] == "claude"
        and not (c["bound_type"] == "ask" and c["bound_status"] == "open")
    ]


def _human_waits(goal: dict | None, asks: list[dict]) -> list[dict]:
    """この作業に掛かっている人の待ち。askと、askに出していない人の条件（askに結んだ条件は重ねない）。"""
    asked = {k["id"] for k in asks}
    waits = [{"type": "ask", "id": k["id"], "text": strip_auto_head(k["question"]), "since": k["first_seen_at"]} for k in asks]
    for c in _open_conditions(goal, "human"):
        if c["bound_type"] == "ask" and c["bound_id"] in asked:
            continue
        by_ask = c["bound_type"] == "ask" and c["bound_status"] == "open"
        text = (c["bound_title"] if by_ask else None) or c["statement"]
        waits.append({"type": "condition", "id": c["id"], "text": strip_auto_head(text), "since": _cond_time(c)})
    return waits


def _human_stop(waits: list[dict]) -> dict:
    """人の待ち（_human_waits。1件以上）から作る、人の番の止まり方。"""
    asks = [w for w in waits if w["type"] == "ask"]
    if asks:
        oldest = min((w["since"] for w in asks if w["since"]), default=None)
        return {"kind": "ask", "holder": "human", "reason": asks[0]["text"], "since": oldest}
    return {"kind": "human", "holder": "human", "reason": waits[0]["text"], "since": waits[0]["since"]}


def _touch_time(a: dict) -> str | None:
    return a.get("last_touch_at") or a.get("created_at")


def _is_orch(a: dict, tags: list[str]) -> bool:
    """orchのまとめ役か。oneoff_autoclose_serviceと同じく `orch` タグか「[統合]」で始まる題で見分ける。"""
    return "orch" in tags or (a.get("title") or "").startswith("[統合]")


def _classify(
    a: dict,
    *,
    goal: dict | None,
    asks: list[dict],
    open_deps: list[int],
    open_children: list[int],
    now: datetime,
    under_orch: bool = False,
    for_human: bool = False,
    bound_at: str | None = None,
    last_log_at: str | None = None,
) -> dict:
    """自分自身の情報だけで止まり方を決める（dep・childrenの担い手は後で根っこから決める）。

    sinceは「今の止まり方がいつ始まったか」の目安で、止まり方の履歴を持たないため近似する。
    ask=止めているopen askのうち最も古いものが出た時刻、human・external=理由に出した条件の
    updated_at（無ければcreated_at）、stalled・idle・resting=最後に触られた時刻（無ければ作った時刻）、
    unstarted=親の条件に結ばれた時刻。上位の止まり方（ask等）が解けてこの止まり方に落ちた場合でも、
    その時刻までは遡れないので、実際より早い時刻を返すことがある。dep・childrenは根っこを
    たどった後で build_board_with_conn が埋める。それ以外（live・working・close・judge・done）はNone。

    under_orch: 開いたorchが今も待っている子か（idleの担い手を決める）。
    for_human: 開いた親の人の条件に結ばれた子か（同じく）。
    bound_at: 開いた親の判定前のgoalの、開いたClaudeの条件に結ばれた時刻のうち最も古いもの（無ければNone）。
    last_log_at: いちばん新しいログの時刻。
    """
    status = a["status"]
    if status == "completed":
        return {"kind": "done", "holder": "none", "reason": a.get("closed_reason") or "", "since": None}
    if status in RESTING_STATUSES:
        reason = "寝かせ中" if status == "snoozed" else "棚上げ中"
        return {"kind": "resting", "holder": "none", "reason": reason, "since": _touch_time(a)}
    waits = _human_waits(goal, asks)
    left = _claude_left(goal)
    if waits and not left:
        return _human_stop(waits)
    heartbeat = _parse_time(a.get("last_heartbeat_at"))
    if heartbeat is not None and (now - heartbeat).total_seconds() <= HEARTBEAT_TIMEOUT_MINUTES * 60:
        return {"kind": "live", "holder": "claude", "reason": "セッションが触っている", "since": None}
    if open_deps:
        return {"kind": "dep", "holder": "claude", "reason": "", "since": None}
    external = _open_conditions(goal, "external")
    if external and not waits:
        cond = external[0]
        return {"kind": "external", "holder": "external", "reason": cond["statement"], "since": _cond_time(cond)}
    if goal is not None and goal["closed"] and goal["verdict"] is not None:
        verdict = "達成" if goal["verdict"] == "achieved" else "失敗"
        return {"kind": "close", "holder": "claude", "reason": f"goalは{verdict}と判定済み", "since": None}
    if goal is not None and not goal["closed"]:
        recorded = [c for c in goal["conditions"] if c["state"] == "open" and c["bound_type"] in _RECORD_BOUND_TYPES]
        if recorded:
            reason = f"条件『{recorded[0]['statement']}』は記録に結んである。済みと記す番"
            return {"kind": "judge", "holder": "claude", "reason": reason, "since": None}
        unconfirmed = [c for c in goal["conditions"] if c["unconfirmed"]]
        if unconfirmed and all(c["state"] != "open" for c in goal["conditions"]):
            todo = "済みと言われただけ。見て確かめる番" if unconfirmed[0]["has_check"] else "人の答え未確認。答えの記録に結ぶ番"
            reason = f"条件『{unconfirmed[0]['statement']}』は{todo}"
            return {"kind": "judge", "holder": "claude", "reason": reason, "since": None}
    if goal is not None and goal["conditions"] and all(c["state"] != "open" for c in goal["conditions"]):
        return {"kind": "judge", "holder": "claude", "reason": "条件は全部済み。判定して閉じるだけ", "since": None}
    if open_children:
        return {"kind": "children", "holder": "claude", "reason": "", "since": None}
    if goal is not None and not goal["closed"]:
        # 子の作業は閉じたのに、その条件がまだ開いている（子のgoalの判定待ち）。
        # goal_serviceの「束縛先は閉じたが未判定」と同じで、Claudeが子を判定する番
        unjudged = [
            c for c in goal["conditions"]
            if c["state"] == "open" and c["bound_type"] == "activity" and c["bound_status"] == "completed"
        ]
        if unjudged:
            reason = f"子『{unjudged[0]['bound_title']}』は閉じたが、条件の判定がまだ"
            return {"kind": "judge", "holder": "claude", "reason": reason, "since": None}
    remaining = f"Claudeの残り: {left[0]['statement']}" if waits and left else ""
    if status == "in_progress":
        touched = _parse_time(a.get("last_touch_at"))
        if touched is not None and (now - touched).total_seconds() > STALLED_AFTER_HOURS * 3600:
            return {"kind": "stalled", "holder": "claude", "reason": remaining or "in_progressのまま触られていない", "since": _touch_time(a)}
        return {"kind": "working", "holder": "claude", "reason": remaining, "since": None}
    if _is_unstarted(a, bound_at=bound_at, last_log_at=last_log_at, now=now):
        return {
            "kind": "unstarted",
            "holder": "claude",
            "reason": f"親の条件に結ばれて{UNSTARTED_AFTER_HOURS}時間以上、check-inも記録も無い",
            "since": bound_at,
        }
    return {
        "kind": "idle",
        "holder": "human" if for_human else "claude" if under_orch or remaining else "none",
        "reason": remaining or ("人がやる作業" if for_human else "まだ誰も着手していない"),
        "since": _touch_time(a),
    }


def _is_unstarted(a: dict, *, bound_at: str | None, last_log_at: str | None, now: datetime) -> bool:
    """振ったが未着手か: pendingの子で、親の条件に結ばれてUNSTARTED_AFTER_HOURS以上たち、
    その後にheartbeat（check-inしたセッションが残す）もログも無い。check_inはpendingを
    in_progressに変えるので、pendingのままならcheck-inもされていない。"""
    if a["status"] != "pending":
        return False
    bound = _parse_time(bound_at)
    if bound is None or (now - bound).total_seconds() < UNSTARTED_AFTER_HOURS * 3600:
        return False
    for later in (a.get("last_heartbeat_at"), last_log_at):
        touched = _parse_time(later)
        if touched is not None and touched >= bound:
            return False
    return True


# 止まり方が始まるのは since からこの時間後（since はその起点の時刻）
_ONSET_AFTER_HOURS = {"stalled": STALLED_AFTER_HOURS, "unstarted": UNSTARTED_AFTER_HOURS}


def _written_stop(a: dict, stop: dict) -> dict | None:
    """書かれた止まっている理由。無い・欠けている・書いた後に触られて古いならNone。

    作業者の理由は、書いた同じターンの終わりのheartbeatを数えないよう、書いてから
    HEARTBEAT_TIMEOUT_MINUTES以内の触りは数えない。見回りの理由は外から書いたものなので、
    書いた後に一度でも触られれば古い。また、今の止まり方が書いた後に始まった（未着手が
    振ったが未着手になった等）ときも、別の止まり方について書いたものとして使わない。

    確かめ方のある理由は、対象を見た結果を書くまで消えないので、触られても古くならない。古い扱いに
    すると、見回りが毎回その作業を拾い直し、書けずに断られ続ける。
    """
    if not a.get("stop_reason") or not a.get("stop_holder") or not a.get("stop_reason_source"):
        return None
    current = {"reason": a["stop_reason"], "holder": a["stop_holder"], "source": a["stop_reason_source"]}
    if a.get("stop_check_target"):
        return current
    written = _parse_time(a.get("stop_reason_at"))
    if written is None:
        return None
    patrol = a["stop_reason_source"] == REASON_SOURCE_PATROL
    grace = 0 if patrol else HEARTBEAT_TIMEOUT_MINUTES * 60
    touched = _parse_time(a.get("last_touch_at"))
    if touched is not None and (touched - written).total_seconds() > grace:
        return None
    if patrol:
        start = _parse_time(stop.get("since"))
        if start is not None:
            onset = start.timestamp() + _ONSET_AFTER_HOURS.get(stop["kind"], 0) * 3600
            if onset > written.timestamp():
                return None
    return current


def _load_lost_windows(conn: sqlite3.Connection, ids: list[int]) -> dict[int, str]:
    """その作業を最後に開いていた窓の心拍が途絶えている作業と、最後の心拍の時刻。

    同じ作業を開いた生きている窓があるもの、最後の窓が普通に閉じたもの、心拍の無いつなぎ方は入れない。
    """
    if not ids:
        return {}
    alive = live_session_rows(conn)
    alive_sessions = {r[0] for r in alive}
    alive_activities = {r[1] for r in alive}
    lost: dict[int, str] = {}
    seen: set[int] = set()
    for r in conn.execute(
        f"""
        SELECT session_id, last_checkin_activity_id AS activity_id, last_heartbeat_at, ended_reason
        FROM sessions
        WHERE last_checkin_activity_id IN ({",".join("?" * len(ids))}) AND last_heartbeat_at IS NOT NULL
        ORDER BY last_heartbeat_at DESC
        """,
        ids,
    ):
        i = r["activity_id"]
        if i in seen or i in alive_activities:
            continue
        seen.add(i)
        gone = r["ended_reason"] in _LOST_SESSION_REASONS or (
            r["ended_reason"] is None and r["session_id"] not in alive_sessions
        )
        if gone:
            lost[i] = r["last_heartbeat_at"]
    return lost


def _halted_stop(a: dict, written: dict, last_beat: str | None) -> dict | None:
    """理由を書いた後に窓の心拍が途絶えていれば、書いた理由の代わりに使う止まり方。"""
    beat, at = _parse_time(last_beat), _parse_time(a.get("stop_reason_at"))
    # 心拍は1分おきなので、書いた直後に途絶えた窓の最後の心拍は、書いた時刻より少し前のことがある
    if beat is None or at is None or (at - beat).total_seconds() > 120:
        return None
    reason = "理由を書いた後に窓の心拍が途絶えた"
    if written["holder"] == "human":
        # 人の手が要ると書いてあったことは、窓が止まっても落とさない。一覧の行は後ろが切れるので先に書く
        reason = f"止まる前は人の番: {written['reason']}（{reason}）"
    return {
        "kind": "halted", "holder": "external", "reason": reason,
        "since": last_beat, "stale_reason": written["reason"],
    }


def _root_causes(start: int, edges: dict[int, list[int]], stop: dict[int, dict]) -> list[int]:
    """依存先・子をたどり、それ自身はdep・childrenでない開いたアクティビティを集める。"""
    found: list[int] = []
    seen = {start}
    stack = list(reversed(edges.get(start, [])))
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        kind = stop[node]["kind"]
        if kind in _CHAINED_KINDS:
            stack.extend(reversed(edges.get(node, [])))
        elif kind != "done":
            found.append(node)
    return found


def _holder_from(roots: list[int], stop: dict[int, dict]) -> str:
    holders = {stop[r]["holder"] for r in roots}
    for holder in ("claude", "human", "external"):
        if holder in holders:
            return holder
    return "none"


def _children_summary(kids: list[int], stop: dict[int, dict]) -> dict | None:
    """子の止まり方の内訳。親の行で「子4: 人の回答待ち1・止まってる1・完了2」と出すため。"""
    if not kids:
        return None
    by_kind: dict[str, int] = {}
    for kid in kids:
        kind = stop[kid]["kind"]
        by_kind[kind] = by_kind.get(kind, 0) + 1
    return {"total": len(kids), "open": len(kids) - by_kind.get("done", 0), "by_kind": by_kind}


def _chained_since(
    i: int,
    kind: str,
    blockers: list[int],
    dep_since: dict[tuple[int, int], str | None],
    goal: dict | None,
) -> str | None:
    """dep・childrenのsince。今止めている直接の相手（開いた依存先・開いた子）とつないだ時刻の
    うち最も新しいものにする（depは依存を張った時刻、childrenは子を結んだ条件のupdated_at）。
    それより前から待っていたこともあるので、遅い方に寄せた目安になる。"""
    if kind == "dep":
        times = [dep_since.get((i, d)) for d in blockers]
    else:
        wanted = set(blockers)
        conditions = goal["conditions"] if goal else []
        times = [_cond_time(c) for c in conditions if c["bound_type"] == "activity" and c["bound_id"] in wanted]
    return max((t for t in times if t), default=None)


def build_board_with_conn(conn: sqlite3.Connection, *, include_resting: bool = False, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    acts = _load_activities(conn, include_resting)
    ids = sorted(acts)
    goals, children = _load_goals(conn, ids)
    deps = _load_dependencies(conn, ids)
    blocked_counts = human_queue.BlockedCounts(conn)
    ranked_asks = human_queue.rank_open_asks(conn, blocked_counts, now)
    asks = _load_open_asks(conn, ids, ranked_asks)
    tags = get_entity_tags_batch(conn, "activity_tags", "activity_id", ids)
    last_logs = _load_last_logs(conn, ids)
    log_days = _load_log_days(conn, ids, now)

    depends_on: dict[int, list[int]] = {}
    blocks: dict[int, list[int]] = {}
    dep_since: dict[tuple[int, int], str | None] = {}
    for dependent, dependency, created_at in deps:
        depends_on.setdefault(dependent, []).append(dependency)
        blocks.setdefault(dependency, []).append(dependent)
        dep_since[(dependent, dependency)] = created_at
    parents: dict[int, list[int]] = {}
    for parent, kids in children.items():
        for kid in kids:
            if kid in acts and parent in acts:
                parents.setdefault(kid, []).append(parent)
    children = {p: [k for k in kids if k in acts] for p, kids in children.items() if p in acts}

    def _is_open(i: int) -> bool:
        return acts[i]["status"] != "completed"

    # 今も子を待っている親: 開いた（pending・in_progressの）親の、判定前のgoalの、開いた条件に
    # 結ばれていること。済み・不要にした条件や判定済みのgoal、寝かせた親は、もう子を待っていない。
    # bound_at はそのうちClaudeが満たす条件に結ばれた時刻の最も古いもの（「振ったが未着手」に使う。
    # 人・外部の条件に結ばれた子は、Claudeが振って動かすものではないので数えない）
    waiting_parents: dict[int, set[int]] = {}
    bound_at: dict[int, str] = {}
    human_children: set[int] = set()
    for owner, goal in goals.items():
        if goal["closed"] or acts[owner]["status"] not in OPEN_STATUSES:
            continue
        for c in goal["conditions"]:
            kid = c["bound_id"]
            if c["state"] != "open" or c["bound_type"] != "activity" or kid is None or kid == owner:
                continue
            waiting_parents.setdefault(kid, set()).add(owner)
            if c["actor"] == "human":
                human_children.add(kid)
            when = _cond_time(c)
            if c["actor"] == "claude" and when and (kid not in bound_at or when < bound_at[kid]):
                bound_at[kid] = when

    def _under_orch(i: int) -> bool:
        return any(_is_orch(acts[p], tags.get(p, [])) for p in waiting_parents.get(i, ()))

    lost_windows = _load_lost_windows(conn, [i for i in ids if acts[i]["stop_reason"]])
    stop: dict[int, dict] = {}
    own_waits: dict[int, list[dict]] = {}
    for i in ids:
        a = acts[i]
        stop[i] = _classify(
            a,
            goal=goals.get(i),
            asks=asks.get(i, []),
            open_deps=[d for d in depends_on.get(i, []) if _is_open(d)],
            open_children=[c for c in children.get(i, []) if _is_open(c)],
            now=now,
            under_orch=_under_orch(i),
            for_human=i in human_children,
            bound_at=bound_at.get(i),
            last_log_at=(last_logs.get(i) or {}).get("created_at"),
        )
        stop[i]["reason_source"] = REASON_SOURCE_DERIVED
        # Claudeが手を出せるかは推測しない。書かれた理由があるときだけその担い手から決める
        stop[i]["can_claude_act"] = None
        written = _written_stop(a, stop[i]) if stop[i]["kind"] in WRITABLE_KINDS else None
        halted = None
        if written is not None and stop[i]["kind"] != "resting" and not a.get("stop_check_target"):
            halted = _halted_stop(a, written, lost_windows.get(i))
        if halted is not None:
            stop[i].update(halted)
        elif written is not None:
            stop[i]["reason"] = written["reason"]
            stop[i]["holder"] = written["holder"]
            stop[i]["reason_source"] = written["source"]
            stop[i]["can_claude_act"] = written["holder"] == "claude"
        if a["status"] in OPEN_STATUSES and stop[i]["kind"] not in ("ask", "human"):
            waits = _human_waits(goals.get(i), asks.get(i, []))
            if waits:
                own_waits[i] = waits
                stop[i]["human_waits"] = {"count": len(waits), "first": waits[0]["text"]}

    def _back_to_human(i: int) -> None:
        """Claudeに今できることが無いのに人の待ちが残る作業を、人の番に戻す。"""
        for key in ("human_waits", "stale_reason"):
            stop[i].pop(key, None)
        stop[i].update(_human_stop(own_waits.pop(i)), reason_source=REASON_SOURCE_DERIVED, can_claude_act=None)

    for i in list(own_waits):
        if stop[i]["kind"] not in _CHAINED_KINDS and stop[i]["holder"] in ("external", "none"):
            _back_to_human(i)

    # 根っこ: depは開いた依存先、childrenは開いた子をたどる。
    chain_edges: dict[int, list[int]] = {}
    for i in ids:
        if stop[i]["kind"] == "dep":
            chain_edges[i] = [d for d in depends_on.get(i, []) if _is_open(d)]
        elif stop[i]["kind"] == "children":
            chain_edges[i] = [c for c in children.get(i, []) if _is_open(c)]
    # 根っこがどれも人・外部・未着手なら、自分の人の待ちが先。戻した作業は、それを待つ作業から見ると
    # 新しい根っこになるので、変わらなくなるまで見直す
    changed = True
    while changed:
        changed = False
        for i in list(own_waits):
            if stop[i]["kind"] in _CHAINED_KINDS and _holder_from(_root_causes(i, chain_edges, stop), stop) != "claude":
                _back_to_human(i)
                chain_edges.pop(i, None)
                changed = True
    for i in ids:
        if stop[i]["kind"] not in _CHAINED_KINDS:
            continue
        roots = _root_causes(i, chain_edges, stop)
        stop[i]["since"] = _chained_since(i, stop[i]["kind"], chain_edges[i], dep_since, goals.get(i))
        holder = _holder_from(roots, stop)
        # 担い手を決めた根っこを先頭に出す（残りはたどった順のまま）
        roots.sort(key=lambda n: stop[n]["holder"] != holder)
        root_holders: dict[str, int] = {}
        for n in roots:
            root_holders[stop[n]["holder"]] = root_holders.get(stop[n]["holder"], 0) + 1
        stop[i]["root_causes"] = roots[:_MAX_ROOT_CAUSES]
        stop[i]["root_cause_count"] = len(roots)
        stop[i]["root_holders"] = root_holders
        stop[i]["holder"] = holder
        if roots:
            first = acts[roots[0]]
            label = KIND_LABELS[stop[roots[0]]["kind"]]
            more = f" ほか{len(roots) - 1}件" if len(roots) > 1 else ""
            stop[i]["reason"] = f"#{first['id']} {first['title']}（{label}）{more}"
        else:
            # 輪になった依存など、たどっても開いた根っこに着かない
            stop[i]["reason"] = "依存か親子が輪になっていて根っこが無い"

    _rank_human_turns(acts, stop, asks, goals, ranked_asks, blocked_counts, now)
    running = _load_running_sessions(conn, [i for i in ids if stop[i]["kind"] == "live"])
    behind = _load_sessions(conn, [i for i in ids if acts[i]["status"] != "completed"])
    downstream = {i: _downstream(i, blocks) for i in ids}

    counts: dict[str, int] = {}
    items = []
    for i in ids:
        a = acts[i]
        touched = _parse_time(a["last_touch_at"])
        hours = int((now - touched).total_seconds() // 3600) if touched else None
        description = a["description"] or ""
        tag_list = tags.get(i, [])
        item = {
            "id": i,
            "title": a["title"],
            "status": a["status"],
            "domains": _domains(tag_list),
            "tags": tag_list,
            "created_at": a["created_at"],
            "last_touch_at": a["last_touch_at"],
            "hours_since_touch": hours,
            "closed_at": a["closed_at"],
            "description": description[:_DESCRIPTION_LIMIT],
            "description_truncated": len(description) > _DESCRIPTION_LIMIT,
            "stop": {
                "label": KIND_LABELS[stop[i]["kind"]],
                **stop[i],
            },
            # 止まり方が何であれ、人の番の作業と人の待ちが添えてある作業は「止まってる所」から外さない
            "stuck": stop[i]["kind"] in STUCK_KINDS
            or "human_waits" in stop[i]
            or (stop[i]["holder"] == "human" and a["status"] in OPEN_STATUSES),
            "children_summary": _children_summary(children.get(i, []), stop),
            "parents": parents.get(i, []),
            "children": children.get(i, []),
            "depends_on": depends_on.get(i, []),
            "blocks": blocks.get(i, []),
            "asks": asks.get(i, []),
            "goal": goals.get(i),
            "last_log": last_logs.get(i),
            "log_days": log_days.get(i),
            "is_orch": _is_orch(a, tag_list),
            "unblocks": len([d for d in downstream[i] if _is_open(d)]),
            "session": running.get(i),
            "sessions": behind.get(i, []),
        }
        items.append(item)
        # 親・子・依存先として載っただけの寝かせた作業は、隠すときは数えない
        if a["status"] != "completed" and (include_resting or a["status"] not in RESTING_STATUSES):
            counts[stop[i]["kind"]] = counts.get(stop[i]["kind"], 0) + 1
    return {
        "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "activities": items,
        "counts": counts,
        "human_waiting": human_queue.human_waiting(conn),
        "kind_labels": KIND_LABELS,
    }


def _downstream(start: int, blocks: dict[int, list[int]]) -> list[int]:
    """startの完了を（依存をたどって）待っている作業。start自身は含めない。並びはたどった順。"""
    found: list[int] = []
    seen = {start}
    stack = list(reversed(blocks.get(start, [])))
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        found.append(node)
        stack.extend(reversed(blocks.get(node, [])))
    return found


def _load_running_sessions(conn: sqlite3.Connection, ids: list[int]) -> dict[int, dict]:
    """作業中（live）の作業ごとに、いま触っているセッションの機械と動き始めた時刻。

    sessionsには「その作業を始めた時刻」の列が無いので、そのセッションが最後にこの作業へ
    check-inした時刻（last_checkin_at）を始めた時刻の目安にする。同じ作業に生きている
    セッションが複数あれば、いちばん新しくcheck-inしたものを返す。見つからなければ載せない
    （heartbeatだけがアクティビティに残っている等）。"""
    if not ids:
        return {}
    id_list = ",".join(str(i) for i in ids)
    result: dict[int, dict] = {}
    for r in conn.execute(
        f"""
        SELECT last_checkin_activity_id AS activity_id, host, harness, cwd, last_checkin_at, last_heartbeat_at
        FROM sessions
        WHERE last_checkin_activity_id IN ({id_list}) AND ended_at IS NULL
        ORDER BY last_checkin_at DESC
        """
    ):
        result.setdefault(
            r["activity_id"],
            {
                "host": r["host"],
                "harness": r["harness"],
                "cwd": r["cwd"],
                "started_at": r["last_checkin_at"],
                "last_heartbeat_at": r["last_heartbeat_at"],
            },
        )
    return result


# 作業の後ろにいるセッションとして返す数と、終わったセッションを載せる長さ
_SESSIONS_PER_ACTIVITY = 3
_ENDED_SESSION_HOURS = 24


def _short_session_id(session_id: str | None) -> str:
    return (session_id or "")[:8]


def _session_aliases() -> dict[str, str]:
    """会話識別子 → 人が読める別名（session_registry_serviceの対応表）。読めなければ空。"""
    from src.services import session_registry_service

    try:
        return session_registry_service.aliases_by_cli_session()
    except Exception:  # noqa: BLE001 別名は飾り。読めなくてもボードは返す
        return {}


def _load_sessions(conn: sqlite3.Connection, ids: list[int]) -> dict[int, list[dict]]:
    """作業ごとに、その作業へ最後にcheck-inしたセッション（生きているものを先に、
    終わったものは_ENDED_SESSION_HOURS時間以内のものだけ）。TUIが「この作業の後ろにいる
    セッション」を見せ、そこへメッセージを送る先を選ぶため。"""
    if not ids:
        return {}
    id_list = ",".join(str(i) for i in ids)
    aliases = _session_aliases()
    result: dict[int, list[dict]] = {}
    for r in conn.execute(
        f"""
        SELECT last_checkin_activity_id AS activity_id, session_id, cli_session_id, harness, host,
               last_checkin_at, last_heartbeat_at, ended_at
        FROM sessions
        WHERE last_checkin_activity_id IN ({id_list})
          AND (ended_at IS NULL OR ended_at >= datetime('now', '-{_ENDED_SESSION_HOURS} hours'))
        ORDER BY (ended_at IS NULL) DESC, last_checkin_at DESC
        """
    ):
        found = result.setdefault(r["activity_id"], [])
        if len(found) >= _SESSIONS_PER_ACTIVITY:
            continue
        key = r["cli_session_id"] or r["session_id"]
        found.append(
            {
                "session_id": r["session_id"],
                "short_id": _short_session_id(key),
                "alias": aliases.get(r["cli_session_id"] or ""),
                "harness": r["harness"],
                "host": r["host"],
                "alive": r["ended_at"] is None,
                "last_checkin_at": r["last_checkin_at"],
                "last_heartbeat_at": r["last_heartbeat_at"],
            }
        )
    return result


def _rank_human_turns(
    acts: dict[int, dict],
    stop: dict[int, dict],
    asks: dict[int, list[dict]],
    goals: dict[int, dict],
    ranked_asks: dict[int, human_queue.RankedAsk],
    blocked_counts: human_queue.BlockedCounts,
    now: datetime,
) -> None:
    """人の番の作業に rank と、上の数件に order_reason を付ける（stopへ書く）。

    1つの作業に人の待ちが複数あれば、いちばん先に来るものの重さで並べる。問いの重さと同点の順は
    askの一覧のものをそのまま使うので、問いのある作業どうしの順はaskの一覧とずれない。
    """
    ranked = []
    for i, st in stop.items():
        if st["holder"] != "human" or acts[i]["status"] not in OPEN_STATUSES:
            continue
        conditions = _open_conditions(goals.get(i), "human")
        # 問いは、この作業を止めるものと、goalを分け合う作業の問いに人の条件が結ばれているもの
        ask_ids = {k["id"] for k in asks.get(i, [])}
        ask_ids |= {c["bound_id"] for c in conditions if c["bound_type"] == "ask" and c["bound_id"] in ranked_asks}
        turns = [(r.key, r.position, r.reason) for r in (ranked_asks[k] for k in ask_ids)]
        waits = [human_queue.Wait(activity_ids=(i,), since=c["created_at"]) for c in conditions]
        if not turns and not waits:
            waits = [human_queue.Wait(activity_ids=(i,), since=st["since"])]
        blocked = blocked_counts.count([i])
        turns += [
            (human_queue.order_key(w, blocked, now), len(ranked_asks), human_queue.order_reason(w, blocked, now))
            for w in waits
        ]
        key, position, why = min(turns)
        ranked.append(((st["kind"] in _CHAINED_KINDS, key, position, i), i, why))
    ranked.sort()
    for n, (_, i, why) in enumerate(ranked, start=1):
        stop[i]["rank"] = n
        if n <= human_queue.REASON_TOP and why:
            stop[i]["order_reason"] = why


def _load_last_logs(conn: sqlite3.Connection, ids: list[int]) -> dict[int, dict]:
    """アクティビティごとの、いちばん新しいログ（取り消したものは除く）。"""
    if not ids:
        return {}
    id_list = ",".join(str(i) for i in ids)
    result: dict[int, dict] = {}
    for r in conn.execute(
        f"""
        SELECT r.source_id AS activity_id, l.id, l.title, l.created_at
        FROM relations r JOIN discussion_logs l ON l.id = r.target_id
        WHERE r.source_type = 'activity' AND r.target_type = 'log'
          AND r.source_id IN ({id_list}) AND l.retracted_at IS NULL
        ORDER BY l.created_at DESC, l.id DESC
        """
    ):
        result.setdefault(r["activity_id"], {"id": r["id"], "title": r["title"], "created_at": r["created_at"]})
    return result


_SPARK_DAYS = 14


def _load_log_days(conn: sqlite3.Connection, ids: list[int], now: datetime) -> dict[int, list[int]]:
    """アクティビティごとの、直近_SPARK_DAYS日の1日あたりのログ数（古い日→今日）。動いた跡を小さな棒で見せるため。"""
    if not ids:
        return {}
    id_list = ",".join(str(i) for i in ids)
    today = now.astimezone(UTC).date()
    result: dict[int, list[int]] = {}
    for r in conn.execute(
        f"""
        SELECT r.source_id AS activity_id, date(l.created_at) AS day, COUNT(*) AS n
        FROM relations r JOIN discussion_logs l ON l.id = r.target_id
        WHERE r.source_type = 'activity' AND r.target_type = 'log'
          AND r.source_id IN ({id_list}) AND l.retracted_at IS NULL
          AND l.created_at >= datetime(?, '-{_SPARK_DAYS} days')
        GROUP BY r.source_id, date(l.created_at)
        """,
        (now.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S"),),
    ):
        try:
            age = (today - datetime.strptime(r["day"], "%Y-%m-%d").date()).days
        except (TypeError, ValueError):
            continue
        if 0 <= age < _SPARK_DAYS:
            days = result.setdefault(r["activity_id"], [0] * _SPARK_DAYS)
            days[_SPARK_DAYS - 1 - age] += r["n"]
    return result


def get_work_board(include_resting: bool = False) -> dict:
    conn = get_connection()
    try:
        return build_board_with_conn(conn, include_resting=include_resting)
    finally:
        conn.close()


_SNAPSHOT_ASK_LIMIT = 100


def _ask_path(activity_id: int, by_id: dict[int, dict]) -> list[dict]:
    """いちばん上の統合からその作業までの道（上から順）。親が複数あれば統合の親を先に選ぶ。"""
    path = [activity_id]
    seen = {activity_id}
    node = activity_id
    while True:
        parents = [p for p in (by_id.get(node) or {}).get("parents") or [] if p in by_id and p not in seen]
        if not parents:
            break
        parents.sort(key=lambda p: (not by_id[p]["is_orch"], p))
        node = parents[0]
        seen.add(node)
        path.append(node)
    return [
        {"id": i, "title": by_id[i]["title"], "is_orch": by_id[i]["is_orch"]} for i in reversed(path) if i in by_id
    ]


def build_snapshot_with_conn(
    conn: sqlite3.Connection, *, include_resting: bool = False, now: datetime | None = None
) -> dict:
    """作業と回答待ちのaskを同じ瞬間でまとめて返す（端末のTUIが1回の読み込みで全部のタブを描くため）。

    askごとに次を足す:
    - unblocks: 答えると動く作業の数（止めている作業の完了を依存でたどって待っている、開いた作業）。
      止めている作業そのものは数えない
    - unblocks_ids: その作業のid（たどった順）
    - path: いちばん上の統合から、止めている作業（開いたものの先頭）までの道
    - version: 問い・背景・選択肢の版（回答のexpected_versionに渡す）
    versionはスナップショット全体の版で、中身が変わったときだけ変わる。
    """
    from src.services import ask_service

    board = build_board_with_conn(conn, include_resting=include_resting, now=now)
    by_id = {a["id"]: a for a in board["activities"]}
    listed = ask_service.get_asks_with_conn(conn, status="open", limit=_SNAPSHOT_ASK_LIMIT, order="importance")
    if "error" in listed:
        raise sqlite3.Error(listed["error"].get("message"))
    asks = listed["asks"]
    blocks_map = {i: a["blocks"] for i, a in by_id.items()}
    for ask in asks:
        blocked = [b["id_raw"] for b in ask.get("blocks") or [] if b.get("status") != "completed"]
        moved: list[int] = []
        for b in blocked:
            for d in _downstream(b, blocks_map):
                if d not in moved and d not in blocked and by_id.get(d, {}).get("status") != "completed":
                    moved.append(d)
        ask["unblocks"] = len(moved)
        ask["unblocks_ids"] = moved
        ask["path"] = _ask_path(blocked[0], by_id) if blocked and blocked[0] in by_id else []
        ask["version"] = ask_service.ask_version(ask.get("question"), ask.get("context"), ask.get("choices"))
    triage = conn.execute("SELECT COUNT(*) FROM asks WHERE status = 'answered' AND triage IS NULL").fetchone()[0]
    snapshot = {
        "generated_at": board["generated_at"],
        "activities": board["activities"],
        "counts": board["counts"],
        "kind_labels": board["kind_labels"],
        "asks": asks,
        "ask_counts": {"open": listed["total_count"], "triage": triage},
    }
    body = json.dumps({k: v for k, v in snapshot.items() if k != "generated_at"}, ensure_ascii=False, sort_keys=True, default=str)
    snapshot["version"] = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    return snapshot


def get_board_snapshot(include_resting: bool = False) -> dict:
    conn = get_connection()
    try:
        return build_snapshot_with_conn(conn, include_resting=include_resting)
    finally:
        conn.close()


# LLM向けの要約（get_work_board ツール）で使う並び。人が持つものを先に（その中はrankの順）、
# ほかは同じ担い手なら止まり方の順
HOLDERS = ("human", "external", "claude", "none")
_KIND_ORDER = tuple(KIND_LABELS)
SUMMARY_LIMIT_DEFAULT = 20
SUMMARY_LIMIT_MAX = 100


def _summary_sort_key(item: dict) -> tuple:
    stop = item["stop"]
    hours = item["hours_since_touch"]
    return (
        HOLDERS.index(stop["holder"]) if stop["holder"] in HOLDERS else len(HOLDERS),
        stop.get("rank", 0),
        _KIND_ORDER.index(stop["kind"]) if stop["kind"] in _KIND_ORDER else len(_KIND_ORDER),
        -(hours if isinstance(hours, int) else -1),
        item["id"],
    )


def _summary_item(item: dict) -> dict:
    """ボードの1行を、LLMが読む分だけに縮める。空の欄は省く。"""
    stop = item["stop"]
    out: dict = {
        "id": item["id"],
        "title": item["title"],
        "status": item["status"],
        "stop": {
            "kind": stop["kind"],
            "label": stop["label"],
            "holder": stop["holder"],
            "reason": stop["reason"],
            "since": stop.get("since"),
            "reason_source": stop.get("reason_source", REASON_SOURCE_DERIVED),
            "can_claude_act": stop.get("can_claude_act"),
        },
        "hours_since_touch": item["hours_since_touch"],
    }
    for key in ("order_reason", "human_waits", "stale_reason"):
        if stop.get(key):
            out["stop"][key] = stop[key]
    if len(stop.get("root_holders") or {}) > 1:
        out["stop"]["root_holders"] = stop["root_holders"]
    if stop.get("root_causes"):
        out["stop"]["root_causes"] = stop["root_causes"]
        if stop.get("root_cause_count", 0) > len(stop["root_causes"]):
            out["stop"]["root_cause_count"] = stop["root_cause_count"]
    if item["parents"]:
        out["parents"] = item["parents"]
    if item["children_summary"]:
        out["children_summary"] = item["children_summary"]
    if item["asks"]:
        out["asks"] = [{"id": a["id"], "question": a["question"]} for a in item["asks"]]
    return out


def get_work_board_summary(
    holder: str | None = None, include_all: bool = False, limit: int = SUMMARY_LIMIT_DEFAULT,
) -> dict:
    """開いている作業（pending・in_progress）の止まり方を、LLMが読む形に縮めて返す。読むだけ。

    既定は止まっているもの（STUCK_KINDSと、人の番・人の待ちが添えてあるもの）だけ。並びは担い手
    （人→外部→Claude→なし）、人の番の中は大事な順、ほかは止まり方、長く触られていない順。
    countsは開いている作業全体の止まり方の件数、
    stuck_by_holderは止まっている作業の担い手ごとの件数（holder・limitに関わらず全体）。
    """
    if holder is not None and holder not in HOLDERS[:3]:
        return {"error": {"code": "VALIDATION_ERROR", "message": "holder must be human, claude or external"}}
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        return {"error": {"code": "VALIDATION_ERROR", "message": "limit must be a positive integer"}}
    limit = min(limit, SUMMARY_LIMIT_MAX)
    board = get_work_board()
    open_items = [a for a in board["activities"] if a["status"] in OPEN_STATUSES]
    stuck_by_holder: dict[str, int] = {}
    for a in open_items:
        if a["stuck"]:
            stuck_by_holder[a["stop"]["holder"]] = stuck_by_holder.get(a["stop"]["holder"], 0) + 1
    picked = [
        a for a in open_items
        if (include_all or a["stuck"]) and (holder is None or a["stop"]["holder"] == holder)
    ]
    picked.sort(key=_summary_sort_key)
    return {
        "generated_at": board["generated_at"],
        "human_waiting": board["human_waiting"],
        "counts": board["counts"],
        "stuck_by_holder": stuck_by_holder,
        "total_count": len(picked),
        "activities": [_summary_item(a) for a in picked[:limit]],
    }


def resolve_condition(condition_id: int, state: str, note: str) -> dict:
    """人が条件を済み（satisfied）か不要（waived）にする。noteは必須（何で済んだか・なぜ要らないか）。

    goal_service の update_goal と同じ道で書く。人の条件を済みにしたときは、noteがその人の
    答えそのものなので、答えた問いとして残して条件を結ぶ（何にも結ばないと人の答え未確認になる）。
    """
    from src.services import ask_service, goal_service

    if state not in ("satisfied", "waived"):
        return {"error": {"code": "VALIDATION_ERROR", "message": "state must be satisfied or waived"}}
    if not isinstance(note, str) or not note.strip():
        return {"error": {"code": "VALIDATION_ERROR", "message": "note is required"}}
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT gc.goal_id, gc.statement, gc.actor, gc.state, gc.bound_type, gc.bound_id, g.closed,
                   CASE WHEN gc.bound_type = 'ask' THEN (SELECT status FROM asks WHERE id = gc.bound_id) END
                       AS ask_status
            FROM goal_conditions gc JOIN goals g ON g.id = gc.goal_id
            WHERE gc.id = ?
            """,
            (condition_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return {"error": {"code": "NOT_FOUND", "message": f"condition {condition_id} not found"}}
    refusal = _unresolvable_reason(row)
    if refusal is not None:
        return {"error": {"code": "CONFLICT", "message": refusal}}
    note = note.strip()
    changes: list[dict] = [{"op": "set", "id": condition_id, "state": state, "note": note, "checked_by": "human"}]

    def with_answer(conn: sqlite3.Connection) -> list[dict]:
        ask_id = ask_service.record_board_answer_with_conn(conn, row["goal_id"], row["statement"], note)
        return [{"op": "edit", "id": condition_id, "bound": {"type": "ask", "id": ask_id}}, *changes]

    answered = row["bound_type"] == "ask" and row["ask_status"] in ("answered", "promoted", "dismissed")
    needs_answer = state == "satisfied" and row["actor"] == "human" and not answered
    result = goal_service.update_goal(
        row["goal_id"], changes=changes, build_changes=with_answer if needs_answer else None
    )
    if "info" in result and "error" not in result:
        # GOAL_CLOSEDなど、書き込まずに返ってきたもの。成功に見せない
        return {"error": {"code": "CONFLICT", "message": f"条件を変えられなかった（{result['info']}）"}}
    return result


def _unresolvable_reason(row: sqlite3.Row) -> str | None:
    """人がボードから済み・不要にしてよい条件か。だめならその理由。

    ボードに番号付きで出すのと同じ範囲（開いたgoalの、開いている人・外部の条件で、
    子の作業や記録に結んでいないもの）だけを受け付ける。open askに結んだ条件は、
    askに答えるのが筋なので受け付けない。
    """
    if row["closed"]:
        return "goalはもう判定済み"
    if row["state"] != "open":
        return "条件はもう開いていない"
    if row["actor"] not in ("human", "external"):
        return "Claudeの条件は人からは変えない"
    if row["bound_type"] == "activity" or row["bound_type"] in _RECORD_BOUND_TYPES:
        return "作業や記録に結んだ条件は、そちらが済めば済む"
    if row["bound_type"] == "ask" and row["ask_status"] == "open":
        return "askに結んだ条件。askに答えて"
    return None


def _excerpt(text: str) -> str:
    text = (text or "").strip()
    return text if len(text) <= _PROGRESS_EXCERPT else text[:_PROGRESS_EXCERPT] + "…"


def _find_refs(texts: list[str]) -> dict:
    """記録の本文に出てくるPRのURLとブランチ名を、出てきた順に重ねずに拾う。"""
    prs: list[dict] = []
    branches: list[str] = []
    seen_pr: set[str] = set()
    for text in texts:
        chunk = (text or "")[:_SCAN_LIMIT]
        for m in _PR_URL_RE.finditer(chunk):
            url = m.group(0)
            if url not in seen_pr:
                seen_pr.add(url)
                prs.append({"url": url, "owner": m.group(1), "repo": m.group(2), "number": int(m.group(3))})
        for pattern in (_BRANCH_AFTER_WORD_RE, _BRANCH_BACKTICK_RE):
            for m in pattern.finditer(chunk):
                name = m.group(1).removeprefix("origin/")
                if "/" not in name or _FILE_SUFFIX_RE.search(name) or name.startswith(("http", "/")):
                    continue
                if name not in branches:
                    branches.append(name)
    return {"prs": prs, "branches": branches}


def get_activity_progress(activity_id: int, log_limit: int = _PROGRESS_LOG_LIMIT) -> dict:
    """1つの作業の「どこまでやったか」: 新しい順のログ、関係する決定・資材、
    この作業にcheck-inしたセッション、記録に出てくるPR・ブランチ。読むだけ。"""
    conn = get_connection()
    try:
        act = conn.execute(
            "SELECT id, title, description, status FROM activities WHERE id = ?", (activity_id,)
        ).fetchone()
        if act is None:
            return {"error": {"code": "NOT_FOUND", "message": f"activity {activity_id} not found"}}

        def related(kind: str, table: str, columns: str, order: str) -> list[sqlite3.Row]:
            return conn.execute(
                f"""
                SELECT {columns} FROM relations r JOIN {table} x ON x.id = r.target_id
                WHERE r.source_type = 'activity' AND r.source_id = ? AND r.target_type = ?
                  AND x.retracted_at IS NULL
                ORDER BY {order}
                """,
                (activity_id, kind),
            ).fetchall()

        log_rows = related("log", "discussion_logs", "x.id, x.title, x.content, x.created_at", "x.created_at DESC, x.id DESC")
        decision_rows = related("decision", "decisions", "x.id, x.title, x.created_at", "x.created_at DESC, x.id DESC")
        material_rows = related(
            "material", "materials", "x.id, x.title, x.content, x.created_at, x.updated_at",
            "COALESCE(x.updated_at, x.created_at) DESC, x.id DESC",
        )
        session_rows = conn.execute(
            """
            SELECT host, cwd, harness, last_heartbeat_at, last_checkin_at, ended_at
            FROM sessions WHERE last_checkin_activity_id = ?
            ORDER BY last_checkin_at DESC LIMIT 5
            """,
            (activity_id,),
        ).fetchall()
    finally:
        conn.close()

    texts = [act["description"] or ""]
    texts += [r["content"] for r in log_rows]
    texts += [r["title"] + "\n" + (r["content"] or "") for r in material_rows]
    refs = _find_refs(texts)
    return {
        "activity_id": activity_id,
        "logs": [
            {"id": r["id"], "title": r["title"], "created_at": r["created_at"], "excerpt": _excerpt(r["content"])}
            for r in log_rows[:log_limit]
        ],
        "log_count": len(log_rows),
        "decisions": [{"id": r["id"], "title": r["title"], "created_at": r["created_at"]} for r in decision_rows[:8]],
        "materials": [
            {"id": r["id"], "title": r["title"], "updated_at": r["updated_at"] or r["created_at"]}
            for r in material_rows[:8]
        ],
        "sessions": [
            {
                "host": r["host"],
                "cwd": r["cwd"],
                "harness": r["harness"],
                "last_heartbeat_at": r["last_heartbeat_at"],
                "last_checkin_at": r["last_checkin_at"],
                "ended": r["ended_at"] is not None,
            }
            for r in session_rows
        ],
        "prs": refs["prs"],
        "branches": refs["branches"],
    }
