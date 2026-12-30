"""check_inのtier形（anchor/control/context/catalog/env）応答を収集・組み立てる。

全体予算（応答全体の字数切り詰め）はこのモジュールの責務に含めない。呼び出し側が
必要に応じて別途適用する。

収集した情報は、以下の5枠に分けて返す（中身が空の枠・キーは省く。ただし
anchor.activity・control.goal・env.coverage・env.sessionは常に置く）。

    anchor:  activity, pinned
    control: goal, previous_windows, title_check, confirm_still_happens, decisions_after_description, new_logs, asks,
             neighbor_asks, recent_settled_asks, orphan_asks, board_questions, decision_candidates, dependencies
    context: topics, activities, decisions, latest_log, materials
    catalog: logs, map
    env:     tag_notes, subjects, hints, coverage, session, flow_guide
"""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
from collections.abc import Callable
from typing import Literal, cast

from src.config import (
    ASK_ORPHAN_GRACE_SEC,
    CHECKIN_BUDGET_CHARS,
    CHECKIN_CONTROL_CAP_CHARS,
    CHECKIN_HARD_MAX_CHARS,
    CHECKIN_PINNED_MAX_ITEMS,
    CHECKIN_TAG_NOTES_CAP_CHARS,
)
from src.db import get_connection, row_to_dict
from src.infra import session_identity
from src.services import (
    activity_service,
    ask_handover_service,
    board_service,
    breach_service,
    condition_resolution,
    goal_service,
    hint_service,
    instruction_scope_service,
    premise_service,
    previous_window_service,
    repeat_question_service,
    response_budget,
    session_ledger_service,
    subject_service,
    validity_service,
)
from src.services.ask_service import get_pending_asks_with_conn
from src.services.checkin_queries import (
    _count_decisions_from_topics,
    _get_activities_overview,
    _get_decisions_after,
    _get_decisions_from_topics,
    _get_direct_relations,
    _get_logs_catalog_from_topics,
    _get_pinned_targets,
    _get_topics_info,
    _get_unpromoted_decision_candidates,
    _pinned_item_pointer,
)
from src.services.material_service import get_materials_by_relation_with_conn
from src.services.readable_id import strip_entity_id_inplace
from src.services.relation_service import _get_map_with_conn
from src.services.response_budget import (
    BudgetPolicy,
    CappedSection,
    CutStep,
    PinnedPolicy,
)
from src.services.signal_service import record_signal
from src.services.tag_service import (
    TagNotesReservation,
    _fold_pointer_text,
    cancel_tag_notes_reservation,
    confirm_tag_notes_reservation,
    get_entity_tags,
    release_folded_tag,
    reserve_tag_notes_for_injection,
)

logger = logging.getLogger(__name__)

# 件数の上限。どれも新しい順に並べたリストの後方（古い側）を切り捨てる。
RELATED_ACTIVITIES_MAX = 20
MATERIALS_MAX = 20
CATALOG_LOGS_MAX = 30
CATALOG_MAP_MAX = 30

# control.asksの上限。awaiting_answer/awaiting_triageを合わせて新しい順に数える。
ASKS_MAX = 5
ASK_ANSWER_BODY_MAX_CHARS = 300

# control.neighbor_asks / control.recent_settled_asksそれぞれの上限件数。
# 超えた分は件数（more）とget_asksへのポインタにする。
HANDOVER_ASKS_MAX = 3

# control.orphan_asksの案内。下の作業を止めていたaskが回答済みのまま、質問した窓も
# その作業の窓も残っていないとき、この作業を担う窓に引き取らせる。
_ORPHAN_ASKS_GUIDE = (
    "下の作業を止めていたaskに回答があり、質問した窓もその作業の窓も残っていない。"
    "人とやり取りしている窓ならこの窓で引き取る: 続きをやるなら止めていた作業にcheck_inして回答に沿って進め、"
    "答えを決定に残すならadd_decisions（answers_asks）、残さないならresolve_ask(action='triage')で閉じる。"
    "止めていた作業が閉じていれば、続ける作業へupdate_activity(move_asks_to)で付け替えてから捌く"
)


def _with_guide(frame: dict | None, guide: str) -> dict | None:
    if frame is None:
        return None
    return {**frame, "guide": guide}


# control.decision_candidatesの上限件数と、1件あたりのtitleの上限文字数。
# 超えた分は件数（more）に畳む。
DECISION_CANDIDATES_MAX = 3
DECISION_CANDIDATE_TITLE_MAX_CHARS = 60

_DECISION_CANDIDATES_GUIDE = (
    "記録役が退避した決定事項の候補で、まだ閉じていない。本文に明示的な承認があれば"
    "add_decisionsで決定事項にしてadd_relationで候補と結ぶ（同じ決定事項が既にあればそれと結ぶ）。"
    "合意でなかったならretractする。曖昧ならユーザーに確かめる。"
    "閉じると、残りの候補が次のcheck_inで出る。"
)

# control.title_check。作ったときの題が残って中身とずれるのを、作業に着手したAIに直させる。
_TITLE_CHECK_GUIDE = (
    "題が今の中身（説明・直近の経緯）と合っていなければ、update_activityのtitleで付け直す。"
    "題だけで何の作業か分かる35字以内にし、内輪の呼び名や内部の番号は使わない。"
    "頭の[作業][統合]などの種類の印は残し、[未合意]などの状態の印は当てはまらなくなっていたら外す。"
    "人が付けた題でもずれていれば直してよい（前の題は説明の末尾に残る）。"
    "言い回しの好みでは変えない。合っていれば何もしない。"
)

# control.decisions_after_description。説明だけを読んで、その後に決まったことを知らずに進めるのを防ぐ。
DECISIONS_AFTER_DESCRIPTION_MAX = 3
_DECISIONS_AFTER_DESCRIPTION_GUIDE = (
    "説明より後に決まったこと。食い違うところは決定に従い、get_decisionsで読んでから説明を書き直す"
)

# control.confirm_still_happens。別の窓や別の変更でもう直っている不具合を、もう一度直し始めるのを防ぐ。
_CONFIRM_STILL_HAPPENS_GUIDE = (
    "直し始める前に、今のコードでまだ起きるかを確かめる。もう起きなければ、直した変更を書いて閉じる"
)
_FIX_TITLE_RE = re.compile(r"直す|直し|修正|不具合|バグ|壊れ|\b(?:fix|bug)", re.IGNORECASE)

# control.dependenciesの上限。
DEPENDENCIES_MAX = 10

# control.new_logs（子を持つアクティビティで、前回のcheck_in以降に届いたログ）の上限件数と
# 1件あたりのtitleの上限文字数。超えた分は件数（more）とget_logsへのポインタにする。
NEW_LOGS_MAX = 5
NEW_LOG_TITLE_MAX_CHARS = 80
# moreのときnextに並べる、出しきれなかったログのidの上限（新しい順）
NEW_LOGS_POINTER_MAX = 10

# env.hintsの上限（即時配達hintのみ。7月仕様の値を踏襲）。
HINTS_MAX = 5

# セッション別のcheck_in初回呼び出し追跡（session_idキー、256セッションのLRUで追い出す）。
_greeted_sessions: dict[str, bool] = {}
_greeted_sessions_lock = threading.Lock()
_GREETED_SESSIONS_MAX = 256

_FLOW_GUIDE_COMPACT = (
    "深掘りの手がかり: 経緯の詳細はget_decisions・get_logsで辿れる（議論の経緯は"
    "logsにあることが多い）。キーワード探索はsearch、結果の本文取得はget_by_ids"
    "（search結果のチェリーピック・参照先の一括取得・IDで聞かれたときに使う）。"
    "長期的に参照し続けるエンティティ（ユビキタス言語のmaterial、方針を決める"
    "decision等）はadd_pinでピン留めする。関連構造の俯瞰はget_map、時系列の"
    "変遷はget_timelineで追える。supersedes・depends_onリレーション"
    "（add_relationで設定）は差し替えやブロッカーの管理に使う。"
)


def _consume_first_call_flag(session_id: str | None) -> bool:
    """このセッションでのcheck_in初回呼び出しならTrueを返し、以後はFalseにする。

    session_idが解決できない（None）場合は記録を読み書きせず、毎回Trueを返す。
    check_inが失敗したら_release_first_call_flagで戻す。
    """
    key = session_identity.delivery_key(session_id)
    if key is None:
        return True
    with _greeted_sessions_lock:
        if key in _greeted_sessions:
            return False
        session_identity.evict_for_new_key(_greeted_sessions, _GREETED_SESSIONS_MAX)
        _greeted_sessions[key] = True
        return True


def _release_first_call_flag(session_id: str | None) -> None:
    """_consume_first_call_flagで消費した初回の印を戻す（flow_guideを届けられなかったとき用）。"""
    key = session_identity.delivery_key(session_id)
    if key is None:
        return
    with _greeted_sessions_lock:
        _greeted_sessions.pop(key, None)


def _get_dependencies(conn: sqlite3.Connection, activity_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT a.id, a.title, a.status
           FROM activity_dependencies ad
           JOIN activities a ON a.id = ad.dependency_id
           WHERE ad.dependent_id = ?""",
        (activity_id,),
    ).fetchall()
    result = []
    for r in rows:
        item = {"id": r["id"], "title": r["title"], "status": r["status"]}
        strip_entity_id_inplace(item)
        result.append(item)
    return result


def _get_immediate_hints(conn: sqlite3.Connection, activity_id: int) -> list[hint_service.Hint]:
    """env.hintsに出す即時配達hintをHINTS_MAX件まで返す。日次クールダウンはここでは書かず、
    応答を届けられた後で、出したhintの分だけ書く（落としたhint・失敗したcheck_inで
    当日の再発火を止めないため）。"""
    hints = hint_service.get_hints_with_conn(conn, "activity", activity_id, apply_cooldowns=False)
    return [h for h in hints if h["delivery_hint"] == "immediate"][:HINTS_MAX]


def _cap_asks(conn: sqlite3.Connection, pending_asks: dict, activity_id: int) -> dict | None:
    """awaiting_answer/awaiting_triageを合わせて新しい順にASKS_MAX件へ絞る。

    6件目以降はmoreに件数、nextにget_asksへのポインタを付ける
    （黙って落とさない）。awaiting_triageの残った要素はanswer_bodyを
    ASK_ANSWER_BODY_MAX_CHARSで切り、answer_truncated: trueを付ける。問いを出した後に
    変わった決定があればchanged_since_askedを足す。
    """
    combined = [(item, "awaiting_answer") for item in pending_asks.get("awaiting_answer") or []]
    combined += [(item, "awaiting_triage") for item in pending_asks.get("awaiting_triage") or []]
    if not combined:
        return None
    combined.sort(key=lambda pair: pair[0].get("last_seen_at") or "", reverse=True)
    kept, overflow = combined[:ASKS_MAX], combined[ASKS_MAX:]

    result: dict = {"awaiting_answer": [], "awaiting_triage": []}
    for item, kind in kept:
        if kind == "awaiting_triage":
            item = dict(item)
            body = item.get("answer_body") or ""
            if len(body) > ASK_ANSWER_BODY_MAX_CHARS:
                item["answer_body"] = body[:ASK_ANSWER_BODY_MAX_CHARS]
                item["answer_truncated"] = True
        result[kind].append(item)
    premise_service.attach_to_answers(
        conn, result["awaiting_triage"], session_identity.delivery_key(session_identity.get_caller_session_id())
    )

    if overflow:
        result["more"] = len(overflow)
        result["next"] = [{"tool": "get_asks", "args": {"blocking_activity_id": activity_id}}]
    return result


def _cap_handover(items: list[dict], overflow: int, overflow_activity_ids: list[int]) -> dict | None:
    """隣の作業のask・最近決着したaskの枠を組み立てる。件数は取得側でHANDOVER_ASKS_MAX
    に絞り済みで、超過分は件数と、超過したaskを止めている作業ごとのget_asksへの
    ポインタにする（黙って落とさない）。回答本文は載せない。
    """
    if not items:
        return None
    result: dict = {"items": items}
    if overflow:
        result["more"] = overflow
        result["next"] = [
            {"tool": "get_asks", "args": {"blocking_activity_id": aid, "status": None}}
            for aid in overflow_activity_ids[:HANDOVER_ASKS_MAX]
        ]
    return result


def _has_child_activities(conn: sqlite3.Connection, activity_id: int) -> bool:
    """このアクティビティの判定前のgoalに、別のアクティビティ（子）へ結んだ条件があるか。

    同じgoalを共有するアクティビティ同士（set_goalのgoal_idで相乗りしたもの）は子に数えない。
    """
    row = conn.execute(
        """
        SELECT 1 FROM goal_activities ga
        JOIN goals g ON g.id = ga.goal_id AND g.closed = 0
        JOIN goal_conditions gc ON gc.goal_id = ga.goal_id
        WHERE ga.activity_id = ? AND gc.bound_type = 'activity' AND gc.bound_id IS NOT NULL
          AND gc.bound_id NOT IN (SELECT activity_id FROM goal_activities WHERE goal_id = ga.goal_id)
        LIMIT 1
        """,
        (activity_id,),
    ).fetchone()
    return row is not None


def _collect_new_logs(
    conn: sqlite3.Connection, activity: dict, topic_ids: list[int]
) -> tuple[dict | None, int | None]:
    """子を持つアクティビティについて、前回のcheck_in以降に届いたログを集める。

    「アクティビティに届いたログ」は、check_inがこのアクティビティのログとして出すものと同じ
    （直接関連するtopicに属する、取り消していないログ）。子の作業をするセッションは報告を
    そこへadd_logsで書く。

    読んだ位置（activities.last_read_log_id）は、読んだ時点のログ全体の最大のidにする。
    ログのidは書いた順に増えるので、「そのidより大きい」は「前回読んだ後に書かれた」になり、
    後からtopicを関連づけても、そのtopicの前回より前のログは届いたことにならない。
    位置がNULLなら、今の最大のidから数え始めるだけで何も出さない（初回に過去のログが溢れないため）。

    Returns: (control.new_logsに置く枠 | None, 読んだ位置を進める先のid | None)。
        子が無ければ (None, None)。
    """
    if not _has_child_activities(conn, activity["id"]):
        return None, None
    row = conn.execute("SELECT MAX(id) FROM discussion_logs").fetchone()
    latest_id = row[0] if row and row[0] is not None else 0
    last_read = activity.get("last_read_log_id")
    if last_read is None or not topic_ids:
        return None, latest_id
    placeholders = ",".join("?" * len(topic_ids))
    scope = f"""
        FROM discussion_logs l
        WHERE l.retracted_at IS NULL AND l.id > ? AND l.id <= ? AND l.id IN (
            SELECT r.source_id FROM relations r
            WHERE r.source_type = 'log' AND r.target_type = 'topic'
              AND r.relation_type = 'belongs_to' AND r.target_id IN ({placeholders})
        )
    """
    params = (last_read, latest_id, *topic_ids)
    total = conn.execute(f"SELECT COUNT(*) {scope}", params).fetchone()[0]
    if total == 0:
        return None, latest_id
    rows = conn.execute(
        f"SELECT l.id, l.title, substr(l.content, 1, 50) AS head, l.created_at {scope} ORDER BY l.id DESC LIMIT ?",
        (*params, NEW_LOGS_MAX + NEW_LOGS_POINTER_MAX),
    ).fetchall()
    items = []
    for r in rows[:NEW_LOGS_MAX]:
        title = r["title"] or r["head"] or ""
        item = {"id": r["id"], "title": title[:NEW_LOG_TITLE_MAX_CHARS], "created_at": r["created_at"]}
        strip_entity_id_inplace(item)
        items.append(item)
    block: dict = {"items": items}
    if total > NEW_LOGS_MAX:
        block["more"] = total - NEW_LOGS_MAX
        rest = [{"type": "log", "id": r["id"]} for r in rows[NEW_LOGS_MAX:]]
        block["next"] = {"tool": "get_by_ids", "args": {"items": rest}}
    return block, latest_id


def _advance_last_read_log(conn: sqlite3.Connection, activity_id: int, log_id: int) -> None:
    """読んだ位置を進める（戻さない）。失敗してもcheck_inは止めない。"""
    try:
        conn.execute(
            "UPDATE activities SET last_read_log_id = MAX(COALESCE(last_read_log_id, 0), ?) WHERE id = ?",
            (log_id, activity_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        logger.warning("Failed to advance last_read_log_id of activity %d", activity_id, exc_info=True)


def _cap_dependencies(dependencies: list[dict], activity_id: int):
    """DEPENDENCIES_MAX件へ絞る。超えた分は件数とget_mapへのポインタにする
    （黙って落とさない）。超過が無ければ素のリストのまま返す。
    """
    if not dependencies:
        return None
    kept, overflow = dependencies[:DEPENDENCIES_MAX], dependencies[DEPENDENCIES_MAX:]
    if not overflow:
        return kept
    return {
        "items": kept,
        "more": len(overflow),
        "next": [{"tool": "get_map", "args": {"entity_type": "activity", "entity_id": activity_id}}],
    }


def _build_decision_candidates(candidates: list[dict], total: int) -> dict | None:
    """閉じていない決定候補(取得側でDECISION_CANDIDATES_MAX件に絞り済み)に閉じ方の案内を付ける。

    総数が表示件数を超えるときはmoreに残りの件数を入れる（黙って落とさない）。
    """
    if not candidates:
        return None
    items = []
    for c in candidates:
        title = c["title"] or ""
        if len(title) > DECISION_CANDIDATE_TITLE_MAX_CHARS:
            title = title[:DECISION_CANDIDATE_TITLE_MAX_CHARS] + "…"
        item = {"id": c["id"], "title": title}
        strip_entity_id_inplace(item)
        items.append(item)
    result: dict = {"items": items, "guide": _DECISION_CANDIDATES_GUIDE}
    if total > len(items):
        result["more"] = total - len(items)
    return result


# 配信済みにせず毎回注入するnamespace。天井で畳んでも帳簿の対象にしない。
ALWAYS_INJECT_NAMESPACES = ["intent"]


def _decisions_after_description(
    conn: sqlite3.Connection, activity: dict, topic_ids: list[int], window: instruction_scope_service.Window
) -> dict | None:
    """説明を書いた後（書き換えの記録が無ければ作った後）に増えた決定の件数と、新しい3件の題。"""
    count, items = _get_decisions_after(
        conn, topic_ids, activity["description_updated_at"] or activity["created_at"], DECISIONS_AFTER_DESCRIPTION_MAX, window
    )
    if not count:
        return None
    return {"count": count, "latest": items, "guide": _DECISIONS_AFTER_DESCRIPTION_GUIDE}


def _is_fix(title: str, tags: list[str]) -> bool:
    """直しの作業か。原因を調べる作業（intent:debug）と、題が直しを指す実装の作業。"""
    return "intent:debug" in tags or ("intent:implement" in tags and bool(_FIX_TITLE_RE.search(title)))


def _collect_static(conn: sqlite3.Connection, activity_id: int, session_id: str | None) -> dict | None:
    """statusを変更する前に完結する読み取り。

    tag_notesはセッションの配信済みに仮登録して集める（返り値のtag_notes_reservation）。
    last_injected_atの書き込みは応答を届けられた後で行い、失敗したら仮登録を外す。
    activityが見つからない場合はNoneを返す。
    """
    row = conn.execute("SELECT * FROM activities WHERE id = ?", (activity_id,)).fetchone()
    if row is None:
        return None
    activity = row_to_dict(row)
    tags = get_entity_tags(conn, "activity_tags", "activity_id", activity_id)

    direct = _get_direct_relations(conn, "activity", activity_id)
    related_topics = _get_topics_info(conn, direct["topic"])
    related_activities = _get_activities_overview(conn, direct["activity"])
    dependencies = _get_dependencies(conn, activity_id)
    pinned_targets = _get_pinned_targets(conn, activity_id)
    decision_candidates = _build_decision_candidates(
        *_get_unpromoted_decision_candidates(conn, activity_id, direct["topic"], DECISION_CANDIDATES_MAX)
    )
    board_questions = board_service.open_questions_for_checkin(
        conn, activity_id, direct["topic"], session_id
    )

    materials = get_materials_by_relation_with_conn(conn, activity_id, limit=MATERIALS_MAX)
    window = instruction_scope_service.Window.of(conn, session_id, activity_id=activity_id)
    recent_decisions = _get_decisions_from_topics(conn, direct["topic"], window)
    # 話題をまたいで効く、この窓のリポジトリに限った人の決まり
    repo_rules = instruction_scope_service.repo_rules(conn, window, [d["id_raw"] for d in recent_decisions])
    for item in repo_rules["items"] if repo_rules else []:
        strip_entity_id_inplace(item)
    latest_log, logs_catalog_full = _get_logs_catalog_from_topics(conn, direct["topic"])

    total_decisions = _count_decisions_from_topics(conn, direct["topic"])
    total_materials_row = conn.execute(
        """SELECT COUNT(*) FROM relations r
           JOIN materials m ON m.id = r.target_id
           WHERE r.source_type = 'activity' AND r.source_id = ? AND r.target_type = 'material'
             AND m.retracted_at IS NULL""",
        (activity_id,),
    ).fetchone()
    total_materials = total_materials_row[0] if total_materials_row else 0
    total_logs = (1 if latest_log else 0) + len(logs_catalog_full)
    new_logs, read_up_to = _collect_new_logs(conn, activity, direct["topic"])

    catalog_map_full = _get_map_with_conn(conn, "activity", activity_id, min_depth=1, max_depth=2)
    # 作業に関わる機械・repoの現行の事実（タグnotesに書かれていた環境の事実の置き場）
    subjects = subject_service.subjects_for_activity_with_conn(conn, activity_id)

    # 終わりの日を過ぎた・版の古い記録に1行添える
    for kind, rows in (
        ("decision", [*recent_decisions, *pinned_targets.get("decisions", [])]),
        ("log", [*([latest_log] if latest_log else []), *logs_catalog_full[:CATALOG_LOGS_MAX], *(new_logs or {}).get("items", []),
                 *pinned_targets.get("logs", [])]),
        ("material", [*materials, *pinned_targets.get("materials", [])]),
    ):
        validity_service.attach(conn, rows, kind)

    # 仮登録は読み取りの最後に行う（ここより前で例外が出たとき、外す控えが呼び出し側に
    # 渡らないまま登録だけが残らないように）
    tag_notes_reservation = reserve_tag_notes_for_injection(
        conn, tags, session_id=session_id, always_inject_namespaces=ALWAYS_INJECT_NAMESPACES
    )

    return {
        "activity": activity,
        "tags": tags,
        "tag_notes": tag_notes_reservation.notes or [],
        "tag_notes_reservation": tag_notes_reservation,
        "subjects": subjects,
        "related_topics": related_topics,
        "related_activities": related_activities[:RELATED_ACTIVITIES_MAX],
        "dependencies": dependencies,
        "pinned_targets": pinned_targets,
        "decision_candidates": decision_candidates,
        "board_questions": board_questions,
        "decisions_after_description": _decisions_after_description(conn, activity, direct["topic"], window),
        "materials": materials,
        "recent_decisions": recent_decisions,
        "repo_rules": repo_rules,
        "latest_log": latest_log,
        "logs_catalog": logs_catalog_full[:CATALOG_LOGS_MAX],
        "new_logs": new_logs,
        "read_up_to": read_up_to,
        "catalog_map": catalog_map_full[:CATALOG_MAP_MAX],
        "coverage": {
            "decisions": f"{len(recent_decisions)}/{total_decisions}",
            "materials": f"{len(materials)}/{total_materials}",
            "logs": f"{1 if latest_log else 0}/{total_logs}",
        },
    }


def _transition_status(activity_id: int, activity: dict) -> None:
    """statusがin_progress以外ならin_progressへ更新する（completed等も再オープン）。

    update_activityは内部で別コネクションを使用するため、check_inのトランザクション
    とは独立にコミットされる。呼び出しは、このconnで後続の書き込み（hintの
    クールダウンマーカー等）を始める前に行う必要がある。同じconnが未コミットの
    書き込みトランザクションを抱えたままだと、別コネクション側がSQLiteの
    writerロックで待たされうるため。
    """
    if activity["status"] == "in_progress":
        return
    update_result = activity_service.update_activity(activity_id, status="in_progress")
    if "error" in update_result:
        logger.warning(
            "Failed to update activity %d status: %s", activity_id, update_result["error"]
        )
    else:
        activity["status"] = "in_progress"


def _touch_heartbeat(conn: sqlite3.Connection, activity_id: int, session_id: str | None) -> None:
    """check_inしたactivityのheartbeatを今にする。

    heartbeatはStop hookが打つが、hookの無い経路（claude.aiのコネクタなど）から
    作業していると一度も打たれず、get_overviewで「止まっている」と出てしまう
    （D#4777）。check_inは着手・再開の宣言なので、その時点の生存とみなす。
    statusをin_progressにできたときだけ呼ぶ（できなかったcompleted等を生きていると
    見せないため）。書いてすぐcommitする。失敗してもcheck_inは止めず、rollbackも
    しない（失敗した文はSQLiteが自分で取り消し、connの他の書き込みを巻き込まない）。
    """
    try:
        conn.execute(
            "UPDATE activities SET last_heartbeat_at = datetime('now'), "
            "last_heartbeat_session_id = COALESCE(?, last_heartbeat_session_id) WHERE id = ?",
            (session_id, activity_id),
        )
        conn.commit()
    except Exception:
        logger.warning("Failed to touch heartbeat of activity %d", activity_id, exc_info=True)


_CHECKIN_MARK_COLUMNS = ("status", "updated_at", "last_heartbeat_at", "last_heartbeat_session_id", "resumed_at")


def _read_checkin_marks(conn: sqlite3.Connection, activity_id: int) -> dict | None:
    """check_inが書き換える列（status・updated_at・heartbeat・resumed_at）の今の値を読む。

    statusの遷移とheartbeatは応答の組み立てより先にコミットする（再オープンした
    activityのブロックaskを拾うため）。組み立てが例外で終わったときに元へ戻す
    ための控え。読めなければNone（戻さない）。
    """
    try:
        row = conn.execute(
            f"SELECT {', '.join(_CHECKIN_MARK_COLUMNS)} FROM activities WHERE id = ?",
            (activity_id,),
        ).fetchone()
    except Exception:
        logger.warning("Failed to read check-in marks of activity %d", activity_id, exc_info=True)
        return None
    return dict(row) if row is not None else None


def _restore_checkin_marks(conn: sqlite3.Connection, activity_id: int, before: dict, after: dict) -> None:
    """check_inが失敗したとき、先にコミットしたstatusの遷移とheartbeatを元に戻す。

    呼び手には失敗を返すので、activityが「作業中」に変わったまま・生存印が今のまま
    残ると、宣言と実態が食い違う。status・updated_at・heartbeat・resumed_atを、check_in
    前に読んだ値(before)へ書き戻し、自動で閉じた作業の「戻された」印も外す。戻すのは
    全部の列がcheck_inの書いた直後の値(after)のままのときだけで、その間に別の書き込みがstatusかheartbeatのどれかを変えていれば
    そちらを優先して触らない。戻しに失敗してもエラー応答は変えない。
    """
    if before == after:
        return
    try:
        restored = conn.execute(
            f"""
            UPDATE activities
            SET {", ".join(f"{c} = ?" for c in _CHECKIN_MARK_COLUMNS)}
            WHERE id = ? AND {" AND ".join(f"{c} IS ?" for c in _CHECKIN_MARK_COLUMNS)}
            """,
            (
                *(before[c] for c in _CHECKIN_MARK_COLUMNS),
                activity_id,
                *(after[c] for c in _CHECKIN_MARK_COLUMNS),
            ),
        )
        if restored.rowcount == 1 and before["resumed_at"] != after["resumed_at"]:
            conn.execute(
                "UPDATE auto_closes SET reopened_at = NULL WHERE activity_id = ? AND reopened_at = ?",
                (activity_id, after["resumed_at"]),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        logger.warning("Failed to restore check-in marks of activity %d", activity_id, exc_info=True)


def _build_goal_block(conn: sqlite3.Connection, activity_id: int, session_id: str | None) -> dict:
    """goalブロックの組み立てを本体と別のtryで囲む。失敗しても他のキーは失わず、

    goalにerrorの形を置くだけにする。machine_errorのsignalを同じ接続で記録する。
    """
    try:
        return goal_service.build_goal_block_for_activity(conn, activity_id)
    except Exception as e:
        try:
            record_signal(
                "machine_error",
                f"check_inでgoalブロック組み立てに失敗: activity {activity_id}",
                source="tool:check_in",
                detail=str(e),
                session_id=session_id,
                conn=conn,
            )
        except Exception:
            logger.debug("failed to record machine_error signal for goal block", exc_info=True)
        return {"error": {"code": "DATABASE_ERROR", "message": "goal ブロックを組み立てられなかった"}}


def _previous_windows(conn: sqlite3.Connection, activity_id: int, session_id: str | None) -> dict | None:
    """この作業に前に入った窓の様子。サブエージェントには出さない（親が受け取る）。失敗しても他のキーは失わない。"""
    if session_identity.current_agent_id() is not None:
        return None
    try:
        return previous_window_service.build(conn, activity_id, session_id)
    except Exception:
        logger.warning("Failed to build previous windows of activity %d", activity_id, exc_info=True)
        return None


def _register_session(
    activity_id: int, activity: dict,
) -> tuple[dict, str | None, tuple[str, dict | None] | None]:
    """セッション別名レジストリを更新する。呼び出し元識別子を解決できない場合や

    予期せぬ例外が起きた場合もcheck_in本体は失敗させない。

    Returns: (env.session block, bridge_id, 書き換える前の行の控え)。サブエージェント
        からの呼び出しではbridge_idをNoneにする（呼び出し側が台帳に親の作業として
        書かないため）。控えは、check_inが後で失敗したときに行を戻すのに使う
    """
    bridge_id = None
    reg = None
    snapshot = None
    try:
        from src.services import session_registry_service

        bridge_id = session_identity.get_caller_session_id()
        if session_identity.current_agent_id() is not None:
            # サブエージェントは親の別名行も台帳の「持っている作業」も書き換えない
            # （どちらも親のセッションに紐づく）。台帳へ書かせないためbridge_idを返さない
            return {"registered": False, "reason": "subagent"}, None, None
        if bridge_id:
            snapshot = session_registry_service.snapshot_checkin_entry(bridge_id)
            reg = session_registry_service.register_checkin(
                bridge_session_id=bridge_id,
                activity_id=activity_id,
                activity_title=activity["title"],
                activity_status=activity["status"],
            )
    except Exception:
        logger.debug("session registry update failed", exc_info=True)
        reg = None

    if reg is None:
        return {"registered": False, "reason": "cli_unresolved"}, bridge_id, None
    return (
        {"name": reg["name"], "alias": reg["alias"], "alias_collision": reg["collided"]},
        bridge_id,
        snapshot,
    )


def _restore_session(activity_id: int, snapshot: tuple[str, dict | None]) -> None:
    """check_inが失敗したとき、別名レジストリの行を書き換える前へ戻す。失敗しても
    エラー応答は変えない。"""
    try:
        from src.services import session_registry_service

        session_registry_service.restore_checkin_entry(snapshot, activity_id=activity_id)
    except Exception:
        logger.warning("Failed to restore session registry of activity %d", activity_id, exc_info=True)


def _drop_empty(d: dict) -> dict:
    """値が None・空list・空dictのキーを除いた新しいdictを返す（0や空文字は残す）。"""
    return {k: v for k, v in d.items() if v not in (None, [], {})}


def collect_and_assemble(
    activity_id: int,
    session_id: str | None = None,
    finalize: Callable[[dict], dict] | None = None,
    check_title: bool = True,
) -> dict:
    """アクティビティにcheck-inし、tier形（anchor/control/context/catalog/env）の

    応答を組み立てる。全体予算の適用は行わない（finalizeに任せる）。

    statusの遷移とheartbeatは組み立てより先にコミットする。組み立て・finalize
    のどこかで例外が出たら、それらと別名レジストリの行をcheck_in前へ戻して
    エラーを返す。「届けた」記録（tag notesの配信済みとlast_injected_at、
    flow_guideの初回の印、hintの日次クールダウン）はfinalizeが通った後に確定し、
    失敗したときは残さない（次のcheck_inで改めて届ける）。台帳への記録も
    finalizeが通った後に行う。

    Args:
        activity_id: アクティビティID
        finalize: 組み立てた応答に最後に当てる処理（flavorの展開・全体予算）。
            例外は他の失敗と同じく巻き戻してエラーにする
        check_title: control.title_checkを付けるか。作成直後のcheck_inは、題を
            いま付けたばかりなのでFalseを渡す

    Returns:
        tier形のcheck-in結果。中身が空の枠・キーは省く（anchor.activity・
        control.goal・env.coverage・env.sessionは常に置く）。activityが
        存在しない場合は{"error": {"code": "NOT_FOUND", ...}}、内部エラー時は
        {"error": {"code": "DATABASE_ERROR", ...}}を返す。
    """
    if session_id is None:
        session_id = session_identity.get_caller_session_id()
    conn = get_connection()
    marks_before: dict | None = None
    marks_after: dict | None = None
    registry_before: tuple[str, dict | None] | None = None
    tag_notes_reservation: TagNotesReservation | None = None
    greeted = False
    try:
        static = _collect_static(conn, activity_id, session_id)
        if static is None:
            return {"error": {"code": "NOT_FOUND", "message": f"Activity with id {activity_id} not found"}}
        tag_notes_reservation = static["tag_notes_reservation"]

        activity = static["activity"]
        marks_before = _read_checkin_marks(conn, activity_id)
        _transition_status(activity_id, activity)
        if activity["status"] == "in_progress":
            _touch_heartbeat(conn, activity_id, session_id)
        marks_after = _read_checkin_marks(conn, activity_id)

        immediate_hints = _get_immediate_hints(conn, activity_id)
        pending_asks = get_pending_asks_with_conn(conn, activity_id)
        orphan_rows = (
            ask_handover_service.get_subtree_orphaned_rows(
                conn,
                activity_id,
                ASK_ORPHAN_GRACE_SEC,
                exclude_session_ids=[session_id] if session_id else None,
            )
            if ask_handover_service.caller_takes_orphans(conn, session_id)
            else []
        )
        neighbor_asks = _cap_handover(
            *ask_handover_service.get_neighbor_pending_asks(
                conn, activity_id, HANDOVER_ASKS_MAX, exclude_ask_ids=[r["id"] for r in orphan_rows]
            )
        )
        recent_settled_asks = _cap_handover(
            *ask_handover_service.get_recent_settled_asks(conn, activity_id, HANDOVER_ASKS_MAX)
        )
        orphan_asks = _with_guide(
            _cap_handover(
                *ask_handover_service.format_orphaned_rows(
                    orphan_rows, HANDOVER_ASKS_MAX, answer_chars=ASK_ANSWER_BODY_MAX_CHARS
                )
            ),
            _ORPHAN_ASKS_GUIDE,
        )
        goal_block = _build_goal_block(conn, activity_id, session_id)
        session_block, bridge_id, registry_before = _register_session(activity_id, activity)
        greeted = _consume_first_call_flag(session_id)
        flow_guide = _FLOW_GUIDE_COMPACT if greeted else None

        activity_block = {
            "id": activity["id"],
            "title": activity["title"],
            "description": activity["description"],
            "status": activity["status"],
            "tags": static["tags"],
        }
        strip_entity_id_inplace(activity_block)

        # activity・goal・coverage・sessionは値が常に非空dictのため、_drop_emptyで
        # 削られることはない（anchor.activity・control.goal・env.coverage・
        # env.sessionを常に置くという契約は、この非空性がそのまま満たす）。
        breaches = breach_service.breaches_for_activity(conn, activity_id, viewer_session_id=session_id)
        anchor = _drop_empty(
            {
                "activity": activity_block,
                "breaches": {"note": breach_service.BREACH_NOTE, "items": breaches} if breaches else None,
                "pinned": static["pinned_targets"],
            }
        )

        from src.services import wait_evidence_service

        waiting_records = wait_evidence_service.later_records_for_activities(conn, [activity_id]).get(activity_id)
        unrecorded_wait = wait_evidence_service.unrecorded_waiting_activity_ids(conn, [activity_id])
        # 仕事の一部だけを任された呼び出し元（サブエージェント・headless）は、自分の分担に
        # 合わせて全体の題を変えてしまうので、題の付け直しは頼まない
        ask_title_check = check_title and ask_handover_service.caller_takes_orphans(conn, session_id)

        control = _drop_empty(
            {
                "repeat_questions": repeat_question_service.unfixed_for_activity(conn, activity_id, session_id),
                "reopened_waits": condition_resolution.reopened_waits_with_conn(conn, activity_id),
                "goal": goal_block,
                "previous_windows": _previous_windows(conn, activity_id, session_id),
                "title_check": _TITLE_CHECK_GUIDE if ask_title_check else None,
                "confirm_still_happens": (
                    _CONFIRM_STILL_HAPPENS_GUIDE if _is_fix(activity["title"], static["tags"]) else None
                ),
                "decisions_after_description": static["decisions_after_description"],
                "new_logs": static["new_logs"],
                "unrecorded_wait": wait_evidence_service.UNRECORDED_WAIT_HINT if unrecorded_wait else None,
                "later_records": waiting_records,
                "later_records_hint": wait_evidence_service.HINT if waiting_records else None,
                "asks": _cap_asks(conn, pending_asks, activity_id),
                "neighbor_asks": neighbor_asks,
                "recent_settled_asks": recent_settled_asks,
                "orphan_asks": orphan_asks,
                "board_questions": static["board_questions"],
                "decision_candidates": static["decision_candidates"],
                "dependencies": _cap_dependencies(static["dependencies"], activity_id),
            }
        )

        context = _drop_empty(
            {
                "topics": static["related_topics"],
                "activities": static["related_activities"],
                "decisions": static["recent_decisions"],
                "repo_rules": static["repo_rules"],
                "latest_log": static["latest_log"],
                "materials": static["materials"],
            }
        )

        catalog = _drop_empty({"logs": static["logs_catalog"], "map": static["catalog_map"]})

        env = _drop_empty(
            {
                "tag_notes": static["tag_notes"],
                "subjects": static["subjects"],
                "hints": [h["message"] for h in immediate_hints],
                "coverage": static["coverage"],
                "session": session_block,
                "flow_guide": flow_guide,
            }
        )

        result: dict = {"anchor": anchor, "control": control}
        if context:
            result["context"] = context
        if catalog:
            result["catalog"] = catalog
        result["env"] = env

        if finalize is not None:
            result = finalize(result)

        # 応答を届けられると決まってから「届けた」記録を確定する（hintの日次クールダウン・
        # tag notesのlast_injected_at）。ここまでに例外が出ればrollbackで消え、
        # tag notesとflow_guideの配信済みの印もexceptで戻す
        hint_service.apply_hint_cooldowns_with_conn(conn, immediate_hints)
        confirm_tag_notes_reservation(conn, tag_notes_reservation)
        conn.commit()

        # 読んだ位置は応答を組み立て終えてから進める。届いたログの枠が最後まで残ったとき
        # だけ（予算で削られた・失敗したときは次のcheck_inで出し直す）。NULLからの数え始めは
        # 枠が無くても進める
        read_up_to = static["read_up_to"]
        if read_up_to is not None:
            shown = static["new_logs"] is None or isinstance(result.get("control", {}).get("new_logs"), dict)
            if shown:
                _advance_last_read_log(conn, activity_id, read_up_to)

        try:
            # 台帳に載せる呼び出し元（launcherのヘッダかMcp-Session-Idがある）なら、
            # まだ行が無くても作って書く（最初の呼び出しがcheck_inのとき）
            ledger_identity = session_identity.get_caller_ledger_identity() if bridge_id else None
            session_ledger_service.record_checkin(
                bridge_id,
                activity_id,
                id_kind=cast(
                    Literal["bridge", "ephemeral"] | None,
                    ledger_identity[1] if ledger_identity and ledger_identity[0] == bridge_id else None,
                ),
            )
        except Exception:
            logger.debug("session ledger check-in record failed", exc_info=True)

        return result

    except Exception as e:
        conn.rollback()
        if tag_notes_reservation is not None:
            cancel_tag_notes_reservation(tag_notes_reservation)
        if greeted:
            _release_first_call_flag(session_id)
        if marks_before is not None and marks_after is not None:
            _restore_checkin_marks(conn, activity_id, marks_before, marks_after)
        if registry_before is not None:
            _restore_session(activity_id, registry_before)
        return {"error": {"code": "DATABASE_ERROR", "message": str(e)}}
    finally:
        conn.close()


# --- 全体予算（tier形の方針） -------------------------------------------------
#
# response_budget.apply_budgetはこのモジュールの応答形（anchor/control/context/
# catalog/env）を知らない。パスをドット区切りで教える方針定数をここに置く。


def _topic_ids(response: dict) -> list[int]:
    topics = response.get("context", {}).get("topics") if isinstance(response.get("context"), dict) else None
    return [t["id_raw"] for t in topics or [] if isinstance(t, dict) and "id_raw" in t]


def _activity_id(response: dict) -> int | None:
    anchor = response.get("anchor")
    activity = anchor.get("activity") if isinstance(anchor, dict) else None
    return activity.get("id_raw") if isinstance(activity, dict) else None


# 削った枠のポインタに並べるtopicの上限。topicが多いとポインタだけで数千字になり、
# 応答全体の上限を食うため先頭から絞る（残りのtopicはcontext.topicsにある）。
_POINTER_TOPICS_MAX = 5


def _first_topic_pointer(tool: str):
    """context.topicsの先頭のtopicごとに、指定toolへのポインタ一覧を組み立てる関数を返す。"""
    def _pointer(response: dict) -> list[dict]:
        return [
            {"tool": tool, "args": {"entity_type": "topic", "entity_id": tid}}
            for tid in _topic_ids(response)[:_POINTER_TOPICS_MAX]
        ]
    return _pointer


def _catalog_map_pointer(response: dict) -> list[dict]:
    return [{"tool": "get_map", "args": {"entity_type": "activity", "entity_id": _activity_id(response)}}]


def _materials_pointer(response: dict) -> list[dict]:
    return [
        {"tool": "get_timeline", "args": {"activity_id": _activity_id(response), "entity_types": ["material"]}}
    ]


def _activity_description_pointer(response: dict) -> list[dict]:
    return [{"tool": "get_by_ids", "args": {"items": [{"type": "activity", "id": _activity_id(response)}]}}]


# 予算を当てた後に応答へ足されるもの（destination_middlewareの宛先候補の行と
# structured_contentの両方）のために、ハード上限から空けておく字数。
CHECKIN_POST_BUDGET_RESERVE_CHARS = 2000


# env.subjects の天井。対象と事実は件数・値の長さを切って出すが、それでも長い値が
# 重なったときに context を削らせないよう、全体予算の外で独自に抑える
CHECKIN_SUBJECTS_CAP_CHARS = 2000


def _fold_subjects(response: dict) -> None:
    """env.subjects が天井を超えたら、事実の多い対象の末尾から事実を more_facts へ、
    事実が尽きたら末尾の対象を more へ畳む（全部は get_subject で引ける）。"""
    block = response.get("env", {}).get("subjects")
    if not isinstance(block, dict):
        return
    items = block.get("items") or []
    while items and response_budget.measure_chars(block) > CHECKIN_SUBJECTS_CAP_CHARS:
        target = max(items, key=lambda i: len(i.get("facts") or []))
        if target.get("facts"):
            target["facts"].pop()
            target["more_facts"] = target.get("more_facts", 0) + 1
            if not target["facts"]:
                del target["facts"]
        else:
            items.pop()
            block["more"] = block.get("more", 0) + 1
    if not items:
        # 全部畳んだら items を残さず、対象がいくつあったかだけを出す
        block.pop("items", None)


def _fold_tag_notes(response: dict) -> None:
    """env.tag_notesの天井超過分を、大きいnotesから順に1行ポインタへ縮退させる。

    畳んだタグは全文が届いていないので配信済みから外す。同じセッションで
    ポインタを出し済みのタグは、ポインタも出さず項目ごと取り除く。
    """
    env = response.get("env")
    notes = env.get("tag_notes") if isinstance(env, dict) else None
    if not isinstance(notes, list) or not notes:
        return
    session_id = session_identity.get_caller_session_id()
    sized = sorted(
        (item for item in notes if isinstance(item, dict)),
        key=lambda item: response_budget.measure_chars(item.get("notes", "")),
        reverse=True,
    )
    for item in sized:
        if response_budget.measure_chars(notes) <= CHECKIN_TAG_NOTES_CAP_CHARS:
            break
        tag = item.get("tag")
        if not isinstance(tag, str):
            continue
        if tag.partition(":")[0] in ALWAYS_INJECT_NAMESPACES or release_folded_tag(session_id, tag):
            item["notes"] = _fold_pointer_text(tag)
        else:
            notes.remove(item)
    if not notes:
        del env["tag_notes"]


# tier形のcheck_in応答に対する予算方針。保護パス（予算に数えるが削らない）は
# anchor.activity・context.topics・env.hints・env.session・env.coverage・
# env.flow_guideの6つ。control全体・env.tag_notes・env.subjectsは全体予算
# 10,000字には数えず、それぞれ独立の天井（3,000字・6,000字・2,000字）を持つ。
# controlの天井は超えたことを旗で知らせるだけで畳まない。anchor.pinnedも全体予算に
# 数えず、本文ごと出す件数の上限だけを持つ（字数では縮めない）。応答全体が
# CHECKIN_HARD_MAX_CHARSを超えたときだけ、pinnedの大きい要素の先頭を残して切り、
# それでも超えればanchor.activity.descriptionを切る。この上限はtruncatedを付けた後の
# 応答全体で見て、予算の後に足されるもの（宛先候補のmiddleware等）の分として
# CHECKIN_POST_BUDGET_RESERVE_CHARSを空けておく。
TIER_FORM_BUDGET_POLICY = BudgetPolicy(
    budget_chars=CHECKIN_BUDGET_CHARS,
    hard_max_chars=CHECKIN_HARD_MAX_CHARS,
    coverage_path="env.coverage",
    activity_path="anchor.activity",
    protected_paths=frozenset({
        "anchor.activity", "context.topics", "context.repo_rules", "env.hints", "env.session",
        "env.coverage", "env.flow_guide",
    }),
    capped_sections=(
        CappedSection(
            name="control", paths=("control",),
            cap_chars=CHECKIN_CONTROL_CAP_CHARS, fold=None,
        ),
        CappedSection(
            name="tag_notes", paths=("env.tag_notes",),
            cap_chars=CHECKIN_TAG_NOTES_CAP_CHARS, fold=_fold_tag_notes,
        ),
        CappedSection(
            name="subjects", paths=("env.subjects",),
            cap_chars=CHECKIN_SUBJECTS_CAP_CHARS, fold=_fold_subjects,
        ),
    ),
    pinned=PinnedPolicy(
        path="anchor.pinned",
        max_items=CHECKIN_PINNED_MAX_ITEMS,
        content_field={"decisions": "reason", "logs": "content", "materials": "content"},
        pointer=_pinned_item_pointer,
    ),
    cut_steps=(
        CutStep(path="catalog.map", mode="tail_list", pointer=_catalog_map_pointer),
        CutStep(path="catalog.logs", mode="tail_list", pointer=_first_topic_pointer("get_logs")),
        CutStep(path="context.materials", mode="tail_list", coverage_key="materials", pointer=_materials_pointer),
        CutStep(path="context.activities", mode="tail_list"),
        CutStep(path="context.decisions", mode="tail_list", coverage_key="decisions", pointer=_first_topic_pointer("get_decisions")),
        CutStep(path="context.latest_log", mode="stub_dict", coverage_key="logs", pointer=_first_topic_pointer("get_logs")),
    ),
    hard_max_pointer=_activity_description_pointer,
    reserve_chars=CHECKIN_POST_BUDGET_RESERVE_CHARS,
)
