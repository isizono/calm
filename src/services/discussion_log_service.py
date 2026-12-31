"""議論ログ管理サービス"""
import re
import sqlite3
from typing import Any

from src.db import get_connection, inserted_row_id, row_to_dict
from src.services import (
    board_service,
    subject_service,
    validity_service,
    write_receipt_service,
)
from src.services.budget_service import count_entities_for_topics
from src.services.citations_pure import truncate_keeping_cites
from src.services.citations_service import (
    apply_and_writeback_conversions,
    upsert_citations_for_owner_with_conn,
)
from src.services.condition_resolution import (
    notify_answered_asks,
    parse_resolves,
    resolve_conditions_with_conn,
)
from src.services.embedding_service import (
    build_embedding_text,
    generate_and_store_embedding,
)
from src.services.item_keys import unknown_key_warnings
from src.services.readable_id import strip_entity_id_inplace
from src.services.relation_service import _add_relation_with_conn
from src.services.tag_service import (
    ensure_tag_ids,
    get_effective_tags_batch,
    get_effective_tags_batch_by_ids,
    link_tags,
    validate_and_parse_tags,
)


def _auto_generate_title(content: str) -> str | None:
    """contentの先頭行からtitleを自動生成する。生成できない場合はNoneを返す。

    50字で切るとき、`{{cite:X#NNN}}` の途中では切らない（テンプレの手前で切る）。
    """
    first_line = re.split(r'\n|\\n', content.strip(), maxsplit=1)[0].strip()
    title = truncate_keeping_cites(first_line, 50)
    return title if title else None


# activityの一覧でたどる、つながる話題の数の上限（新しい順）
_ACTIVITY_TOPICS_MAX = 10

_ITEM_KEYS = (
    "topic_id", "content", "title", "tags", "resolves",
    "question_to", "reply_to", "closes_questions", "notice", "validity",
)


def add_logs(items: list[dict], caller_session_id: str | None = None) -> dict:
    """
    複数のログを一括追加する（最大10件）。

    SAVEPOINT方式で各アイテムを個別に処理し、部分成功を許容する。
    embedding生成はcreated分のみ一括で行う。

    Args:
        items: ログ情報のリスト。各要素は以下のキーを持つ:
            - topic_id (int, 必須): 対象トピックのID
            - content (str, 必須): 議論内容（マークダウン可）
            - title (str, optional): ログのタイトル。省略時はcontentの先頭行から自動生成
            - tags (list[str], optional): 追加タグ。省略時はtopicのタグを継承
            - resolves (list[int], optional): このログが答えになるgoal条件のid。同じitemの中で
              state='satisfied'・bound=(log, 新id)・checked_at=now にする。束縛先がaskなら
              そのaskを振り分け済み（dismissed）まで進める。条件が無い・openでない・activity/decision/log/materialに
              束縛済みのときはitemエラー（ログも作られない）
            - question_to (str, optional): boardタグのtopicに問いとして投稿する。呼んだ相手の名前、
              誰も呼んでいなければ"なし"
            - reply_to (int, optional): 返事先の問いのログid
            - closes_questions (list[int], optional): このログで答えを受け入れて閉じる問いのログid。
              問いでない・閉じているときはitemエラー
            - notice (bool, optional): 掲示板への知らせ・経過。boardタグのtopicへの投稿は、上の3つか
              これのどれかが無いとitemエラー
            - validity (dict, optional): いつ時点の話か・終わりの日・前提の版・外の人（validity_service参照）
        caller_session_id: 呼出セッションの相関キー。記録=クエリ添付のセッション内重複排除と
            injection_telemetryの記録に使う。MCP context外の直接呼出ではNone

    Returns:
        {created: [...], errors: [{index, error}], related_records: [...]}
        どの引数でもないキーを渡したitemがあれば warnings [{index, unknown_keys, message}] が付く
        （ログは作成する）
        related_records（応答トップレベル、呼び出し全体で類似する既存記録上位3件
        [{type, id, title, snippet}]、similarity降順、topicを除く全種別が対象）は
        関連する既存の議論・決定・資材に気づくための導線。
    """
    # バリデーション: 1 <= len(items) <= 10
    if not items:
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "items must not be empty",
            }
        }
    if len(items) > 10:
        return {
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "items must not exceed 10",
            }
        }

    created: list[dict[str, Any]] = []
    errors = []
    notify_asks: list[int] = []

    conn = get_connection()
    try:
        # 読んでから書くと、間に別の接続が書き終えたとき、待たずに locked で落ちる。読む前に書き込みロックを取る
        conn.execute("BEGIN IMMEDIATE")
        for i, item in enumerate(items):
            conn.execute(f"SAVEPOINT item_{i}")
            try:
                topic_id = item.get("topic_id")
                if topic_id is None:
                    # 所属の無いログは判例の経路やtopicのタグの継承から漏れる
                    raise ValueError("topic_id is required")
                content = item.get("content", "")
                title = item.get("title")
                tags = item.get("tags")
                resolves = parse_resolves(item.get("resolves"))
                asked_to, reply_to = board_service.parse_post_marks(item)
                closes_questions = board_service.parse_closes_questions(item.get("closes_questions"))
                validity = validity_service.parse(item.get("validity"))

                # title自動生成
                title_is_auto = not title or not title.strip()
                if title_is_auto:
                    title = _auto_generate_title(content)
                    if not title:
                        raise ValueError("title and content cannot both be empty")

                # タグのバリデーション（tagsが指定された場合のみ）
                parsed_tags: list[tuple[str, str]] | None = None
                if tags is not None:
                    parsed = validate_and_parse_tags(tags)
                    if isinstance(parsed, dict):
                        raise ValueError(parsed["error"]["message"])
                    parsed_tags = parsed

                # 親 topic の存在チェック (旧 FK 制約相当の不変条件を維持)
                exists = conn.execute(
                    "SELECT 1 FROM discussion_topics WHERE id = ?",
                    (topic_id,),
                ).fetchone()
                if not exists:
                    raise sqlite3.IntegrityError(
                        f"topic_id {topic_id} does not exist in discussion_topics"
                    )

                # ログをINSERT (親 topic は relations.belongs_to で表現するため topic_id は持たせない)
                cursor = conn.execute(
                    "INSERT INTO discussion_logs (title, content) VALUES (?, ?)",
                    (title, content),
                )
                log_id = inserted_row_id(cursor)

                # 親 topic との belongs_to リレーションを記録
                _add_relation_with_conn(
                    conn, "log", log_id,
                    [{"type": "topic", "ids": [topic_id]}],
                )

                # タグをリンク（指定された場合のみ）
                if parsed_tags:
                    tag_ids = ensure_tag_ids(conn, parsed_tags)
                    link_tags(conn, "log_tags", "log_id", log_id, tag_ids)

                # 生 ID リテラルを {{cite:...}} に変換し、書き換わった本文を DB に書き戻す
                # (title は auto-generated 由来のため対象外、content のみ変換対象)
                converted = apply_and_writeback_conversions(
                    conn,
                    entity_type="log",
                    entity_id=log_id,
                    fields_payload={"content": content},
                    tool_name="add_logs",
                    table="discussion_logs",
                )
                content = converted["content"]
                if title_is_auto:
                    # 自動の題は変換後の本文から作り直す（生IDを題に残すと表示で展開されない）
                    regenerated = _auto_generate_title(content or "")
                    if regenerated and regenerated != title:
                        title = regenerated
                        conn.execute(
                            "UPDATE discussion_logs SET title = ? WHERE id = ?", (title, log_id)
                        )

                # 本文中の {{cite:X#NNN}} を citations テーブルに保存
                upsert_citations_for_owner_with_conn(
                    conn, "log", log_id, content=content
                )

                # このログが答えになる待ち（goal条件）を同じSAVEPOINTの中で閉じる
                item_notify: list[int] = []
                resolved = resolve_conditions_with_conn(
                    conn, resolves, "log", log_id, item_notify, session_id=caller_session_id
                )
                question = board_service.mark_post_with_conn(
                    conn, log_id, topic_id, asked_to, reply_to, caller_session_id,
                    other_kind=bool(closes_questions or item.get("notice")),
                )
                closed_questions = board_service.close_questions_with_conn(
                    conn, closes_questions, "log", log_id, caller_session_id
                )
                validity = validity_service.save_with_conn(conn, "log", log_id, validity, caller_session_id)

                conn.execute(f"RELEASE SAVEPOINT item_{i}")
                notify_asks.extend(item_notify)
                # topic_id は API 互換のため返す (DB カラムは 0047 で物理削除済み、
                # 親 topic 情報は relations.belongs_to が正)
                created_item: dict[str, Any] = {
                    "log_id": log_id,
                    "topic_id": topic_id,
                    "title": title,
                    "content": content,
                }
                if resolved:
                    created_item["resolved_conditions"] = resolved
                if question:
                    created_item["question"] = question
                if closed_questions:
                    created_item["closed_questions"] = closed_questions
                if validity:
                    created_item["validity"] = validity
                created.append(created_item)

            except Exception as e:
                conn.execute(f"ROLLBACK TO SAVEPOINT item_{i}")
                conn.execute(f"RELEASE SAVEPOINT item_{i}")
                # DBが塞がっていたなどは、中身を直さなくても、もう一度送れば入る
                error_code = (
                    "CONSTRAINT_VIOLATION" if isinstance(e, sqlite3.IntegrityError)
                    else "DATABASE_ERROR" if isinstance(e, sqlite3.OperationalError) else "ITEM_ERROR"
                )
                errors.append({
                    "index": i,
                    "error": {"code": error_code, "message": str(e)},
                })

        subject_service.autolink_in_write_with_conn(conn, [("log", c["log_id"]) for c in created])
        write_receipt_service.mark_with_conn(conn, [("log", c["log_id"]) for c in created])
        conn.commit()
        notify_answered_asks(notify_asks)
        if any(isinstance(item, dict) and item.get("reply_to") for item in items):
            # 掲示板の返事は、誰も読まなければ記録役に渡す。循環importを避けて関数内でimportする
            from src.services import unattended_pickup

            unattended_pickup.notify()

        # created分の有効タグを一括取得
        if created:
            created_ids = [c["log_id"] for c in created]
            tags_map = get_effective_tags_batch_by_ids(conn, "log", created_ids)

            # created_atを一括取得
            placeholders = ",".join("?" * len(created_ids))
            rows = conn.execute(
                f"SELECT id, created_at FROM discussion_logs WHERE id IN ({placeholders})",
                tuple(created_ids),
            ).fetchall()
            created_at_map = {row["id"]: row["created_at"] for row in rows}

            for c in created:
                c["tags"] = tags_map.get(c["log_id"], [])
                c["created_at"] = created_at_map.get(c["log_id"])

            # embedding一括生成（created分のみ。失敗してもエラーにしない）。
            # search_serviceは関数内importでcircular import回避のため。
            from src.services import search_service
            related_records_items = []
            for c in created:
                tag_text = " ".join(c["tags"]) if c["tags"] else ""
                embedding = generate_and_store_embedding(
                    "log", c["log_id"],
                    build_embedding_text(c["title"], c["content"], tag_text),
                )
                related_records_items.append({
                    "source_type": "log",
                    "source_id": c["log_id"],
                    "embedding": embedding,
                })

            # レスポンス軽量化: embedding生成後にcontentを除去
            for c in created:
                c.pop("content", None)

            # 記録=クエリ添付: 呼び出し全体で類似する既存記録（topicを除く全種別）
            # 上位3件を組み立てる。
            related_records = search_service.build_related_records_manifest(
                trigger_tool="add_logs",
                created_items=related_records_items,
                entity_types=search_service.RELATED_RECORDS_CROSS_TYPES,
                caller_session_id=caller_session_id,
            )
        else:
            related_records = []

        response: dict[str, Any] = {"created": created, "errors": errors, "related_records": related_records}
        if unknown := unknown_key_warnings(items, _ITEM_KEYS):
            response["warnings"] = unknown
        return response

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


def _count_logs_for_topics(
    conn: sqlite3.Connection,
    topic_ids: list[int],
    log_retract_filter: str,
    id_bound: tuple[str, int] | None = None,
) -> int:
    """topic_ids にbelongs_toするlog件数（DISTINCTで重複除外）を返す。

    id_bound=None なら topic 全体の総件数（start_id/limit の影響を受けない）。
    id_bound=(op, value) を渡すと `l.id op value` の範囲制約を追加する（op は内部
    生成の ">=" / "<=" リテラルのみ）。ページの残件数算出に使う。
    """
    return count_entities_for_topics(
        conn, "discussion_logs", "l", "log", topic_ids, log_retract_filter, id_bound
    )


def get_logs(
    entity_type: str,
    entity_id: int,
    start_id: int | None = None,
    limit: int = 30,
    include_retracted: bool = False,
) -> dict:
    """
    指定エンティティの議論ログを取得する。

    Args:
        entity_type: エンティティタイプ（"topic" または "activity"）
        entity_id: 対象エンティティのID
        start_id: 取得開始位置のログID（ページネーション用）
        limit: 取得件数上限（最大30件）
        include_retracted: Trueのとき取り消し済みログも含める（デフォルトFalse）

    Returns:
        議論ログ一覧（各logにtags付き）。
        entity_type == "topic" のとき、各 item は要求された topic_id を `topic_id` フィールドで返す。
        entity_type == "activity" のとき、各 item は `topic_id` フィールドを含まない
        (複数 topic に belongs_to する場合に「主たる親」を一意に決められないため、
         呼び出し側で必要なら relations.belongs_to を別途 query する設計)。
        total_count: 対象 topic 全体の log 総件数（retractフィルタ適用後、limit/start_idの影響を受けない）
        truncated: この応答が limit/start_id により後続の log を打ち切ったとき true
            （＝続きのページが存在する）
        remaining_count: この応答より後ろに残っている件数
        topics_capped: activity指定で、つながる話題が上限を超えて古い話題を数えていないときtrue
    """
    retract_filter = "" if include_retracted else " AND retracted_at IS NULL"

    if limit < 1:
        # 負の値は min(limit, 30) を素通りして SQLite の LIMIT -1（無制限）になる
        return {"error": {"code": "INVALID_PARAMETER", "message": "limit must be >= 1"}}

    conn = get_connection()
    try:
        # limitを30件に制限
        limit = min(limit, 30)

        if entity_type == "topic":
            topic_id = entity_id
            include_topic_id = topic_id
            # discussion_logs の親 topic は relations.belongs_to 経由で解決
            log_retract_filter = retract_filter.replace("retracted_at", "l.retracted_at")
            if start_id is None:
                rows = conn.execute(
                    f"""
                    SELECT l.* FROM discussion_logs l
                    JOIN relations r ON r.source_type = 'log' AND r.source_id = l.id
                                    AND r.target_type = 'topic' AND r.target_id = ?
                                    AND r.relation_type = 'belongs_to'
                    WHERE 1=1{log_retract_filter}
                    ORDER BY l.created_at ASC, l.id ASC
                    LIMIT ?
                    """,
                    (topic_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT l.* FROM discussion_logs l
                    JOIN relations r ON r.source_type = 'log' AND r.source_id = l.id
                                    AND r.target_type = 'topic' AND r.target_id = ?
                                    AND r.relation_type = 'belongs_to'
                    WHERE l.id >= ?{log_retract_filter}
                    ORDER BY l.created_at ASC, l.id ASC
                    LIMIT ?
                    """,
                    (topic_id, start_id, limit),
                ).fetchall()

            # バッチでタグ取得
            tags_map = get_effective_tags_batch(conn, "log", topic_id)
            marks = board_service.marks_for_logs_with_conn(conn, [row["id"] for row in rows])

            logs = []
            for row in rows:
                log = row_to_dict(row)
                # title fallback: title が空なら content の先頭 50 文字
                display_title = log["title"] or truncate_keeping_cites(log["content"] or "", 50)
                item = {
                    "id": log["id"],
                    "topic_id": include_topic_id,
                    "title": display_title,
                    "content": log["content"],
                    "tags": tags_map.get(log["id"], []),
                    "created_at": log["created_at"],
                }
                if log.get("retracted_at"):
                    item["retracted_at"] = log["retracted_at"]
                item.update(marks.get(log["id"], {}))
                strip_entity_id_inplace(item)
                logs.append(item)

            total_count = _count_logs_for_topics(conn, [topic_id], log_retract_filter)
            if start_id is None:
                remaining_count = total_count
            else:
                remaining_count = _count_logs_for_topics(
                    conn, [topic_id], log_retract_filter, id_bound=(">=", start_id)
                )

            return {
                "logs": logs,
                "total_count": total_count,
                "truncated": len(logs) < remaining_count,
                "remaining_count": remaining_count - len(logs),
            }

        elif entity_type == "activity":
            # activity → related topics（新しい順に上限10件）→ logs集約
            relation_rows = conn.execute(
                "SELECT target_id FROM relations_view"
                " WHERE source_type = ? AND source_id = ? AND target_type = 'topic'"
                " ORDER BY target_id DESC LIMIT ?",
                ("activity", entity_id, _ACTIVITY_TOPICS_MAX + 1),
            ).fetchall()
            topics_capped = len(relation_rows) > _ACTIVITY_TOPICS_MAX
            topic_ids = [r["target_id"] for r in relation_rows[:_ACTIVITY_TOPICS_MAX]]

            if not topic_ids:
                return {"logs": [], "total_count": 0, "truncated": False}

            placeholders = ",".join("?" * len(topic_ids))
            log_retract_filter = retract_filter.replace("retracted_at", "l.retracted_at")
            if start_id is None:
                rows = conn.execute(
                    f"""
                    SELECT DISTINCT l.* FROM discussion_logs l
                    JOIN relations r ON r.source_type = 'log' AND r.source_id = l.id
                                    AND r.target_type = 'topic' AND r.relation_type = 'belongs_to'
                                    AND r.target_id IN ({placeholders})
                    WHERE 1=1{log_retract_filter}
                    ORDER BY l.id DESC
                    LIMIT ?
                    """,
                    tuple(topic_ids) + (limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT DISTINCT l.* FROM discussion_logs l
                    JOIN relations r ON r.source_type = 'log' AND r.source_id = l.id
                                    AND r.target_type = 'topic' AND r.relation_type = 'belongs_to'
                                    AND r.target_id IN ({placeholders})
                    WHERE l.id <= ?{log_retract_filter}
                    ORDER BY l.id DESC
                    LIMIT ?
                    """,
                    tuple(topic_ids) + (start_id, limit),
                ).fetchall()

            # 全topic_idを横断してバッチでタグ取得
            log_ids = [row_to_dict(row)["id"] for row in rows]
            tags_map = get_effective_tags_batch_by_ids(conn, "log", log_ids) if log_ids else {}
            marks = board_service.marks_for_logs_with_conn(conn, log_ids)

            logs = []
            for row in rows:
                log = row_to_dict(row)
                # title fallback: title が空なら content の先頭 50 文字
                display_title = log["title"] or truncate_keeping_cites(log["content"] or "", 50)
                item = {
                    "id": log["id"],
                    "title": display_title,
                    "content": log["content"],
                    "tags": tags_map.get(log["id"], []),
                    "created_at": log["created_at"],
                }
                if log.get("retracted_at"):
                    item["retracted_at"] = log["retracted_at"]
                item.update(marks.get(log["id"], {}))
                strip_entity_id_inplace(item)
                logs.append(item)

            total_count = _count_logs_for_topics(conn, topic_ids, log_retract_filter)
            if start_id is None:
                remaining_count = total_count
            else:
                remaining_count = _count_logs_for_topics(
                    conn, topic_ids, log_retract_filter, id_bound=("<=", start_id)
                )

            return {
                "logs": logs,
                "total_count": total_count,
                "truncated": len(logs) < remaining_count,
                "remaining_count": remaining_count - len(logs),
                "topics_capped": topics_capped,
            }

        else:
            return {
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": f"Invalid entity_type: {entity_type}. Must be 'topic' or 'activity'",
                }
            }

    except Exception as e:
        return {
            "error": {
                "code": "DATABASE_ERROR",
                "message": str(e),
            }
        }
    finally:
        conn.close()
