"""進行状況の窓 — 5節の集計を1回で返す読み取り専用サービス。

読み取り専用であり、DB への書き込みを一切行わない。特に
activity_service.get_activities が持つ「期限切れ snoozed の自動復活」は
本サービスに持ち込まない（窓を覗いた副作用で status が動くと、窓が
映しているものと DB の実態がずれる）。

get_overview 1回の呼び出しで開く sqlite 接続は計6本になる
（activities側の接続1本 + ask_service.get_asksを4回呼ぶことによる4本 +
goal条件の読み取り1本の計6本）。
awaiting_human節はopen側・回答済み未捌き(pending)側それぞれで「非メタ取得+
kind="meta"専用取得」の2回呼びを行うため、この節だけで4本になる（メタaskは
表示上限（limit）を超えて他のaskが多数存在していても必ず表示するため）。
with_conn版の分離はconn共有のためではなくテストでの単体呼び出しやすさが
目的で、この6本を1本に集約する最適化は行っていない。
"""
from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

from src.config import HEARTBEAT_TIMEOUT_MINUTES, SNOOZE_DURATION_DAYS
from src.db import get_connection, row_to_dict
from src.services import (
    ask_service,
    fix_check_service,
    human_queue,
    wait_evidence_service,
)
from src.services.activity_service import REAL_STATUSES
from src.services.readable_id import strip_entity_id_inplace
from src.services.tag_service import get_entity_tags_batch

DEFAULT_DAYS = 7
DEFAULT_LIMIT = 20

# get_overview の limit 引数の上限。ask_service.get_asks の _MAX_LIMIT と揃える
# （第3節がask_service.get_asksへそのまま委譲するため、揃えないと節ごとに
# 切り詰め件数が食い違う。詳細はget_overviewのdocstring参照）。
_MAX_LIMIT = 100

# 鮮度の基準時刻。COALESCE を外すと SQLite の max() が NULL 伝播し、
# heartbeat を一度も打っていないアクティビティの last_touch_at が NULL になる。
_LAST_TOUCH = "MAX(a.updated_at, COALESCE(a.last_heartbeat_at, ''))"

# 最終接触からの経過時間（時間、切り捨て）。秒の整数で引いてから割る。juliandayの
# 浮動小数で掛け算すると、ちょうど10時間が9.999…になり9に切り捨てられることがある。
_HOURS_SINCE_TOUCH = f"((strftime('%s', :now) - strftime('%s', {_LAST_TOUCH})) / 3600)"

# 'now'リテラルではなく:nowバインドパラメータを使う。呼び出し元がPythonの
# datetime.now(timezone.utc)から作った文字列をここへ流し込むことで、テストが
# 基準時刻をモックで固定できる（SQLiteの'now'はシステム時計を直接読むため
# Python側のモックが効かない）。
#
# COALESCE を外すと last_heartbeat_at IS NULL の行でこの式が NULL になり、
# 第4節の NOT (_HOT) が NULL となって行が両方の節から消える。
_IS_LIVE = "(COALESCE(a.last_heartbeat_at, '') > datetime(:now, '-' || :hb_min || ' minutes'))"

# in_progressを「今動いている」とみなす最終接触からの時間。これより前に触られたきりの
# in_progressはstalled節に出す。日数の窓（days）では、数時間〜数日止まった作業が
# 最大days日「進行中」と出続け、止まったことが見えなかった（2026-12-02、D#4777）。
# 12時間は確認待ちまとめの間隔（1日2回）に揃えた。
STALLED_AFTER_HOURS = 12

_HOT = f"""(
    {_IS_LIVE}
    OR (a.status = 'in_progress'
        AND {_LAST_TOUCH} >= datetime(:now, '-' || :stalled_hours || ' hours'))
)"""

# stalled節の母集団。in_progressと宣言されたまま、heartbeatも無く
# STALLED_AFTER_HOURS時間触られていないもの。backlog.stale_in_progress_countと同じ集合。
_STALLED_WHERE = f"""
    a.status = 'in_progress'
    AND NOT {_HOT}
"""

# 最後にheartbeatを打ったセッションが終わっているか。stop hookはCLIの会話識別子を、
# check_inは起動器の識別子を書くので両方の列で引く。台帳に行が無ければNULL（不明）。
# 同じ会話を再開すると1つのcli_session_idに複数の行が付くので、一致した行が全部
# 終わっているときだけ終了済みとする（1行でも生きていれば、作業はまだ続いている）。
_SESSION_ENDED = """(
    SELECT MIN(CASE WHEN s.ended_at IS NOT NULL THEN 1 ELSE 0 END)
    FROM sessions s
    WHERE a.last_heartbeat_session_id IS NOT NULL
      AND (s.session_id = a.last_heartbeat_session_id
           OR s.cli_session_id = a.last_heartbeat_session_id)
)"""


def _sql_in_list(values) -> str:
    """固定のstatus定数集合からSQLのIN句用リテラル列を組み立てる。

    値はactivity_service側の定数（コード内の固定集合であり、呼び出し引数や
    DB内容など外部由来の値ではない）に限定して使う。文字列連結だが注入経路にはならない。
    """
    return ", ".join(f"'{v}'" for v in sorted(values))


# workingに載りうるstatus。activity_service.ACTIVE_STATUSESは
# get_activitiesのstatus="active"フィルタ別名の定義であり別概念のため、
# そちらには結びつけない（statusの全体集合はREAL_STATUSES）。
# 「pendingが混ざりうるのは_IS_LIVE側の分岐のみ（_HOTの2つ目の分岐は
# status='in_progress'を要求するため、pending行はheartbeatが生きている
# 場合にしか_HOTを満たさない）」。
_WORKING_ELIGIBLE_STATUSES = ("in_progress", "pending")
_WORKING_ELIGIBLE_STATUS = f"a.status IN ({_sql_in_list(_WORKING_ELIGIBLE_STATUSES)})"

_WORKING_WHERE = f"""
    {_WORKING_ELIGIBLE_STATUS}
    AND {_HOT}
"""

# backlog節の母集団条件。「未完了で、working節に載らなかったもの」。
# statusはactivity_service.REAL_STATUSESから'completed'を除いたもの
# （手書きリテラルにすると、将来REAL_STATUSESに新statusが増えても
# ここが追随せず4節すべてから静かに漏れる）。
# 除外側は_HOT単体ではなく「working対象statusかつ_HOT」の否定にする。
# snoozed/shelvedはそもそもworkingのstatus条件を満たさないため、この2状態は
# heartbeatの生死に関わらず常にbacklog側に残る（_HOT単体をNOTすると、
# heartbeatだけ生きているsnoozed/shelvedがworking・backlogどちらの
# 条件も満たさず消えてしまう）。
_BACKLOG_STATUSES = REAL_STATUSES - {"completed"}
_BACKLOG_WHERE = f"""
    a.status IN ({_sql_in_list(_BACKLOG_STATUSES)})
    AND NOT ({_WORKING_ELIGIBLE_STATUS} AND {_HOT})
"""

# by_statusの内訳表示専用。期限切れsnoozed（updated_atがSNOOZE_DURATION_DAYSを超過）は
# pending相当として数える（モジュールdocstring通り書き込みは行わず、表示時の評価のみ）。
# _BACKLOG_WHERE側の母集団条件は変えない（snoozed/shelvedの母集団所属はそのまま）。
# :nowは呼び出し元が1回だけ計算した基準時刻（本関数の`now`引数）を使う。'now'リテラルの
# 直書きはgenerated_at等との基準時刻ずれを生むため使わない（モジュールdocstring参照）。
_DISPLAY_STATUS_FOR_BACKLOG = (
    f"CASE WHEN a.status = 'snoozed' AND a.updated_at <= datetime(:now, '-{SNOOZE_DURATION_DAYS} days')"
    " THEN 'pending' ELSE a.status END"
)


def _invalid_parameter(message: str) -> dict:
    return {"error": {"code": "INVALID_PARAMETER", "message": message}}


def _extract_domains(tags: list[str]) -> list[str]:
    """タグ文字列リストから domain: 名前空間の name 部分だけを抜き出す。"""
    return [tag.split(":", 1)[1] for tag in tags if tag.startswith("domain:")]


def _days_since(timestamp_str: str, now: datetime) -> int:
    """`YYYY-MM-DD HH:MM:SS`（UTC）文字列から now までの経過日数を計算する。

    src/services/dashboard_service.py の _calc_elapsed_days と同じ床関数の意味になる
    （naive文字列にUTCを付与してnowとの差を取り、timedelta.daysで切り捨てる）。
    now は呼び出し元から渡す。get_overview 内で二度目の datetime.now() を
    読むと、generated_at・SQL側の:nowバインドと基準時刻がずれうるため
    （日跨ぎの瞬間に発生しうる不整合を避ける）。
    """
    ts = datetime.fromisoformat(timestamp_str).replace(tzinfo=UTC)
    return (now - ts).days


def _rows_to_items(conn: sqlite3.Connection, rows: list[sqlite3.Row], *, bool_fields: tuple[str, ...] = ()) -> list[dict]:
    """activitiesのrowsからitem配列を組み立てる（working/recently_done共通)。

    id集めてdomainsをバッチ合流し、id_rawへ正規化するまでの並びを1箇所にまとめる。
    bool_fieldsで指定した列はSQLite上0/1の整数で返るためboolへ変換する。
    """
    ids = [row["id"] for row in rows]
    tags_map = get_entity_tags_batch(conn, "activity_tags", "activity_id", ids)

    items = []
    for row in rows:
        item = row_to_dict(row)
        item["domains"] = _extract_domains(tags_map.get(item["id"], []))
        for field in bool_fields:
            item[field] = bool(item[field])
        strip_entity_id_inplace(item)
        items.append(item)
    return items


def _hot_params(hb_min: int, now: str) -> dict:
    return {"hb_min": hb_min, "now": now, "stalled_hours": STALLED_AFTER_HOURS}


def _collect_working_with_conn(conn: sqlite3.Connection, *, limit: int, hb_min: int, now: str) -> dict:
    """working節（今動いているもの）を集計する。

    heartbeat が生きているか、in_progress かつ max(updated_at, heartbeat) が
    STALLED_AFTER_HOURS 時間以内のアクティビティを対象にする。status='in_progress'
    は宣言であって実態ではないため、鮮度を掛けたものだけを載せる。
    """
    params = _hot_params(hb_min, now)

    total_count = conn.execute(
        f"SELECT COUNT(*) FROM activities a WHERE {_WORKING_WHERE}", params
    ).fetchone()[0]

    rows = conn.execute(
        f"""
        SELECT a.id, a.title, a.status,
               {_LAST_TOUCH} AS last_touch_at,
               CASE WHEN {_IS_LIVE} THEN 1 ELSE 0 END AS is_live,
               {_HOURS_SINCE_TOUCH} AS hours_since_touch,
               (SELECT COUNT(*) FROM ask_blocks ab
                 JOIN asks k ON k.id = ab.ask_id
                WHERE ab.activity_id = a.id AND k.status = 'open') AS open_ask_count
        FROM activities a
        WHERE {_WORKING_WHERE}
        ORDER BY is_live DESC, last_touch_at DESC
        LIMIT :limit
        """,
        {**params, "limit": limit},
    ).fetchall()

    items = _rows_to_items(conn, rows, bool_fields=("is_live",))

    return {"items": items, "count": len(items), "total_count": total_count}


def _collect_stalled_with_conn(conn: sqlite3.Connection, *, limit: int, hb_min: int, now: str) -> dict:
    """stalled節（進行中と宣言されたまま止まっているもの）を集計する。

    in_progressで、heartbeatが無く、STALLED_AFTER_HOURS時間触られていないもの。
    担い手のセッションが入れ替わると「誰かがやっている」という宣言だけが残るため、
    止まった時間と、最後に触ったセッションが終わっているかを添えて見せる。
    新しく止まった順（今日止まった作業が先）。statusは変えない（D#4506）。
    """
    params = _hot_params(hb_min, now)

    total_count = conn.execute(
        f"SELECT COUNT(*) FROM activities a WHERE {_STALLED_WHERE}", params
    ).fetchone()[0]

    rows = conn.execute(
        f"""
        SELECT a.id, a.title, a.status,
               {_LAST_TOUCH} AS last_touch_at,
               {_HOURS_SINCE_TOUCH} AS hours_idle,
               {_SESSION_ENDED} AS session_ended,
               (SELECT COUNT(*) FROM ask_blocks ab
                 JOIN asks k ON k.id = ab.ask_id
                WHERE ab.activity_id = a.id AND k.status = 'open') AS open_ask_count
        FROM activities a
        WHERE {_STALLED_WHERE}
        ORDER BY last_touch_at DESC, a.id DESC
        LIMIT :limit
        """,
        {**params, "limit": limit},
    ).fetchall()

    items = _rows_to_items(conn, rows)
    for item in items:
        if item["session_ended"] is not None:
            item["session_ended"] = bool(item["session_ended"])

    return {"items": items, "count": len(items), "total_count": total_count}


def _collect_recently_done_with_conn(conn: sqlite3.Connection, *, days: int, limit: int, now: str) -> dict:
    """recently_done節（最近終わったもの）を集計する。

    completedかつupdated_atがdays日以内のアクティビティが対象。days日より
    古いcompletedはこの節にもbacklogにも現れない（仕様。backlog母集団は
    完了系statusを含まないため）。activitiesに完了時刻カラムは無いため、
    完了日時はupdated_atで近似する（caveat: 完了済みアクティビティを後から
    編集するとupdated_atがbumpされ再浮上する。件数を「今週の完了数」として
    語らないこと）。
    """
    where = "a.status = 'completed' AND a.updated_at >= datetime(:now, '-' || :days || ' days')"
    params = {"days": days, "now": now}

    total_count = conn.execute(
        f"SELECT COUNT(*) FROM activities a WHERE {where}", params
    ).fetchone()[0]

    rows = conn.execute(
        f"""
        SELECT a.id, a.title, a.status, a.updated_at,
               CAST(julianday(:now) - julianday(a.updated_at) AS INTEGER) AS days_ago
        FROM activities a
        WHERE {where}
        ORDER BY a.updated_at DESC, a.id DESC
        LIMIT :limit
        """,
        {**params, "limit": limit},
    ).fetchall()

    items = _rows_to_items(conn, rows)

    return {"items": items, "count": len(items), "total_count": total_count}


def _collect_backlog_with_conn(conn: sqlite3.Connection, *, hb_min: int, now: str) -> dict:
    """backlog節（それ以外の残り）を集計する。件数と内訳のみで個別アクティビティは返さない。

    集計軸はdomain:タグ。tag-cleanupでdomainタグを統合すると別名と正規名に票が
    割れるため、canonical解決してから数える（get_active_domains_with_connは
    canonical解決していないが、本ツールだけ意図的に解決する）。
    """
    params = _hot_params(hb_min, now)

    total_count = conn.execute(
        f"SELECT COUNT(*) FROM activities a WHERE {_BACKLOG_WHERE}", params
    ).fetchone()[0]

    by_status: dict[str, int] = {}
    for row in conn.execute(
        f"""
        SELECT {_DISPLAY_STATUS_FOR_BACKLOG} AS status, COUNT(*) AS c
        FROM activities a WHERE {_BACKLOG_WHERE} GROUP BY status
        """,
        params,
    ).fetchall():
        by_status[row["status"]] = row["c"]

    by_domain_rows = conn.execute(
        f"""
        SELECT COALESCE(ct.name, t.name) AS domain, COUNT(DISTINCT a.id) AS c
        FROM activities a
        JOIN activity_tags at ON at.activity_id = a.id
        JOIN tags t          ON t.id = at.tag_id
        LEFT JOIN tags ct    ON ct.id = t.canonical_id
        WHERE {_BACKLOG_WHERE}
          AND COALESCE(ct.namespace, t.namespace) = 'domain'
        GROUP BY domain
        ORDER BY c DESC, domain ASC
        """,
        params,
    ).fetchall()
    by_domain = [{"domain": row["domain"], "count": row["c"]} for row in by_domain_rows]

    no_domain_count = conn.execute(
        f"""
        SELECT COUNT(*) FROM activities a
        WHERE {_BACKLOG_WHERE}
          AND NOT EXISTS (
            SELECT 1 FROM activity_tags at
            JOIN tags t       ON t.id = at.tag_id
            LEFT JOIN tags ct ON ct.id = t.canonical_id
            WHERE at.activity_id = a.id
              AND COALESCE(ct.namespace, t.namespace) = 'domain')
        """,
        params,
    ).fetchone()[0]

    return {
        "total_count": total_count,
        "stale_in_progress_count": by_status.get("in_progress", 0),
        "by_status": by_status,
        "by_domain": by_domain,
        "no_domain_count": no_domain_count,
    }


def _fetch_asks_with_guaranteed_meta(*, page_limit: int, **base_kwargs) -> dict:
    """base_kwargsに合致するaskを取得し、kind="meta"のものはページの表示上限
    （page_limit）に関わらず必ず含める（メタask常時表示）。

    base_kwargsはask_service.get_asksへそのまま渡すフィルタ（status="open"や
    triage_pending_only=True等）。kindは指定しない（既存の全kind混在取得を
    そのまま使う）。メタask専用に_MAX_LIMIT件までの取得を別途行い、idで
    dedupしてから先頭に配置する。

    total_countはページ側の呼び出しが返すtotal_count（kindで絞っていない
    SELECT COUNT(*)であり、既にメタも含む母集団全体の件数）のみを使う。
    メタ専用取得側の件数をここへ加算しない。加算すると、ページ
    （page_limit件、kind混在）にメタが偶然含まれるかどうかでtotal_countが
    page_limitの値ごとに変動してしまい、「件数はlimitに依らない」という
    既存の設計思想（triage_pending_countの元々の実装意図）を壊す。
    """
    page = ask_service.get_asks(limit=page_limit, **base_kwargs)
    if "error" in page:
        return page
    meta = ask_service.get_asks(kind="meta", limit=_MAX_LIMIT, **base_kwargs)
    if "error" in meta:
        return meta

    meta_ids = {ask["id_raw"] for ask in meta["asks"]}
    deduped_page = [ask for ask in page["asks"] if ask["id_raw"] not in meta_ids]
    asks = meta["asks"] + deduped_page  # メタを先頭に

    return {"asks": asks, "total_count": page["total_count"]}


def _format_ask_item(ask: dict, now: datetime) -> dict:
    """ask_service.get_asksが返す1件から、awaiting_human表示用のitemを組み立てる。

    items・triage_pending_items共通の整形ロジック（両方とも同じask形状を
    受け取るため）。
    """
    first_seen_at = ask["first_seen_at"]
    return {
        "id_raw": ask["id_raw"],
        "question": ask["question"],
        "kind": ask["kind"],
        "choices": ask.get("choices"),
        "occurrence_count": ask["occurrence_count"],
        "first_seen_at": first_seen_at,
        "days_open": _days_since(first_seen_at, now),
        "domains": _extract_domains(ask.get("tags", [])),
        "blocks": ask.get("blocks", []),
        **{k: ask[k] for k in ("due_on", "order_reason", "later_records") if ask.get(k)},
    }


def _collect_goal_human_conditions(conn: sqlite3.Connection, *, limit: int, now: datetime) -> dict:
    """担い手がhumanでopenのgoal条件を、条件1件につき1行で列挙する。判定済み
    goalの条件は数えない。人待ちの正本はこの条件で、条件に束縛されたopenのaskは
    itemsに出さない（_collect_awaiting_human）。条件がaskに束縛されていれば、答えるための
    askのidをaskに添える。

    goalには複数activityが属しうるため、条件単位に集約する。未完了
    （completed・shelved以外）のactivityが1件でもあればwaiting、属するactivityが
    全てcompleted・shelvedか、属するactivityが1件も無い（activityの削除で
    goal_activitiesが空になった）ならstale（作業は閉じたのにgoalが未判定）。
    activityは1件だけ添える（waitingは未完了のうち最小id、staleは最小id、
    属するactivityが無ければNone）。経過日数は条件を作った時刻（開き直した
    条件は最後に満たした時刻）から数える（wait_evidence_service.HUMAN_WAIT_SINCE_SQL。
    askを結ぶ・noteを直すといった待ちが続いたままの操作では数え直さない）。どちらも古い順。total_countはlimitに依らない。
    """
    finished = {"completed", "shelved"}
    rows = conn.execute(
        """
        SELECT gc.id AS cond_id, gc.statement, """ + wait_evidence_service.HUMAN_WAIT_SINCE_SQL + """ AS since,
               gc.bound_type, gc.bound_id,
               g.handle AS goal_handle,
               a.id AS act_id, a.title, a.status
        FROM goal_conditions gc
        JOIN goals g ON g.id = gc.goal_id
        LEFT JOIN goal_activities ga ON ga.goal_id = gc.goal_id
        LEFT JOIN activities a ON a.id = ga.activity_id
        WHERE """ + wait_evidence_service.HUMAN_WAIT_CONDITION_WHERE + """
        ORDER BY since ASC, gc.id ASC, a.id ASC
        """
    ).fetchall()

    by_cond: dict[int, list[sqlite3.Row]] = {}
    for r in rows:
        by_cond.setdefault(r["cond_id"], []).append(r)
    later = wait_evidence_service.later_records_for_conditions(conn, list(by_cond))

    sections: dict[str, list[dict]] = {"waiting": [], "stale": []}
    for group in by_cond.values():  # dictは挿入順 = 古い順
        live = [r for r in group if r["act_id"] is not None and r["status"] not in finished]
        r = (live or group)[0]
        activity = None
        if r["act_id"] is not None:
            activity = {"id": r["act_id"], "title": r["title"], "status": r["status"]}
            strip_entity_id_inplace(activity)
        item = {
            "id": r["cond_id"],
            "statement": r["statement"],
            "goal_handle": r["goal_handle"],
            "days_open": _days_since(r["since"], now),
            "activity": activity,
        }
        if r["bound_type"] == "ask":
            ask_ref = {"id": r["bound_id"]}
            strip_entity_id_inplace(ask_ref)
            item["ask"] = ask_ref
        if r["cond_id"] in later:
            item["later_records"] = later[r["cond_id"]]
        strip_entity_id_inplace(item)
        sections["waiting" if live else "stale"].append(item)

    return {
        key: {"items": items[:limit], "count": len(items[:limit]), "total_count": len(items)}
        for key, items in sections.items()
    }


def _collect_awaiting_human(*, limit: int, now: datetime) -> dict:
    """awaiting_human節（人間の裁定待ちで止まっているもの）を集計する。

    itemsの抽出条件はstatus='open'で、人待ちとして数えるgoalの人の条件に束縛されていないもの
    （束縛されたaskの待ちは、条件としてgoal_human_waiting/staleに出す）。status='answered' AND triage IS NULL
    （トリアージ未了）はtriage_pending_countとして件数を返すのに加え、
    triage_pending_itemsとしてタイトル（question）付きの一覧も返す
    （件数だけでは何を捌くべきか分からず、人間が既に答えた内容を思い出す
    手段がないため）。残っているのはpromote/dismissという処理側の仕事だが、
    その判断材料としてquestion等を見せる。

    kind="meta"のaskは、items・triage_pending_itemsいずれにおいても表示上限
    （limit）を超えて他のaskが多数存在していても必ず含め、両配列内で非メタ
    askより先頭に配置する（_fetch_asks_with_guaranteed_meta参照）。

    human_waitingは本人が答える件数（human_queue.human_waiting。作業ボード・askの一覧と同じ数）。
    itemsとgoal_human_*は出し方の都合で分けているので、足した数は件数と一致しないことがある。

    kindフィールドは"ask"/"meta"の固定enumとして型付けしない（将来"decision"
    が増える設計変更を型定義の変更なしに受け入れるため）。
    """
    # 人待ちの正本はgoalの人の条件。条件に束縛されたopenのaskはgoal_human_waiting/staleの側で
    # 出すので、itemsには条件に束縛されていないaskだけを出す。人に聞くほどではないaskは出さない
    raw = _fetch_asks_with_guaranteed_meta(page_limit=limit, status="open", unbound_only=True, for_human=True, order="importance")
    if "error" in raw:
        return raw
    pending = _fetch_asks_with_guaranteed_meta(
        page_limit=limit, status=None, triage_pending_only=True
    )
    if "error" in pending:
        return pending

    items = [_format_ask_item(ask, now) for ask in raw["asks"]]
    triage_pending_items = [_format_ask_item(ask, now) for ask in pending["asks"]]

    conn = get_connection()
    try:
        goal_human = _collect_goal_human_conditions(conn, limit=limit, now=now)
        waiting = human_queue.human_waiting(conn)
    finally:
        conn.close()

    section = {
        "human_waiting": waiting,
        "items": items,
        "count": len(items),
        "total_count": raw["total_count"],
        "triage_pending_count": pending["total_count"],
        "triage_pending_items": triage_pending_items,
        "goal_human_waiting": goal_human["waiting"],
        "goal_human_stale": goal_human["stale"],
    }
    has_later = any(
        "later_records" in item
        for item in [*items, *goal_human["waiting"]["items"], *goal_human["stale"]["items"]]
    )
    if has_later:
        section["later_records_hint"] = wait_evidence_service.HINT
    return section


def get_overview(days: int = DEFAULT_DAYS, limit: int = DEFAULT_LIMIT) -> dict:
    """5節（working / stalled / recently_done / awaiting_human / backlog）を集計して返す。

    副作用ゼロ。activity_service.get_activitiesが持つ「期限切れsnoozedの
    自動復活」は行わない。

    limitは入口で上限側のみ100に丸める（ask_service.get_asksが内部で黙って
    100に切るため、丸めないとawaiting_human節だけ他節と件数が食い違う）。
    limit<1・days<1は丸めずにINVALID_PARAMETERで弾く（activity_service.
    get_activitiesの既存挙動に揃える）。heartbeatのタイムアウトは引数にせず、
    src.config.HEARTBEAT_TIMEOUT_MINUTESの実効値をそのまま使う。

    Returns:
        成功時: {"generated_at", "params", "working", "stalled", "recently_done",
                 "awaiting_human", "backlog"}
        失敗時: {"error": {"code": "INVALID_PARAMETER" | "DATABASE_ERROR", "message": str}}
    """
    if days < 1:
        return _invalid_parameter(f"days must be positive, got {days}")
    if limit < 1:
        return _invalid_parameter(f"limit must be positive, got {limit}")
    limit = min(limit, _MAX_LIMIT)

    hb_min = HEARTBEAT_TIMEOUT_MINUTES
    # generated_at・SQL側の:nowバインド・awaiting_human.items[].days_openを
    # 同じ基準時刻にする。個別にdatetime.now()するとその間の実時間経過分だけ
    # 理論上ずれうるため、1回だけ計算して使い回す（now_strはSQL・generated_at用、
    # nowはPython側でdays_openを計算する_days_since用）。
    now = datetime.now(UTC)
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")

    conn = get_connection()
    try:
        working = _collect_working_with_conn(conn, limit=limit, hb_min=hb_min, now=now_str)
        stalled = _collect_stalled_with_conn(conn, limit=limit, hb_min=hb_min, now=now_str)
        recently_done = _collect_recently_done_with_conn(conn, days=days, limit=limit, now=now_str)
        backlog = _collect_backlog_with_conn(conn, hb_min=hb_min, now=now_str)
        fix_checks = fix_check_service.summary(conn, now)
    except Exception as e:
        return {"error": {"code": "DATABASE_ERROR", "message": str(e)}}
    finally:
        conn.close()

    try:
        with wait_evidence_service.shared_index():
            awaiting_human = _collect_awaiting_human(limit=limit, now=now)
    except Exception as e:
        return {"error": {"code": "DATABASE_ERROR", "message": str(e)}}
    if "error" in awaiting_human:
        return awaiting_human

    return {
        "generated_at": now_str,
        "params": {
            "days": days,
            "limit": limit,
            "heartbeat_timeout_minutes": hb_min,
            "stalled_after_hours": STALLED_AFTER_HOURS,
        },
        "working": working,
        "stalled": stalled,
        "recently_done": recently_done,
        "awaiting_human": awaiting_human,
        "backlog": backlog,
        **({"fix_checks": fix_checks} if fix_checks else {}),
    }
