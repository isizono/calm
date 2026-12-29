"""版に入った直しが、この利用者の手元で動いたかを追う。

直しのPRは、確かめの3項目（何が直るか・どの記録が動いた跡か・試し方）を `src/fix_checks/<名前>.yaml` に
足し、版に同梱する。サーバーは起動時に、同梱されたファイルのうち初めて見るものを台帳（fix_checks）へ載せる。
その後の最初のcheck_inで件数を知らせ、開いた窓が記録で跡を照らすか1回試して、結果を残す。
14日たっても跡の無いものは、結果が残るまで1日1回、作業を開いた応答に出す。
時刻で回る処理は持たず、すべて起動・check_in・get_overview・check_fixesの中で済ませる。

見直し日を過ぎた試しの機能（beta.BETA_REVIEW_ON）も、使っている利用者にだけ同じ道で出す。
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import yaml

from src import beta
from src.services import signal_service
from src.services.ask_handover_service import caller_takes_orphans

logger = logging.getLogger(__name__)

CHECKS_DIR = Path("src") / "fix_checks"
FIELDS = ("fixes", "trace", "try")

OVERDUE_DAYS = 14
_REMIND_DAYS = 1
# 1つの窓に一度に確かめさせる数。版をまとめて上げた利用者の窓に、頼まれた仕事を押しのけるほど渡さない
LIST_LIMIT = 3
RESULTS = ("worked", "not_working", "not_applicable", "not_yet")

_BETA_PREFIX = "beta:"

# 動いているコードに同梱された直し。起動時に一度だけ読む。後から読むと、gitのチェックアウトでは
# まだ動いていない直しまで入る
_bundled: dict[str, dict[str, str]] = {}


def bundled_names(root: Path) -> set[str]:
    """rootに置かれた版が同梱する直しの名前。"""
    return {p.stem for p in (root / CHECKS_DIR).glob("*.yaml")}


def read_bundle(root: Path, skip=frozenset()) -> dict[str, dict[str, str]]:
    """rootに同梱された直しを、skipの名前を除いて名前順に読む。読めないファイルは飛ばす（起動とcheck_inを止めない）。"""
    bundle: dict[str, dict[str, str]] = {}
    for name in sorted(bundled_names(root) - skip):
        try:
            data = yaml.safe_load((root / CHECKS_DIR / f"{name}.yaml").read_text(encoding="utf-8"))
            bundle[name] = {key: str(data[key]).strip() for key in FIELDS}
        except (OSError, ValueError, yaml.YAMLError, KeyError, TypeError):
            logger.warning("fix check could not be read: %s", name, exc_info=True)
    return bundle


def not_running_count(root: Path) -> int:
    """rootにある版の直しのうち、動いているサーバーにまだ入っていないものの数。

    読めないファイルは起動し直しても入らないので数えない。
    """
    return len(read_bundle(root, skip=_bundled.keys()))


def _ts(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def record_startup(conn: sqlite3.Connection, root: Path, version: str, now: datetime | None = None) -> None:
    """版の切り替わりと、この版で初めて入った直しを台帳に載せる。commitまで行う。

    作業が1件も無いDBでの初めての起動（入れたばかりの利用者）では、直る前の版を使っていないので、
    同梱済みの直しを確かめる対象にしない。
    """
    now = now or datetime.now(UTC)
    _bundled.clear()
    _bundled.update(read_bundle(root))
    # 並んで起動したサーバーが同じ切り替わりを二重に書かないよう、読む前に書き込みの鍵を取る
    conn.execute("BEGIN IMMEDIATE")
    last = conn.execute("SELECT version FROM server_versions ORDER BY id DESC LIMIT 1").fetchone()
    new_user = last is None and conn.execute("SELECT 1 FROM activities LIMIT 1").fetchone() is None
    if last is None or last[0] != version:
        conn.execute("INSERT INTO server_versions (version, started_at) VALUES (?, ?)", (version, _ts(now)))
    _add(conn, _bundled, version, now, "baseline" if new_user else "open")
    conn.commit()


def _add(conn: sqlite3.Connection, names, version: str, now: datetime, status: str = "open") -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO fix_checks (name, version, first_seen_at, status, notify_at) VALUES (?, ?, ?, ?, ?)",
        [(name, version, _ts(now), status, _ts(now)) for name in names],
    )


def _running(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT version FROM server_versions ORDER BY id DESC LIMIT 1").fetchone()
    return row[0] if row else "不明"


def _due_betas(today: date) -> dict[str, dict[str, str]]:
    """この利用者が使っている試しの機能のうち、見直し日を過ぎたもの。名前に日付を入れ、日付が延びたらまた出す。"""
    due = {}
    for feature in sorted(beta.enabled_features() & beta.BETA_FEATURES.keys()):
        review_on = beta.BETA_REVIEW_ON.get(feature)
        if review_on is not None and today > review_on:
            due[f"{_BETA_PREFIX}{feature}:{review_on}"] = {
                "fixes": f"試しの機能 {feature}（見直し日 {review_on}）: {beta.BETA_FEATURES[feature]}",
                "trace": "この2週間の記録に、この機能が動いた跡がある",
                "try": (
                    "跡があればworkedで閉じる。無ければ、使っていない機能をCALM_BETAから外せると人に1行伝え、"
                    "何を伝えたかをnoteに書いてworkedで閉じる。動くはずの場面で動いていなければnot_workingにする"
                ),
            }
    return due


def _items(conn: sqlite3.Connection, now: datetime) -> dict[str, dict[str, str]]:
    """いま確かめられるもの。動いていない版の直しと、もう使っていない試しの機能は入らない。"""
    betas = _due_betas(now.date())
    if betas:
        _add(conn, betas, _running(conn), now)
    return {**_bundled, **betas}


def _open_rows(conn: sqlite3.Connection, items: dict, now: datetime) -> list[sqlite3.Row]:
    """確かめる番のもの。「まだ確かめられない」と残してから14日たたないものは入れない。"""
    rows = conn.execute(
        "SELECT * FROM fix_checks WHERE status = 'open' AND (checked_at IS NULL OR checked_at <= ?)"
        " ORDER BY first_seen_at, name",
        (_ts(now - timedelta(days=OVERDUE_DAYS)),),
    ).fetchall()
    return [row for row in rows if row["name"] in items]


def _overdue(row: sqlite3.Row, now: datetime) -> bool:
    return row["first_seen_at"] <= _ts(now - timedelta(days=OVERDUE_DAYS))


def _is_beta(row: sqlite3.Row) -> bool:
    return row["name"].startswith(_BETA_PREFIX)


# ---- 作業を開いた応答に出す ----

_ASK = (
    f"頼まれた仕事の区切りで check_fixes() を1回引き、返った分（{LIST_LIMIT}件まで）だけ、"
    "跡を照らすか1回試して結果を残す（人には聞かない）"
)


def claim_notice(conn: sqlite3.Connection, session_id: str | None, now: datetime | None = None) -> str:
    """知らせる番の来ているものを1行にし、次に知らせる時刻を進める。commitまで行う。

    1つの窓が受け取った分は、ほかの窓には14日後まで（14日を過ぎたものは翌日まで）出さない。
    範囲の決まった仕事を任された窓（サブエージェント・headless）は受け取らない。
    """
    now = now or datetime.now(UTC)
    if not caller_takes_orphans(conn, session_id):
        return ""
    items = _items(conn, now)
    taken = []
    for row in _open_rows(conn, items, now):
        if row["notify_at"] > _ts(now):
            continue
        if _is_beta(row) or _overdue(row, now):
            following = now + timedelta(days=_REMIND_DAYS)
        else:
            following = datetime.fromisoformat(row["first_seen_at"]) + timedelta(days=OVERDUE_DAYS)
        # 同時に開いた別の窓が先に受け取っていれば、notify_atが変わっていて当たらない
        claimed = conn.execute(
            "UPDATE fix_checks SET notify_at = ? WHERE name = ? AND status = 'open' AND notify_at = ?",
            (_ts(following), row["name"], row["notify_at"]),
        )
        if claimed.rowcount:
            taken.append(row)
    conn.commit()
    if not taken:
        return ""

    betas = sum(_is_beta(r) for r in taken)
    late = sum(_overdue(r, now) for r in taken if not _is_beta(r))
    new = len(taken) - betas - late
    parts = []
    if new:
        parts.append(f"新しく入った、動いたか確かめていない直しが{new}件")
    if late:
        parts.append(f"入って{OVERDUE_DAYS}日たっても動いた跡の無い直しが{late}件")
    if betas:
        parts.append(f"見直し日を過ぎた試しの機能が{betas}件")
    return f"CALMの版 {_running(conn)}: {'、'.join(parts)}ある。{_ASK}\n"


def summary(conn: sqlite3.Connection, now: datetime | None = None) -> dict | None:
    """全体の概況に載せる件数。読むだけで、知らせる番は進めない。確かめるものが無ければNone。"""
    now = now or datetime.now(UTC)
    rows = _open_rows(conn, {**_bundled, **_due_betas(now.date())}, now)
    if not rows:
        return None
    return {
        "open_count": len(rows),
        "overdue_count": sum(_overdue(r, now) or _is_beta(r) for r in rows),
        "next": "check_fixes() で一覧を引き、動いた跡を照らして結果を残す",
    }


# ---- 一覧と結果 ----

_HOW = (
    "1件ずつ、traceの跡がsince以降の記録や応答にあるかを照らす。無ければtryを1回だけ行う。"
    'check_fixes(name, "worked"|"not_working"|"not_applicable"|"not_yet", note) で、見たものをnoteに書いて残す。'
    "not_applicableは、OSや使う道具が違ってこの利用者には関係ないもの（もう出ない）。"
    f"not_yetはいま確かめられないもので、{OVERDUE_DAYS}日後にまた出る。残りがあっても、この窓で確かめるのはここに返った分まで"
)


def list_open(conn: sqlite3.Connection, now: datetime | None = None) -> dict:
    """確かめる番のものを古い順にLIST_LIMIT件まで返す。commitは呼び出し側。"""
    now = now or datetime.now(UTC)
    items = _items(conn, now)
    rows = _open_rows(conn, items, now)
    checks = []
    for row in rows[:LIST_LIMIT]:
        check = {
            "name": row["name"], **items[row["name"]], "version": row["version"], "since": row["first_seen_at"],
            "overdue": _overdue(row, now) or _is_beta(row),
        }
        if row["note"]:
            check["last_note"] = row["note"]
        checks.append(check)
    result: dict = {"running_version": _running(conn), "checks": checks, "total_count": len(rows)}
    if checks:
        result["how"] = _HOW
    return result


def record_result(
    conn: sqlite3.Connection, name: str, result: str | None, note: str | None, session_id: str | None,
    now: datetime | None = None,
) -> dict:
    """確かめた結果を残す。commitは呼び出し側。閉じたものも、後で違うと分かれば書き直せる。

    動いていなかったものは、直す側が拾えるようfrictionのシグナルにも積む。
    """
    now = now or datetime.now(UTC)
    if result not in RESULTS:
        raise ValueError(f"result は {'・'.join(RESULTS)} のどれか: {result!r}")
    if not note or not note.strip():
        raise ValueError("note に、どの記録・応答を見たか（not_applicable・not_yet なら、その訳）を1文で書く")
    note = note.strip()
    items = _items(conn, now)
    row = conn.execute("SELECT * FROM fix_checks WHERE name = ?", (name,)).fetchone()
    if row is None or name not in items:
        raise LookupError(f"動いている版に無い名前: {name}。check_fixes() の一覧の name を使う")
    status = "open" if result == "not_yet" else result
    notify_at = _ts(now + timedelta(days=OVERDUE_DAYS)) if result == "not_yet" else row["notify_at"]
    conn.execute(
        "UPDATE fix_checks SET status = ?, notify_at = ?, note = ?, checked_at = ?, checked_by = ? WHERE name = ?",
        (status, notify_at, note, _ts(now), session_id, name),
    )
    out = {"name": name, "result": result, "remaining": len(_open_rows(conn, items, now))}
    if result == "not_working":
        out["signal_id"] = signal_service.record_signal(
            "friction", f"入った直しが動いていない: {items[name]['fixes']}"[:200],
            detail=note, context={"fix_check": name, "version": _running(conn)}, session_id=session_id, conn=conn,
        )["id"]
    return out
