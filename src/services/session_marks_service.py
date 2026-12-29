"""セッションが今触っているものの目印(session_marks)と、その数え上げ(session_mark_counters)の読み書き。

書き口は2つで、どちらも応答の外（session_touch_middleware の別スレッド）から呼ばれる。

- apply_launcher_marks: launcherがヘッダーで送ったリポジトリ・ブランチ・変更中のファイルを、
  そのセッションの今の集合で置き換える（消えたファイルの目印は消す）。目印を出さない
  リポジトリ（CALM_SHARED_AWARENESS_EXCLUDE_REPOS）の分は書かない。
  launcherの申告した harness・host で、台帳の行の空いている列を埋める
- add_log_marks: ログの本文とタグから抜いたエラー・外部リソースの目印を足す（追記）

届いた値は信用せず、marks_protocol と mark_extraction でもう一度ふるいにかける。
元の文字列（エラーの文・ローカルのパス・ファイルの中身）は保存しない。
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Iterable
from datetime import UTC, datetime

from src.config import shared_awareness_excluded_repos
from src.db import get_connection, get_db_path
from src.infra import marks_protocol
from src.services import mark_extraction

logger = logging.getLogger(__name__)

LAUNCHER_KINDS = ("repo", "branch", "file")
LOG_KINDS = ("error", "resource")
# error・resourceの目印、終わったセッションのrepo・branch・fileの目印を消すまでの日数
STALE_DAYS = 7
CLEANUP_INTERVAL_SEC = 3600.0
UNKNOWN_HARNESS = "unknown"

COUNTER_MARKS_WRITTEN = "marks_written"
COUNTER_CWD_UNAVAILABLE = "cwd_unavailable"
# 作業フォルダを読めたと報告したヘッダー（cwd_miss が0）の数。cwd_unavailable の割合を見る分母
COUNTER_CWD_READ = "cwd_read"
COUNTER_HEADER_REJECTED = "header_rejected"
COUNTER_WRITE_FAILED = "write_failed"
# 書き手の別スレッドの待ちがあふれて捨てた仕事（session_touch_middleware）
COUNTER_JOBS_DROPPED = "jobs_dropped"

_cleanup_lock = threading.Lock()
_last_cleanup: float | None = None

# 目印の書き込みと突き合わせは書き手の別スレッドで目印が変わるたびに走るので、スレッドごとに
# 接続を持ち回る（接続を開くたびに大きなスキーマを読み直す分、1回あたり1ms以上かかり、
# その間の Python の処理がツール呼び出しの処理と GIL を取り合うため）。DBのパスが変われば開き直す
_thread_conns = threading.local()


def background_connection() -> sqlite3.Connection:
    """このスレッドが持ち回る接続。閉じずに使い回す（閉じるのは close_background_connection）。"""
    path = get_db_path()
    conn = getattr(_thread_conns, "conn", None)
    if conn is not None and getattr(_thread_conns, "path", None) == path:
        return conn
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    conn = get_connection(load_vec=False)
    _thread_conns.conn = conn
    _thread_conns.path = path
    return conn


def close_background_connection() -> None:
    """このスレッドが持ち回っている接続を閉じる（テストの後始末用）。"""
    conn = getattr(_thread_conns, "conn", None)
    if conn is not None:
        conn.close()
    _thread_conns.conn = None
    _thread_conns.path = None


def _today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def _bump(conn: sqlite3.Connection, harness: str | None, name: str, amount: int) -> None:
    if amount <= 0:
        return
    conn.execute(
        """
        INSERT INTO session_mark_counters (day, harness, name, count) VALUES (?, ?, ?, ?)
        ON CONFLICT(day, harness, name) DO UPDATE SET count = count + excluded.count
        """,
        (_today(), harness or UNKNOWN_HARNESS, name, amount),
    )


def _session_row(conn: sqlite3.Connection, session_id: str) -> tuple[str | None, int | None]:
    """台帳の (harness, last_checkin_activity_id)。行が無ければ (None, None)。"""
    row = conn.execute(
        "SELECT harness, last_checkin_activity_id FROM sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    return (row[0], row[1]) if row else (None, None)


def bump_counter(harness: str | None, name: str, amount: int = 1) -> None:
    """数え上げを1つ足す（自前の接続で）。失敗は握りつぶす（数え上げで止めない）。"""
    if amount <= 0:
        return
    conn = get_connection(load_vec=False)
    try:
        _bump(conn, harness, name, amount)
        conn.commit()
    except Exception:
        conn.rollback()
        logger.debug("session mark counter bump failed", exc_info=True)
    finally:
        conn.close()


def count_rejected_header(session_id: str) -> None:
    """壊れた・大きすぎるヘッダーを数える（ランタイムは台帳の行から引く）。"""
    conn = get_connection(load_vec=False)
    try:
        harness, _ = _session_row(conn, session_id)
        _bump(conn, harness, COUNTER_HEADER_REJECTED, 1)
        conn.commit()
    except Exception:
        conn.rollback()
        logger.debug("session mark counter bump failed", exc_info=True)
    finally:
        conn.close()


def _launcher_marks(payload: dict, excluded: frozenset[str]) -> list[tuple[str, str, str]]:
    """(kind, fingerprint, label) の並び。作業ツリーが複数あればまとめる（同じ目印は1つ）。"""
    marks: list[tuple[str, str, str]] = []
    for tree in marks_protocol.trees_of(payload):
        repo, branch = tree["repo"], tree["branch"]
        if marks_protocol.is_repo_excluded(repo, excluded):
            continue
        key = repo.lower()
        marks.append(("repo", key, repo))
        if branch:
            marks.append(("branch", f"{key}:{branch}", branch))
        marks.extend(("file", f"{key}:{path}", path) for path in tree["files"])
    return list({(kind, fp): (kind, fp, label) for kind, fp, label in marks}.values())


def apply_launcher_marks(session_id: str, payload: object) -> int:
    """launcherが送った中身で、そのセッションのrepo・branch・fileの目印を置き換える。

    payload は marks_protocol.decode_header の結果（sanitize_payload を通した dict）か、
    同じ形の dict。ここでもう一度 sanitize_payload を通す。形が違えば header_rejected を
    数えて何もしない。

    Returns:
        書いた目印の数。
    """
    return replace_launcher_marks(session_id, payload)[0]


def replace_launcher_marks(session_id: str, payload: object) -> tuple[int, bool]:
    """apply_launcher_marks と同じ。(書いた目印の数, 目印の集合が変わったか) を返す。

    集合が変わらなければ（launcherの定期の送り直し・つなぎ直し）、突き合わせ直す必要は無い。
    """
    clean = marks_protocol.sanitize_payload(payload)
    if clean is None:
        count_rejected_header(session_id)
        return 0, False
    desired = _launcher_marks(clean, shared_awareness_excluded_repos())

    conn = background_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        # launcherの申告で、台帳の行の空いている harness・host を埋める（別の機械の
        # launcherは登録が届かず、ツール呼び出しで作った行が空のままになるため）。
        # 会話識別子のある行は harness を部分一意索引に使うので触らない
        if clean["harness"]:
            conn.execute(
                "UPDATE sessions SET harness = ? "
                "WHERE session_id = ? AND harness IS NULL AND cli_session_id IS NULL",
                (clean["harness"], session_id),
            )
        if clean["host"]:
            conn.execute(
                "UPDATE sessions SET host = ? WHERE session_id = ? AND host IS NULL",
                (clean["host"], session_id),
            )
        row_harness, activity_id = _session_row(conn, session_id)
        harness = clean["harness"] or row_harness

        placeholders = ",".join("?" * len(LAUNCHER_KINDS))
        existing = {
            (r[0], r[1]): r[2]
            for r in conn.execute(
                f"SELECT kind, fingerprint, label FROM session_marks "
                f"WHERE session_id = ? AND kind IN ({placeholders})",
                (session_id, *LAUNCHER_KINDS),
            )
        }
        wanted = {(kind, fp) for kind, fp, _ in desired}
        stale = existing.keys() - wanted
        changed = bool(stale) or bool(wanted - existing.keys())
        conn.executemany(
            "DELETE FROM session_marks WHERE session_id = ? AND kind = ? AND fingerprint = ?",
            [(session_id, kind, fp) for kind, fp in stale],
        )
        # 残る行は1文でまとめて更新し、新しい・表示名の変わった行だけを1行ずつ書く
        # （書き手のスレッドの1回の重さを、変わった分に比例させる）
        conn.execute(
            f"UPDATE session_marks SET activity_id = ?, updated_at = CURRENT_TIMESTAMP "
            f"WHERE session_id = ? AND kind IN ({placeholders})",
            (activity_id, session_id, *LAUNCHER_KINDS),
        )
        _upsert(conn, session_id, activity_id, [m for m in desired if existing.get((m[0], m[1])) != m[2]])
        _bump(conn, harness, COUNTER_MARKS_WRITTEN, len(desired))
        _bump(conn, harness, COUNTER_CWD_UNAVAILABLE, clean["cwd_miss"])
        _bump(conn, harness, COUNTER_CWD_READ, 0 if clean["cwd_miss"] else 1)
        conn.commit()
    except Exception:
        conn.rollback()
        bump_counter(clean.get("harness"), COUNTER_WRITE_FAILED)
        raise
    _maybe_cleanup()
    return len(desired), changed


def _upsert(
    conn: sqlite3.Connection,
    session_id: str,
    activity_id: int | None,
    marks: Iterable[tuple[str, str, str]],
) -> None:
    conn.executemany(
        """
        INSERT INTO session_marks (session_id, activity_id, kind, fingerprint, label)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(session_id, kind, fingerprint) DO UPDATE SET
            activity_id = excluded.activity_id,
            label = excluded.label,
            updated_at = CURRENT_TIMESTAMP
        """,
        [(session_id, activity_id, kind, fp, label) for kind, fp, label in marks],
    )


def add_log_marks(session_id: str, texts: list[str], tags: list[str]) -> int:
    """ログの本文とタグからエラー・外部リソースの目印を抜いて足す。

    Returns:
        書いた目印の数。
    """
    marks = mark_extraction.extract_marks(texts, tags)
    if not marks:
        return 0
    conn = background_connection()
    harness = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        harness, activity_id = _session_row(conn, session_id)
        _upsert(conn, session_id, activity_id, [(m.kind, m.fingerprint, m.label) for m in marks])
        _bump(conn, harness, COUNTER_MARKS_WRITTEN, len(marks))
        conn.commit()
    except Exception:
        conn.rollback()
        bump_counter(harness, COUNTER_WRITE_FAILED)
        raise
    _maybe_cleanup()
    return len(marks)


def cleanup_stale_marks(stale_days: int = STALE_DAYS) -> int:
    """古い目印を消す: error・resourceは stale_days 日書かれていないもの、
    repo・branch・fileは終わった（または台帳に無い）セッションの stale_days 日書かれていないもの。

    Returns:
        消した行数。
    """
    window = f"-{int(stale_days)} days"
    conn = get_connection(load_vec=False)
    try:
        removed = conn.execute(
            "DELETE FROM session_marks WHERE kind IN ('error', 'resource') "
            "AND updated_at < datetime('now', ?)",
            (window,),
        ).rowcount
        removed += conn.execute(
            """
            DELETE FROM session_marks
            WHERE kind IN ('repo', 'branch', 'file') AND updated_at < datetime('now', ?)
              AND NOT EXISTS (
                  SELECT 1 FROM sessions s
                  WHERE s.session_id = session_marks.session_id AND s.ended_at IS NULL)
            """,
            (window,),
        ).rowcount
        conn.commit()
        return removed
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _maybe_cleanup() -> None:
    global _last_cleanup
    now = time.monotonic()
    with _cleanup_lock:
        if _last_cleanup is not None and now - _last_cleanup < CLEANUP_INTERVAL_SEC:
            return
        _last_cleanup = now
    try:
        removed = cleanup_stale_marks()
        if removed:
            logger.info("Removed %d stale session mark(s)", removed)
    except Exception:
        logger.warning("session marks cleanup failed", exc_info=True)


def get_session_marks(session_id: str) -> list[dict]:
    """そのセッションの目印（kind, fingerprint の順）。"""
    conn = get_connection(load_vec=False)
    try:
        rows = conn.execute(
            "SELECT kind, fingerprint, label, activity_id, created_at, updated_at "
            "FROM session_marks WHERE session_id = ? ORDER BY kind, fingerprint",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_counters(days: int = 7) -> list[dict]:
    """直近 days 日（今日を含む、UTC）の数え上げ。日・ランタイム・名前の順。"""
    conn = get_connection(load_vec=False)
    try:
        rows = conn.execute(
            "SELECT day, harness, name, count FROM session_mark_counters "
            "WHERE day >= date('now', ?) ORDER BY day, harness, name",
            (f"-{max(int(days), 1) - 1} days",),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()
