"""フィードバック機構のMCPツール3本（引く/書く/ノートを足す）の実装。

エントリの変更（update/delete、削除済み名前へのcreateによる復活）は必ず
get_feedback_entriesで取得した最新read_mark（MAX(feedback_notes.id)）を
要求する。これにより「変更前に必ずノートが読まれる」を仕組みで保証する。
"""
from __future__ import annotations

import difflib
import json
import re
import sqlite3
from collections.abc import Callable
from typing import Literal

from sqlite_vec import serialize_float32

from hooks.turn_origin import NONHUMAN_TURN_MARKERS
from src.db import get_connection, inserted_row_id
from src.infra.session_identity import (
    current_agent_id,
    find_launcher_registration,
    get_bridge_session_id,
    is_record_only_caller,
)
from src.services import embedding_service, feedback_scenes, write_receipt_service
from src.services.feedback_rules import (
    PENDING_STUMBLES_SQL,
    ConditionError,
    maintenance_hint,
    override_rate_high,
    parse_condition,
    unresolvable_field_warnings,
    validate_condition,
)

_NAME_RE = re.compile(r"[a-z0-9-]+")
_VALID_STRENGTHS = ("notify", "block")
_VALID_TIMINGS = ("utterance", "tool_fail", "pre_tool", "output")
_VALID_KINDS = ("stumble", "note")

# 新規作成と本文を変える更新に掛ける上限。DBのCHECK(100字)は、上限導入前に
# 書かれた既存エントリを壊さないため据え置く。
BODY_MAX_LEN = 50
LEGACY_BODY_MAX_LEN = 100
REF_MAX_LEN = 500
NOTE_BODY_MAX_LEN = 500

_VALID_DETAILS = ("full", "summary")
# 作成時に似た既存エントリとして返す類似度(name+body+refの文字3-gramのJaccard)の下限と件数
SIMILAR_THRESHOLD = 0.5
SIMILAR_MAX = 3
# NOT_FOUNDで示す近い名前の件数
CANDIDATES_MAX = 3
# notesをまとめて引くときの1クエリあたりのentry_id数(SQLiteの変数上限より十分小さく)
_IN_CHUNK = 500

_FIX_HINTS = {
    "VALIDATION_ERROR": "引数を見直す",
    "NOT_FOUND": "nameを確認する(未作成、または削除済みの可能性がある)",
    "CONFLICT": "get_feedback_entriesで最新のread_markを取り直してから再実行する",
    "DUPLICATE": "既存エントリを直すときは、返したnotesを読んだうえでaction='update'と返したread_markを使う",
    "EXAMPLE_MISMATCH": "例が正しければconditionを直す。例の場面が実際と違うなら例を直す。直して呼び直す",
    "CHECK_FAILED": "同じ引数でもう一度呼ぶ。続くならreport_signalに残す",
    "DATABASE_ERROR": "エラーメッセージを確認して引数を見直す",
}


def _reject(code: str, message: str, **extra) -> dict:
    error = {"code": code, "message": message, "fix": _FIX_HINTS.get(code, "引数を見直す")}
    error.update(extra)
    return {"ok": False, "error": error}


class _Rejected(Exception):
    """トランザクション内の拒否をrollbackまで一気に伝えるための内部シグナル。"""

    def __init__(self, result: dict):
        self.result = result


class _NeedsTrial(Exception):
    """条件をまだ例に当てていない。書き込みのロックを放してから当てるための内部シグナル。"""

    def __init__(self, condition: dict, timing: str, examples_json: str):
        self.condition = condition
        self.timing = timing
        self.examples_json = examples_json


# ---------------------------------------------------------------------------
# 共通ヘルパー
# ---------------------------------------------------------------------------


def _fetch_notes_with_read_mark(conn: sqlite3.Connection, entry_id: int) -> tuple[list[dict], int]:
    """1件分のノート一覧とread_mark(末尾行のid、無ければ0)を返す。"""
    return _fetch_notes_by_entry(conn, [entry_id]).get(entry_id, ([], 0))


def _fetch_notes_by_entry(conn: sqlite3.Connection, entry_ids: list[int]) -> dict[int, tuple[list[dict], int]]:
    """複数エントリのノート一覧とread_markを、entry_idのIN検索でまとめて引く。

    ノートはidの昇順で並ぶので、末尾行のidが常にMAX(id)と一致する
    (feedback_notesは追記専用でidは単調増加のため)。ノートの無いエントリは含めない
    (呼び出し側で([], 0)とみなす)。
    """
    grouped: dict[int, tuple[list[dict], int]] = {}
    for i in range(0, len(entry_ids), _IN_CHUNK):
        chunk = entry_ids[i:i + _IN_CHUNK]
        placeholders = ",".join("?" * len(chunk))
        rows = conn.execute(
            f"SELECT id, entry_id, kind, body, created_at FROM feedback_notes "
            f"WHERE entry_id IN ({placeholders}) ORDER BY entry_id, id",
            chunk,
        ).fetchall()
        for r in rows:
            notes, _ = grouped.get(r["entry_id"], ([], 0))
            notes.append({"kind": r["kind"], "body": r["body"], "created_at": r["created_at"]})
            grouped[r["entry_id"]] = (notes, r["id"])
    return grouped


def _fetch_note_counts(conn: sqlite3.Connection, entry_ids: list[int]) -> dict[int, tuple[int, int]]:
    """複数エントリのノート件数とread_markを、本文を読まずにまとめて引く。"""
    counts: dict[int, tuple[int, int]] = {}
    for i in range(0, len(entry_ids), _IN_CHUNK):
        chunk = entry_ids[i:i + _IN_CHUNK]
        placeholders = ",".join("?" * len(chunk))
        for r in conn.execute(
            f"SELECT entry_id, COUNT(*) AS n, MAX(id) AS m FROM feedback_notes "
            f"WHERE entry_id IN ({placeholders}) GROUP BY entry_id",
            chunk,
        ):
            counts[r["entry_id"]] = (r["n"], r["m"])
    return counts


def _read_mark(conn: sqlite3.Connection, entry_id: int) -> int:
    row = conn.execute(
        "SELECT MAX(id) AS m FROM feedback_notes WHERE entry_id = ?", (entry_id,)
    ).fetchone()
    return row["m"] or 0


def _full_entry(row: sqlite3.Row, notes: list[dict], read_mark: int, *, with_examples: bool = True) -> dict:
    # 例は1件で数千字になりうるので、1件を名指ししないときは付けない
    examples = {"examples": json.loads(row["examples_json"]) if row["examples_json"] else None} if with_examples else {}
    return {
        "id": row["id"],
        "name": row["name"],
        "body": row["body"],
        "ref": row["ref"],
        "strength": row["strength"],
        "timing": row["timing"],
        "condition": json.loads(row["condition_json"]),
        **examples,
        "delivered_count": row["delivered_count"],
        "overridden_count": row["overridden_count"],
        "deleted_at": row["deleted_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "notes": notes,
        "read_mark": read_mark,
    }


def _row_to_entry(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    notes, read_mark = _fetch_notes_with_read_mark(conn, row["id"])
    return _full_entry(row, notes, read_mark)


def _condition_tool(row: sqlite3.Row) -> str | None:
    try:
        tool = json.loads(row["condition_json"]).get("tool")
    except (ValueError, AttributeError):
        return None
    return tool if isinstance(tool, str) else None


# 手入れの目安。get_feedback_entriesのneeds_attentionで1つに絞るときに使う
Attention = Literal["stumble", "undelivered", "overridden"]
_ATTENTION: dict[Attention, Callable[[sqlite3.Row], bool]] = {
    "stumble": lambda row: row["pending_stumbles"] > 0,
    "undelivered": lambda row: row["delivered_count"] == 0,
    "overridden": lambda row: override_rate_high(row["delivered_count"], row["overridden_count"]),
}


def _like_pattern(word: str) -> str:
    escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


# 1語ぶんの照合。name・body・ref・condition_json・ノート本文のどれかに含まれれば当たり
_QUERY_WORD_SQL = (
    "(e.name LIKE ? ESCAPE '\\' OR e.body LIKE ? ESCAPE '\\' OR e.ref LIKE ? ESCAPE '\\'"
    " OR e.condition_json LIKE ? ESCAPE '\\'"
    " OR EXISTS (SELECT 1 FROM feedback_notes qn WHERE qn.entry_id = e.id AND qn.body LIKE ? ESCAPE '\\'))"
)


# ---------------------------------------------------------------------------
# 引く
# ---------------------------------------------------------------------------


def get_feedback_entries(
    name: str | None = None,
    query: str | None = None,
    include_deleted: bool = False,
    detail: str = "full",
    timing: str | None = None,
    strength: str | None = None,
    tool: str | None = None,
    needs_attention: bool | Attention = False,
) -> dict:
    """エントリを引く。

    query は空白で区切った語のAND。各語は name・body・ref・condition_json・ノート本文の
    どれかへの部分一致（%と_は文字どおり）。tool はconditionのtoolがその名前に当たる
    エントリ（toolがnullのエントリは含めない）。detail='summary' はノート本文・ref・
    conditionを省き、件数と手入れの目安だけを返す。例(examples)はnameで1件を引いたときだけ付く。needs_attention はTrueで目安のどれかに
    当たるもの、目安の名前（_ATTENTION のキー）でその目安に当たるものだけに絞る。
    """
    if detail not in _VALID_DETAILS:
        return _reject("VALIDATION_ERROR", f"detail は {_VALID_DETAILS} のいずれか")
    if timing is not None and timing not in _VALID_TIMINGS:
        return _reject("VALIDATION_ERROR", f"timing は {_VALID_TIMINGS} のいずれか")
    if strength is not None and strength not in _VALID_STRENGTHS:
        return _reject("VALIDATION_ERROR", f"strength は {_VALID_STRENGTHS} のいずれか")
    if not isinstance(needs_attention, bool) and needs_attention not in _ATTENTION:
        return _reject("VALIDATION_ERROR", f"needs_attention は true か {tuple(_ATTENTION)} のいずれか")

    conn = get_connection()
    try:
        # PENDING_STUMBLES_SQLはエイリアス`e`(=feedback_entries)を前提にした相関サブクエリ
        sql = f"SELECT e.*, {PENDING_STUMBLES_SQL} AS pending_stumbles FROM feedback_entries e WHERE 1=1"
        params: list = []
        if name is not None:
            sql += " AND e.name = ?"
            params.append(name)
        for word in (query or "").split():
            sql += f" AND {_QUERY_WORD_SQL}"
            params.extend([_like_pattern(word)] * 5)
        if timing is not None:
            sql += " AND e.timing = ?"
            params.append(timing)
        if strength is not None:
            sql += " AND e.strength = ?"
            params.append(strength)
        if not include_deleted:
            sql += " AND e.deleted_at IS NULL"
        sql += " ORDER BY e.name"
        rows = conn.execute(sql, params).fetchall()
        if tool is not None:
            hit = feedback_scenes.run_tool_matches([t for r in rows if (t := _condition_tool(r)) is not None], tool)
            rows = [r for r in rows if _condition_tool(r) in hit]
        if needs_attention:
            checks = list(_ATTENTION.values()) if needs_attention is True else [_ATTENTION[needs_attention]]
            rows = [r for r in rows if any(check(r) for check in checks)]

        ids = [r["id"] for r in rows]
        if detail == "summary":
            counts = _fetch_note_counts(conn, ids)
            entries = []
            for row in rows:
                notes_count, read_mark = counts.get(row["id"], (0, 0))
                entries.append({
                    "name": row["name"],
                    "body": row["body"],
                    "strength": row["strength"],
                    "timing": row["timing"],
                    "tool": _condition_tool(row),
                    "delivered_count": row["delivered_count"],
                    "overridden_count": row["overridden_count"],
                    "pending_stumbles": row["pending_stumbles"],
                    "notes_count": notes_count,
                    "read_mark": read_mark,
                })
            return {"ok": True, "entries": entries}
        notes_by_entry = _fetch_notes_by_entry(conn, ids)
        return {
            "ok": True,
            "entries": [
                _full_entry(row, *notes_by_entry.get(row["id"], ([], 0)), with_examples=name is not None) for row in rows
            ],
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 意味の近さで引く（作業を開いた応答に添える）
# ---------------------------------------------------------------------------


def is_on(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT mode FROM feedback_switch WHERE id = 1").fetchone()
    return row is not None and row["mode"] == "on"


def nearest_entries(conn: sqlite3.Connection, text: str, limit: int) -> list[dict]:
    """文に意味の近い有効な教訓を近い順に返す。埋め込みを作れないとき・教訓が無いときは空。

    近さの下限は置かない（当てはまるかは受け取った側が決める）。埋め込みサーバーの起動は待たない
    （作業を開く応答が何十秒も遅れるより、教訓が付かない方がよい）。
    """
    if conn.execute("SELECT 1 FROM feedback_entries WHERE deleted_at IS NULL LIMIT 1").fetchone() is None:
        return []
    embedding = embedding_service.encode_query_without_waiting(text)
    if embedding is None:
        return []
    # 消し損ねた行が混ざっても件数が減らないよう、余分に引いてから有効なものに絞る
    near = conn.execute(
        "SELECT rowid, distance FROM feedback_vec WHERE embedding MATCH ? AND k = ? ORDER BY distance",
        (serialize_float32(embedding), limit * 5),
    ).fetchall()
    out = []
    for hit in near:
        row = conn.execute(
            "SELECT id, name, body, ref FROM feedback_entries WHERE id = ? AND deleted_at IS NULL", (hit["rowid"],)
        ).fetchone()
        if row is not None:
            out.append(dict(row))
    return out[:limit]


def note_attached(conn: sqlite3.Connection, entry_ids: list[int]) -> None:
    """作業を開いた応答に添えた回数を足す。commitは呼び出し側。"""
    conn.executemany(
        "UPDATE feedback_entries SET attached_count = attached_count + 1, last_attached_at = CURRENT_TIMESTAMP "
        "WHERE id = ?",
        [(i,) for i in entry_ids],
    )


# ---------------------------------------------------------------------------
# 書く（create/update/delete）
# ---------------------------------------------------------------------------


def _require_body(body, existing_body: str | None = None) -> str:
    """bodyを検査する。existing_bodyと同一の本文は、上限導入前の長い本文でも通す
    （条件だけの更新を妨げないため）。"""
    if not isinstance(body, str) or not body.strip():
        raise _Rejected(_reject("VALIDATION_ERROR", "body は非空文字列"))
    if len(body) > LEGACY_BODY_MAX_LEN:
        raise _Rejected(_reject("VALIDATION_ERROR", f"body は{LEGACY_BODY_MAX_LEN}字以内"))
    if len(body) > BODY_MAX_LEN and body != existing_body:
        raise _Rejected(_reject(
            "VALIDATION_ERROR",
            f"body は{BODY_MAX_LEN}字以内の一言にする(現在{len(body)}字)。"
            f"長い説明はref({REF_MAX_LEN}字まで)に置き、bodyは参照先を指す一言に縮める",
        ))
    return body


def _check_ref(ref) -> str | None:
    if ref is not None and (not isinstance(ref, str) or len(ref) > REF_MAX_LEN):
        raise _Rejected(_reject("VALIDATION_ERROR", f"ref は{REF_MAX_LEN}字以内の文字列"))
    return ref


def _validate_content(strength, timing, condition) -> dict:
    if strength not in _VALID_STRENGTHS:
        raise _Rejected(_reject("VALIDATION_ERROR", f"strength は {_VALID_STRENGTHS} のいずれか"))
    if timing not in _VALID_TIMINGS:
        raise _Rejected(_reject("VALIDATION_ERROR", f"timing は {_VALID_TIMINGS} のいずれか"))
    if (strength == "block") != (timing == "pre_tool"):
        raise _Rejected(_reject(
            "VALIDATION_ERROR", "strength='block' と timing='pre_tool' は常に対応させる"
        ))
    try:
        parsed = parse_condition(condition)
        return validate_condition(parsed, strength=strength, timing=timing)
    except ConditionError as e:
        raise _Rejected(_reject("VALIDATION_ERROR", str(e))) from e


def _examples_json(examples, condition: dict, timing: str, tried: set[tuple]) -> str:
    """例の形を検査し、保存するJSONを返す。条件に当てていない例なら _NeedsTrial で当てさせる。"""
    if examples is None:
        raise _Rejected(_reject(
            "VALIDATION_ERROR",
            "examples が必要: 当たるべき場面をhitに、語は似ているが出てほしくない場面をmissに、2つずつ以上書く",
        ))
    try:
        normalized = feedback_scenes.validate_examples(examples, condition, timing=timing)
    except ConditionError as e:
        raise _Rejected(_reject("VALIDATION_ERROR", str(e))) from e
    examples_json = json.dumps(normalized, ensure_ascii=False)
    if _trial_key(condition, timing, examples_json) not in tried:
        raise _NeedsTrial(condition, timing, examples_json)
    return examples_json


def _trial_key(condition: dict, timing: str, examples_json: str) -> tuple[str, str, str]:
    return json.dumps(condition, sort_keys=True), timing, examples_json


def _try_examples(trial: _NeedsTrial) -> dict | None:
    """条件を例に当てる。合わない例がある・当てられないときは拒否の応答を返す。"""
    try:
        mismatches = feedback_scenes.run_examples(
            trial.condition, json.loads(trial.examples_json), timing=trial.timing
        )
    except ConditionError as e:
        return _reject("VALIDATION_ERROR", str(e))
    except (OSError, ValueError) as e:
        return _reject("CHECK_FAILED", f"例の照合を動かせず、登録していない: {e}")
    if mismatches:
        return _reject(
            "EXAMPLE_MISMATCH",
            f"条件が場面の例に合わないので登録していない({len(mismatches)}件)",
            mismatches=mismatches,
        )
    return None


def _check_read_mark(conn: sqlite3.Connection, entry_id: int, read_mark) -> None:
    if not isinstance(read_mark, int) or isinstance(read_mark, bool):
        raise _Rejected(_reject("VALIDATION_ERROR", "read_mark(整数)が必要"))
    current = _read_mark(conn, entry_id)
    if read_mark != current:
        raise _Rejected(_reject(
            "CONFLICT",
            f"read_markが古い(渡された値={read_mark}、現在={current})。"
            "get_feedback_entriesで読み直してから再実行すること。",
        ))


def _close_names(conn: sqlite3.Connection, name: str) -> list[str]:
    """nameに近い既存の名前（削除済みを含む）を最大CANDIDATES_MAX件返す。

    部分文字列として含む・含まれる名前を先に、続けて綴りの近い名前を並べる。
    """
    names = [r["name"] for r in conn.execute("SELECT name FROM feedback_entries ORDER BY name")]
    contained = [n for n in names if n != name and (name in n or n in name)]
    close = difflib.get_close_matches(name, names, n=CANDIDATES_MAX, cutoff=0.5)
    return list(dict.fromkeys(contained + close))[:CANDIDATES_MAX]


def _not_found(conn: sqlite3.Connection, name: str, existing) -> _Rejected:
    if existing is not None and existing["deleted_at"] is not None:
        return _Rejected(_reject(
            "NOT_FOUND",
            f"name '{name}' は削除済み。復活させるときはaction='create'とread_markを渡す",
        ))
    return _Rejected(_name_not_found(conn, name))


def _name_not_found(conn: sqlite3.Connection, name: str) -> dict:
    candidates = _close_names(conn, name)
    if not candidates:
        return _reject("NOT_FOUND", f"name '{name}' のエントリが存在しない")
    return _reject(
        "NOT_FOUND",
        f"name '{name}' のエントリが存在しない。近い名前: {', '.join(candidates)}",
        candidates=candidates,
    )


def _apply_delete(conn: sqlite3.Connection, name: str, existing, read_mark) -> int:
    if existing is None or existing["deleted_at"] is not None:
        raise _not_found(conn, name, existing)
    _check_read_mark(conn, existing["id"], read_mark)
    conn.execute(
        "UPDATE feedback_entries SET deleted_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        (existing["id"],),
    )
    return existing["id"]


def _start_counts_over(conn: sqlite3.Connection, entry_id: int) -> None:
    """手入れをした（直した・見直した結果を残した）ので、手入れの後の回数をここから数え直す。"""
    conn.execute(
        "UPDATE feedback_entries SET reviewed_delivered = delivered_count, reviewed_overridden = overridden_count, "
        "outcome_stopped = 0, outcome_fixed = 0, outcome_unchanged = 0 WHERE id = ?",
        (entry_id,),
    )
    conn.execute("DELETE FROM feedback_outcome_waits WHERE entry_id = ?", (entry_id,))


def _apply_update(
    conn: sqlite3.Connection, name: str, existing, body, ref, strength, timing, condition, examples, read_mark, tried
) -> tuple[int, dict, bool]:
    """部分更新。渡さなかった(None)項目は今の値を保つ。refだけは空文字で消せる。

    strength・timingだけを変えたときも、保ったconditionを新しいtimingで検査し直す。
    条件かtimingが変わるときは例を当て直す（例を渡さなければ、前に付けた例を当てる）。
    """
    if existing is None or existing["deleted_at"] is not None:
        raise _not_found(conn, name, existing)
    _check_read_mark(conn, existing["id"], read_mark)
    if all(v is None for v in (body, ref, strength, timing, condition, examples)):
        raise _Rejected(_reject(
            "VALIDATION_ERROR", "変える項目(body・ref・strength・timing・condition・examplesのどれか)を渡す"
        ))
    body = existing["body"] if body is None else _require_body(body, existing["body"])
    if ref is None:
        ref = existing["ref"]
    elif ref == "":
        ref = None
    else:
        ref = _check_ref(ref)
    strength = existing["strength"] if strength is None else strength
    timing = existing["timing"] if timing is None else timing
    if condition is None:
        condition = json.loads(existing["condition_json"])
    normalized = _validate_content(strength, timing, condition)
    examples_json = existing["examples_json"]
    retested = (
        examples is not None
        or timing != existing["timing"]
        or normalized != json.loads(existing["condition_json"])
    )
    if retested:
        examples_json = _examples_json(examples if examples is not None else examples_json, normalized, timing, tried)
    conn.execute(
        """UPDATE feedback_entries
           SET body = ?, ref = ?, strength = ?, timing = ?, condition_json = ?, examples_json = ?,
               updated_at = CURRENT_TIMESTAMP
           WHERE id = ?""",
        (body, ref, strength, timing, json.dumps(normalized, ensure_ascii=False), examples_json, existing["id"]),
    )
    _start_counts_over(conn, existing["id"])
    return existing["id"], normalized, retested


def _existing_notes_extra(conn: sqlite3.Connection, entry_id: int) -> dict:
    """拒否の応答に添える、既存エントリのノートとread_mark（読んでから直せるように）。"""
    notes, read_mark = _fetch_notes_with_read_mark(conn, entry_id)
    return {"read_mark": read_mark, "notes": notes}


def _apply_create(
    conn: sqlite3.Connection, name, existing, body, ref, strength, timing, condition, examples, read_mark, tried
) -> tuple[int, dict, bool]:
    if existing is not None and existing["deleted_at"] is None:
        extra = _existing_notes_extra(conn, existing["id"])
        raise _Rejected(_reject(
            "DUPLICATE",
            f"name '{name}' は既に使われている(read_mark={extra['read_mark']})",
            **extra,
        ))

    if existing is not None:
        # 削除済みエントリの名前を再利用する復活。既存エントリへの変更そのものなので
        # read_markを要求する(骨格「変更前に必ずノートが読まれる」を仕組みで保証する)。
        # read_mark検証を内容検証より先に行う(_apply_updateと同じ順序に揃える。
        # read_markが古くbodyも不正、という入力でCONFLICT/VALIDATION_ERRORの
        # どちらが返るかが変更経路によって食い違わないようにするため)。
        if read_mark is None:
            extra = _existing_notes_extra(conn, existing["id"])
            raise _Rejected(_reject(
                "VALIDATION_ERROR",
                f"name '{name}' は削除済みのエントリ。返したnotesを読み、"
                f"read_mark={extra['read_mark']}を渡すと復活する",
                **extra,
            ))
        _check_read_mark(conn, existing["id"], read_mark)

    if condition is None:
        raise _Rejected(_reject(
            "VALIDATION_ERROR",
            "condition が必要(該当timingのすべてに当てるなら明示的に {} を渡す)",
        ))
    body = _require_body(body, existing["body"] if existing is not None else None)
    ref = _check_ref(ref)
    normalized = _validate_content(strength, timing, condition)
    condition_json = json.dumps(normalized, ensure_ascii=False)
    examples_json = _examples_json(examples, normalized, timing, tried)

    if existing is not None:
        conn.execute(
            """UPDATE feedback_entries
               SET body = ?, ref = ?, strength = ?, timing = ?, condition_json = ?, examples_json = ?,
                   deleted_at = NULL, updated_at = CURRENT_TIMESTAMP
               WHERE id = ?""",
            (body, ref, strength, timing, condition_json, examples_json, existing["id"]),
        )
        _start_counts_over(conn, existing["id"])
        return existing["id"], normalized, True

    cur = conn.execute(
        """INSERT INTO feedback_entries (name, body, ref, strength, timing, condition_json, examples_json)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (name, body, ref, strength, timing, condition_json, examples_json),
    )
    return inserted_row_id(cur), normalized, True


def _marker_core(marker: str) -> str:
    return marker.strip("<[:").strip().lower()


_NONHUMAN_MARKER_CORES = tuple(_marker_core(m) for m in NONHUMAN_TURN_MARKERS)


def _condition_warnings(condition: dict, timing: str) -> list[str]:
    """書き込みは通すが、実行時に当たらない見込みの節を知らせる文の一覧。"""
    warnings = unresolvable_field_warnings(condition, timing=timing)
    if timing == "utterance":
        for clause in condition.get("all", []):
            if clause["op"] != "regex":
                continue
            plain = clause["value"].replace("\\", "").lower()
            if any(core in plain for core in _NONHUMAN_MARKER_CORES):
                warnings.append(
                    f"prompt の正規表現 '{clause['value']}' は中継・通知のターンの目印を含む。"
                    "utteranceは人の発話でないターンには配達しないので、当たるのがそのターンだけなら届かない"
                )
    return warnings


def _trigrams(text: str) -> set[str]:
    t = " ".join(text.lower().split())
    if len(t) < 3:
        return {t} if t else set()
    return {t[i:i + 3] for i in range(len(t) - 2)}


def _similarity_text(name: str, body: str, ref: str | None) -> str:
    return " ".join(x for x in (name.replace("-", " "), body, ref or "") if x)


def _similar_entries(conn: sqlite3.Connection, entry: dict) -> list[dict]:
    """作ったエントリに似た有効な既存エントリ(name+body+refの文字3-gramのJaccard)を返す。"""
    base = _trigrams(_similarity_text(entry["name"], entry["body"], entry["ref"]))
    scored = []
    for r in conn.execute(
        "SELECT name, body, ref FROM feedback_entries WHERE deleted_at IS NULL AND id != ?", (entry["id"],)
    ):
        other = _trigrams(_similarity_text(r["name"], r["body"], r["ref"]))
        union = base | other
        if not union:
            continue
        score = len(base & other) / len(union)
        if score >= SIMILAR_THRESHOLD:
            scored.append((score, r["name"], r["body"]))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [{"name": n, "body": b, "score": round(sc, 2)} for sc, n, b in scored[:SIMILAR_MAX]]


def _past_check(conn: sqlite3.Connection, condition: dict, timing: str) -> dict | None:
    """この機械の過去の会話に条件を当てた結果。

    会話を読むのは、この機械で起動器を通して開いた、人とやり取りする窓からの呼び出しだけ。別の機械からの
    接続・コネクタ・サブエージェント・無人で動く窓には、手元の会話の抜き書きを渡さない。
    無条件の教訓はどの場面にも当たると分かっているので、読まない。
    """
    if feedback_scenes.is_unconditional(condition) or current_agent_id() is not None or is_record_only_caller():
        return None
    session_id = get_bridge_session_id()
    if session_id is None or find_launcher_registration(session_id) is None:
        return None
    try:
        row = conn.execute("SELECT mode FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    except sqlite3.Error:  # 教訓はもう書けているので、添え物のために失敗と返さない
        return None
    if row is not None and row["mode"] == "headless":
        return None
    return feedback_scenes.run_scan(condition, timing=timing)


def _indexed_text(row: sqlite3.Row | None) -> tuple | None:
    """意味の近さの索引に載る中身。載らない（無い・削除済み）ならNone。"""
    if row is None or row["deleted_at"] is not None:
        return None
    return row["name"], row["body"], row["ref"]


def write_feedback_entry(
    name: str,
    action: str,
    body: str | None = None,
    ref: str | None = None,
    strength: str | None = None,
    timing: str | None = None,
    condition=None,
    read_mark: int | None = None,
    examples=None,
) -> dict:
    if action not in ("create", "update", "delete"):
        return _reject("VALIDATION_ERROR", f"action は create/update/delete のいずれか: {action}")
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        return _reject("VALIDATION_ERROR", "name は英小文字・数字・ハイフンのみの非空文字列")

    conn = get_connection()
    try:
        tried: set[tuple] = set()
        while True:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM feedback_entries WHERE name = ?", (name,)).fetchone()
            normalized: dict | None = None
            retested = False
            try:
                if action == "delete":
                    entry_id = _apply_delete(conn, name, existing, read_mark)
                elif action == "update":
                    entry_id, normalized, retested = _apply_update(
                        conn, name, existing, body, ref, strength, timing, condition, examples, read_mark, tried
                    )
                else:
                    entry_id, normalized, retested = _apply_create(
                        conn, name, existing, body, ref, strength, timing, condition, examples, read_mark, tried
                    )
                break
            except _NeedsTrial as trial:
                # 当てるのは数秒かかりうる。書き込みのロックを持ったままだとほかの窓の記録が止まるので、
                # 放してから当て、書き込みは最初からやり直す（その間に変わっていれば当て直す）
                conn.rollback()
                if rejected := _try_examples(trial):
                    return rejected
                tried.add(_trial_key(trial.condition, trial.timing, trial.examples_json))

        row = conn.execute("SELECT * FROM feedback_entries WHERE id = ?", (entry_id,)).fetchone()
        entry = _row_to_entry(conn, row)
        similar = _similar_entries(conn, entry) if action == "create" else []
        conn.commit()
        if _indexed_text(existing) != _indexed_text(row):
            embedding_service.refresh_feedback_embedding(entry_id)
        result: dict = {"ok": True, "entry": entry}
        # 会話を読むのは数秒かかりうるので、書き込みのロックを放してから行う
        if retested and normalized is not None and (past := _past_check(conn, normalized, row["timing"])):
            result["past"] = past
        if normalized is not None:
            warnings = _condition_warnings(normalized, row["timing"])
            if warnings:
                result["warnings"] = warnings
        if similar:
            result["similar"] = similar
        return result
    except _Rejected as e:
        conn.rollback()
        return e.result
    except sqlite3.Error as e:
        conn.rollback()
        return _reject("DATABASE_ERROR", str(e))
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# ノートを足す
# ---------------------------------------------------------------------------


def add_feedback_note(name: str, kind: str, body: str) -> dict:
    if kind not in _VALID_KINDS:
        return _reject("VALIDATION_ERROR", f"kind は {_VALID_KINDS} のいずれか")
    if not isinstance(body, str) or not body.strip():
        return _reject("VALIDATION_ERROR", "body は非空文字列")
    if len(body) > NOTE_BODY_MAX_LEN:
        return _reject("VALIDATION_ERROR", f"body は{NOTE_BODY_MAX_LEN}字以内")

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id FROM feedback_entries WHERE name = ?", (name,)).fetchone()
        if row is None:
            result = _name_not_found(conn, name)
            conn.rollback()
            return result
        entry_id = row["id"]
        cur = conn.execute(
            "INSERT INTO feedback_notes (entry_id, kind, body) VALUES (?, ?, ?)",
            (entry_id, kind, body),
        )
        if kind == "note":
            _start_counts_over(conn, entry_id)
        note_row = conn.execute(
            "SELECT id, kind, body, created_at FROM feedback_notes WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        # PENDING_STUMBLES_SQLはエイリアス`e`(=feedback_entries)を前提にした相関サブクエリなので、
        # このクエリの`FROM feedback_entries e`は変更しないこと。
        pending_row = conn.execute(
            f"SELECT {PENDING_STUMBLES_SQL} AS p FROM feedback_entries e WHERE e.id = ?",
            (entry_id,),
        ).fetchone()
        write_receipt_service.mark_with_conn(conn, [("feedback_note", note_row["id"])])
        conn.commit()
        result = {
            "ok": True,
            "note": {
                "kind": note_row["kind"],
                "body": note_row["body"],
                "created_at": note_row["created_at"],
            },
            "read_mark": note_row["id"],
        }
        hint = maintenance_hint(0, pending_row["p"])
        if hint:
            result["hint"] = hint
        return result
    except sqlite3.Error as e:
        conn.rollback()
        return _reject("DATABASE_ERROR", str(e))
    finally:
        conn.close()
