"""アクティビティ管理サービス"""
import logging
import re
import sqlite3
from collections.abc import Callable
from datetime import datetime
from typing import Any

from src.db import get_connection, inserted_row_id, row_to_dict
from src.services import (
    ask_handover_service,
    done_check_service,
    goal_service,
    subject_service,
    write_receipt_service,
)
from src.services.check_target import parse_check, parse_seen
from src.services.citations_service import (
    apply_and_writeback_conversions,
    apply_raw_to_cite_conversion,
    upsert_citations_for_owner_with_conn,
)
from src.services.embedding_service import (
    build_embedding_text,
    generate_and_store_embedding,
)
from src.services.oneoff_autoclose_service import is_resuming, note_reopened_with_conn
from src.services.pin_service import ENTITY_TABLE_MAP as PIN_ENTITY_TABLE_MAP
from src.services.pin_service import _add_pin_with_conn, bump_updated_at_with_conn
from src.services.readable_id import strip_entity_id_inplace
from src.services.relation_service import (
    RelationEndpointNotFoundError,
    _add_relation_with_conn,
    _validate_targets,
)
from src.services.signal_service import capture_signal_safe
from src.services.tag_service import (
    ensure_tag_ids,
    get_available_intents,
    get_entity_tags,
    get_entity_tags_batch,
    link_tags,
    resolve_tag_ids,
    validate_and_parse_tags,
)
from src.services.title_history import keep_previous_titles
from src.services.title_validation import validate_title

logger = logging.getLogger(__name__)

# get_activitiesでdescriptionを切り詰める上限文字数
ACTIVITY_DESC_MAX_LEN = 200
from src.config import (  # noqa: E402
    ACTIVITIES_BUDGET_CHARS,
    HEARTBEAT_TIMEOUT_MINUTES,
    SNOOZE_DURATION_DAYS,
)
from src.services.response_budget import BudgetPolicy, CutStep  # noqa: E402
from src.services.topic_service import DESC_ELLIPSIS  # noqa: E402

# DB格納可能なステータス値
REAL_STATUSES = {"pending", "in_progress", "completed", "snoozed", "shelved"}
# "active"エイリアスが展開されるステータス
ACTIVE_STATUSES = ("in_progress", "pending")
# get_activities用（エイリアス含む）
VALID_STATUSES = REAL_STATUSES | {"active"}
# update_activityのclosed_by引数が受け付ける値（'goal_judge'と'auto'はサーバー専用で引数としては受けない）
VALID_CLOSED_BY = {"user", "claude", "external"}

# 完了の応答で、止めていた作業がもう残らないaskがあったときの一言（askを要るか判断するのはこの時点）
PENDING_ASKS_OBSOLETE_HINT = (
    "no_open_work_leftのaskは止める作業が残っていない。続きの作業があればmove_asks_toで付け替え、"
    "要らなければresolve_ask(action=\"withdraw\", obsolete=True)で理由を書いて取り下げる"
)

# 止まっている理由（止まり方の一覧のstop.reasonに出す一行）を書くときの、誰の手にあるか・誰が書いたか
STOP_HOLDERS = ("human", "claude", "external")
STOP_REASON_SOURCES = ("worker", "patrol")
STOP_REASON_MAX_LEN = 200

# 期限切れsnoozed（updated_atがSNOOZE_DURATION_DAYSを超過）をpending相当として扱うための
# 共通条件・表示ステータス式。SNOOZE_DURATION_DAYSはconfigの固定intであり、文字列連結でも
# 注入経路にはならない（_sql_in_listと同じ理由）。読み取り専用の一覧
# （get_active_domains_with_conn等、dashboard_serviceが使う）がget_activitiesのような
# 一括UPDATEを踏まずに済むよう、表示時だけpending扱いする（DBのstatusは書き換えない）。
_EXPIRED_SNOOZED_SQL = (
    f"(a.status = 'snoozed' AND a.updated_at <= datetime('now', '-{SNOOZE_DURATION_DAYS} days'))"
)
_DISPLAY_STATUS_SQL = f"CASE WHEN {_EXPIRED_SNOOZED_SQL} THEN 'pending' ELSE a.status END"


def _activities_next_pointer(_response: dict) -> list[dict]:
    """activitiesが文字数予算で切られたときの継続ヒント。

    件数(limit)ではなく文字数超過でのcutのため、offset/start_id相当のcursorを
    持たない。tags/status/since/untilで対象を絞るか、limitを下げて再実行することを
    促す静的ヒントであり、他のcut_stepのpointerのような実行可能なtool呼び出しの
    再現ではない。
    """
    return [{"hint": "tags/status/since/untilで対象を絞るか、limitを下げて再実行してください"}]


# get_activities応答のうちactivities・total_count（JSON文字列化後）の予算方針。
# check_inのTIER_FORM_BUDGET_POLICYと同じ考え方（超過時は後方を切り、truncatedで
# 示す）。activity_pathに対応するキーが応答に無いため、hard_max側のactivity.description
# 切り詰めは常にno-opになる（budget_chars超過分はcut_stepsのtail_listのみで吸収する）。
# ハード上限はtruncatedを付けた後の応答全体で測るため、budget_charsと同じ値にすると
# 予算内に切った直後にtruncatedキー自体の字数で超過と判定され、もう一度削られる。
# truncatedの分としてACTIVITIES_HARD_MAX_HEADROOM_CHARSを空けておく。
# main.pyのget_activitiesツール側（flavor適用の後、archived_tags/tag_notes付与の前）
# が呼ぶ。archived_tags/tag_notesはトリム後に残ったactivitiesだけから集めるため、
# この予算には数えない。
ACTIVITIES_HARD_MAX_HEADROOM_CHARS = 2000
ACTIVITIES_BUDGET_POLICY = BudgetPolicy(
    budget_chars=ACTIVITIES_BUDGET_CHARS,
    hard_max_chars=ACTIVITIES_BUDGET_CHARS + ACTIVITIES_HARD_MAX_HEADROOM_CHARS,
    protected_paths=frozenset({"total_count"}),
    capped_sections=(),
    pinned=None,
    cut_steps=(
        CutStep(path="activities", mode="tail_list", pointer=_activities_next_pointer),
    ),
)


IMPLEMENT_WORKFLOW_GUARD_MESSAGE = (
    "This implement has no decision in its related entities.\n\n"
    "Add a decision recording either:\n"
    "- the agreement reached through discussion, or\n"
    "- the reason for proceeding without design (e.g., \"typo-only\", \"hotfix\").\n\n"
    "Then retry add_activity."
)


def _has_intent_implement(conn, parsed_tags: list[tuple[str, str]]) -> bool:
    """parsed_tags が intent:implement を（aliasを辿った上で）含むかを返す。

    既存タグの canonical_id を SELECT して、エイリアス越しに
    intent:implement に解決されるかを判定する。
    """
    intent_tags = [(ns, name) for ns, name in parsed_tags if ns == "intent"]
    if not intent_tags:
        return False
    if any(name == "implement" for _, name in intent_tags):
        return True
    placeholders = " OR ".join("(t.namespace = ? AND t.name = ?)" for _ in intent_tags)
    flat = [v for pair in intent_tags for v in pair]
    rows = conn.execute(
        f"""
        SELECT ct.namespace AS canonical_ns, ct.name AS canonical_name
        FROM tags t
        LEFT JOIN tags ct ON t.canonical_id = ct.id
        WHERE {placeholders}
        """,
        flat,
    ).fetchall()
    return any(
        row["canonical_ns"] == "intent" and row["canonical_name"] == "implement"
        for row in rows
    )


def _check_implement_workflow_guard(
    conn, parsed_tags: list[tuple[str, str]], related: list[dict] | None
) -> dict | None:
    """intent:implement アクティビティに decision の direct relate を要求する。

    通過条件:
        - intent:implement を含まない、または
        - related に type='decision' で実在する decision_id を1件以上含む

    Returns:
        通過時: None
        ブロック時: {"error": {"code": "IMPLEMENT_WORKFLOW_GUARD", "message": ...}}
    """
    if not _has_intent_implement(conn, parsed_tags):
        return None

    decision_ids = [
        decision_id
        for t in (related or [])
        if t.get("type") == "decision"
        for decision_id in (t.get("ids") or [])
    ]
    if decision_ids:
        placeholders = ",".join("?" * len(decision_ids))
        # retracted_at IS NULL: 取り消し済 decision はガード通過の根拠にしない
        row = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM decisions "
            f"WHERE id IN ({placeholders}) AND retracted_at IS NULL",
            decision_ids,
        ).fetchone()
        if row["cnt"] > 0:
            return None

    return {
        "error": {
            "code": "IMPLEMENT_WORKFLOW_GUARD",
            "message": IMPLEMENT_WORKFLOW_GUARD_MESSAGE,
        }
    }


def _validate_pins(pins: list[dict]) -> dict | None:
    """add_activityのpins引数をバリデーションする。不正な場合はエラーdictを返す。

    呼び出し元は空リスト・Noneをno-opとして扱い、非空の場合のみ本関数を呼ぶ。
    """
    for pin in pins:
        if "type" not in pin or "ref" not in pin:
            return {
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "Each pin must have 'type' and 'ref' fields",
                }
            }
        if pin["type"] not in PIN_ENTITY_TABLE_MAP:
            return {
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": f"Invalid pin type: {pin['type']}. Must be one of: {', '.join(sorted(PIN_ENTITY_TABLE_MAP.keys()))}",
                }
            }
    return None


def add_activity(
    title: str,
    description: str,
    tags: list[str],
    related: list[dict] | None = None,
    pins: list[dict] | None = None,
    check_in: bool = True,
    check_in_finalize: Callable[[dict, dict], dict] | None = None,
) -> dict:
    """
    アクティビティを作成してIDを返す

    Args:
        title: アクティビティのタイトル（35字以内）
        description: アクティビティの説明
        tags: タグ配列（必須、1個以上）
        related: 関連エンティティ（optional）。
            [{"type": "topic" | "activity" | "material" | "decision" | "log", "ids": [int, ...]}, ...] 形式。
            複数エンティティを配列で同時紐付け可能。
            例: [{"type": "topic", "ids": [1, 2]}, {"type": "decision", "ids": [10]}]
            intent:implement タグを含む場合、related に type='decision' のエントリを
            最低1件含めないと IMPLEMENT_WORKFLOW_GUARD エラーで弾かれる。
        pins: 作成したactivity自身から張るpin（optional）。
            [{"type": "tag" | "activity" | "topic" | "decision" | "log" | "material", "ref": int | str}, ...] 形式。
            source は作成された activity 自身になる。ref は add_pin の target_ref と同じ形式
            （tag のみ namespace:name 文字列を許容、それ以外は整数ID）。
            いずれかの pin が解決できない・存在しない場合、activity 自体の作成も含めて
            全体が失敗する（部分成功はしない）。
        check_in: 作成後にcheck_inを実行するか（デフォルト: True）
        check_in_finalize: check_inの応答に最後に当てる処理。(check_in結果, 外側の結果)
            を受け取る。check_inの巻き戻しの範囲に入る

    Returns:
        作成されたアクティビティ情報（check_in=Trueの場合はcheck_in_resultを含む）
    """
    # titleのバリデーション
    title_err = validate_title(title)
    if title_err:
        return title_err
    # タグのバリデーション
    parsed_tags = validate_and_parse_tags(tags, required=True)
    if isinstance(parsed_tags, dict):
        return parsed_tags

    # relatedのバリデーション
    if related:
        err = _validate_targets("activity", related)
        if err:
            return err

    # pinsのバリデーション
    if pins:
        err = _validate_pins(pins)
        if err:
            return err

    conn = get_connection()
    try:
        # Workflow guard: intent:implement アクティビティは related に decision を必須とする
        guard_err = _check_implement_workflow_guard(conn, parsed_tags, related)
        if guard_err:
            return guard_err

        # アクティビティをINSERT
        cursor = conn.execute(
            "INSERT INTO activities (title, description, status) "
            "VALUES (?, ?, ?)",
            (title, description, 'pending'),
        )
        activity_id = inserted_row_id(cursor)

        # タグをリンク
        tag_ids = ensure_tag_ids(conn, parsed_tags)
        link_tags(conn, "activity_tags", "activity_id", activity_id, tag_ids)

        # リレーションを追加
        if related:
            _add_relation_with_conn(conn, "activity", activity_id, related)

        # 生 ID リテラルを {{cite:...}} に変換し、書き換わった本文を DB に書き戻す。
        # 直後の citations upsert が変換後の title/description を要求するため、
        # 変換はそれより必ず前に行う。
        converted = apply_and_writeback_conversions(
            conn,
            entity_type="activity",
            entity_id=activity_id,
            fields_payload={"title": title, "description": description},
            tool_name="add_activity",
            table="activities",
        )
        # 非 None で渡した field は変換後も非 None で返る
        converted_title = converted["title"]
        converted_description = converted["description"]
        assert converted_title is not None and converted_description is not None
        title = converted_title
        description = converted_description

        # 本文中の {{cite:X#NNN}} を citations テーブルに保存
        upsert_citations_for_owner_with_conn(
            conn, "activity", activity_id, title=title, description=description
        )

        # pinを追加（source は作成した activity 自身）。
        # いずれかが失敗したらトランザクション全体を破棄し、activity作成自体も失敗させる。
        # updated_atのbumpはpinごとに個別発火させず、relation_serviceの
        # _bump_endpoints_with_connと同様にsourceを1回・targetを
        # 重複排除してループ後にまとめて行う（同一targetへの重複UPDATEを避ける）。
        if pins:
            seen_targets: set[tuple[str, int]] = set()
            for pin in pins:
                pin_result = _add_pin_with_conn(
                    conn, "activity", activity_id, pin["type"], pin["ref"], bump=False
                )
                if "error" in pin_result:
                    conn.rollback()
                    return pin_result
                seen_targets.add((pin_result["target_type"], pin_result["target_id"]))

            bump_updated_at_with_conn(conn, "activity", activity_id)
            for target_type, target_id in seen_targets:
                bump_updated_at_with_conn(conn, target_type, target_id)

        subject_service.autolink_in_write_with_conn(conn, [("activity", activity_id)])
        write_receipt_service.mark_with_conn(conn, [("activity", activity_id)])
        conn.commit()

        # タグを取得
        tag_strings = get_entity_tags(conn, "activity_tags", "activity_id", activity_id)

        # embedding生成（失敗してもactivity作成には影響しない）
        tag_text = " ".join(tag_strings) if tag_strings else ""
        generate_and_store_embedding("activity", activity_id, build_embedding_text(title, description, tag_text))

        result: dict[str, Any] = {"activity_id": activity_id}
        # intent一覧は固定の約1KBなので、intentを選び終えている呼び出しには返さない（#804）
        if not any(namespace == "intent" for namespace, _ in parsed_tags):
            try:
                result["available_intents"] = get_available_intents()
            except Exception:
                result["available_intents"] = []

    except RelationEndpointNotFoundError as e:
        conn.rollback()
        return {"error": {"code": "NOT_FOUND", "message": f"related target not found: {e}"}}
    except sqlite3.IntegrityError as e:
        conn.rollback()
        return {
            "error": {
                "code": "CONSTRAINT_VIOLATION",
                "message": str(e),
            }
        }
    except Exception as e:
        conn.rollback()
        return {
            "error": {
                "code": "DATABASE_ERROR",
                "message": str(e),
            }
        }
    finally:
        conn.close()

    # check_in実行（connを閉じた後に呼ぶ。checkin_tier_serviceが別connを開くため）
    if check_in:
        from src.services.checkin_tier_service import (
            collect_and_assemble as do_check_in,
        )
        finalize = None
        if check_in_finalize is not None:
            outer = dict(result)

            def finalize(check_in_result: dict) -> dict:
                return check_in_finalize(check_in_result, outer)

        check_in_result = do_check_in(activity_id, finalize=finalize, check_title=False)
        result["check_in_result"] = check_in_result

    return result


def get_activities(
    tags: list[str] | None = None,
    status: str = "active",
    limit: int = 5,
    since: str | None = None,
    until: str | None = None,
) -> dict:
    """
    アクティビティ一覧を取得（tags/statusでフィルタリング）

    呼び出し時、updated_atがSNOOZE_DURATION_DAYS（デフォルト3日）を超過したsnoozed
    アクティビティをpendingへ一括自動復活させてから検索する（lazy evaluation）。

    Args:
        tags: タグ配列（optional。指定時はAND条件でフィルタ、未指定時は全件）
        status: フィルタするステータス（active/pending/in_progress/completed/snoozed/shelved、デフォルト: active）
                "active"はpending+in_progressの両方を返すエイリアス（snoozed/shelvedは含まない）
        limit: 取得件数上限（デフォルト: 5）
        since: ISO日付文字列（例: "2026-03-10"）。この日付以降に更新されたアクティビティのみ返す
        until: ISO日付文字列。この日付以前に更新されたアクティビティのみ返す

    Returns:
        アクティビティ一覧とtotal_count。応答全体の予算適用はmain.pyのget_activities
        ツール側が担う（flavor適用後の字数で測る必要があるため。_finalize_checkin_result
        と同じ理由）。本関数自体は切り詰めを行わない
    """
    # タグのバリデーション（tags指定時のみ）
    parsed_tags: list[tuple[str, str]] | None = None
    if tags is not None:
        parsed = validate_and_parse_tags(tags, required=True)
        if isinstance(parsed, dict):
            return parsed
        parsed_tags = parsed

    if limit < 1:
        return {
            "error": {
                "code": "INVALID_PARAMETER",
                "message": f"limit must be positive, got {limit}",
            }
        }

    if status not in VALID_STATUSES:
        return {
            "error": {
                "code": "INVALID_STATUS",
                "message": f"Invalid status: {status}. Must be one of {sorted(VALID_STATUSES)}",
            }
        }

    date_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}( \d{2}:\d{2}:\d{2})?$")
    if since is not None and not date_pattern.match(since):
        return {
            "error": {
                "code": "INVALID_PARAMETER",
                "message": f"since must be ISO date format (YYYY-MM-DD), got '{since}'",
            }
        }
    if until is not None and not date_pattern.match(until):
        return {
            "error": {
                "code": "INVALID_PARAMETER",
                "message": f"until must be ISO date format (YYYY-MM-DD), got '{until}'",
            }
        }

    conn = get_connection()
    try:
        # Lazy evaluation: 期限切れsnoozedを自動復活
        conn.execute(
            """UPDATE activities SET status = 'pending', updated_at = CURRENT_TIMESTAMP
               WHERE status = 'snoozed'
                 AND updated_at <= datetime('now', '-' || ? || ' days')""",
            (SNOOZE_DURATION_DAYS,),
        )
        conn.commit()

        # タグフィルタでactivity_idsを絞り込む（tags指定時のみ）
        activity_ids = None
        if parsed_tags is not None:
            tag_ids = resolve_tag_ids(conn, parsed_tags)
            if not tag_ids or len(tag_ids) < len(parsed_tags):
                return {"activities": [], "total_count": 0}
            # エイリアスとそのcanonicalを両方指定すると同じIDが並ぶ。重複したままだと
            # HAVING COUNT(DISTINCT tag_id)が指定数に届かず何も返らないため畳む
            tag_ids = list(dict.fromkeys(tag_ids))
            tag_placeholders = ",".join("?" * len(tag_ids))

            activity_ids_rows = conn.execute(
                f"""
                SELECT activity_id FROM activity_tags
                WHERE tag_id IN ({tag_placeholders})
                GROUP BY activity_id
                HAVING COUNT(DISTINCT tag_id) = ?
                """,
                (*tag_ids, len(tag_ids)),
            ).fetchall()

            activity_ids = [row["activity_id"] for row in activity_ids_rows]

            if not activity_ids:
                return {"activities": [], "total_count": 0}

        # WHERE句・ORDER BY句・パラメータを組み立て
        conditions = []
        where_params = []

        if activity_ids is not None:
            id_placeholders = ",".join("?" * len(activity_ids))
            conditions.append(f"id IN ({id_placeholders})")
            where_params.extend(activity_ids)

        if status == "active":
            status_placeholders = ", ".join("?" for _ in ACTIVE_STATUSES)
            conditions.append(f"status IN ({status_placeholders})")
            where_params.extend(ACTIVE_STATUSES)
            order_clause = "CASE status WHEN 'in_progress' THEN 0 ELSE 1 END, updated_at DESC"
        else:
            conditions.append("status = ?")
            where_params.append(status)
            order_clause = "updated_at DESC, id DESC"

        if since is not None:
            conditions.append("updated_at >= ?")
            where_params.append(since)

        if until is not None:
            # 日付のみ指定時は当日を含めるため末尾に時刻を付与
            until_value = until if " " in until else until + " 23:59:59"
            conditions.append("updated_at <= ?")
            where_params.append(until_value)

        if conditions:
            where_clause = "WHERE " + " AND ".join(conditions)
        else:
            where_clause = ""

        # 1. total_count取得（LIMITなし）
        count_row = conn.execute(
            f"SELECT COUNT(*) as count FROM activities {where_clause}",
            where_params,
        ).fetchone()
        total_count = count_row["count"]

        # 2. LIMIT付きでデータ取得
        rows = conn.execute(
            f"""
            SELECT *,
                   CASE WHEN last_heartbeat_at > datetime('now', '-' || ? || ' minutes') THEN 1 ELSE 0 END AS is_heartbeat_active
            FROM activities
            {where_clause}
            ORDER BY {order_clause}
            LIMIT ?
            """,
            (HEARTBEAT_TIMEOUT_MINUTES, *where_params, limit),
        ).fetchall()

        # バッチでタグ取得
        fetched_ids = [row["id"] for row in rows]
        tags_map = get_entity_tags_batch(conn, "activity_tags", "activity_id", fetched_ids)

        activities = []
        for row in rows:
            activity = row_to_dict(row)
            full_description = activity["description"] or ""
            item = {
                "id": activity["id"],
                "title": activity["title"],
                "description": full_description[:ACTIVITY_DESC_MAX_LEN],
                "status": activity["status"],
                "tags": tags_map.get(activity["id"], []),
                "created_at": activity["created_at"],
                "updated_at": activity["updated_at"],
                "is_heartbeat_active": bool(activity["is_heartbeat_active"]),
            }
            if len(full_description) > ACTIVITY_DESC_MAX_LEN:
                item["description"] += DESC_ELLIPSIS
                item["description_truncated"] = True
            strip_entity_id_inplace(item)
            activities.append(item)

        result: dict = {"activities": activities, "total_count": total_count}
        _attach_later_records(conn, result)
        return result

    except Exception as e:
        return {
            "error": {
                "code": "DATABASE_ERROR",
                "message": str(e),
            }
        }
    finally:
        conn.close()


def _attach_later_records(conn, result: dict) -> None:
    """印だけの人待ち（askにも人の条件にも無い）の活動に、待ち始めより後の別の記録があれば足す（in-place）。"""
    from src.services import wait_evidence_service

    found = wait_evidence_service.later_records_for_activities(
        conn, [a["id_raw"] for a in result["activities"]]
    )
    if not found:
        return
    for activity in result["activities"]:
        if activity["id_raw"] in found:
            activity["later_records"] = found[activity["id_raw"]]
    result["later_records_hint"] = wait_evidence_service.HINT


def get_active_domains_with_conn(conn) -> list[dict]:
    """アクティブなアクティビティ（in_progress/pending、および期限切れsnoozed）がある
    domain:タグを取得する（conn共有版）。

    期限切れsnoozedをpending相当に含めるのは表示時の評価のみで、statusの書き換えは
    行わない（_EXPIRED_SNOOZED_SQL参照）。

    Returns:
        [{"tag_id": int, "name": str}, ...]（name順ソート）
    """
    rows = conn.execute(
        f"""
        SELECT DISTINCT t.id AS tag_id, t.name
        FROM tags t
        JOIN activity_tags at ON t.id = at.tag_id
        JOIN activities a ON at.activity_id = a.id
        WHERE t.namespace = 'domain'
          AND (a.status IN ('in_progress', 'pending') OR {_EXPIRED_SNOOZED_SQL})
        ORDER BY t.name
        """,
    ).fetchall()
    return [row_to_dict(r) for r in rows]


def get_active_domains() -> list[dict]:
    """アクティブなアクティビティ（in_progress/pending）があるdomain:タグを取得する。"""
    conn = get_connection()
    try:
        return get_active_domains_with_conn(conn)
    finally:
        conn.close()


def get_active_activities_by_tag_with_conn(conn, tag_id: int) -> list[dict]:
    """domain:タグに紐づくホットアクティビティを取得する（conn共有版）。

    期限切れsnoozedはpending相当として含める（statusを'pending'として返すが、DBの
    statusは書き換えない。表示時の評価のみ。_EXPIRED_SNOOZED_SQL参照）。

    last_heartbeat_session_id は呼び出し側（dashboard_service）が自セッション
    照合に使うため一緒に返す。

    Returns:
        [{"id": int, "title": str, "status": str, "updated_at": str,
          "last_heartbeat_session_id": str | None, "is_heartbeat_active": bool}, ...]
        （in_progress優先、updated_at降順）
    """
    rows = conn.execute(
        f"""
        SELECT a.id, a.title, {_DISPLAY_STATUS_SQL} AS status, a.updated_at, a.last_heartbeat_session_id,
               CASE WHEN a.last_heartbeat_at > datetime('now', '-' || ? || ' minutes') THEN 1 ELSE 0 END AS is_heartbeat_active
        FROM activities a
        JOIN activity_tags at ON a.id = at.activity_id
        WHERE at.tag_id = ?
          AND (a.status IN ('in_progress', 'pending') OR {_EXPIRED_SNOOZED_SQL})
        ORDER BY CASE a.status WHEN 'in_progress' THEN 0 ELSE 1 END,
                 a.updated_at DESC
        """,
        (HEARTBEAT_TIMEOUT_MINUTES, tag_id),
    ).fetchall()
    result = []
    for r in rows:
        d = row_to_dict(r)
        d["is_heartbeat_active"] = bool(d["is_heartbeat_active"])
        result.append(d)
    return result


def get_active_activities_by_tag(tag_id: int) -> list[dict]:
    """domain:タグに紐づくホットアクティビティ（pending + in_progress）を取得する。"""
    conn = get_connection()
    try:
        return get_active_activities_by_tag_with_conn(conn, tag_id)
    finally:
        conn.close()


def get_pinned_active_activities_with_conn(conn) -> list[dict]:
    """pinsテーブルでtargetがactivityになっているactive activitiesを取得する（conn共有版）。

    pinsテーブルを介したpin関係のうち target_type='activity' のものを引き、
    status IN ('in_progress', 'pending') の activity（および期限切れsnoozed。
    pending相当として表示時に評価するのみでDBのstatusは書き換えない。
    _EXPIRED_SNOOZED_SQL参照）を返す。
    複数の source（tag/activity 等）から同じ activity にpinされている場合でも
    DISTINCT で1件に集約する。

    Returns:
        [{"id": int, "title": str, "status": str, "updated_at": str,
          "last_heartbeat_session_id": str | None, "is_heartbeat_active": bool}, ...]
        （updated_at 降順、id を tie-breaker）
    """
    rows = conn.execute(
        f"""
        SELECT DISTINCT a.id, a.title, {_DISPLAY_STATUS_SQL} AS status, a.updated_at,
               a.last_heartbeat_session_id,
               CASE WHEN a.last_heartbeat_at > datetime('now', '-' || ? || ' minutes') THEN 1 ELSE 0 END AS is_heartbeat_active
        FROM activities a
        JOIN pins p ON p.target_type = 'activity' AND p.target_id = a.id
        WHERE (a.status IN ('in_progress', 'pending') OR {_EXPIRED_SNOOZED_SQL})
        ORDER BY a.updated_at DESC, a.id DESC
        """,
        (HEARTBEAT_TIMEOUT_MINUTES,),
    ).fetchall()
    result = []
    for r in rows:
        d = row_to_dict(r)
        d["is_heartbeat_active"] = bool(d["is_heartbeat_active"])
        result.append(d)
    return result


def get_pinned_active_activities() -> list[dict]:
    """pinsテーブルでtargetがactivityになっているactive activitiesを取得する。"""
    conn = get_connection()
    try:
        return get_pinned_active_activities_with_conn(conn)
    finally:
        conn.close()


def _validate_stop_reason(reason: str | None, holder: str | None, source: str) -> dict | None:
    """止まっている理由の引数を確かめる。問題なければNone。reasonが空文字なら消す指定。"""
    if source not in STOP_REASON_SOURCES:
        return {"error": {"code": "VALIDATION_ERROR", "message": f"source must be one of {list(STOP_REASON_SOURCES)}"}}
    if reason is None:
        if holder is not None:
            return {"error": {"code": "VALIDATION_ERROR", "message": "stop_holder is only accepted together with stop_reason"}}
        return None
    if reason.strip() == "":
        if holder is not None:
            return {
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "an empty stop_reason clears the reason; do not pass stop_holder with it",
                }
            }
        return None
    if holder not in STOP_HOLDERS:
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": f"stop_holder must be one of {list(STOP_HOLDERS)} when stop_reason is given",
            }
        }
    if len(_one_line(reason)) > STOP_REASON_MAX_LEN:
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": f"stop_reason must be at most {STOP_REASON_MAX_LEN} characters (one line)",
            }
        }
    return None


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _stop_reason_assignments(reason: str, holder: str | None, source: str) -> tuple[list[str], list[Any]]:
    """UPDATEのSET句に足す止まっている理由の4列。reasonが空文字なら4列ともNULLにする。"""
    if reason.strip() == "":
        return (
            ["stop_reason = NULL", "stop_holder = NULL", "stop_reason_source = NULL", "stop_reason_at = NULL"],
            [],
        )
    return (
        ["stop_reason = ?", "stop_holder = ?", "stop_reason_source = ?", "stop_reason_at = CURRENT_TIMESTAMP"],
        [_one_line(reason), holder, source],
    )


def _parse_stop_check(value: object) -> dict | None:
    """update_activityのstop_checkを確かめる。{"target", "done"} か {"seen"}。不正なら ValueError。"""
    if value is None:
        return None
    if isinstance(value, dict) and set(value) == {"seen"}:
        return {"seen": parse_seen(value["seen"], "stop_check.seen")}
    return parse_check(value, "stop_check")


def _stop_check_assignments(
    conn: sqlite3.Connection, activity_id: int, reason: str | None, check: dict | None, source: str
) -> tuple[list[str], list[Any], dict | None]:
    """止まっている理由の確かめ方の4列に書くもの。(SET句, 値, エラー) を返す。

    確かめ方のある理由は、見たもの（seen）を渡さないと消すことも別の理由に替えることもできない。
    見回りは対象を見ていないので、そういう理由に触らせない。
    """
    row = conn.execute(
        "SELECT stop_reason, stop_check_target, stop_check_done FROM activities WHERE id = ?", (activity_id,)
    ).fetchone()
    if row is None:
        return [], [], None  # NOT_FOUNDはUPDATEの側で返す
    changes_reason = reason is not None and _one_line(reason) != (row["stop_reason"] or "")
    has_check = row["stop_check_target"] is not None
    if has_check and changes_reason and source == "patrol":
        return [], [], {"error": {"code": "CONFLICT", "message": "the reason has a check; the worker must look at it first"}}
    seen = (check or {}).get("seen")
    if has_check and changes_reason and seen is None:
        return [], [], {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": (
                    f"the current stop reason has a check: look at {row['stop_check_target']!r} for "
                    f"{row['stop_check_done']!r} and pass what you saw as stop_check={{\"seen\": ...}}. "
                    "Someone saying it is done is not enough"
                ),
            }
        }
    if seen is not None and not has_check:
        return [], [], {
            "error": {"code": "VALIDATION_ERROR", "message": "stop_check.seen needs a stop reason with a check"}
        }
    if check is not None and seen is None:
        if not (_one_line(reason) if reason is not None else row["stop_reason"]):
            return [], [], {
                "error": {"code": "VALIDATION_ERROR", "message": "stop_check needs a stop_reason to belong to"}
            }
        return (
            ["stop_check_target = ?", "stop_check_done = ?", "stop_check_seen = NULL", "stop_checked_at = NULL"],
            [check["target"], check["done"]],
            None,
        )
    if changes_reason:
        return (
            [f"{c} = NULL" for c in ("stop_check_target", "stop_check_done", "stop_check_seen", "stop_checked_at")],
            [],
            None,
        )
    if seen is not None:
        return ["stop_check_seen = ?", "stop_checked_at = CURRENT_TIMESTAMP"], [seen], None
    return [], [], None


def _attach_stop_check_request(result: dict) -> None:
    """人か外の待ちで止めたのに確かめ方が無ければ、書き足しを求める（in-place）。"""
    stop = result.get("stop_reason")
    if stop and stop["holder"] in ("human", "external") and "check" not in stop:
        result["check_request"] = done_check_service.STOP_REQUEST


def _read_stop_reason(conn: sqlite3.Connection, activity_id: int) -> dict | None:
    row = conn.execute(
        "SELECT stop_reason, stop_holder, stop_reason_source, stop_reason_at, stop_check_target, stop_check_done, "
        "stop_check_seen, stop_checked_at FROM activities WHERE id = ?",
        (activity_id,),
    ).fetchone()
    if row is None or row["stop_reason"] is None:
        return None
    stop = {
        "reason": row["stop_reason"],
        "holder": row["stop_holder"],
        "source": row["stop_reason_source"],
        "at": row["stop_reason_at"],
    }
    if row["stop_check_target"] is not None:
        stop["check"] = {"target": row["stop_check_target"], "done": row["stop_check_done"]}
        if row["stop_checked_at"] is not None:
            stop["check"] |= {"seen": row["stop_check_seen"], "checked_at": row["stop_checked_at"]}
    return stop


def _db_time(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _patrol_conflict(conn: sqlite3.Connection, activity_id: int, seen_touch_at: str | None) -> dict | None:
    """見回りが書いてよいか。作業が読んだ後に動いた・作業者の理由がまだ生きている、ならCONFLICT。

    作業者の理由が生きているかは止まり方の一覧と同じ規則（書いてから
    HEARTBEAT_TIMEOUT_MINUTESを超えて触られていなければ生きている）で見る。
    """
    row = conn.execute(
        "SELECT MAX(updated_at, COALESCE(last_heartbeat_at, '')) AS touch, stop_reason, "
        "stop_reason_source, stop_reason_at FROM activities WHERE id = ?",
        (activity_id,),
    ).fetchone()
    if row is None:
        return None  # NOT_FOUNDはUPDATEの側で返す
    if seen_touch_at is not None and (row["touch"] or "") != seen_touch_at:
        return {"error": {"code": "CONFLICT", "message": "the activity was touched after the board was read"}}
    if row["stop_reason"] and row["stop_reason_source"] == "worker":
        written, touched = _db_time(row["stop_reason_at"]), _db_time(row["touch"])
        if written is not None and (
            touched is None or (touched - written).total_seconds() <= HEARTBEAT_TIMEOUT_MINUTES * 60
        ):
            return {"error": {"code": "CONFLICT", "message": "a reason written by the worker is still current"}}
    return None


def set_stop_reason(
    activity_id: int,
    reason: str | None,
    holder: str | None = None,
    source: str = "worker",
    seen_touch_at: str | None = None,
    check: dict | None = None,
) -> dict:
    """止まっている理由を書く（止まり方の一覧のstop.reasonに出す一行）。reasonが空文字なら消す。

    holderは誰の手にあるか（human・claude・external、書くときは必須）、sourceは誰が書いたか
    （worker＝作業者・patrol＝見回り）。書いた時刻をstop_reason_atに残す。消すときは4列とも
    NULLにする。updated_atは変えない（理由を書き置くことは作業を進めたことにならないため）。

    見回り（patrol）は、作業者がまだ生きている理由を書いていれば上書きしない。seen_touch_at
    （見回りが読んだときの止まり方の一覧のlast_touch_at）を渡すと、その後に作業が触られていれば
    書かない。どちらもCONFLICTを返す。

    checkは確かめ方（_parse_stop_checkの形）。reasonがNoneなら、今の理由の確かめ方だけを書く。

    Returns:
        {"activity_id", "stop_reason": {reason, holder, source, at, check?} | None, "check_request"?}
    """
    if not isinstance(reason, str) and not (reason is None and check is not None):
        return {"error": {"code": "VALIDATION_ERROR", "message": "reason must be a string (empty string clears it)"}}
    err = _validate_stop_reason(reason, holder, source)
    if err:
        return err
    try:
        parsed = _parse_stop_check(check)
    except ValueError as e:
        return {"error": {"code": "VALIDATION_ERROR", "message": str(e)}}
    parts, values = _stop_reason_assignments(reason, holder, source) if reason is not None else ([], [])
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if source == "patrol":
            conflict = _patrol_conflict(conn, activity_id, seen_touch_at)
            if conflict:
                return conflict
        check_parts, check_values, refused = _stop_check_assignments(conn, activity_id, reason, parsed, source)
        if refused:
            return refused
        cur = conn.execute(
            f"UPDATE activities SET {', '.join([*parts, *check_parts]) or 'id = id'} WHERE id = ?",
            (*values, *check_values, activity_id),
        )
        if cur.rowcount == 0:
            return {"error": {"code": "NOT_FOUND", "message": f"Activity with id {activity_id} not found"}}
        conn.commit()
        result = {"activity_id": activity_id, "stop_reason": _read_stop_reason(conn, activity_id)}
        if source == "worker":
            _attach_stop_check_request(result)
        return result
    except Exception as e:
        conn.rollback()
        return {"error": {"code": "DATABASE_ERROR", "message": str(e)}}
    finally:
        conn.close()


def update_activity(
    activity_id: int,
    status: str | None = None,
    title: str | None = None,
    description: str | None = None,
    tags: list[str] | None = None,
    closed_by: str | None = None,
    closed_reason: str | None = None,
    move_asks_to: int | None = None,
    move_ask_ids: list[int] | None = None,
    stop_reason: str | None = None,
    stop_holder: str | None = None,
    stop_check: dict | None = None,
    before_close: Callable[[sqlite3.Connection, list[int]], dict | None] | None = None,
) -> dict:
    """
    アクティビティを更新する（ステータス、タイトル、説明、タグを変更可能）

    snoozed状態のアクティビティに対しstatusを指定せず他フィールドのみ更新すると、
    自動的にstatus="pending"へ復活する。

    Args:
        activity_id: アクティビティID
        status: 新しいステータス（optional）
        title: 新しいタイトル（optional、35字以内）。変えると、前の題を説明の末尾に
            「前の題: 」の行で残す。説明を書き換えてもその行は残る
        description: 新しい説明（optional）。現在値の先頭200字（末尾の省略記号・前後の空白は
            無視）と一致する値（get_activitiesが切って返した形）はVALIDATION_ERRORで拒否する
        tags: 新しいタグ配列（optional、指定時は全置換。1個以上必須）
        closed_by: activityを閉じた意思の主体（"user"|"claude"|"external"）。
            status="completed"と同時のときだけ受け付ける。省略時、紐づくgoalが
            判定済みなら"goal_judge"がサーバー側で書かれる（'goal_judge'と、自動で
            閉じたことを示す'auto'は引数として渡せない）
        closed_reason: 閉じた理由（自由文）。status="completed"と同時のときだけ
            受け付ける
        move_asks_to: このactivityを止めている未決着ask（openまたは回答済み未triage）の
            blockを、指定したactivityへ付け替える。付け替え先は存在し、完了済みでない
            こと。他のフィールドの更新・status変更と同じ呼び出しで行える
        move_ask_ids: move_asks_toと一緒に渡すと、そのaskだけを付け替える。省略時は
            未決着askを全件付け替える。このactivityを止めている未決着askでないidが
            あれば、何も変更せずVALIDATION_ERRORにする
        stop_reason: 止まっている理由の一行（止まり方の一覧のstop.reasonに出す）。空文字で消す。
            書いた主体はworker（作業者）として残す。これだけを渡したときはupdated_atを
            変えず、snoozedも復活させない（set_stop_reason）
        stop_holder: stop_reasonと一緒に、誰の手にあるか（"human"|"claude"|"external"）
        stop_check: 済んだと分かる確かめ方 {"target", "done"}、または見た結果 {"seen"}。確かめ方のある
            理由を消す・別の理由に替えるにはseenが要る。updated_atの扱いはstop_reasonと同じ
        before_close: 未完了からcompletedにする直前に、接続と閉じる作業のidの列で呼ぶ。
            エラーのdictを返したら、何も書かずにそれを返す

    Returns:
        更新されたアクティビティ情報。既にcompletedのactivityへstatus="completed"を
        再度指定し、かつclosed_by/closed_reasonも渡した場合、その値は1回目の記録を
        保持したまま書き換わらない。この場合closed_fields_unchanged=trueを応答に足す
        （closed_by/closed_reasonを渡さなければ、このキーは付かない）。
        status="completed"の呼び出しでは、紐づくgoalが未判定ならgoal_hintも返す
        （拒否はしない）。同じ呼び出しで、このactivityを止めている未決着ask
        （付け替え後に残ったもの）があれば{id_raw, question, status}の一覧を
        pending_asksに添える（完了は止めない）。付け替えたaskはmoved_asksに返す。
        stop_reasonを渡したときは書いた後の値をstop_reason（消したならNone）に返す
    """
    stop_err = _validate_stop_reason(stop_reason, stop_holder, "worker")
    if stop_err:
        return stop_err
    others = (status, title, description, tags, closed_by, closed_reason, move_asks_to, move_ask_ids)
    if (stop_reason is not None or stop_check is not None) and all(v is None for v in others):
        return set_stop_reason(activity_id, stop_reason, stop_holder, source="worker", check=stop_check)
    try:
        parsed_stop_check = _parse_stop_check(stop_check)
    except ValueError as e:
        return {"error": {"code": "VALIDATION_ERROR", "message": str(e)}}

    if move_ask_ids is not None and move_asks_to is None:
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "move_ask_ids is only accepted together with move_asks_to",
            }
        }

    # 最低1つのオプショナルパラメータが必要
    if (
        status is None
        and title is None
        and description is None
        and tags is None
        and closed_by is None
        and closed_reason is None
        and move_asks_to is None
    ):
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": (
                    "At least one of status, title, description, tags, move_asks_to, "
                    "or stop_reason must be provided"
                ),
            }
        }

    # ステータスバリデーション（closed_by/closed_reasonのチェックより先に行う。
    # 後段はstatusの値が有効である前提で"completed"と比較するため、無効な
    # statusを先に弾かないと無関係なclosed_by/closed_reasonのエラーが返る）
    if status is not None and status not in REAL_STATUSES:
        return {
            "error": {
                "code": "INVALID_STATUS",
                "message": f"Invalid status: {status}. Must be one of {sorted(REAL_STATUSES)}",
            }
        }

    # closed_by/closed_reasonはstatus='completed'と同時のときだけ受け付ける
    if (closed_by is not None or closed_reason is not None) and status != "completed":
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "closed_by and closed_reason are only accepted together with status='completed'",
            }
        }
    if closed_by is not None and closed_by not in VALID_CLOSED_BY:
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": f"closed_by must be one of {sorted(VALID_CLOSED_BY)}",
            }
        }

    # タグのバリデーション（tags指定時のみ）
    parsed_tags: list[tuple[str, str]] | None = None
    if tags is not None:
        parsed = validate_and_parse_tags(tags, required=True)
        if isinstance(parsed, dict):
            return parsed
        parsed_tags = parsed

    # titleのバリデーション
    title_err = validate_title(title)
    if title_err:
        return title_err

    # 空文字バリデーション
    if title is not None and title.strip() == "":
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "title must not be empty",
            }
        }

    if description is not None and description.strip() == "":
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "description must not be empty",
            }
        }

    conn = get_connection()
    try:
        # 題か説明を書くときは、読んだ説明をもとに前の題の行を組むので、読む前に書き込みロックを取る
        if title is not None or description is not None:
            conn.execute("BEGIN IMMEDIATE")

        # 現在のアクティビティ情報を取得
        cursor = conn.execute("SELECT * FROM activities WHERE id = ?", (activity_id,))
        row = cursor.fetchone()
        if not row:
            return {
                "error": {
                    "code": "NOT_FOUND",
                    "message": f"Activity with id {activity_id} not found",
                }
            }

        # 一覧で切られたdescription（先頭200字＋省略記号）をそのまま書き戻すと
        # 後半が消えるため止める
        current_description = row["description"] or ""
        if (
            description is not None
            and len(current_description) > ACTIVITY_DESC_MAX_LEN
            and description.strip().removesuffix(DESC_ELLIPSIS)
            == current_description[:ACTIVITY_DESC_MAX_LEN]
        ):
            return {
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": (
                        "description is the truncated form shown in get_activities "
                        f"(first {ACTIVITY_DESC_MAX_LEN} chars + '{DESC_ELLIPSIS}'). "
                        "Fetch the full text with get_by_ids before rewriting"
                    ),
                }
            }

        check_parts: list[str] = []
        check_values: list[Any] = []
        if stop_reason is not None or parsed_stop_check is not None:
            check_parts, check_values, check_err = _stop_check_assignments(
                conn, activity_id, stop_reason, parsed_stop_check, "worker"
            )
            if check_err:
                return check_err

        moved_asks: list[dict] = []
        if move_asks_to is not None:
            move_result = ask_handover_service.move_pending_asks_with_conn(
                conn, activity_id, move_asks_to, move_ask_ids
            )
            if "error" in move_result:
                return move_result
            moved_asks = move_result["moved"]

        # snoozed中にstatus指定なしでフィールド更新 → 自動復活
        old_status = row["status"]
        if status is None and old_status == "snoozed":
            status = "pending"

        # completedへの遷移時だけclosed_at/closed_by/closed_reasonを書く。
        # 既にcompletedのactivityにstatus='completed'を渡しても書き換えない
        # （closed_*は「最後に閉じたときの記録」であり、その遷移では閉じ直して
        # いないため）。
        is_completing = status == "completed" and old_status != "completed"
        if is_completing and before_close is not None and (refused := before_close(conn, [activity_id])):
            conn.rollback()
            return refused
        # 既にcompletedのactivityへstatus="completed"を再度指定し、かつ
        # closed_by/closed_reasonも渡された場合、その値は書き換わらない
        # （is_completingがFalseのため）。呼び出し側が「書き込まれた」と
        # 思い込まないよう、応答でその旨を知らせる
        reclose_without_rewrite = (
            status == "completed"
            and old_status == "completed"
            and (closed_by is not None or closed_reason is not None)
        )
        resolved_closed_by = None
        resolved_closed_reason = None
        if is_completing:
            resolved_closed_by = closed_by
            resolved_closed_reason = closed_reason
            if resolved_closed_by is None:
                goal_link_row = conn.execute(
                    """
                    SELECT g.closed AS goal_closed, g.judge_note AS judge_note
                    FROM goal_activities ga
                    JOIN goals g ON g.id = ga.goal_id
                    WHERE ga.activity_id = ? AND ga.goal_id IS NOT NULL
                    """,
                    (activity_id,),
                ).fetchone()
                if goal_link_row is not None and goal_link_row["goal_closed"] == 1:
                    resolved_closed_by = "goal_judge"
                    resolved_closed_reason = (
                        closed_reason if closed_reason is not None else goal_link_row["judge_note"]
                    )

        # 生 ID リテラルを {{cite:...}} に変換する。update系はUPDATE対象の
        # activity_idが呼び出し時点で既に存在する行のため（add系と異なりINSERT
        # による確定を待つ必要がない）、SET句組み立て前に変換を先に行い、
        # 変換前後の値のどちらを書くかで2段UPDATEになるのを避け1回のUPDATEに統合する。
        # 変換対象は呼び出し引数として明示された field のみ (title/description が
        # None の場合は既存値を触らない)。
        conversion = apply_raw_to_cite_conversion(
            conn,
            entity_type="activity",
            entity_id=activity_id,
            fields_payload={
                k: v for k, v in {"title": title, "description": description}.items()
                if v is not None
            },
            tool_name="update_activity",
        )
        converted_fields = conversion["fields"]
        converted_title = converted_fields.get("title")
        converted_description = converted_fields.get("description")

        # 題を変えるときと説明を書き換えるときは、前の題の行を説明に残す
        replaced_title = (
            row["title"] if title is not None and converted_title != row["title"] else None
        )
        written_description = None
        if description is not None or replaced_title is not None:
            written_description = keep_previous_titles(
                current_description,
                converted_description if description is not None else current_description,
                replaced_title,
            )

        # 動的SQL構築: 指定されたフィールドのみUPDATEする
        set_parts: list[str] = []
        values: list[Any] = []

        if status is not None:
            set_parts.append("status = ?")
            values.append(status)

        if title is not None:
            set_parts.append("title = ?")
            values.append(converted_title)

        if written_description is not None:
            set_parts.append("description = ?")
            values.append(written_description)
        if description is not None:
            set_parts.append("description_updated_at = CURRENT_TIMESTAMP")

        if is_completing:
            set_parts.append("closed_at = CURRENT_TIMESTAMP")
            set_parts.append("closed_by = ?")
            values.append(resolved_closed_by)
            set_parts.append("closed_reason = ?")
            values.append(resolved_closed_reason)
        elif status == "shelved" and old_status != "shelved":
            # 手で棚上げしたら、前回の自動クローズの記録（closed_by='auto'等）を消す。
            # 残すと棚上げ件数の判定が「CALMが自分で片付けたもの」として除外してしまう。
            # 既にshelvedの行への再指定（PATCHが同じstatusを送る等）では消さない。
            # 消すと、CALMが棚上げしたまま誰も戻していないものが件数に戻ってしまう
            set_parts.append("closed_at = NULL")
            set_parts.append("closed_by = NULL")
            set_parts.append("closed_reason = NULL")

        # タグの全置換（tags指定時のみ）
        if parsed_tags is not None:
            conn.execute("DELETE FROM activity_tags WHERE activity_id = ?", (activity_id,))
            tag_ids = ensure_tag_ids(conn, parsed_tags)
            link_tags(conn, "activity_tags", "activity_id", activity_id, tag_ids)

        if stop_reason is not None:
            stop_parts, stop_values = _stop_reason_assignments(stop_reason, stop_holder, "worker")
            set_parts.extend(stop_parts)
            values.extend(stop_values)
        set_parts.extend(check_parts)
        values.extend(check_values)

        set_parts.append("updated_at = CURRENT_TIMESTAMP")
        resuming = is_resuming(old_status, status)
        if resuming:
            set_parts.append("resumed_at = CURRENT_TIMESTAMP")

        set_clause = ", ".join(set_parts)
        values.append(activity_id)

        conn.execute(
            f"UPDATE activities SET {set_clause} WHERE id = ?",
            tuple(values),
        )
        if resuming:
            note_reopened_with_conn(conn, activity_id, old_status)

        # citations 全削除→再投入 (本文無変更でも実施)
        new_title = converted_title if title is not None else row["title"]
        new_description = written_description if written_description is not None else row["description"]
        upsert_citations_for_owner_with_conn(
            conn, "activity", activity_id,
            title=new_title, description=new_description,
        )

        conn.commit()

        # 更新後のアクティビティを取得
        cursor = conn.execute("SELECT * FROM activities WHERE id = ?", (activity_id,))
        row = cursor.fetchone()
        if not row:
            raise Exception("Failed to retrieve updated activity")

        # タグを取得
        tag_strings = get_entity_tags(conn, "activity_tags", "activity_id", activity_id)

        updated = row_to_dict(row)

        # title/description/tagsが変更された場合、embeddingを再生成
        if title is not None or description is not None or parsed_tags is not None:
            tag_text = " ".join(tag_strings) if tag_strings else ""
            generate_and_store_embedding(
                "activity", activity_id,
                build_embedding_text(updated["title"], updated["description"], tag_text),
            )

        result = {"activity_id": activity_id, "status": updated["status"]}

        if reclose_without_rewrite:
            result["closed_fields_unchanged"] = True

        if stop_reason is not None or stop_check is not None:
            result["stop_reason"] = _read_stop_reason(conn, activity_id)
            _attach_stop_check_request(result)

        if moved_asks:
            result["moved_asks"] = moved_asks

        # completedにする呼び出しでは、このactivityを止めている未決着askを添える
        # （完了は止めない）。完了のコミット後に読み、失敗しても完了は失わない。
        if status == "completed":
            try:
                pending_asks = ask_handover_service.get_pending_asks_blocking(conn, activity_id)
                if pending_asks:
                    result["pending_asks"] = pending_asks
                    if any(a.get("no_open_work_left") for a in pending_asks):
                        result["pending_asks_hint"] = PENDING_ASKS_OBSOLETE_HINT
            except Exception as e:
                capture_signal_safe(
                    "machine_error",
                    f"update_activityでpending_asks取得に失敗: activity {activity_id}",
                    source="tool:update_activity",
                    detail=str(e),
                )

                # completedにする呼び出しでは、紐づくgoalが未判定ならgoal_hintを添える
        # （拒否はしない）。完了のコミットの後に組み立て、例外が出ても完了は
        # 失わずgoal_hintにエラーの形を置くだけにする。
        if status == "completed":
            try:
                goal_hint = goal_service.build_goal_hint(conn, activity_id)
                if goal_hint is not None:
                    result["goal_hint"] = goal_hint
            except Exception as e:
                result["goal_hint"] = {
                    "error": {
                        "code": "DATABASE_ERROR",
                        "message": "goal_hint を組み立てられなかった",
                    }
                }
                capture_signal_safe(
                    "machine_error",
                    f"update_activityでgoal_hint組み立てに失敗: activity {activity_id}",
                    source="tool:update_activity",
                    detail=str(e),
                )

        return result

    except sqlite3.IntegrityError as e:
        conn.rollback()
        return {
            "error": {
                "code": "CONSTRAINT_VIOLATION",
                "message": str(e),
            }
        }
    except Exception as e:
        conn.rollback()
        return {
            "error": {
                "code": "DATABASE_ERROR",
                "message": str(e),
            }
        }
    finally:
        conn.close()


def rename_activity(activity_id: int, title: str) -> dict:
    """人が端末から題だけを付け直す。検証はupdate_activityと同じ（長さ・空文字）。

    寝かせた作業は、題を変えただけで未着手に戻らないよう、statusを寝かせのまま渡す
    （update_activityはstatus指定なしの更新で寝かせを起こすため）。"""
    if not isinstance(title, str):
        return {"error": {"code": "VALIDATION_ERROR", "message": "title must be a string"}}
    title = title.strip()
    conn = get_connection()
    try:
        row = conn.execute("SELECT status FROM activities WHERE id = ?", (activity_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return {"error": {"code": "NOT_FOUND", "message": f"Activity with id {activity_id} not found"}}
    keep = "snoozed" if row["status"] == "snoozed" else None
    result = update_activity(activity_id, title=title, status=keep)
    if "error" in result:
        return result
    return {"activity_id": activity_id, "title": title, "status": result.get("status")}
