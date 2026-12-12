"""citation 参照テンプレ (`{{cite:X#NNN}}`) の DB 永続化を担うサービス。

本文中の `{{cite:X#NNN}}` テンプレを `citations` テーブルに保存し、
read 経路では `flavor` で展開形式を切り替える前提の参照基盤を提供する。

pure (副作用なし) なロジック — 定数表・正規表現・抽出器・型バリデータ・本文結合・
target 存在チェック — は `src.services.citations_pure` 側へ集約済み。本モジュールは
そちらを import して DB I/O を伴う高レベル API (extract_and_insert / replace_all /
upsert_citations_for_owner_with_conn / get_in_out 等) を提供する。

X は M/D/L/A/T のいずれかで、それぞれ material/decision/log/activity/topic に対応する。
"""
import json
import re
import sqlite3
from datetime import UTC, datetime
from typing import Any

from src.db import get_connection, inserted_row_id
from src.services.citations_pure import (
    _CITE_PATTERN,
    OWNER_TEXT_FIELDS,
    TITLE_FALLBACK,
    TYPE_CODE_TO_NAME,
    TYPE_TO_TABLE,
    TYPE_TO_TITLE_EXPR,
    TYPES_WITH_RETRACT,
    VALID_TARGET_TYPES,
    _combine_owner_text,
    _validate_owner_type,
    check_target_exists,
    convert_raw_to_cite,
    extract_citations,
)

__all__ = [
    "extract_and_insert",
    "replace_all",
    "delete_all_for_owner",
    "upsert_citations_for_owner_with_conn",
    "get_in_out",
    "record_citation_event",
    "apply_raw_to_cite_conversion",
    "apply_and_writeback_conversions",
    "VALID_EVENT_SOURCES",
    "VALID_VERIFICATION_RESULTS",
]

# citation_event_log.source の許容値 (migration 0046 の CHECK 制約と一致させる)
VALID_EVENT_SOURCES: tuple[str, ...] = (
    "write_auto_convert",
    "bulk_migration",
    "transcript_post_tool_use",
    "transcript_session_start_backfill",
    "external_doc_sanitize",
)

# citation_event_log.verification_result の許容値 (CHECK 制約と一致)
VALID_VERIFICATION_RESULTS: tuple[str, ...] = ("exists", "dangling", "skip")


def extract_and_insert(owner_type: str, owner_id: int, content: str) -> int:
    """owner 本文をパースして citations へ INSERT する公開関数。

    既存 citations は削除しない (新規 INSERT のみ)。update 経路では replace_all を使うこと。

    Returns:
        INSERT 件数
    """
    _validate_owner_type(owner_type)
    with get_connection() as conn:
        with conn:
            return _extract_and_insert_with_conn(conn, owner_type, owner_id, content)


def _extract_and_insert_with_conn(
    conn: sqlite3.Connection, owner_type: str, owner_id: int, content: str
) -> int:
    citations = extract_citations(content or "")
    if not citations:
        return 0
    rows = [
        (owner_type, owner_id, target_type, target_id, occurrence)
        for occurrence, (target_type, target_id) in enumerate(citations, start=1)
    ]
    conn.executemany(
        "INSERT INTO citations (owner_type, owner_id, target_type, target_id, occurrence) "
        "VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    return len(rows)


def replace_all(owner_type: str, owner_id: int, content: str) -> int:
    """既存 citations 全削除 → 新本文をパース → 再投入 (update 経路用)。"""
    _validate_owner_type(owner_type)
    with get_connection() as conn:
        with conn:
            return _replace_all_with_conn(conn, owner_type, owner_id, content)


def _replace_all_with_conn(
    conn: sqlite3.Connection, owner_type: str, owner_id: int, content: str
) -> int:
    conn.execute(
        "DELETE FROM citations WHERE owner_type = ? AND owner_id = ?",
        (owner_type, owner_id),
    )
    return _extract_and_insert_with_conn(conn, owner_type, owner_id, content)


def delete_all_for_owner(owner_type: str, owner_id: int) -> int:
    """owner 自身が削除されたとき呼ぶ手動 cascade (DB トリガーで自動削除されるが
    トリガー経由しない経路の互換用)。"""
    _validate_owner_type(owner_type)
    with get_connection() as conn:
        with conn:
            return _delete_all_for_owner_with_conn(conn, owner_type, owner_id)


def _delete_all_for_owner_with_conn(
    conn: sqlite3.Connection, owner_type: str, owner_id: int
) -> int:
    cur = conn.execute(
        "DELETE FROM citations WHERE owner_type = ? AND owner_id = ?",
        (owner_type, owner_id),
    )
    return cur.rowcount


def upsert_citations_for_owner_with_conn(
    conn: sqlite3.Connection, owner_type: str, owner_id: int, **fields
) -> int:
    """add/update 共通: 既存 citations を全削除 → 本文結合 → 再投入。

    本文無変更でも呼ぶことで occurrence の一貫性が保たれる。
    fields は OWNER_TEXT_FIELDS で定義された名前の部分集合を渡す
    (未指定キーは空文字扱い)。
    """
    _validate_owner_type(owner_type)
    if owner_type not in OWNER_TEXT_FIELDS:
        return 0
    text = _combine_owner_text(owner_type, fields)
    return _replace_all_with_conn(conn, owner_type, owner_id, text)


def _resolve_targets(
    conn: sqlite3.Connection,
    pairs: list[tuple[str, int]],
    *,
    _expand_nested: bool = True,
) -> dict[tuple[str, int], dict]:
    """(type, id) の集合に対し、現在の DB から title / deleted / retracted を取得する。

    題が空の decision / log は本文の先頭 (TITLE_FALLBACK) を題の代わりにする。本文は
    変換済みで `{{cite:...}}` を含みうるので、含まれる引用は引かれた側の題に置き換えて
    から切る（テンプレをそのまま運ぶと、表示で入れ子が展開されず内部IDが出る）。
    置き換えは1段だけで、その先の引用は外す。題そのものに引用がある記録（変換済みの
    資材の題、本文から作ったlogの自動の題）も同じく、引かれた側の題に置き換える。

    Returns:
        {(type, id): {"title": str|None, "deleted": bool, "retracted": bool}}
    """
    if not pairs:
        return {}
    by_type: dict[str, set[int]] = {}
    for t, i in pairs:
        by_type.setdefault(t, set()).add(i)
    out: dict[tuple[str, int], dict] = {}
    fallback_bodies: dict[tuple[str, int], str] = {}
    cited_titles: dict[tuple[str, int], str] = {}
    for t, ids in by_type.items():
        table = TYPE_TO_TABLE[t]
        fallback = TITLE_FALLBACK.get(t)
        if fallback is not None:
            title_select = f"NULLIF(TRIM(title), '') AS title, {fallback[0]} AS fallback_body"
        else:
            title_select = f"{TYPE_TO_TITLE_EXPR[t]} AS title, NULL AS fallback_body"
        placeholders = ",".join(["?"] * len(ids))
        has_retract = t in TYPES_WITH_RETRACT
        retract_expr = "retracted_at" if has_retract else "NULL"
        query = (
            f"SELECT id, {title_select}, {retract_expr} AS retracted_at "
            f"FROM {table} WHERE id IN ({placeholders})"
        )
        found_ids: set[int] = set()
        for row in conn.execute(query, tuple(ids)):
            found_ids.add(row["id"])
            out[(t, row["id"])] = {
                "title": row["title"],
                "deleted": False,
                "retracted": bool(row["retracted_at"]) if has_retract else False,
            }
            if row["title"] is None and row["fallback_body"] is not None:
                fallback_bodies[(t, row["id"])] = row["fallback_body"]
            elif row["title"] and "{{cite:" in row["title"]:
                cited_titles[(t, row["id"])] = row["title"]
        # 未発見 = 物理削除済
        for missing in ids - found_ids:
            out[(t, missing)] = {"title": None, "deleted": True, "retracted": False}

    if fallback_bodies or cited_titles:
        nested: dict[tuple[str, int], dict] = {}
        if _expand_nested:
            nested_pairs = {
                (TYPE_CODE_TO_NAME[m.group(1)], int(m.group(2)))
                for body in (*fallback_bodies.values(), *cited_titles.values())
                for m in _CITE_PATTERN.finditer(body)
            }
            nested = _resolve_targets(conn, list(nested_pairs), _expand_nested=False)

        def _nested_title(m: "re.Match[str]") -> str:
            meta = nested.get((TYPE_CODE_TO_NAME[m.group(1)], int(m.group(2))))
            return (meta or {}).get("title") or ""

        for key, body in fallback_bodies.items():
            limit = TITLE_FALLBACK[key[0]][1]
            out[key]["title"] = _CITE_PATTERN.sub(_nested_title, body)[:limit]
        for key, title in cited_titles.items():
            out[key]["title"] = _CITE_PATTERN.sub(_nested_title, title)
    return out


def get_in_out(owner_type: str, owner_id: int) -> dict:
    """owner の citations_in / citations_out を DISTINCT で取得する。"""
    _validate_owner_type(owner_type)
    with get_connection() as conn:
        return _get_in_out_with_conn(conn, owner_type, owner_id)


def _get_in_out_with_conn(
    conn: sqlite3.Connection, owner_type: str, owner_id: int
) -> dict:
    out_pairs: list[tuple[str, int]] = []
    for row in conn.execute(
        "SELECT DISTINCT target_type, target_id FROM citations "
        "WHERE owner_type = ? AND owner_id = ? "
        "ORDER BY target_type, target_id",
        (owner_type, owner_id),
    ):
        out_pairs.append((row["target_type"], row["target_id"]))
    in_pairs: list[tuple[str, int]] = []
    for row in conn.execute(
        "SELECT DISTINCT owner_type, owner_id FROM citations "
        "WHERE target_type = ? AND target_id = ? "
        "ORDER BY owner_type, owner_id",
        (owner_type, owner_id),
    ):
        in_pairs.append((row["owner_type"], row["owner_id"]))
    resolved_out = _resolve_targets(conn, out_pairs)
    resolved_in = _resolve_targets(conn, in_pairs)
    return {
        "out": [_format_in_out_entry(t, i, resolved_out[(t, i)]) for t, i in out_pairs],
        "in": [_format_in_out_entry(t, i, resolved_in[(t, i)]) for t, i in in_pairs],
    }


def _format_in_out_entry(entity_type: str, entity_id: int, meta: dict) -> dict:
    entry: dict = {
        "type": entity_type,
        "id": entity_id,
        "title": meta["title"],
    }
    if meta["deleted"]:
        entry["deleted"] = True
    if meta["retracted"]:
        entry["retracted"] = True
    return entry


def record_citation_event(
    conn: sqlite3.Connection,
    source: str,
    tool_name: str | None,
    target_entity_type: str | None,
    target_entity_id: int | None,
    target_field: str | None,
    before_text: str,
    after_text: str,
    verified_at: str | None = None,
    verification_result: str | None = None,
    extra: dict | None = None,
) -> int:
    """citation_event_log に 1 件 INSERT し、その row id を返す。

    呼び出し元が開いた conn にぶら下げる (autocommit 制御は呼び出し元側)。

    Args:
        source: VALID_EVENT_SOURCES のいずれか
        tool_name: write 経路の MCP tool 名等 (任意)
        target_entity_type: 'decision' / 'activity' / 'log' / 'material' / 'topic' / None
        target_entity_id: 対象エンティティ ID (任意)
        target_field: 対象 field 名 (任意、content / title 等)
        before_text: 変換前テキスト (空文字 OK、NULL 不可)
        after_text: 変換後テキスト (空文字 OK、NULL 不可)
        verified_at: target 存在チェック時刻 (UTC, "YYYY-MM-DD HH:MM:SS" 形式)
        verification_result: 'exists' / 'dangling' / 'skip' / None
        extra: 追加メタ情報 (JSON シリアライズ可能な dict、None なら extra_json は NULL)
    """
    if source not in VALID_EVENT_SOURCES:
        raise ValueError(
            f"Invalid source {source!r}; must be one of {VALID_EVENT_SOURCES}"
        )
    if (
        target_entity_type is not None
        and target_entity_type not in VALID_TARGET_TYPES
    ):
        raise ValueError(
            f"Invalid target_entity_type {target_entity_type!r}; "
            f"must be one of {VALID_TARGET_TYPES} or None"
        )
    if (
        verification_result is not None
        and verification_result not in VALID_VERIFICATION_RESULTS
    ):
        raise ValueError(
            f"Invalid verification_result {verification_result!r}; "
            f"must be one of {VALID_VERIFICATION_RESULTS} or None"
        )
    extra_json = json.dumps(extra, ensure_ascii=False) if extra is not None else None
    cur = conn.execute(
        "INSERT INTO citation_event_log ("
        "source, tool_name, target_entity_type, target_entity_id, target_field, "
        "before_text, after_text, verified_at, verification_result, extra_json"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            source,
            tool_name,
            target_entity_type,
            target_entity_id,
            target_field,
            before_text,
            after_text,
            verified_at,
            verification_result,
            extra_json,
        ),
    )
    return inserted_row_id(cur)


def _utc_now_stamp() -> str:
    """SQLite の datetime('now') と整合する UTC タイムスタンプ。"""
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")


def apply_raw_to_cite_conversion(
    conn: sqlite3.Connection,
    entity_type: str,
    entity_id: int,
    fields_payload: dict[str, Any],
    tool_name: str | None,
) -> dict:
    """write 経路の自動変換を行う統合 helper。

    OWNER_TEXT_FIELDS (field map) を引いて entity_type ごとの対象 field を抽出し、
    各 field に対し pure 関数 convert_raw_to_cite を呼んで生 `X#NNN` を
    `{{cite:X#NNN}}` に変換する。target が DB に存在しない (dangling) リテラルは
    convert_raw_to_cite 内部で `[deleted X#NNN]` に確定書き換え済みで返る
    (target_validator が False を返した箇所)。変換が発生した field ごとに
    citation_event_log に 1 件 record_citation_event する。

    冪等性: 既に `{{cite:X#NNN}}` 形式のものは convert_raw_to_cite 内でスキップされ、
    入力テキストと出力テキストが一致するため event は記録されない。コードブロック内 /
    インラインバッククォート内 / `\\X#NNN` エスケープも同様にスキップされる。

    Args:
        entity_type: 'material' / 'decision' / 'log' / 'activity' / 'topic'
        entity_id: 対象エンティティ ID
        fields_payload: 対象 field の現在値 ({field_name: text})。OWNER_TEXT_FIELDS に
                        定義された field のみが変換対象、その他の key は素通し。
        tool_name: write tool 名 (event 記録の tool_name 列に入る)

    Returns:
        {
          "fields": {変換後 fields_payload 全 key},
          "event_ids": [int, ...],   # 変換が発生した field 単位の event id
          "stats":    {field_name: {sanitized_count / dangling_count / skipped_*}}
        }
    """
    if entity_type not in OWNER_TEXT_FIELDS:
        raise ValueError(
            f"Invalid entity_type {entity_type!r}; "
            f"must be one of {tuple(OWNER_TEXT_FIELDS)}"
        )
    result_fields: dict[str, Any] = dict(fields_payload)
    event_ids: list[int] = []
    stats: dict[str, dict] = {}
    for field_name in OWNER_TEXT_FIELDS[entity_type]:
        original = fields_payload.get(field_name)
        if not isinstance(original, str) or not original:
            continue

        dangling_set: set[tuple[str, int]] = set()

        def validator(target_type: str, target_id: int) -> bool:
            exists = check_target_exists(conn, target_type, target_id)
            if not exists:
                dangling_set.add((target_type, target_id))  # noqa: B023 (同じループ内で即時に呼ばれる)
            return exists

        converted, counters = convert_raw_to_cite(
            original, target_validator=validator
        )

        result_fields[field_name] = converted

        # `dangling_count` はユニーク (target_type, target_id) 数、
        # `dangling_occurrence_count` は本文中の総置換回数。
        # 同一 dangling target が複数箇所に登場した場合に乖離する。
        field_stats = {
            "sanitized_count": counters["sanitized_count"],
            "dangling_count": len(dangling_set),
            "dangling_occurrence_count": counters["skipped_dangling"],
            "skipped_in_codeblock": counters["skipped_in_codeblock"],
            "skipped_in_existing_cite": counters["skipped_in_existing_cite"],
            "skipped_escape": counters["skipped_escape"],
        }
        stats[field_name] = field_stats

        if converted == original:
            continue
        verification_result = "dangling" if dangling_set else "exists"
        extra: dict = dict(field_stats)
        if dangling_set:
            extra["dangling_targets"] = [
                {"type": t, "id": i}
                for (t, i) in sorted(dangling_set, key=lambda p: (p[0], p[1]))
            ]
        event_id = record_citation_event(
            conn,
            source="write_auto_convert",
            tool_name=tool_name,
            target_entity_type=entity_type,
            target_entity_id=entity_id,
            target_field=field_name,
            before_text=original,
            after_text=converted,
            verified_at=_utc_now_stamp(),
            verification_result=verification_result,
            extra=extra,
        )
        event_ids.append(event_id)
    return {"fields": result_fields, "event_ids": event_ids, "stats": stats}


def apply_and_writeback_conversions(
    conn: sqlite3.Connection,
    entity_type: str,
    entity_id: int,
    fields_payload: dict[str, str | None],
    tool_name: str | None,
    table: str,
) -> dict[str, str | None]:
    """write 経路の raw ID → cite 変換を適用し、本文が書き換わった field を DB に書き戻す。

    apply_raw_to_cite_conversion のラッパーとして、変換 + 書き戻し + 元 payload との
    合成のみを担う。変換判断ロジックそのものは apply_raw_to_cite_conversion 側に閉じる。

    Args:
        conn: 呼び出し元が開いた既存コネクション。INSERT/UPDATE と同一トランザクション
              内で書き戻す前提。
        entity_type: OWNER_TEXT_FIELDS のキー ('material' / 'decision' / 'log' /
                     'activity' / 'topic')
        entity_id: INSERT / UPDATE 直後の row id
        fields_payload: 対象 field の現在値 ({field_name: text | None})。None 値は
                        「呼び出し元が更新対象としていない field」を表し、変換対象からも
                        書き戻し対象からも除外される。
        tool_name: 呼び出し元 MCP tool 名 (citation_event_log.tool_name に記録)。
        table: 書き戻し先の実テーブル名 ('materials' / 'decisions' /
               'discussion_logs' / 'activities' / 'discussion_topics')。主キー列は
               全 owner テーブルで 'id' に統一されている前提でハードコードする。

    Returns:
        変換後の fields dict (呼び出し元が続く upsert_citations_for_owner_with_conn の
        **kwargs に渡す用)。None だった field もそのまま None で含む。
    """
    non_none_fields = {k: v for k, v in fields_payload.items() if v is not None}
    result = apply_raw_to_cite_conversion(
        conn,
        entity_type,
        entity_id,
        non_none_fields,
        tool_name=tool_name,
    )
    converted_fields = result["fields"]

    changed = {
        k: v
        for k, v in converted_fields.items()
        if k in non_none_fields and v != non_none_fields[k]
    }
    if changed:
        set_clause = ", ".join(f"{k} = ?" for k in changed)
        conn.execute(
            f"UPDATE {table} SET {set_clause} WHERE id = ?",
            (*changed.values(), entity_id),
        )

    merged: dict[str, str | None] = dict(fields_payload)
    merged.update(converted_fields)
    return merged
