"""記録（資材・決定・ログ）が、いつ時点の話で、いつまで・どの版で通じるかを持つ。

書く側: 記録を書く道具の validity と set_validity が書く。付けずに書いた記録の文に、後で変わりそうな
言い回しがあれば、応答で付けるよう頼む（request_for）。
読む側: 記録を返す道具が attach を通し、終わりの日を過ぎた物・前提の版が今と違う物・どの版の話か
分からない外の人の話に、1行（validity_note）を添える。順位は変えず、隠しもしない。

今の版と比べられるのはCALM自身だけで、ほかの道具の版は書いてあることを出すだけにする。
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable
from datetime import date

from src.db import get_connection

RECORD_TABLES = {"decision": "decisions", "log": "discussion_logs", "material": "materials"}
FIELDS = ("as_of", "valid_until", "versions", "told_by")
NOTE_KEY = "validity_note"
# versions の CALM の版にこれを書くと、いま動いているサーバーの版に置き換えて残す
CURRENT = "current"

_CALM = "calm"
_CALM_NAMES = frozenset({"calm", "cc-memory"})
_TEXT_MAX = 60
_VERSIONS_MAX = 5
# 番号で新旧を比べられないCALMの版（commitの番号）は、動かなくなってからこの日数で古いとみなす。
# commitの版は更新のたびに変わるので、違うだけで古いとすると、書いた翌日には全部に⚠が付く
_COMMIT_STALE_DAYS = 30
_COMMIT = re.compile(r"[0-9a-f]{7,40}")


# ---- 書く ----


def _parse_date(name: str, value: object) -> str | None:
    if not isinstance(value, str):
        raise ValueError(f"validity.{name} must be a YYYY-MM-DD string")
    text = value.strip()
    if not text:
        return None
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        parsed = None
    if parsed is None or parsed.isoformat() != text:
        raise ValueError(f"validity.{name} must be a YYYY-MM-DD date, got {value!r}")
    return text


def _parse_text(name: str, value: object) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    if not text or len(text) > _TEXT_MAX:
        raise ValueError(f"validity.{name} must be a string of 1-{_TEXT_MAX} characters")
    return text


def _parse_versions(value: object) -> dict[str, str] | None:
    if not isinstance(value, dict) or len(value) > _VERSIONS_MAX:
        raise ValueError(
            f'validity.versions must be an object of up to {_VERSIONS_MAX} entries like {{"calm": "{CURRENT}"}}'
        )
    versions = {}
    for raw_name, raw_version in value.items():
        name = _parse_text("versions", raw_name)
        version = _parse_text("versions", raw_version)
        versions[_CALM if name.lower() in _CALM_NAMES else name] = version
    return versions or None


def parse(value: object) -> dict | None:
    """validity を検証する。渡されたキーだけを返し、空の値（""・{}）は None（消す）にする。不正なら ValueError。"""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("validity must be an object with " + ", ".join(FIELDS))
    given = {k: v for k, v in value.items() if v is not None}
    if unknown := sorted(str(k) for k in given if k not in FIELDS):
        raise ValueError(f"validity has unknown keys: {', '.join(unknown)} (use {', '.join(FIELDS)})")
    parsed: dict = {}
    for name in ("as_of", "valid_until"):
        if name in given:
            parsed[name] = _parse_date(name, given[name])
    if "versions" in given:
        parsed["versions"] = _parse_versions(given["versions"])
    if "told_by" in given:
        parsed["told_by"] = _parse_text("told_by", given["told_by"]) if given["told_by"] != "" else None
    return parsed or None


def save_with_conn(
    conn: sqlite3.Connection, record_type: str, record_id: int, parsed: dict | None, session_id: str | None = None
) -> dict | None:
    """parse の結果を書き、残った欄を返す。渡されなかった欄は前のまま。全部空になれば行を消す。"""
    if not parsed:
        return None
    merged = {**get_with_conn(conn, record_type, record_id), **parsed}
    versions = merged.get("versions")
    if versions and versions.get(_CALM) == CURRENT:
        running = _running_version(conn)
        if running is None:
            raise ValueError('the running CALM version is unknown; write the version itself instead of "current"')
        merged["versions"] = {**versions, _CALM: running}
    merged = {k: merged[k] for k in FIELDS if merged.get(k)}
    if "as_of" in merged and "valid_until" in merged and merged["valid_until"] < merged["as_of"]:
        raise ValueError("validity.valid_until must not be before as_of")
    if not merged:
        conn.execute("DELETE FROM record_validity WHERE record_type = ? AND record_id = ?", (record_type, record_id))
        return {}
    conn.execute(
        "INSERT INTO record_validity (record_type, record_id, as_of, valid_until, versions, told_by, session_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (record_type, record_id) DO UPDATE SET "
        "as_of = excluded.as_of, valid_until = excluded.valid_until, versions = excluded.versions, "
        "told_by = excluded.told_by, session_id = excluded.session_id, "
        "updated_at = strftime('%Y-%m-%d %H:%M:%S', 'now')",
        (
            record_type, record_id, merged.get("as_of"), merged.get("valid_until"),
            json.dumps(merged["versions"], ensure_ascii=False) if "versions" in merged else None,
            merged.get("told_by"), session_id,
        ),
    )
    return merged


def set_validity(record_type: str, record_id: int, value: dict, session_id: str | None = None) -> dict:
    """もう書いた記録の欄を書く・書き直す・消す。"""
    def error(code: str, message: str) -> dict:
        return {"error": {"code": code, "message": message}}

    if record_type not in RECORD_TABLES:
        return error("INVALID_ENTITY_TYPE", f"entity_type must be one of {sorted(RECORD_TABLES)}")
    try:
        parsed = parse(value)
    except ValueError as e:
        return error("VALIDATION_ERROR", str(e))
    if parsed is None:
        return error("VALIDATION_ERROR", f"at least one of {', '.join(FIELDS)} is required")
    conn = get_connection(load_vec=False)
    try:
        row = conn.execute(
            f"SELECT 1 FROM {RECORD_TABLES[record_type]} WHERE id = ? AND retracted_at IS NULL", (record_id,)
        ).fetchone()
        if row is None:
            return error("NOT_FOUND", f"{record_type} with id {record_id} not found")
        saved = save_with_conn(conn, record_type, record_id, parsed, session_id)
        conn.commit()
        result: dict = {"type": record_type, "id_raw": record_id, "validity": saved}
        if note := _note(conn, saved or {}):
            result[NOTE_KEY] = note
        return result
    except ValueError as e:
        conn.rollback()
        return error("VALIDATION_ERROR", str(e))
    except sqlite3.Error as e:
        conn.rollback()
        return error("DATABASE_ERROR", str(e))
    finally:
        conn.close()


# ---- 読む ----


def _load(conn: sqlite3.Connection, record_type: str, ids: list[int]) -> dict[int, dict]:
    if not ids:
        return {}
    rows = conn.execute(
        f"SELECT record_id, {', '.join(FIELDS)} FROM record_validity "
        f"WHERE record_type = ? AND record_id IN ({','.join('?' * len(ids))})",
        (record_type, *ids),
    ).fetchall()
    found = {}
    for row in rows:
        values = {name: row[name] for name in FIELDS if row[name]}
        if "versions" in values:
            values["versions"] = json.loads(values["versions"])
        found[row["record_id"]] = values
    return found


def get_with_conn(conn: sqlite3.Connection, record_type: str, record_id: int) -> dict:
    return _load(conn, record_type, [record_id]).get(record_id, {})


def attach(
    conn: sqlite3.Connection, items: Iterable[dict], record_type: str | None = None, *, with_fields: bool = False
) -> None:
    """欄のある記録の行に、読む前に知るべきことの1行を先頭のキーとして足す（in-place）。

    items の行は id_raw（資材を開いた応答では material_id_raw）を持つ。record_type を渡さなければ行の type を見る。with_fields は、記録そのものを
    開いた応答で、欄の値（validity）も載せる。
    """
    by_type: dict[str, list[tuple[int, dict]]] = {}
    for item in items:
        kind = record_type or item.get("type")
        record_id = item.get("id_raw", item.get("material_id_raw"))
        if kind in RECORD_TABLES and isinstance(record_id, int):
            by_type.setdefault(kind, []).append((record_id, item))
    for kind, rows in by_type.items():
        found = _load(conn, kind, list(dict.fromkeys(record_id for record_id, _ in rows)))
        for record_id, item in rows:
            values = found.get(record_id)
            if not values:
                continue
            head: dict = {}
            if note := _note(conn, values):
                head[NOTE_KEY] = note
            if with_fields:
                head["validity"] = values
            rest = {k: v for k, v in item.items() if k not in head}
            item.clear()
            item.update({**head, **rest})


def _note(conn: sqlite3.Connection, values: dict, today: date | None = None) -> str | None:
    today = today or date.today()
    parts = []
    stale = False
    if until := values.get("valid_until"):
        days = (today - date.fromisoformat(until)).days
        if days > 0:
            stale = True
            parts.append(f"終わりの日 {until} を{days}日過ぎている")
    versions = values.get("versions") or {}
    if (written := versions.get(_CALM)) and (changed := _calm_changed(conn, written, today)):
        text, old = changed
        stale = stale or old
        parts.append(text)
    if others := "・".join(f"{name} {version}" for name, version in versions.items() if name != _CALM):
        parts.append(f"{others} での話（今の版は比べていない）")
    if told_by := values.get("told_by"):
        if versions:
            parts.append(f"外の人の話（{told_by}）")
        else:
            stale = True
            parts.append(f"外の人の話（{told_by}）で、どの版でのことか書かれていない。今の版では未確認")
    if not parts:
        return None
    if as_of := values.get("as_of"):
        parts.append(f"{as_of} 時点")
    line = "。".join(parts)
    return f"⚠ {line}。今も同じか確かめてから使う" if stale else line


# ---- CALMの版 ----


def record_startup_version(conn: sqlite3.Connection, version: str) -> None:
    """起動したサーバーの版を、前の起動と違うときだけserver_versionsに1行足す。commitまで行う。"""
    # 並んで起動したサーバーが同じ切り替わりを二重に書かないよう、読む前に書き込みの鍵を取る
    conn.execute("BEGIN IMMEDIATE")
    last = conn.execute("SELECT version FROM server_versions ORDER BY id DESC LIMIT 1").fetchone()
    if last is None or last[0] != version:
        conn.execute("INSERT INTO server_versions (version) VALUES (?)", (version,))
    conn.commit()


def _running_version(conn: sqlite3.Connection) -> str | None:
    from src.services import checkin_notices_service

    version = checkin_notices_service.server_version
    if not version:
        row = conn.execute("SELECT version FROM server_versions ORDER BY id DESC LIMIT 1").fetchone()
        version = row[0] if row else None
    # 起動時にgitを読めなかった印（server_version.running_version）は版ではない
    return None if version is None or "不明" in version else version


def _bare(version: str) -> str:
    return version.strip().removeprefix("git ").strip()


def _same_version(a: str, b: str) -> bool:
    """commitの番号は、人が書くときとサーバーの版とで長さが違う（8桁と12桁など）ので、短い方に合わせて比べる。"""
    a, b = _bare(a).lower(), _bare(b).lower()
    if a == b:
        return True
    return bool(_COMMIT.fullmatch(a) and _COMMIT.fullmatch(b)) and (a.startswith(b) or b.startswith(a))


def _numbers(version: str) -> tuple[int, ...] | None:
    match = re.fullmatch(r"v?(\d+(?:\.\d+)+)", version)
    return tuple(int(n) for n in match[1].split(".")) if match else None


def _calm_changed(conn: sqlite3.Connection, written: str, today: date) -> tuple[str, bool] | None:
    """書いたときのCALMの版が、いま動いている版と違えば、その説明と、古いとみなすか。"""
    running = _running_version(conn)
    if running is None or _same_version(written, running):
        return None
    old, new = _numbers(_bare(written)), _numbers(_bare(running))
    comparable = bool(old and new)
    if old and new and old >= new:
        return None
    # server_versions は版が切り替わるたびの行なので、次の行の始まりが、その版の終わり
    replaced_at = None
    ran = False
    for version, started_at in conn.execute("SELECT version, started_at FROM server_versions ORDER BY id"):
        if _same_version(written, version):
            ran, replaced_at = True, None
        elif ran and replaced_at is None:
            replaced_at = started_at[:10]
    until = f"（{replaced_at} まで動いていた版）" if replaced_at else ""
    long_gone = replaced_at is not None and (today - date.fromisoformat(replaced_at)).days >= _COMMIT_STALE_DAYS
    return f"CALM {written}{until}での話で、今は {running}", comparable or long_gone


# ---- 書いたときに頼む ----

_YMD = r"(?P<y>\d{4})[-/年](?P<m>\d{1,2})[-/月](?P<d>\d{1,2})日?"
_MD = r"(?P<m>\d{1,2})[/月](?P<d>\d{1,2})日?"
_AROUND = r"(?:\s*[（(][月火水木金土日][)）])?\s*(?:ごろ|頃)?"
# 「12/20までに」は仕事の締め切りで、書いた事実の終わりではないので拾わない
_UNTIL = r"まで(?!に)"
_DATED_UNTIL = tuple(re.compile(rf"(?<![\d/.年-]){p}{_AROUND}{_UNTIL}") for p in (_YMD, _MD))
_DAY_UNTIL = re.compile(rf"(?<![\d/月-])(\d{{1,2}})日{_AROUND}{_UNTIL}")
_WORD_UNTIL = re.compile(
    rf"(?:明日|今週(?:末|いっぱい)?|来週(?:末|いっぱい)?|"
    rf"今月(?:末|いっぱい)?|来月(?:末)?|年内|年末|年明け){_UNTIL}"
)
_PASSING = re.compile(r"当面|しばらくは|復旧(?:する)?まで|直るまで")
_VERSION = re.compile(r"(?<![\w.])v?\d+\.\d+\.\d+(?![\w.])")
_PROCEDURE = re.compile(r"手順|やり方|設定方法|セットアップ|インストール方法|runbook", re.IGNORECASE)
_TOLD = re.compile(r"さん(?:によると|によれば|いわく|の話では|が言っていた|から聞いた)")
_OUTSIDE_SOURCE = re.compile(
    r"https?://|外部|記事|ブログ|issue|コメント|投稿|フォーラム|Slack|Discord|さん(?:の|から|に)", re.IGNORECASE
)


def _until_cue(text: str, today: date) -> str | None:
    """まだ来ていない日か、書いた日から近い先を指す「〜まで」。過ぎた日付は経緯の話なので拾わない。"""
    for pattern in _DATED_UNTIL:
        for match in pattern.finditer(text):
            year = int(match["y"]) if "y" in match.groupdict() else today.year
            try:
                until = date(year, int(match["m"]), int(match["d"]))
                if "y" not in match.groupdict() and (today - until).days > 180:
                    until = until.replace(year=year + 1)
            except ValueError:
                continue
            if until >= today:
                return match[0]
    for match in _DAY_UNTIL.finditer(text):
        if today.day <= int(match[1]) <= 31:
            return match[0]
    worded = _WORD_UNTIL.search(text) or _PASSING.search(text)
    return worded[0] if worded else None


def _cues(record_type: str, title: str, text: str, source: str, today: date) -> list[str]:
    whole = f"{title}\n{text}"
    if record_type == "material" and "確かめ直す日" in whole:
        return []  # 調べた結果の行が、確かめ直す日を自分で持っている
    cues = [cue] if (cue := _until_cue(whole, today)) else []
    if match := _TOLD.search(whole):
        cues.append(match[0])
    if record_type == "material":
        cues += [m[0] for m in (_PROCEDURE.search(title), _VERSION.search(whole)) if m]
        if match := _OUTSIDE_SOURCE.search(source):
            cues.append(f"出自の「{match[0]}」")
    return cues


def request_for(records: list[dict], today: date | None = None) -> str | None:
    """欄を付けずに書いた記録のうち、後で変わりそうな文のものへ、付けるよう頼む文。無ければNone。

    records: [{type, id_raw, title, text, source?}]
    """
    today = today or date.today()
    lines = []
    for r in records:
        cues = _cues(r["type"], r.get("title") or "", r.get("text") or "", r.get("source") or "", today)
        if cues:
            shown = "・".join(dict.fromkeys(cues))
            lines.append(f'entity_type="{r["type"]}", entity_id={r["id_raw"]}（{shown}）')
    if not lines:
        return None
    return (
        "後で変わるかもしれない話が、いつまで・どの版で通じるかの欄なしで残った。変わる話なら set_validity で "
        "as_of（いつ時点か）・valid_until（終わりの日）・versions（前提の版。CALMの話なら"
        f'{{"calm": "{CURRENT}"}}）を付ける。外の人の話を写したなら told_by と、どの版での話かも。'
        "読む側はその欄を見て古いと気づく。変わらない話・もう終わった経緯なら要らない: " + " / ".join(lines)
    )


# 外の人の話なのに版が無いまま書いたときに頼む文
VERSION_MISSING = (
    "外の人の話に、どの版でのことかが無い。元の話で分かれば set_validity の versions に書く。"
    "分からなければこのままでよく、読む側には「今の版では未確認」と出る"
)


def version_missing(saved: dict | None) -> bool:
    return bool(saved and saved.get("told_by") and not saved.get("versions"))
