"""アクティビティ一覧（作業中・優先の階層、goal束縛の子のツリー、未表示の内訳）の組み立て。

check_in応答の env.dashboard になる表示用markdown。
"""
from datetime import UTC, datetime

from src import config
from src.services import session_registry_service
from src.services.activity_service import (
    get_active_activities_by_tag_with_conn,
    get_active_domains_with_conn,
    get_pinned_active_activities_with_conn,
)
from src.services.ask_constants import minor_ask_sql

_RECENT_CREATED_HOURS = 24
_PIN_MARK = "\U0001f4cc"
_NEW_MARK = "\U0001f195"
_CHILD_MARK_FAILED = "✕"  # ✕
_CHILD_MARK_WAITING = "◷"  # ◷
_CHILD_MARK_READY = "▷"  # ▷
_CHILD_MARK_ACHIEVED = "✓"  # ✓
_LEGEND_LINE = (
    f"{_CHILD_MARK_ACHIEVED}達成 {_CHILD_MARK_READY}着手できる "
    f"{_CHILD_MARK_WAITING}待ち {_CHILD_MARK_FAILED}失敗"
)


def format_readable_id(id_int: int, title: str | None) -> str:
    """一覧の行に出す `#NNN {title}` 形式の文字列を返す（タイトルが無ければ `#NNN`）。"""
    if title:
        return f"#{id_int} {title}"
    return f"#{id_int}"


def _calc_elapsed_days(updated_at_str: str) -> int:
    """updated_atからの経過日数を計算する。"""
    try:
        updated = datetime.fromisoformat(updated_at_str).replace(tzinfo=UTC)
        now = datetime.now(UTC)
        return (now - updated).days
    except (ValueError, TypeError):
        return 0


def _get_unresolved_deps(conn, activity_ids: list[int]) -> dict[int, list[dict]]:
    """アクティビティIDリストに対し、未完了の依存先を一括取得する。

    Returns:
        {dependent_id: [{"id": int, "title": str, "status": str}, ...], ...}
    """
    if not activity_ids:
        return {}
    placeholders = ",".join("?" * len(activity_ids))
    rows = conn.execute(
        f"""SELECT ad.dependent_id, a.id, a.title, a.status
            FROM activity_dependencies ad
            JOIN activities a ON a.id = ad.dependency_id
            WHERE ad.dependent_id IN ({placeholders})
              AND a.status != 'completed'""",
        tuple(activity_ids),
    ).fetchall()
    result: dict[int, list[dict]] = {}
    for r in rows:
        dep_id = r["dependent_id"]
        if dep_id not in result:
            result[dep_id] = []
        result[dep_id].append({"id": r["id"], "title": r["title"], "status": r["status"]})
    return result


def _get_created_ats(conn, activity_ids: list[int]) -> dict[int, str]:
    """アクティビティIDリストに対し、created_atを一括取得する。

    Returns:
        {activity_id: created_at, ...}
    """
    if not activity_ids:
        return {}
    placeholders = ",".join("?" * len(activity_ids))
    rows = conn.execute(
        f"SELECT id, created_at FROM activities WHERE id IN ({placeholders})",
        tuple(activity_ids),
    ).fetchall()
    return {r["id"]: r["created_at"] for r in rows}


def _is_recent_created(created_at_str: str, hours: int = _RECENT_CREATED_HOURS) -> bool:
    """created_atが指定時間以内かを判定する。"""
    try:
        created = datetime.fromisoformat(created_at_str).replace(tzinfo=UTC)
        now = datetime.now(UTC)
        return (now - created).total_seconds() < hours * 3600
    except (ValueError, TypeError):
        return False


def _fetch_children_by_parent(conn, parent_ids: list[int]) -> dict[int, list[dict]]:
    """activity束縛のgoal条件から、親activity_idごとの子の一覧を一括取得する。

    親子はgoal_conditionsのbound_type='activity' / bound_idで結ばれる
    （goalはparent_ids側のactivityに紐づくものだけを見る）。子自身の
    status（completed/snoozed/shelved等）は問わない（子の条件がopenな限り
    未完了として扱う）ため、all_active経由ではなくactivitiesを直接引く。

    Returns:
        {parent_id: [{"parent_id", "condition_id", "state", "child_id",
                      "child_title", "child_status", "child_updated_at",
                      "child_last_heartbeat_at"}, ...]（condition_id昇順）, ...}
    """
    if not parent_ids:
        return {}
    placeholders = ",".join("?" * len(parent_ids))
    rows = conn.execute(
        f"""
        SELECT ga.activity_id AS parent_id, gc.id AS condition_id, gc.state AS state,
               gc.bound_id AS child_id, c.title AS child_title,
               c.status AS child_status, c.updated_at AS child_updated_at,
               c.last_heartbeat_at AS child_last_heartbeat_at
        FROM goal_activities ga
        JOIN goal_conditions gc ON gc.goal_id = ga.goal_id AND gc.bound_type = 'activity'
        JOIN activities c ON c.id = gc.bound_id
        WHERE ga.activity_id IN ({placeholders})
        ORDER BY gc.id
        """,
        tuple(parent_ids),
    ).fetchall()
    result: dict[int, list[dict]] = {}
    for r in rows:
        result.setdefault(r["parent_id"], []).append(dict(r))
    return result


def _inherit_freshness_from_children(
    all_active: list[dict], children_by_parent: dict[int, list[dict]]
) -> None:
    """親の行のupdated_at・statusを、条件がopenの子の進みで引き上げる（行をその場で書き換える）。

    子のcheck_inやheartbeatは親の行を更新しない。openな子は親の下にしか出さない
    ため、引き上げないと担い手のいない親が鮮度切れやpendingで階層2から落ちたとき、
    動いている子までまとめて一覧から消える。実効の更新時刻は親自身と、条件が
    openかつ子自身が終了していない（pending/in_progress）子のupdated_at・
    last_heartbeat_atのうち最新（いずれもSQLiteの'YYYY-MM-DD HH:MM:SS'形式
    なので文字列で比べられる）。その子にin_progressが1件でもあれば親も
    in_progressとして扱う。書き換えた値は階層判定に限らず、この一覧の組み立て
    全体（並び順・未表示の例示）で使われる。子の値はDBの行から読むため引き継ぎは
    1段だけで、孫の進みは祖父に伝わらない。
    """
    for a in all_active:
        open_children = [
            c
            for c in children_by_parent.get(a["id"], [])
            if c["state"] == "open" and c["child_status"] in ("pending", "in_progress")
        ]
        if not open_children:
            continue
        a["updated_at"] = max(
            [a["updated_at"] or ""]
            + [c["child_updated_at"] or "" for c in open_children]
            + [c["child_last_heartbeat_at"] or "" for c in open_children]
        )
        if any(c["child_status"] == "in_progress" for c in open_children):
            a["status"] = "in_progress"


def _classify_children(
    conn, child_ids: list[int], unresolved_deps: dict[int, list[dict]]
) -> dict[int, str | None]:
    """未完了（open状態）の子1件ごとに、一覧表示用の状態記号を決める。

    決定事項「止まっている子を『待ち』と『着手できる』に分ける」の判定を
    そのまま実装する（check_inのattention判定・_stalled_hintは変更しない、
    別物として並存させる）。子自身のgoal（あれば）の判定結果・open ask・
    heartbeatの3種を子ごとに1回ずつのバッチ問い合わせでまとめて読む。
    depends_onの未完了はunresolved_depsを呼び出し元（blocked_by meta行の
    組み立てと共有するids_for_metaのバッチ問い合わせ）からそのまま受け取り、
    ここで再度問い合わせない。

    Returns:
        {child_id: "✕"|"◷"|"▷"|None, ...}（Noneは無印＝動いている）
    """
    if not child_ids:
        return {}
    placeholders = ",".join("?" * len(child_ids))
    rows = conn.execute(
        f"""
        SELECT a.id AS id,
               a.last_heartbeat_at AS last_heartbeat_at,
               CAST(
                   (julianday('now') - julianday(MAX(a.updated_at, COALESCE(a.last_heartbeat_at, ''))))
                   * 24 * 60 AS INTEGER
               ) AS minutes_since,
               (
                   SELECT 1 FROM ask_blocks ab
                   JOIN asks ak ON ak.id = ab.ask_id
                   WHERE ab.activity_id = a.id AND ak.status = 'open' AND NOT {minor_ask_sql("ak")}
                   LIMIT 1
               ) AS has_open_ask,
               ga.goal_id AS own_goal_id,
               g.closed AS own_goal_closed,
               g.verdict AS own_goal_verdict
        FROM activities a
        LEFT JOIN goal_activities ga ON ga.activity_id = a.id
        LEFT JOIN goals g ON g.id = ga.goal_id
        WHERE a.id IN ({placeholders})
        """,
        tuple(child_ids),
    ).fetchall()

    own_goal_ids = sorted({r["own_goal_id"] for r in rows if r["own_goal_id"] is not None})
    human_wait_goal_ids: set[int] = set()
    if own_goal_ids:
        goal_placeholders = ",".join("?" * len(own_goal_ids))
        wait_rows = conn.execute(
            f"""
            SELECT DISTINCT goal_id FROM goal_conditions
            WHERE goal_id IN ({goal_placeholders}) AND actor IN ('human', 'external') AND state = 'open'
            """,
            tuple(own_goal_ids),
        ).fetchall()
        human_wait_goal_ids = {r["goal_id"] for r in wait_rows}

    marks: dict[int, str | None] = {}
    for r in rows:
        if r["own_goal_closed"] == 1 and r["own_goal_verdict"] == "failed":
            marks[r["id"]] = _CHILD_MARK_FAILED
            continue
        waiting = (
            bool(r["has_open_ask"])
            or (r["own_goal_id"] is not None and r["own_goal_id"] in human_wait_goal_ids)
            or r["id"] in unresolved_deps
        )
        if waiting:
            marks[r["id"]] = _CHILD_MARK_WAITING
            continue
        never_active = r["last_heartbeat_at"] is None
        stalled = (
            r["minutes_since"] is not None
            and r["minutes_since"] > config.HEARTBEAT_TIMEOUT_MINUTES
        )
        marks[r["id"]] = _CHILD_MARK_READY if (never_active or stalled) else None
    return marks


_DETERMINISTIC_RENDER_NOTICE = (
    "この一覧は CALM が決定論的に組み立てた表示用 markdown です。"
    "再フォーマットや優先順の再評価をせず、並び・階層・状態記号を保ったまま使ってください。"
    "ユーザーに示すときは行頭の#NNNを外し、タイトルだけを示してください。"
)


def _build_fixed_nav() -> str:
    """一覧セクション末尾の固定ナビを組み立てる。

    check_in（なければactivity-start経由で作成）への導線と、未表示の内訳
    （ドメイン別件数と例示）・過去の文脈の取得経路を案内する静的文。
    未表示の実際の内訳は`## 未表示`節（_build_undisplayed_lines）が別途出す
    ため、ここでは固定文言のみを返す。
    """
    return (
        "作業開始時は該当アクティビティにcheck_in（なければ作成 — activity-start）。"
        "未表示や過去の文脈はget_activities・search・get系で取得する。"
    )


_UNDISPLAYED_EXAMPLE_DOMAINS = 3


def _build_undisplayed_lines(
    undisplayed: list[dict], domains: list[dict], domain_pool: dict[int, list[dict]]
) -> list[str]:
    """末尾『未表示』節の行群を組み立てる。

    domainごとの件数と、そのdomainで最近更新された順に2件のタイトルを
    例示する。未表示のいるdomainが `_UNDISPLAYED_EXAMPLE_DOMAINS + 1` 件を
    超えるとき（まとめ行が2 domain以上を受け持つとき）だけ畳み、件数上位
    `_UNDISPLAYED_EXAMPLE_DOMAINS` 件は例示付きで出し、残りは名前と件数だけを
    件数降順で1行にまとめる（省略せず全domain分を載せる）。
    domainタグを持たない未表示activity（pin経由のみ）は、そのタグを持つ
    domainが無いため、どの内訳行にも現れない（見出しの総数には数えるが、
    domain単位の内訳の対象外という受容済みの隙間）。
    """
    if not undisplayed:
        return []
    undisplayed_ids = {a["id"] for a in undisplayed}
    groups: list[tuple[str, list[dict]]] = []
    for domain in domains:
        members = [a for a in domain_pool.get(domain["tag_id"], []) if a["id"] in undisplayed_ids]
        if members:
            groups.append((domain["name"], members))
    groups.sort(key=lambda g: len(g[1]), reverse=True)

    # 畳んでも残りが1 domainだけなら例示行と変わらないため、まとめ行は2 domain以上を受け持つときに限る
    fold = len(groups) > _UNDISPLAYED_EXAMPLE_DOMAINS + 1
    shown_groups = groups[:_UNDISPLAYED_EXAMPLE_DOMAINS] if fold else groups

    lines = [f"## 未表示 {len(undisplayed)}件"]
    for name, members in shown_groups:
        ordered = sorted(members, key=lambda a: a["updated_at"], reverse=True)
        examples = [a["title"] for a in ordered[:2]]
        suffix = " など" if len(members) > len(examples) else ""
        lines.append(f"- {name} {len(members)}件：{'、'.join(examples)}{suffix}")
    if fold:
        rest = groups[_UNDISPLAYED_EXAMPLE_DOMAINS:]
        summary = "、".join(f"{name} {len(members)}件" for name, members in rest)
        lines.append(f"- ほか{len(rest)} domain：{summary}")
    return lines


def _build_activities_section(conn, session_id: str | None = None) -> str:
    """アクティビティ一覧を組み立てる。

    階層 1「作業中（別セッション）」: heartbeat 中で自セッションでなく、
        打刻主セッションの生存が確認できるもの（session_registry_service.
        is_session_alive）。生存確認できない場合（別名ファイルにエントリが
        無い、プロセスが死んでいる等）は死亡側に倒し、階層 1 には出さない。
    階層 2「優先」: 階層 1 に入らなかった activity のうち、
        (in_progress かつ updated_at が config.TIER2_MAX_AGE_DAYS 日以内) または
        (pinned かつ updated_at が config.PIN_SURFACE_DECAY_DAYS 日以内) を集約し、
        pinned 先頭 → updated_at 降順で上位 `config.TIER2_MAX_ITEMS` 件（既定5、
        flat、topic 別グルーピングなし）。
        pinned が decay 日数を超えると階層 2 から外れる（pin 自体は残り、
        activity を touch すれば updated_at 更新により自動復帰する）。

    行フォーマット: `#id タイトル`（📌 は pinned 時のみ先頭、🆕 は階層 2 で
    24h 以内作成時のみ末尾）。blocked_by 未解決依存があるときのみ meta 行
    1 行を続ける（階層 2 のみ）。goal条件がactivity束縛の親には、未完了
    （open状態）の子を `|` `├-` `└-` で行の下にぶら下げ、行の末尾に子の
    内訳（✓達成数 ▷着手できる数 ◷待ち数 ✕失敗数のうち0件でないもの）を
    付ける。openな子は必ず親の下にのみ出すため階層 1・2 の候補プールから
    除外し、その代わり親の鮮度と状態をopenな子から引き継ぐ
    （_inherit_freshness_from_children）。束縛条件がsatisfied/waivedになった子（✓の内訳に数える分）は
    条件の充足と子自身のactivityの終了が別操作であるため除外しない
    （子が非completedのまま残っていれば通常のactivityと同じ基準で候補
    プールに残り、選ばれなければ未表示に数える）。

    末尾には『未表示』節（表示された親の下に出たopenな子は含まない）と
    凡例・固定文・固定ナビを付ける。active な activity が 1 件も無いとき
    は固定ナビだけを返す。

    重複排除: 上位階層に採用された activity は下位階層（および統計対象）から除外する。
    """
    domains = get_active_domains_with_conn(conn)

    seen_collect: set[int] = set()
    all_active: list[dict] = []
    domain_pool: dict[int, list[dict]] = {}
    for domain in domains:
        members = get_active_activities_by_tag_with_conn(conn, domain["tag_id"])
        domain_pool[domain["tag_id"]] = members
        for a in members:
            if a["id"] in seen_collect:
                continue
            seen_collect.add(a["id"])
            all_active.append(a)

    # pinned は active domain の有無と独立して存在しうるため、
    # domain が 0 件でも早期 return せず必ず pinned を引く。
    pinned_all = get_pinned_active_activities_with_conn(conn)
    pinned_ids = {a["id"] for a in pinned_all}
    for a in pinned_all:
        if a["id"] in seen_collect:
            continue
        seen_collect.add(a["id"])
        all_active.append(a)

    if not all_active:
        return _build_fixed_nav()

    all_active_ids = [a["id"] for a in all_active]
    children_by_parent = _fetch_children_by_parent(conn, all_active_ids)
    open_child_ids = sorted(
        {
            row["child_id"]
            for rows in children_by_parent.values()
            for row in rows
            if row["state"] == "open"
        }
    )
    # 除外するのはopenな子だけ（openな子は必ず親の下にツリー表示されるため、
    # 優先枠と二重に競合させない）。束縛条件がsatisfied/waivedになった子は、
    # 条件の充足と子自身のactivityの終了は別操作であるため状態問わず除外
    # しない。子自身が非completedのまま残っていれば、通常のactivityと同じ
    # 基準で候補プールに残り、選ばれなければ未表示に数える（状態を問わず
    # 除外すると、まだ動いている作業が一覧から消えてしまう）。
    child_ids_excluded_from_pool = set(open_child_ids)
    _inherit_freshness_from_children(all_active, children_by_parent)

    seen_ids: set[int] = set()

    # is_session_aliveはプロセス確認でpsサブプロセスを起動しうるため、同じ
    # last_heartbeat_session_idを持つ候補が複数あっても呼び出しは1回に抑える
    # （自セッション・鮮度切れの行は判定不要なので候補集合にも入れない）。
    # 子は自分の親の下にのみ出すため、heartbeat中でも階層1の候補から外す
    # （外さないと親の下と階層1に二重表示されうる）。
    tier1_candidates = [
        a
        for a in all_active
        if a["id"] not in child_ids_excluded_from_pool
        and a.get("is_heartbeat_active")
        and not (
            session_id is not None
            and a.get("last_heartbeat_session_id") == session_id
        )
    ]
    candidate_session_ids = {
        sid
        for a in tier1_candidates
        if (sid := a.get("last_heartbeat_session_id"))
    }
    alive_by_session_id = {
        sid: session_registry_service.is_session_alive(sid)
        for sid in candidate_session_ids
    }

    tier1: list[dict] = [
        a
        for a in tier1_candidates
        if alive_by_session_id.get(a.get("last_heartbeat_session_id"), False)
    ]
    for a in tier1:
        seen_ids.add(a["id"])

    # 階層 1 で消費済みの id はバッチ取得対象から外す。子（未完了分）の
    # blocked_by・🆕判定に使う分もここでまとめて引く。open_child_idsはこの
    # 集合の部分集合なので、_classify_childrenへ渡して問い合わせの重複を避ける。
    lower_ids = [a["id"] for a in all_active if a["id"] not in seen_ids]
    ids_for_meta = sorted(set(lower_ids) | set(open_child_ids))
    unresolved_deps = _get_unresolved_deps(conn, ids_for_meta)
    created_ats = _get_created_ats(conn, ids_for_meta)
    child_marks = _classify_children(conn, open_child_ids, unresolved_deps)

    tier2_pool = [
        a
        for a in all_active
        if a["id"] not in seen_ids
        and a["id"] not in child_ids_excluded_from_pool
        and (
            (
                a["status"] == "in_progress"
                and _calc_elapsed_days(a["updated_at"]) <= config.TIER2_MAX_AGE_DAYS
            )
            or (
                a["id"] in pinned_ids
                and _calc_elapsed_days(a["updated_at"]) <= config.PIN_SURFACE_DECAY_DAYS
            )
        )
    ]
    tier2_pool.sort(key=lambda a: (a["updated_at"], a["id"]), reverse=True)
    tier2_pool.sort(key=lambda a: 0 if a["id"] in pinned_ids else 1)
    tier2 = tier2_pool[:config.TIER2_MAX_ITEMS]
    for a in tier2:
        seen_ids.add(a["id"])

    displayed_ids = {a["id"] for a in tier1} | {a["id"] for a in tier2}
    # 未表示に数えなくてよいのは、実際にツリー行として出るopenな子だけ。
    # satisfied/waivedの子は行として出ないため、ここでの除外対象に含めない
    # （子自身が非completedのまま候補プールから漏れた場合は未表示に数える）。
    rendered_child_ids = {
        row["child_id"]
        for parent_id in displayed_ids
        for row in children_by_parent.get(parent_id, [])
        if row["state"] == "open"
    }

    undisplayed = [
        a for a in all_active if a["id"] not in seen_ids and a["id"] not in rendered_child_ids
    ]

    parts: list[str] = ["# アクティビティ一覧", ""]

    if tier1:
        tier1.sort(key=lambda a: (a["updated_at"], a["id"]), reverse=True)
        parts.append("## 作業中（別セッション）")
        for a in tier1:
            parts.extend(
                _render_activity_block(
                    a,
                    pinned_ids=pinned_ids,
                    created_ats=created_ats,
                    unresolved_deps=unresolved_deps,
                    children_by_parent=children_by_parent,
                    child_marks=child_marks,
                    include_meta=False,
                )
            )
        parts.append("")

    if tier2:
        parts.append("## 優先")
        for a in tier2:
            parts.extend(
                _render_activity_block(
                    a,
                    pinned_ids=pinned_ids,
                    created_ats=created_ats,
                    unresolved_deps=unresolved_deps,
                    children_by_parent=children_by_parent,
                    child_marks=child_marks,
                    include_meta=True,
                )
            )
        parts.append("")

    parts.extend(_build_undisplayed_lines(undisplayed, domains, domain_pool))
    if undisplayed:
        parts.append("")

    if tier1 or tier2:
        parts.append(_LEGEND_LINE)
        parts.append("")

    parts.append(_DETERMINISTIC_RENDER_NOTICE)
    parts.append("")
    parts.append(_build_fixed_nav())

    return "\n".join(parts) + "\n"


def _children_suffix(children: list[dict], child_marks: dict[int, str | None]) -> str:
    """親の行の末尾に付ける子の内訳（✓達成数 ▷着手できる数 ◷待ち数 ✕失敗数）を返す。

    並び順は_LEGEND_LINEと揃える（決定事項「一覧の状態記号は ✓ ▷ ◷ ✕ にする」）。
    0件のカテゴリは省く。子が1件も無い、またはどのカテゴリも0件のときは空文字列。
    """
    achieved = sum(1 for c in children if c["state"] in ("satisfied", "waived"))
    counts = {_CHILD_MARK_ACHIEVED: achieved, _CHILD_MARK_WAITING: 0, _CHILD_MARK_READY: 0, _CHILD_MARK_FAILED: 0}
    for c in children:
        if c["state"] != "open":
            continue
        mark = child_marks.get(c["child_id"])
        if mark in counts:
            counts[mark] += 1
    order = (_CHILD_MARK_ACHIEVED, _CHILD_MARK_READY, _CHILD_MARK_WAITING, _CHILD_MARK_FAILED)
    parts = [f"{sym}{n}" for sym in order if (n := counts[sym]) > 0]
    return ("  " + " ".join(parts)) if parts else ""


def _render_activity_block(
    a: dict,
    *,
    pinned_ids: set[int],
    created_ats: dict[int, str],
    unresolved_deps: dict[int, list[dict]],
    children_by_parent: dict[int, list[dict]],
    child_marks: dict[int, str | None],
    include_meta: bool,
) -> list[str]:
    """1 activity 分の行群（本体行 + 子のツリー）を返す。

    include_meta=True（階層 2）のときのみ blocked_by meta 行・🆕 マーカーを
    出す（階層 1 は従来どおり本体行のみ）。子のツリーは階層の別を問わず、
    未完了（open状態）の子だけを `|` `├-` `└-` で本体行の下にぶら下げる
    （子どうしのネストはしない＝子が親であっても孫は展開しない）。
    """
    aid = a["id"]
    pin_mark = f"{_PIN_MARK} " if aid in pinned_ids else ""
    display = format_readable_id(aid, a["title"])
    children = children_by_parent.get(aid, [])
    suffix = _children_suffix(children, child_marks)

    if include_meta:
        created_at_str = created_ats.get(aid, "")
        new_marker = (
            f" {_NEW_MARK}"
            if created_at_str and _is_recent_created(created_at_str)
            else ""
        )
        lines = [f"- {pin_mark}{display}{suffix}{new_marker}"]
        deps = unresolved_deps.get(aid, [])
        if deps:
            dep_titles = [f"{d['title']}({d['status']})" for d in deps]
            lines.append(f"   blocked_by: {', '.join(dep_titles)}")
    else:
        lines = [f"- {pin_mark}{display}{suffix}"]

    open_children = [c for c in children if c["state"] == "open"]
    if open_children:
        lines.append("  |")
        for i, c in enumerate(open_children):
            connector = "└-" if i == len(open_children) - 1 else "├-"  # └- / ├-
            mark = child_marks.get(c["child_id"])
            mark_prefix = f"{mark} " if mark else ""
            child_pin = f"{_PIN_MARK} " if c["child_id"] in pinned_ids else ""
            child_display = format_readable_id(c["child_id"], c["child_title"])
            lines.append(f"  {connector} {mark_prefix}{child_pin}{child_display}")
            child_deps = unresolved_deps.get(c["child_id"], [])
            if child_deps:
                dep_titles = [f"{d['title']}({d['status']})" for d in child_deps]
                lines.append(f"     blocked_by: {', '.join(dep_titles)}")
    return lines
