"""動きが無くなったactivityを自動で閉じる。2種類ある。

- 一回きりの相談・調査（oneoff）: intentが相談・調査だけのin_progressを、
  CALM_ONEOFF_AUTOCLOSE_DAYS日（既定14日）で閉じる
- 止まった作業（stale）: 続いているプロジェクトでないdomainのin_progress・pendingを、
  intentを問わずCALM_STALE_AUTOCLOSE_DAYS日（既定30日）で閉じる
- 止まった開発の作業（project）: 続いているプロジェクトのdomainも含めて、
  CALM_PROJECT_STALE_DAYS日（既定60日）で閉じる。残す条件はstaleと同じ

staleとprojectは、CALM_AUTOCLOSE_KEEP_DOMAINSに挙げたdomainの作業を閉じない。

動きの無い日数は、仕事が進んだ時刻（PROGRESS_SQL）から数える。説明・題・タグの書き直しや関連の整理では
巻き戻らない。ただし行がTOUCH_GRACE_DAYS日以内に触られた作業は、進んでいなくても閉じず、
窓に見てもらう（tidy_service）。作業者が止まっているわけを書いてから閾値の日数がたっていない作業と、
進みで測る前から開いていて、行を触った時刻（idle_floor_at）から閾値の日数がたっていない作業も閉じない。
閉じた1回ごとにauto_closesへ1行残し、入り直されたらそこに時刻を書く。

どちらも判定（find_*、読み取りのみ）と、閉じる処理（close_*）を分ける。判定は保守的で、
閉じてよいと言い切れないものは閉じない。未判定のgoalには触れない（goalの判定は
judge_goalだけが行う）。閉じ方（completed/shelved）の決め方は共通。
"""
import sqlite3
from datetime import UTC, datetime, timedelta

from src import config
from src.handling_table import amount
from src.services.condition_resolution import UNCONFIRMED_WHERE
from src.services.signal_service import capture_signal_safe

# activityのintentタグがすべてこの集合に入るときだけ、一回きりの相談・調査とみなす
ONEOFF_INTENTS = frozenset({"discuss", "investigate", "research", "相談"})
# domainが「続いているプロジェクト」かを量るための、作る仕事のintent
PROJECT_INTENTS = frozenset({"implement", "design", "fix", "refactor"})
# domainのactivity（intent付き）のうちPROJECT_INTENTSを持つものの割合が、この値以上ならプロジェクト
PROJECT_DOMAIN_SHARE = 0.25

# 止まった作業として見るactivityのstatus。snoozedは寝かせる期限（SNOOZE_DURATION_DAYS）を
# 過ぎたものだけを見る（期限切れのsnoozedは他の箇所でもpending相当に扱う）
STALE_STATUSES = ("in_progress", "pending", "snoozed")
_ONEOFF_STATUSES = ("in_progress",)

# サーバーが自動で束ねた[統合]のgoalのhandleの頭（auto_bundle_serviceが付ける）。
# この束に結ばれていることは、子を閉じない理由にしない（束が子の間引きを止めないように）
AUTO_BUNDLE_HANDLE_PREFIX = "auto-bundle-"

_TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"  # activitiesの時刻列の形（UTC、文字列のまま比べる）
_LAST_TOUCH = "MAX(updated_at, COALESCE(last_heartbeat_at, ''))"
# 行がこの日数以内に触られた作業は、仕事が進んでいなくても自動では閉じない（閾値がこれより短ければ閾値）
TOUCH_GRACE_DAYS = amount("touch_grace_days")

# 進んでいなくても自動では閉じない印が、閾値の日数以内に無い（引数は閾値の時刻を2回）。見回り（patrol）が書いた
# わけは、溜まった作業に一括で付くので数えない
_NOT_HELD = """COALESCE(a.idle_floor_at, '') <= ?
              AND NOT (COALESCE(a.stop_reason_source, '') = 'worker' AND COALESCE(a.stop_reason_at, '') > ?)"""

# 仕事が進んだ時刻（activitiesを a の名で引く文に埋める）。起票・開始や再開・窓の動き・結んだ記録の作成・
# 止めていた問いへの答え・goalの条件の充足のうち一番新しいもの
PROGRESS_SQL = """MAX(
    a.created_at, COALESCE(a.resumed_at, ''), COALESCE(a.last_heartbeat_at, ''),
    COALESCE((SELECT MAX(x.created_at) FROM relations r JOIN decisions x ON x.id = r.target_id
              WHERE r.source_type = 'activity' AND r.source_id = a.id AND r.target_type = 'decision'), ''),
    COALESCE((SELECT MAX(x.created_at) FROM relations r JOIN materials x ON x.id = r.target_id
              WHERE r.source_type = 'activity' AND r.source_id = a.id AND r.target_type = 'material'), ''),
    COALESCE((SELECT MAX(x.created_at) FROM relations r JOIN discussion_logs x ON x.id = r.target_id
              WHERE r.source_type = 'activity' AND r.source_id = a.id AND r.target_type = 'log'), ''),
    COALESCE((SELECT MAX(k.answered_at) FROM ask_blocks b JOIN asks k ON k.id = b.ask_id
              WHERE b.activity_id = a.id), ''),
    COALESCE((SELECT MAX(gc.last_satisfied_at) FROM goal_activities ga JOIN goal_conditions gc ON gc.goal_id = ga.goal_id
              WHERE ga.activity_id = a.id), '')
)"""


# 成果とみなす記録: 取り消されておらず、activityの作成以降に作られたもの。
# 起票時に背景として結んだ既存の記録は、その相談で何かをした証拠にならない。
# relationsのCHECKにより、activityとこれらの組は必ずactivityがsource側になる
_RECORD_MADE_DURING_ACTIVITY = " UNION ALL ".join(
    f"""
    SELECT 1 FROM activities a
    JOIN relations r ON r.source_type = 'activity' AND r.source_id = a.id
                    AND r.target_type = '{record_type}'
    JOIN {table} x ON x.id = r.target_id
    WHERE a.id = :id AND x.retracted_at IS NULL AND x.created_at >= a.created_at
    """
    for record_type, table in (
        ("decision", "decisions"),
        ("material", "materials"),
        ("log", "discussion_logs"),
    )
)


def cutoff(now: datetime, days: int) -> str:
    return (now.astimezone(UTC) - timedelta(days=days)).strftime(_TIMESTAMP_FORMAT)


def _touch_cutoff(now: datetime, days: int) -> str:
    return cutoff(now, min(days, TOUCH_GRACE_DAYS))


def days_since(now: datetime, timestamp: str) -> int:
    """DBの時刻（UTC）から今までの日数。"""
    return (now - datetime.strptime(timestamp[:19], _TIMESTAMP_FORMAT).replace(tzinfo=UTC)).days


def _exists(conn: sqlite3.Connection, query: str, params: dict) -> bool:
    return conn.execute(f"SELECT EXISTS({query})", params).fetchone()[0] == 1


def _tags(conn: sqlite3.Connection, activity_id: int) -> set[tuple[str, str]]:
    rows = conn.execute(
        "SELECT t.namespace, t.name FROM activity_tags at JOIN tags t ON t.id = at.tag_id "
        "WHERE at.activity_id = ?",
        (activity_id,),
    ).fetchall()
    return {(r[0], r[1]) for r in rows}


def find_non_project_domains(conn: sqlite3.Connection) -> set[str]:
    """intent付きactivityがあり、作る仕事の割合が閾値未満のdomain名を返す。"""
    intents = sorted(PROJECT_INTENTS)
    placeholders = ",".join("?" * len(intents))
    rows = conn.execute(
        f"""
        WITH intent_activities AS (
            SELECT at.activity_id, MAX(t.name IN ({placeholders})) AS builds
            FROM activity_tags at JOIN tags t ON t.id = at.tag_id
            WHERE t.namespace = 'intent'
            GROUP BY at.activity_id
        )
        SELECT d.name
        FROM intent_activities ia
        JOIN activity_tags at ON at.activity_id = ia.activity_id
        JOIN tags d ON d.id = at.tag_id AND d.namespace = 'domain'
        GROUP BY d.id
        HAVING AVG(ia.builds) < ?
        """,
        (*intents, PROJECT_DOMAIN_SHARE),
    ).fetchall()
    return {r[0] for r in rows}


def oneoff_blockers_with_conn(
    conn: sqlite3.Connection, activity_id: int, non_project_domains: set[str]
) -> list[str]:
    """一回きりの相談・調査として閉じてはいけない理由を返す。空なら閉じてよい。

    状態（in_progress）と経過日数は見ない（find_stale_oneoffs_with_connが見る）。
    """
    return _blockers(conn, activity_id, non_project_domains, oneoff=True)


def stale_blockers_with_conn(
    conn: sqlite3.Connection, activity_id: int, non_project_domains: set[str]
) -> list[str]:
    """止まった作業として閉じてはいけない理由を返す。空なら閉じてよい。

    一回きりの判定からintentと統合（orch）の条件を外し、pinと未判定goalへの所属を
    足したもの。続いているプロジェクトのdomain（CALM開発など）、回答待ちのaskに止められている
    作業、未判定goalの作業、依存や関連でまだ動いているものと繋がっている作業は残す。
    状態と経過日数は見ない。domainで残すと決まったら、他の理由は調べずに返す。
    """
    return _blockers(conn, activity_id, non_project_domains, oneoff=False)


def project_stale_blockers_with_conn(
    conn: sqlite3.Connection, activity_id: int, non_project_domains: set[str]
) -> list[str]:
    """止まった開発の作業として閉じてはいけない理由を返す。空なら閉じてよい。

    止まった作業の判定を、続いているプロジェクトのdomainの作業に向けたもの。
    domainが無い作業、続いているプロジェクトでないdomainだけの作業（止まった作業の
    判定が受け持つ）、CALM_AUTOCLOSE_KEEP_DOMAINSのdomainの作業は残す。
    """
    return _blockers(conn, activity_id, non_project_domains, oneoff=False, project=True)


def _blockers(
    conn: sqlite3.Connection,
    activity_id: int,
    non_project_domains: set[str],
    *,
    oneoff: bool,
    project: bool = False,
) -> list[str]:
    activity = conn.execute(
        "SELECT title, created_at FROM activities WHERE id = ?", (activity_id,)
    ).fetchone()
    tags = _tags(conn, activity_id)
    intents = {name for ns, name in tags if ns == "intent"}
    domains = {name for ns, name in tags if ns == "domain"}
    params = {"id": activity_id, "created_at": activity["created_at"]}

    blockers = []
    if oneoff and (not intents or not intents <= ONEOFF_INTENTS):
        blockers.append("intent")
    if oneoff:
        domain_blocked = not domains or not domains <= non_project_domains
    elif project:
        # 続いているプロジェクトでないdomainの作業は、止まった作業の判定に任せる
        domain_blocked = (
            not domains
            or domains <= non_project_domains
            or bool(domains & config.AUTOCLOSE_KEEP_DOMAINS)
        )
    else:
        domain_blocked = (
            not domains
            or not domains <= non_project_domains
            or bool(domains & config.AUTOCLOSE_KEEP_DOMAINS)
        )
    if domain_blocked:
        blockers.append("domain")
        if not oneoff:
            # 続いているプロジェクトの作業は他を見るまでもなく残す（毎回の判定を軽くする）
            return blockers
    if oneoff and (("", "orch") in tags or activity["title"].startswith("[統合]")):
        blockers.append("orch")
    if not oneoff and _exists(
        conn, "SELECT 1 FROM pins WHERE target_type = 'activity' AND target_id = :id", params
    ):
        blockers.append("pinned")
    if not oneoff and _exists(
        conn,
        """
        SELECT 1 FROM goal_activities ga JOIN goals g ON g.id = ga.goal_id AND g.closed = 0
        WHERE ga.activity_id = :id
        """,
        params,
    ):
        # 未判定goalの作業は、goalの判定（judge_goal）か差し戻しで動かす
        blockers.append("goal")
    if _exists(
        conn,
        """
        SELECT 1 FROM goal_conditions gc JOIN goals g ON g.id = gc.goal_id
        WHERE gc.bound_type = 'activity' AND gc.bound_id = :id AND g.closed = 0
          AND substr(g.handle, 1, length(:auto_bundle)) <> :auto_bundle
        """,
        {**params, "auto_bundle": AUTO_BUNDLE_HANDLE_PREFIX},
    ):
        blockers.append("bound")
    if _exists(
        conn,
        """
        SELECT 1 FROM goal_activities ga
        JOIN goals g ON g.id = ga.goal_id AND g.closed = 0
        JOIN goal_activities sib ON sib.goal_id = ga.goal_id AND sib.activity_id <> ga.activity_id
        JOIN activities o ON o.id = sib.activity_id
        WHERE ga.activity_id = :id AND o.status <> 'completed'
        """,
        params,
    ):
        blockers.append("sibling")
    if _exists(
        conn,
        """
        SELECT 1 FROM activity_dependencies d
        JOIN activities o
          ON o.id = CASE WHEN d.dependent_id = :id THEN d.dependency_id ELSE d.dependent_id END
        WHERE :id IN (d.dependent_id, d.dependency_id) AND o.status <> 'completed'
        """,
        params,
    ):
        blockers.append("dependency")
    if _exists(
        conn,
        """
        SELECT 1 FROM relations r
        JOIN activities o
          ON o.id = CASE WHEN r.source_id = :id THEN r.target_id ELSE r.source_id END
        WHERE r.source_type = 'activity' AND r.target_type = 'activity'
          AND :id IN (r.source_id, r.target_id)
          AND o.status IN ('in_progress', 'pending') AND o.created_at > :created_at
        """,
        params,
    ):
        blockers.append("followup")
    if _exists(
        conn,
        """
        SELECT 1 FROM ask_blocks b JOIN asks k ON k.id = b.ask_id
        WHERE b.activity_id = :id
          AND (k.status = 'open' OR (k.status = 'answered' AND k.triage IS NULL))
        """,
        params,
    ):
        blockers.append("ask")
    return blockers


CLOSED_STATUSES = ("completed", "shelved")


def is_resuming(old_status: str, new_status: str | None) -> bool:
    """作業を始めた、または閉じた作業を動かし直した遷移か。"""
    if new_status is None or new_status == old_status or new_status in CLOSED_STATUSES:
        return False
    return new_status == "in_progress" or old_status in CLOSED_STATUSES


def note_reopened_with_conn(conn: sqlite3.Connection, activity_id: int, old_status: str) -> None:
    """閉じた作業が動かし直されたとき、自動で閉じた記録があれば戻された時刻を書く（resumed_atを書いた後に呼ぶ）。"""
    if old_status in CLOSED_STATUSES:
        conn.execute(
            "UPDATE auto_closes SET reopened_at = (SELECT resumed_at FROM activities WHERE id = ?) "
            "WHERE id = (SELECT MAX(id) FROM auto_closes WHERE activity_id = ?) AND reopened_at IS NULL",
            (activity_id, activity_id),
        )


def decide_outcome_with_conn(conn: sqlite3.Connection, activity_id: int) -> tuple[str, str]:
    """閉じ方（completed/shelved）と、そう見た根拠を返す。

    済んでいる証拠があるものだけcompletedにする。
    """
    title = conn.execute("SELECT title FROM activities WHERE id = ?", (activity_id,)).fetchone()[0]
    if title.startswith("[未完]"):
        return "shelved", "題が[未完]"

    goal = conn.execute(
        f"""
        SELECT g.closed AS closed,
               (SELECT COUNT(*) FROM goal_conditions c WHERE c.goal_id = g.id AND c.state = 'open') AS open,
               (SELECT COUNT(*) FROM goal_conditions c WHERE c.goal_id = g.id AND c.state = 'satisfied') AS satisfied,
               (SELECT COUNT(*) FROM goal_conditions gc
                WHERE gc.goal_id = g.id AND {UNCONFIRMED_WHERE}) AS unconfirmed
        FROM goal_activities ga JOIN goals g ON g.id = ga.goal_id
        WHERE ga.activity_id = ?
        """,
        (activity_id,),
    ).fetchone()
    if goal is not None:
        if goal["closed"]:
            return "completed", "goalが判定済み"
        if goal["open"]:
            return "shelved", "goalの条件が残っている"
        if goal["unconfirmed"]:
            return "shelved", "goalに未確認の条件がある"
        if goal["satisfied"]:
            return "completed", "goalの条件が終端"
        return "shelved", "goalに充足した条件が無い"

    has_record = _exists(conn, _RECORD_MADE_DURING_ACTIVITY, {"id": activity_id})
    return ("completed", "成果の記録あり") if has_record else ("shelved", "成果の記録なし")


def find_stale_oneoffs_with_conn(conn: sqlite3.Connection, now: datetime, days: int) -> list[dict]:
    """days日以上動きの無い、一回きりの相談・調査のactivityを返す（読み取りのみ）。

    Returns:
        [{"id", "title", "status"(閉じた後の状態), "evidence", "idle_days", "kind"}, ...]（id昇順）
    """
    return _find(conn, now, days, kind="oneoff")


def find_stale_work_with_conn(conn: sqlite3.Connection, now: datetime, days: int) -> list[dict]:
    """days日以上動きの無い、止まった作業のactivityを返す（読み取りのみ）。

    返す形はfind_stale_oneoffs_with_connと同じ（kindは"stale"）。
    """
    return _find(conn, now, days, kind="stale")


def find_project_stale_work_with_conn(
    conn: sqlite3.Connection, now: datetime, days: int
) -> list[dict]:
    """days日以上動きの無い、続いているプロジェクトのdomainの作業を返す（読み取りのみ）。

    返す形はfind_stale_oneoffs_with_connと同じ（kindは"project"）。
    """
    return _find(conn, now, days, kind="project")


_BLOCKERS = {
    "oneoff": oneoff_blockers_with_conn,
    "stale": stale_blockers_with_conn,
    "project": project_stale_blockers_with_conn,
}


def _find(conn: sqlite3.Connection, now: datetime, days: int, *, kind: str) -> list[dict]:
    clause, status_params = status_clause(kind, now)
    blockers = _BLOCKERS[kind]
    before = cutoff(now, days)
    stale = conn.execute(
        f"""
        SELECT id, title, progress_at FROM (
            SELECT a.id, a.title, {PROGRESS_SQL} AS progress_at FROM activities a
            WHERE {clause} AND {_LAST_TOUCH} <= ? AND a.created_at <= ? AND {_NOT_HELD}
        ) WHERE progress_at <= ? ORDER BY id
        """,
        (*status_params, _touch_cutoff(now, days), before, before, before, before),
    ).fetchall()
    if not stale:
        return []

    non_project_domains = find_non_project_domains(conn)
    found = []
    for row in stale:
        if blockers(conn, row["id"], non_project_domains):
            continue
        status, evidence = decide_outcome_with_conn(conn, row["id"])
        found.append(
            {
                "id": row["id"],
                "title": row["title"],
                "status": status,
                "evidence": evidence,
                "idle_days": days_since(now, row["progress_at"]),
                "kind": kind,
            }
        )
    return found


def status_clause(kind: str, now: datetime) -> tuple[str, tuple[str, ...]]:
    """閉じてよいstatusのWHERE句（列名はstatus・updated_at）と、その引数を返す。"""
    statuses = _statuses(kind)
    clause = f"status IN ({','.join('?' * len(statuses))})"
    if "snoozed" not in statuses:
        return clause, statuses
    return (
        f"{clause} AND (status <> 'snoozed' OR updated_at <= ?)",
        (*statuses, cutoff(now, config.SNOOZE_DURATION_DAYS)),
    )


def _statuses(kind: str) -> tuple[str, ...]:
    if kind == "oneoff":
        return _ONEOFF_STATUSES
    if kind in ("stale", "project"):
        return STALE_STATUSES
    raise ValueError(f"unknown autoclose kind: {kind}")


def close_candidates_with_conn(
    conn: sqlite3.Connection, candidates: list[dict], now: datetime, days: int
) -> list[dict]:
    """候補を1件ずつ閉じてコミットし、実際に閉じたものだけを返す。

    候補のkind（無ければ"oneoff"）で、閉じてよいstatusと理由の書き方を決める。
    判定のあとに触られた行（statusを変えるとupdated_atも動く）と、閉じてよいstatusで
    なくなった行（終わった行など）は閉じない（pin・ask・関連など、行に
    触れずに足される止め条件は見直さない。判定から閉じるまでは同じ呼び出しの中で
    一瞬なので、その間に足されたものは次の判定まで待たない）。1件の失敗はsignalに残し、
    残りを続ける。DB自体が使えない失敗（ロック等）は残りも同じ結果になるため、そこで
    打ち切る（次回の呼び出しが拾う）。例外は外へ出さない（閉じ終えた分を呼び出し元が
    必ず表示できるように）。
    """
    closed = []
    for c in candidates:
        kind = c.get("kind", "oneoff")
        clause, status_params = status_clause(kind, now)
        what = "一回きりの相談・調査で、" if kind == "oneoff" else ""
        label = "済み" if c["status"] == "completed" else "途中"
        reason = (
            f"{what}{c['idle_days']}日動きが無かったため自動で閉じた（{label}: {c['evidence']}）"
        )
        now_text = cutoff(now, 0)
        try:
            cursor = conn.execute(
                f"""
                UPDATE activities
                SET status = ?, closed_at = ?, closed_by = 'auto', closed_reason = ?, updated_at = ?
                WHERE id = ? AND {clause} AND {_LAST_TOUCH} <= ?
                """,
                (c["status"], now_text, reason, now_text, c["id"], *status_params, _touch_cutoff(now, days)),
            )
            if cursor.rowcount == 1:
                conn.execute(
                    "INSERT INTO auto_closes (activity_id, kind, status, idle_days, closed_at) VALUES (?, ?, ?, ?, ?)",
                    (c["id"], kind, c["status"], c["idle_days"], now_text),
                )
            conn.commit()
        except Exception as e:  # 閉じ終えた分を呼び出し元へ必ず返すため、ここで握る
            conn.rollback()
            capture_signal_safe(
                "machine_error",
                "一回きりのactivityの自動クローズに失敗"
                if kind == "oneoff"
                else "止まった作業の自動クローズに失敗",
                source=f"hook:{kind}_autoclose",
                detail=f"activity {c['id']}: {type(e).__name__}: {e}",
            )
            if isinstance(e, sqlite3.OperationalError):
                break
            continue
        if cursor.rowcount == 1:
            closed.append(c)
    return closed


def close_stale_oneoffs_with_conn(
    conn: sqlite3.Connection, now: datetime, days: int, *, exclude_id: int | None = None
) -> list[dict]:
    """一回きりの相談・調査を判定して閉じる。閉じたものを返す。days<=0なら何もしない。

    exclude_idのactivityは、条件を満たしても閉じない。
    """
    if days <= 0:
        return []
    found = [c for c in find_stale_oneoffs_with_conn(conn, now, days) if c["id"] != exclude_id]
    return close_candidates_with_conn(conn, found, now, days)


def close_stale_work_with_conn(
    conn: sqlite3.Connection, now: datetime, days: int, *, exclude_id: int | None = None
) -> list[dict]:
    """止まった作業を判定して閉じる。閉じたものを返す。days<=0なら何もしない。

    exclude_idのactivityは、条件を満たしても閉じない。
    """
    if days <= 0:
        return []
    found = [c for c in find_stale_work_with_conn(conn, now, days) if c["id"] != exclude_id]
    return close_candidates_with_conn(conn, found, now, days)


def close_project_stale_work_with_conn(
    conn: sqlite3.Connection, now: datetime, days: int, *, exclude_id: int | None = None
) -> list[dict]:
    """止まった開発の作業を判定して閉じる。閉じたものを返す。days<=0なら何もしない。

    exclude_idのactivityは、条件を満たしても閉じない。
    """
    if days <= 0:
        return []
    found = [
        c for c in find_project_stale_work_with_conn(conn, now, days) if c["id"] != exclude_id
    ]
    return close_candidates_with_conn(conn, found, now, days)
