"""機械・repoなど、記録の外にある「対象」を第一級で扱うサービス（D#4776, D#4783, D#4784, D#4787）。

対象（subject）は handle で一意に引ける。別名（subject_aliases）でも引ける。
対象についての事実（subject_facts）は key ごとに「現行の1件」と、置き換えられた
履歴を持つ。現行かどうかは superseded_by IS NULL で決まり、置き換え先を持たずに
取り下げた事実は superseded_by に自分自身のidを入れる。

対象と記録（decision/log/material/activity）のつながりは relations の
relation_type='about' 行で持つ。relations の型ペアCHECKにより、about 行は
必ず片側が subject で、もう片側は記録になる。subject は relation_service の
VALID_ENTITY_TYPES には入れない（add_relation/get_map から subject を扱えると
about 行と related 行が混ざるため）。
"""
from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Iterator

from src.db import get_connection
from src.services import human_words_service
from src.services.tag_service import resolve_tag_ids, validate_and_parse_tags

logger = logging.getLogger(__name__)

# about 行で対象とつなげる記録の種別 → テーブル名・表示用タイトルの式（テーブル別名 t）
LINKABLE_TYPES: dict[str, tuple[str, str]] = {
    "activity": ("activities", "t.title"),
    "decision": ("decisions", "COALESCE(t.title, substr(t.decision, 1, 60))"),
    "log": ("discussion_logs", "COALESCE(t.title, substr(t.content, 1, 60))"),
    "material": ("materials", "t.title"),
}
# 事実の出典に指定できる種別（retracted_at を持つものは取り下げ検知に使う）
_SOURCE_TYPES = frozenset(LINKABLE_TYPES)
_HAS_RETRACTED_AT = frozenset({"decision", "log", "material"})
_VERIFIERS = frozenset({"claude", "human"})
# 3文字未満の別名は誤リンクが多いため自動リンクの対象にしない（migration側のCHECKと揃える）
AUTO_LINK_MIN_LEN = 3
_HANDLE_RE = re.compile(r"[a-z0-9-]+")  # migration 0094 の CHECK と同じ
_RECENT_LINK_LIMIT = 10


class SubjectError(ValueError):
    """呼び出し側の入力誤り。ツール層で {"error": ...} に変換する。"""


def _resolve_subject_with_conn(conn: sqlite3.Connection, ref: str | int) -> sqlite3.Row | None:
    """id（int）・handle・別名から subject 行を引く。数字だけの文字列は handle・別名を先に見る。"""
    if isinstance(ref, int):
        return conn.execute("SELECT * FROM subjects WHERE id = ?", (ref,)).fetchone()
    ref = ref.strip()
    row = conn.execute("SELECT * FROM subjects WHERE handle = ?", (ref,)).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT s.* FROM subjects s JOIN subject_aliases a ON a.subject_id = s.id WHERE a.alias = ?",
            (ref,),
        ).fetchone()
    if row is None and ref.isdigit():
        row = conn.execute("SELECT * FROM subjects WHERE id = ?", (int(ref),)).fetchone()
    return row


def _resolve_tag_id_with_conn(conn: sqlite3.Connection, tag: str) -> int | None:
    """対象に対応づけるタグを既存タグから引く（新しいタグは作らない）。"" は対応を外す。"""
    if tag == "":
        return None
    parsed = validate_and_parse_tags([tag])
    if isinstance(parsed, dict):
        raise SubjectError(parsed["error"]["message"])
    if not parsed:
        return None
    ids = resolve_tag_ids(conn, parsed)
    if not ids:
        raise SubjectError(f"タグが見つかりません: {tag}（既存のタグだけ対応づけられる）")
    return ids[0]


def _strict_bool(value: object, what: str) -> bool:
    if value is None:
        return False
    if not isinstance(value, bool):
        raise SubjectError(f"{what} は true/false です: {value!r}")
    return value


def _record_exists(conn: sqlite3.Connection, entity_type: str, entity_id: int) -> bool:
    table, _ = LINKABLE_TYPES[entity_type]
    return conn.execute(f"SELECT 1 FROM {table} WHERE id = ?", (entity_id,)).fetchone() is not None


def _parse_ref(item: dict, what: str, allowed: frozenset[str] | dict) -> tuple[str, int]:
    if not isinstance(item, dict) or "type" not in item or "id" not in item:
        raise SubjectError(f"{what} は {{type, id}} で指定してください")
    etype, eid = item["type"], item["id"]
    if etype not in allowed:
        raise SubjectError(f"{what} の type は {sorted(allowed)} のいずれかです: {etype}")
    if not isinstance(eid, int) or isinstance(eid, bool):
        raise SubjectError(f"{what} の id は整数です: {eid!r}")
    return etype, eid


def link_with_conn(conn: sqlite3.Connection, subject_id: int, entity_type: str, entity_id: int) -> bool:
    """subject と記録を about 行でつなぐ。既にあれば何もしない。新規に足したら True。

    relations の canonical order（source_type < target_type）に合わせて並べる。
    'subject' は activity/decision/log/material より後ろに来るので、記録側が source。
    """
    cur = conn.execute(
        "INSERT OR IGNORE INTO relations (source_type, source_id, target_type, target_id, relation_type) "
        "VALUES (?, ?, 'subject', ?, 'about')",
        (entity_type, entity_id, subject_id),
    )
    return cur.rowcount > 0


def _set_fact_with_conn(
    conn: sqlite3.Connection,
    subject_id: int,
    fact: dict,
    default_verifier: str,
    conversation: str | None = None,
) -> dict:
    """事実を1つ書く。quote（人の言葉そのもの）があれば、控えと照らして結ぶ。"""
    try:
        quote = human_words_service.parse_quote(fact.get("quote"), f"facts の quote（{fact.get('key')}）")
    except ValueError as e:
        raise SubjectError(str(e)) from None
    result = _write_fact_with_conn(conn, subject_id, fact, default_verifier)
    if quote and result.get("fact_id") is not None:
        check = human_words_service.bind(conn, conversation, "subject_fact", result["fact_id"], quote)
        if check:
            result["quote_check"] = check
    return result


def _write_fact_with_conn(
    conn: sqlite3.Connection,
    subject_id: int,
    fact: dict,
    default_verifier: str,
) -> dict:
    key = fact.get("key")
    if not isinstance(key, str) or not key.strip():
        raise SubjectError("facts の各要素には key が必要です")
    key = key.strip()
    value = fact.get("value")
    verified = _strict_bool(fact.get("verified"), "verified")
    verifier = fact.get("verified_by", default_verifier)
    if verifier not in _VERIFIERS:
        raise SubjectError(f"verified_by は {sorted(_VERIFIERS)} のいずれかです: {verifier}")
    source_type = source_id = None
    if fact.get("source") is not None:
        source_type, source_id = _parse_ref(fact["source"], "source", _SOURCE_TYPES)
        if not _record_exists(conn, source_type, source_id):
            raise SubjectError(f"source が見つかりません: {source_type}#{source_id}")

    current = conn.execute(
        "SELECT id, value, source_type, source_id FROM subject_facts "
        "WHERE subject_id = ? AND key = ? AND superseded_by IS NULL",
        (subject_id, key),
    ).fetchone()

    if value is None:
        # 取り下げ: 置き換え先なしで現行から外す
        if current is None:
            return {"key": key, "result": "absent"}
        conn.execute("UPDATE subject_facts SET superseded_by = id WHERE id = ?", (current["id"],))
        return {"key": key, "result": "retired", "fact_id": current["id"]}
    if not isinstance(value, str):
        raise SubjectError(f"fact の value は文字列です: {key}")

    if current is not None and current["value"] == value:
        # 値が同じなら新しい行は作らず、出典の付け替えと確認日時の更新だけを行う
        result = "unchanged"
        if source_type is not None and (current["source_type"], current["source_id"]) != (source_type, source_id):
            conn.execute(
                "UPDATE subject_facts SET source_type = ?, source_id = ? WHERE id = ?",
                (source_type, source_id, current["id"]),
            )
            result = "source_updated"
        if verified:
            conn.execute(
                "UPDATE subject_facts SET verified_at = CURRENT_TIMESTAMP, verified_by = ? WHERE id = ?",
                (verifier, current["id"]),
            )
            return {"key": key, "result": "verified", "fact_id": current["id"]}
        return {"key": key, "result": result, "fact_id": current["id"]}

    if current is not None:
        # 部分UNIQUE（現行は1件）を守るため、先に旧行を一時的に現行から外す
        conn.execute("UPDATE subject_facts SET superseded_by = id WHERE id = ?", (current["id"],))
    new_id = conn.execute(
        "INSERT INTO subject_facts (subject_id, key, value, verified_at, verified_by, source_type, source_id) "
        "VALUES (?, ?, ?, CASE WHEN ? THEN CURRENT_TIMESTAMP END, CASE WHEN ? THEN ? END, ?, ?)",
        (subject_id, key, value, verified, verified, verifier, source_type, source_id),
    ).lastrowid
    if current is not None:
        conn.execute("UPDATE subject_facts SET superseded_by = ? WHERE id = ?", (new_id, current["id"]))
        return {"key": key, "result": "replaced", "fact_id": new_id, "previous_value": current["value"]}
    return {"key": key, "result": "added", "fact_id": new_id}


def _set_alias_with_conn(conn: sqlite3.Connection, subject_id: int, alias: str | dict) -> None:
    if isinstance(alias, dict):
        text, auto = alias.get("alias"), alias.get("auto_link")
        if auto is not None:
            auto = _strict_bool(auto, "auto_link")
    else:
        text, auto = alias, None
    if not isinstance(text, str) or len(text.strip()) < 2:
        raise SubjectError(f"別名は2文字以上です: {text!r}")
    text = text.strip()
    owner = conn.execute("SELECT subject_id, auto_link FROM subject_aliases WHERE alias = ?", (text,)).fetchone()
    if owner is not None and owner["subject_id"] != subject_id:
        raise SubjectError(f"別名 {text} は別の対象で使われています")
    if auto is None:
        # 指定が無ければ、既存の別名は今の設定のまま、新しい別名は長さで決める
        auto = bool(owner["auto_link"]) if owner is not None else len(text) >= AUTO_LINK_MIN_LEN
    if auto and len(text) < AUTO_LINK_MIN_LEN:
        raise SubjectError(f"{AUTO_LINK_MIN_LEN}文字未満の別名は自動リンクにできません: {text}")
    conn.execute(
        "INSERT INTO subject_aliases (subject_id, alias, auto_link) VALUES (?, ?, ?) "
        "ON CONFLICT(alias) DO UPDATE SET auto_link = excluded.auto_link",
        (subject_id, text, int(auto)),
    )


def _validate_set_subject_inputs(
    handle: object,
    name: object,
    description: object,
    anchor: object,
    tag: object,
    remove_aliases: object,
) -> None:
    """DBの型親和性や汎用の制約違反メッセージに任せず、入力の形をここで確かめる。"""
    if not isinstance(handle, str) or not _HANDLE_RE.fullmatch(handle):
        raise SubjectError(f"handle は英小文字・数字・- だけです: {handle!r}")
    for what, v in (("name", name), ("description", description), ("anchor", anchor), ("tag", tag)):
        if v is not None and not isinstance(v, str):
            raise SubjectError(f"{what} は文字列です")
    if remove_aliases is not None and (
        not isinstance(remove_aliases, list) or not all(isinstance(a, str) for a in remove_aliases)
    ):
        raise SubjectError("remove_aliases は文字列の配列です")


def set_subject(
    handle: str,
    kind: str | None = None,
    name: str | None = None,
    description: str | None = None,
    anchor: str | None = None,
    tag: str | None = None,
    aliases: list | None = None,
    remove_aliases: list[str] | None = None,
    facts: list[dict] | None = None,
    verified_by: str = "claude",
    link: list[dict] | None = None,
    unlink: list[dict] | None = None,
    caller_session_id: str | None = None,
) -> dict:
    """対象を作る・更新する。handle が未登録なら新規作成（kind 必須）。

    渡した項目だけを変える。facts は key ごとに「値が変われば置き換え、同じなら
    verified のときだけ確認日時を進める、value=None なら取り下げ」。
    """
    conn = get_connection(load_vec=False)
    try:
        _validate_set_subject_inputs(handle, name, description, anchor, tag, remove_aliases)
        row = conn.execute("SELECT * FROM subjects WHERE handle = ?", (handle,)).fetchone()
        created = row is None
        tag_id = _resolve_tag_id_with_conn(conn, tag) if tag is not None else None
        if created:
            if not kind:
                raise SubjectError(f"新しい対象 {handle} には kind が必要です")
            if conn.execute("SELECT 1 FROM subject_kinds WHERE kind = ?", (kind,)).fetchone() is None:
                known = [r["kind"] for r in conn.execute("SELECT kind FROM subject_kinds ORDER BY kind")]
                raise SubjectError(f"未登録の kind です: {kind}（登録済み: {known}）")
            cur = conn.execute(
                "INSERT INTO subjects (kind, handle, name, description, anchor, tag_id) VALUES (?, ?, ?, ?, ?, ?)",
                (kind, handle, name or handle, description or None, anchor or None, tag_id),
            )
            assert cur.lastrowid is not None
            subject_id: int = cur.lastrowid
        else:
            subject_id = row["id"]
            if kind is not None and kind != row["kind"]:
                raise SubjectError(f"kind は変えられません（{row['kind']}）")
            # None は変えない、"" は空にする（name は空にできない）
            updates: dict = {"name": name} if name else {}
            for col, v in (("description", description), ("anchor", anchor)):
                if v is not None:
                    updates[col] = v or None
            if tag is not None:
                updates["tag_id"] = tag_id
            if updates:
                cols = ", ".join(f"{k} = ?" for k in updates)
                conn.execute(
                    f"UPDATE subjects SET {cols}, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (*updates.values(), subject_id),
                )

        for a in aliases or []:
            _set_alias_with_conn(conn, subject_id, a)
        for a in remove_aliases or []:
            conn.execute("DELETE FROM subject_aliases WHERE subject_id = ? AND alias = ?", (subject_id, a.strip()))

        if verified_by not in _VERIFIERS:
            raise SubjectError(f"verified_by は {sorted(_VERIFIERS)} のいずれかです: {verified_by}")
        conversation = human_words_service.caller_conversation(conn, caller_session_id) if facts else None
        fact_results = [_set_fact_with_conn(conn, subject_id, f, verified_by, conversation) for f in facts or []]

        linked = 0
        for item in link or []:
            etype, eid = _parse_ref(item, "link", LINKABLE_TYPES)
            if not _record_exists(conn, etype, eid):
                raise SubjectError(f"link 先が見つかりません: {etype}#{eid}")
            linked += link_with_conn(conn, subject_id, etype, eid)
        unlinked = 0
        for item in unlink or []:
            etype, eid = _parse_ref(item, "unlink", LINKABLE_TYPES)
            unlinked += conn.execute(
                "DELETE FROM relations WHERE source_type = ? AND source_id = ? "
                "AND target_type = 'subject' AND target_id = ? AND relation_type = 'about'",
                (etype, eid, subject_id),
            ).rowcount

        if fact_results and not created:
            conn.execute("UPDATE subjects SET updated_at = CURRENT_TIMESTAMP WHERE id = ?", (subject_id,))
        conn.commit()
        result: dict = {"subject_id": subject_id, "handle": handle, "created": created}
        if fact_results:
            result["facts"] = fact_results
        if link or unlink:
            result["linked"], result["unlinked"] = linked, unlinked
        return result
    except SubjectError as e:
        conn.rollback()
        return {"error": str(e)}
    except sqlite3.IntegrityError as e:
        conn.rollback()
        return {"error": f"制約違反: {e}"}
    finally:
        conn.close()


def _current_facts_with_conn(conn: sqlite3.Connection, subject_ids: list[int]) -> dict[int, list[dict]]:
    if not subject_ids:
        return {}
    marks = ",".join("?" * len(subject_ids))
    rows = conn.execute(
        f"SELECT id, subject_id, key, value, observed_at, verified_at, verified_by, source_type, source_id, "
        f"CAST(julianday('now') - julianday(COALESCE(verified_at, observed_at)) AS INTEGER) AS age_days "
        f"FROM subject_facts WHERE subject_id IN ({marks}) AND superseded_by IS NULL ORDER BY key",
        subject_ids,
    ).fetchall()
    # 出典の取り下げ状態は種別ごとに1回で引く（事実ごとに引かない）
    live: set[tuple[str, int]] = set()
    for stype in _HAS_RETRACTED_AT:
        ids = sorted({r["source_id"] for r in rows if r["source_type"] == stype})
        if ids:
            table, _ = LINKABLE_TYPES[stype]
            q = ",".join("?" * len(ids))
            live.update(
                (stype, x["id"])
                for x in conn.execute(f"SELECT id FROM {table} WHERE id IN ({q}) AND retracted_at IS NULL", ids)
            )
    out: dict[int, list[dict]] = {sid: [] for sid in subject_ids}
    for r in rows:
        fact = {
            "key": r["key"],
            "value": r["value"],
            "verified_at": r["verified_at"],
            "verified_by": r["verified_by"],
            "observed_at": r["observed_at"],
            # 確認（無ければ記録）からの経過日数。古い事実を鵜呑みにしないための目安
            "age_days": r["age_days"],
        }
        if r["source_type"]:
            fact["source"] = {"type": r["source_type"], "id": r["source_id"]}
            if r["source_type"] in _HAS_RETRACTED_AT and (r["source_type"], r["source_id"]) not in live:
                fact["source_retracted"] = True
        out[r["subject_id"]].append(fact)
    return out


def _recent_links_with_conn(conn: sqlite3.Connection, subject_id: int, limit: int) -> list[dict]:
    parts = []
    for etype, (table, title_expr) in LINKABLE_TYPES.items():
        retracted = "AND t.retracted_at IS NULL" if etype in _HAS_RETRACTED_AT else ""
        parts.append(
            f"SELECT '{etype}' AS type, t.id AS id, {title_expr} AS title, t.created_at AS created_at "
            f"FROM relations r JOIN {table} t ON t.id = r.source_id "
            f"WHERE r.source_type = '{etype}' AND r.target_type = 'subject' AND r.target_id = ? "
            f"AND r.relation_type = 'about' {retracted}"
        )
    sql = " UNION ALL ".join(parts) + " ORDER BY created_at DESC, id DESC LIMIT ?"
    rows = conn.execute(sql, (*([subject_id] * len(parts)), limit)).fetchall()
    return [{"type": r["type"], "id": r["id"], "title": r["title"]} for r in rows]


def _subject_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    aliases = conn.execute(
        "SELECT alias, auto_link FROM subject_aliases WHERE subject_id = ? ORDER BY alias", (row["id"],)
    ).fetchall()
    tag = None
    if row["tag_id"] is not None:
        t = conn.execute("SELECT namespace, name FROM tags WHERE id = ?", (row["tag_id"],)).fetchone()
        if t is not None:
            tag = f"{t['namespace']}:{t['name']}" if t["namespace"] else t["name"]
    return {
        "subject_id": row["id"],
        "kind": row["kind"],
        "handle": row["handle"],
        "name": row["name"],
        "description": row["description"],
        "anchor": row["anchor"],
        "tag": tag,
        "aliases": [{"alias": a["alias"], "auto_link": bool(a["auto_link"])} for a in aliases],
    }


def get_subject(subject: str | int | None = None, kind: str | None = None, history: bool = False) -> dict:
    """対象を1件（id・handle・別名で指定）、または一覧を返す。

    1件のときは現行の事実・最近つながった記録を付ける。history=True なら
    置き換えられた事実も古い順に返す。
    """
    conn = get_connection(load_vec=False)
    try:
        if subject is None:
            sql, params = "SELECT * FROM subjects", []
            if kind is not None:
                sql, params = sql + " WHERE kind = ?", [kind]
            rows = conn.execute(sql + " ORDER BY kind, handle", params).fetchall()
            counts = dict(
                conn.execute(
                    "SELECT subject_id, COUNT(*) FROM subject_facts WHERE superseded_by IS NULL GROUP BY subject_id"
                ).fetchall()
            )
            return {
                "subjects": [
                    {"handle": r["handle"], "kind": r["kind"], "name": r["name"], "facts": counts.get(r["id"], 0)}
                    for r in rows
                ]
            }

        row = _resolve_subject_with_conn(conn, subject)
        if row is None:
            return {"error": f"対象が見つかりません: {subject}"}
        result = _subject_dict(conn, row)
        result["facts"] = _current_facts_with_conn(conn, [row["id"]])[row["id"]]
        if history:
            past = conn.execute(
                "SELECT id, key, value, observed_at, superseded_by FROM subject_facts "
                "WHERE subject_id = ? AND superseded_by IS NOT NULL ORDER BY key, id",
                (row["id"],),
            ).fetchall()
            result["past_facts"] = [
                {
                    "key": p["key"],
                    "value": p["value"],
                    "observed_at": p["observed_at"],
                    # 置き換え先なしで取り下げた事実（superseded_by が自分自身）
                    "retired": p["superseded_by"] == p["id"],
                }
                for p in past
            ]
        result["recent_links"] = _recent_links_with_conn(conn, row["id"], _RECENT_LINK_LIMIT)
        return result
    finally:
        conn.close()


# 自動リンクで本文を読む列（記録の種別ごと）
_TEXT_COLUMNS: dict[str, tuple[str, ...]] = {
    "activity": ("title", "description"),
    # reason は却下案などで他の対象に触れることが多いので見ない
    "decision": ("title", "decision"),
    "log": ("title", "content"),
    "material": ("title", "content"),
}
def _script(ch: str) -> str | None:
    """語の続きかどうかを見るための文字の種類。英数字・漢字・カタカナ以外は区切りとみなす。"""
    if not ch:
        return None
    if ch.isascii():
        return "ascii" if (ch.isalnum() or ch == "_") else None
    code = ord(ch)
    if 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF or ch in "々〆":
        return "kanji"
    if 0x30A0 <= code <= 0x30FF or 0x31F0 <= code <= 0x31FF:
        return "katakana"
    return None


def _fold_case(s: str) -> str:
    """大文字小文字をそろえる。長さが変わる文字（"İ" など）はそのまま残し、位置をずらさない。"""
    return "".join(c if len(low := c.lower()) != 1 else low for c in s)


def mention_starts(low: str, needle: str) -> Iterator[int]:
    """本文が別名に触れている位置を頭から返す（どちらも _fold_case 済みで渡す）。

    別名の端の文字と、本文で隣り合う文字が同じ種類（英数字・漢字・カタカナ）なら、
    別の語の一部とみなして一致にしない（"calm" と "calmly"、"Linux機" と "Linux機能"、
    "ラボ" と "ラボラトリー"）。ひらがな・記号・空白は区切りになる。
    """
    head, tail = _script(needle[0]), _script(needle[-1])
    start = 0
    while (pos := low.find(needle, start)) >= 0:
        end = pos + len(needle)
        before = _script(low[pos - 1]) if pos > 0 else None
        after = _script(low[end]) if end < len(low) else None
        if (head and before == head) or (tail and after == tail):
            start = pos + 1
            continue
        yield pos
        start = end


def _mentions(low: str, needle: str) -> bool:
    return next(mention_starts(low, needle), None) is not None


def autolink_with_conn(conn: sqlite3.Connection, records: list[tuple[str, int]]) -> list[dict]:
    """新しく書かれた記録の本文に、自動リンク対象の別名が出ていれば about でつなぐ。

    auto_link=1 の別名（3文字以上）だけを使う。handle は使わない（"oops" のような
    handle は普通の語と区別できないため。本文で拾いたい名前は別名として登録する）。
    Returns: 新しく張ったつながり [{type, id, subject}]。
    """
    aliases = [
        {"needle": _fold_case(r["alias"]), "subject_id": r["subject_id"], "handle": r["handle"]}
        for r in conn.execute(
            "SELECT a.alias, s.id AS subject_id, s.handle FROM subject_aliases a "
            "JOIN subjects s ON s.id = a.subject_id WHERE a.auto_link = 1"
        )
    ]
    if not aliases:
        return []
    linked = []
    for etype, eid in records:
        cols = _TEXT_COLUMNS.get(etype)
        if cols is None:
            continue
        table, _ = LINKABLE_TYPES[etype]
        row = conn.execute(f"SELECT {', '.join(cols)} FROM {table} WHERE id = ?", (eid,)).fetchone()
        if row is None:
            continue
        text = _fold_case("\n".join(str(v) for v in row if v))
        done: set[int] = set()
        for a in aliases:
            if a["subject_id"] in done or not _mentions(text, a["needle"]):
                continue
            done.add(a["subject_id"])
            if link_with_conn(conn, a["subject_id"], etype, eid):
                linked.append({"type": etype, "id": eid, "subject": a["handle"]})
    return linked


def autolink_in_write_with_conn(conn: sqlite3.Connection, records: list[tuple[str, int]]) -> None:
    """記録を書くサービスが commit の直前に呼ぶ。失敗しても本来の書き込みは巻き込まない。

    サービス層で呼ぶのは、add_activity が同じ呼び出しの中で返す check_in に
    つながった対象を出すため（ask の回答で add_logs 等を経由する書き込みもここで拾う）。
    import_bundle は別の実体の記録を写すだけなので対象にしない。更新（update_*）でも
    張り直さない。つなぎ直したいときは set_subject の link/unlink を使う。
    """
    if not records:
        return
    conn.execute("SAVEPOINT subject_autolink")
    try:
        autolink_with_conn(conn, records)
    except Exception:
        logger.warning("subject autolink failed", exc_info=True)
        conn.execute("ROLLBACK TO SAVEPOINT subject_autolink")
    conn.execute("RELEASE SAVEPOINT subject_autolink")


# check_in で出す対象の上限と、確認からこの日数を過ぎた事実に付ける注意
CHECKIN_SUBJECTS_MAX = 5
CHECKIN_FACTS_MAX = 8
# check_in に出す事実の値の長さ。長い値（入っている道具の一覧など）で応答予算を食わないため
CHECKIN_VALUE_MAX = 120
STALE_FACT_DAYS = 30


def subjects_for_activity_with_conn(conn: sqlite3.Connection, activity_id: int) -> dict | None:
    """activity に関わる対象と、その現行の事実を返す（check_in 用）。対象が無ければ None。

    関わる対象 = activity と about でつながった対象（先に並べる）＋ activity のタグに
    tag_id が一致する対象（例: domain:calm の作業なら repo calm）。上限を超えた分は
    直接つながった対象を残し、タグ一致の対象を kind・handle 順の後ろから落とす
    （落ちた数は more。どれが落ちたかは get_subject で引く）。
    Returns: {"items": [...], "more"?: 出しきれなかった対象の数}
    """
    rows = conn.execute(
        "SELECT s.id, s.handle, s.kind, s.name, s.anchor, MIN(m.direct) AS rank FROM subjects s JOIN ("
        "  SELECT target_id AS id, 0 AS direct FROM relations WHERE source_type = 'activity' AND source_id = ? "
        "    AND target_type = 'subject' AND relation_type = 'about' "
        "  UNION ALL SELECT s2.id, 1 FROM subjects s2 JOIN activity_tags at ON at.tag_id = s2.tag_id "
        "    WHERE at.activity_id = ?"
        ") m ON m.id = s.id GROUP BY s.id ORDER BY rank, s.kind, s.handle",
        (activity_id, activity_id),
    ).fetchall()
    if not rows:
        return None
    shown_rows = rows[:CHECKIN_SUBJECTS_MAX]
    facts = _current_facts_with_conn(conn, [r["id"] for r in shown_rows])
    items = []
    for r in shown_rows:
        item: dict = {"handle": r["handle"], "kind": r["kind"], "name": r["name"]}
        if r["anchor"]:
            item["anchor"] = r["anchor"]
        shown = []
        for f in facts[r["id"]][:CHECKIN_FACTS_MAX]:
            value = f["value"]
            if len(value) > CHECKIN_VALUE_MAX:
                value = value[:CHECKIN_VALUE_MAX] + "…（全文は get_subject）"
            fact = {"key": f["key"], "value": value, "age_days": f["age_days"]}
            if f.get("source_retracted"):
                fact["check"] = "出典が取り下げ済み"
            elif f["age_days"] is not None and f["age_days"] > STALE_FACT_DAYS:
                fact["check"] = "古い。使う前に確かめる"
            shown.append(fact)
        if shown:
            item["facts"] = shown
        more = len(facts[r["id"]]) - len(shown)
        if more > 0:
            item["more_facts"] = more
        items.append(item)
    result: dict = {"items": items}
    if len(rows) > len(shown_rows):
        result["more"] = len(rows) - len(shown_rows)
    return result
