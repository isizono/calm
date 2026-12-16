"""セッションが今触っているものの目印(session_marks)と、その数え上げ(session_mark_counters)の読み書き。

書き口は2つで、どちらも応答の外（session_touch_middleware の別スレッド）から呼ばれる。

- apply_launcher_marks: launcherがヘッダーで送ったリポジトリ・ブランチ・変更中のファイルを、
  そのセッションの今の集合で置き換える（消えたファイルの目印は消す）。目印を出さない
  リポジトリ（CALM_SHARED_AWARENESS_EXCLUDE_REPOS）なら全部消して何も書かない。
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
from src.db import get_connection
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
COUNTER_HEADER_REJECTED = "header_rejected"
COUNTER_WRITE_FAILED = "write_failed"

_cleanup_lock = threading.Lock()
_last_cleanup: float | None = None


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


def _launcher_marks(payload: dict) -> list[tuple[str, str, str]]:
    """(kind, fingerprint, label) の並び。repoが無ければ空。"""
    repo = payload.get("repo")
    if not repo:
        return []
    key = repo.lower()
    marks = [("repo", key, repo)]
    branch = payload.get("branch")
    if branch:
        marks.append(("branch", f"{key}:{branch}", branch))
    marks.extend(("file", f"{key}:{path}", path) for path in payload.get("files") or [])
    return marks


def apply_launcher_marks(session_id: str, payload: object) -> int:
    """launcherが送った中身で、そのセッションのrepo・branch・fileの目印を置き換える。

    payload は marks_protocol.decode_header の結果（sanitize_payload を通した dict）か、
    同じ形の dict。ここでもう一度 sanitize_payload を通す。形が違えば header_rejected を
    数えて何もしない。

    Returns:
        書いた目印の数。
    """
    clean = marks_protocol.sanitize_payload(payload)
    if clean is None:
        count_rejected_header(session_id)
        return 0
    if marks_protocol.is_repo_excluded(clean["repo"], shared_awareness_excluded_repos()):
        desired: list[tuple[str, str, str]] = []
    else:
        desired = _launcher_marks(clean)

    conn = get_connection(load_vec=False)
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
            (r[0], r[1])
            for r in conn.execute(
                f"SELECT kind, fingerprint FROM session_marks "
                f"WHERE session_id = ? AND kind IN ({placeholders})",
                (session_id, *LAUNCHER_KINDS),
            )
        }
        wanted = {(kind, fp) for kind, fp, _ in desired}
        stale = existing - wanted
        conn.executemany(
            "DELETE FROM session_marks WHERE session_id = ? AND kind = ? AND fingerprint = ?",
            [(session_id, kind, fp) for kind, fp in stale],
        )
        _upsert(conn, session_id, activity_id, desired)
        _bump(conn, harness, COUNTER_MARKS_WRITTEN, len(desired))
        _bump(conn, harness, COUNTER_CWD_UNAVAILABLE, clean["cwd_miss"])
        conn.commit()
    except Exception:
        conn.rollback()
        bump_counter(clean.get("harness"), COUNTER_WRITE_FAILED)
        raise
    finally:
        conn.close()
    _maybe_cleanup()
    return len(desired)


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
    conn = get_connection(load_vec=False)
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
    finally:
        conn.close()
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
