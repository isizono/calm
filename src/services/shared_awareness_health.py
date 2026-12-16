"""共有意識（セッションの目印・突き合わせ・知らせ）が黙って壊れていないかを確かめる見回り。

目印が届かなくなっても、知らせが来ないだけで誰も困った顔をしないので、壊れたまま気づけない。
そこで、セッション台帳（sessions）と目印の表（session_marks）、数え上げ（session_mark_counters）
だけを読み、決まった規則で異常を挙げる（LLMは使わない）。読むのは数本の集計の問い合わせだけ。

挙げる異常（failures の他はランタイム＝harnessごと）:

- no_marks: 直近24時間にツールを呼んだlauncherのセッション（id_kind='bridge'）があるのに、
  launcherが送るはずの目印（repo・branch・file）が1つも無い。数え上げの marks_written（今日と
  昨日、UTC）が0で、そのランタイムの直近24時間に動いたセッションが持っている repo・branch・file
  の目印も無いとき。launcherの無いリモートの接続（id_kind='ephemeral'）は、目印がログに
  エラーや外部リソースが出たときにしか生まれないので、目印が無くても挙げない。ランタイムの
  分からない launcher の行は、数え上げの unknown にリモートのログの目印が混ざるので、
  持っている目印だけで見る
- failures: write_failed・match_failed・jobs_dropped・deliver_failed が今日と昨日で1以上
  （多くは応答の外の別スレッドで数え、ランタイムが分からないので、ランタイムを合わせて1件にする）
- cwd_unreadable: launcherが作業フォルダを読めなかった回数（cwd_unavailable）が、読めた
  と報告したヘッダーの数（cwd_read）との合計の過半数（読めなかった回数が少ないうちは挙げない）

数え上げは日ごと（UTC）なので、「直近24時間」は今日と昨日の行で見る（最大48時間分）。
作業フォルダがどれもgitの外にある・リポジトリをすべて目印から外している
（CALM_SHARED_AWARENESS_EXCLUDE_REPOS）ランタイムでは no_marks は誤報になる。

report は異常を1件ずつ signal_events に machine_error として書く。同じ異常は要約を
変えないので、新しいうちは occurrence_count に集約される。直近24時間に誰かが片付けた
（new 以外にした）同じ異常は書き直さない。
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict

from src.db import get_connection
from src.services import session_marks_service, session_notes_service, signal_service

WINDOW_HOURS = 24
# 数え上げを見る日数（今日を含む、UTC）
COUNTER_DAYS = 2
# cwd_unreadable を挙げる、読めなかった回数の下限
CWD_MISS_MIN = 3

SIGNAL_KIND = "machine_error"
SIGNAL_SOURCE = "patrol:shared_awareness"

KIND_NO_MARKS = "no_marks"
KIND_FAILURES = "failures"
KIND_CWD_UNREADABLE = "cwd_unreadable"

UNKNOWN = session_marks_service.UNKNOWN_HARNESS

FAILURE_COUNTERS: dict[str, str] = {
    session_marks_service.COUNTER_WRITE_FAILED: "目印の書き込みの失敗",
    session_notes_service.COUNTER_MATCH_FAILED: "突き合わせの失敗",
    session_marks_service.COUNTER_JOBS_DROPPED: "応答の外の仕事の取りこぼし",
    session_notes_service.COUNTER_DELIVER_FAILED: "知らせを届ける読み書きの失敗",
}

_HARNESS_LABELS = {"claude_code": "Claude Code", "codex": "Codex", UNKNOWN: "ランタイム不明"}


def _label(harness: str) -> str:
    return _HARNESS_LABELS.get(harness, harness)


def _sessions_by_runtime(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    """直近24時間にツールを呼んだセッションの数: harness → {"launcher": n, "remote": n}。"""
    result: dict[str, dict[str, int]] = defaultdict(lambda: {"launcher": 0, "remote": 0})
    for row in conn.execute(
        """
        SELECT COALESCE(harness, ?) AS harness, id_kind, COUNT(*) AS n FROM sessions
        WHERE last_tool_call_at >= datetime('now', ?)
        GROUP BY 1, 2
        """,
        (UNKNOWN, f"-{WINDOW_HOURS} hours"),
    ):
        side = "launcher" if row["id_kind"] == "bridge" else "remote"
        result[row["harness"]][side] += row["n"]
    return result


def _held_launcher_marks(conn: sqlite3.Connection) -> dict[str, int]:
    """直近24時間にツールを呼んだlauncherのセッションが今持っている repo・branch・file の目印の数。

    目印の書き込みはヘッダーが変わったときだけなので、ファイルの変わらない長いセッションは
    今日の数え上げに出ない。持っている目印でそれを拾う。
    """
    placeholders = ",".join("?" * len(session_marks_service.LAUNCHER_KINDS))
    return {
        row["harness"]: row["n"]
        for row in conn.execute(
            f"""
            SELECT COALESCE(s.harness, ?) AS harness, COUNT(*) AS n
            FROM session_marks m JOIN sessions s ON s.session_id = m.session_id
            WHERE m.kind IN ({placeholders}) AND s.id_kind = 'bridge'
              AND s.last_tool_call_at >= datetime('now', ?)
            GROUP BY 1
            """,
            (UNKNOWN, *session_marks_service.LAUNCHER_KINDS, f"-{WINDOW_HOURS} hours"),
        )
    }


def _counters(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    """今日と昨日（UTC）の数え上げ: harness → {名前: 合計}。"""
    result: dict[str, dict[str, int]] = defaultdict(dict)
    for row in conn.execute(
        """
        SELECT harness, name, SUM(count) AS n FROM session_mark_counters
        WHERE day >= date('now', ?) GROUP BY harness, name
        """,
        (f"-{COUNTER_DAYS - 1} days",),
    ):
        result[row["harness"]][row["name"]] = row["n"]
    return result


def _alarm(harness: str | None, kind: str, summary: str, detail: str) -> dict:
    return {"harness": harness, "kind": kind, "summary": summary, "detail": detail}


def check(conn: sqlite3.Connection | None = None) -> dict:
    """今の様子と異常の一覧を返す（読むだけ）。

    Returns:
        {"window_hours", "counter_days", "runtimes": [{harness, launcher_sessions,
        remote_sessions, held_launcher_marks, counters}], "alarms": [{harness（failures は None）, kind, summary, detail}]}
    """
    own = conn is None
    db = get_connection(load_vec=False) if conn is None else conn
    try:
        sessions = _sessions_by_runtime(db)
        held = _held_launcher_marks(db)
        counters = _counters(db)
    finally:
        if own:
            db.close()

    runtimes = []
    alarms = []
    for harness in sorted(set(sessions) | set(counters) | set(held)):
        seen = sessions.get(harness, {"launcher": 0, "remote": 0})
        counts = counters.get(harness, {})
        held_marks = held.get(harness, 0)
        runtimes.append(
            {
                "harness": harness,
                "launcher_sessions": seen["launcher"],
                "remote_sessions": seen["remote"],
                "held_launcher_marks": held_marks,
                "counters": dict(sorted(counts.items())),
            }
        )
        label = _label(harness)

        written = 0 if harness == UNKNOWN else counts.get(session_marks_service.COUNTER_MARKS_WRITTEN, 0)
        if seen["launcher"] and not written and not held_marks:
            alarms.append(_alarm(
                harness, KIND_NO_MARKS,
                f"共有意識: {label}のlauncherのセッションが24時間、目印を1つも書いていない",
                f"直近{WINDOW_HOURS}時間にツールを呼んだlauncherのセッション{seen['launcher']}件、"
                f"今日と昨日の marks_written 0、持っている repo・branch・file の目印 0。"
                f"ヘッダー（X-Calm-Marks）が届いていないか、作業フォルダが読めていない。"
                f"作業フォルダがどれもgitの外か、リポジトリをすべて目印から外しているなら誤報",
            ))

        misses = counts.get(session_marks_service.COUNTER_CWD_UNAVAILABLE, 0)
        reads = counts.get(session_marks_service.COUNTER_CWD_READ, 0)
        if misses >= CWD_MISS_MIN and misses * 2 > misses + reads:
            alarms.append(_alarm(
                harness, KIND_CWD_UNREADABLE,
                f"共有意識: {label}のlauncherが作業フォルダをほとんど読めていない",
                f"今日と昨日（UTC）で読めなかった {misses}回、読めたと報告したヘッダー {reads}件。"
                f"launcherが起動元のCLIのプロセスを見つけられていないか、その作業フォルダを読む権限が無い",
            ))

    # 失敗の多くは呼び出し元のランタイムが分からない所（応答の外の別スレッド）で数えるので、
    # ランタイムを合わせて1件にし、内訳を detail に書く
    for name, what in FAILURE_COUNTERS.items():
        by_runtime = {h: c[name] for h, c in sorted(counters.items()) if c.get(name, 0) > 0}
        if by_runtime:
            breakdown = "、".join(f"{_label(h)} {n}回" for h, n in by_runtime.items())
            alarms.append(_alarm(
                None, KIND_FAILURES,
                f"共有意識: {what}（{name}）が起きている",
                f"今日と昨日（UTC）の {name}: {breakdown}。理由はサーバーのログに出ている",
            ))

    return {
        "window_hours": WINDOW_HOURS,
        "counter_days": COUNTER_DAYS,
        "runtimes": runtimes,
        "alarms": alarms,
    }


def _recently_handled(conn: sqlite3.Connection, summary: str) -> bool:
    """同じ異常が直近24時間に書かれ、もう new でない（誰かが片付けた）か。"""
    row = conn.execute(
        """
        SELECT status FROM signal_events
        WHERE kind = ? AND source = ? AND summary = ? AND last_seen_at >= datetime('now', ?)
        ORDER BY id DESC LIMIT 1
        """,
        (SIGNAL_KIND, SIGNAL_SOURCE, summary, f"-{WINDOW_HOURS} hours"),
    ).fetchone()
    return row is not None and row["status"] != "new"


def report(alarms: list[dict]) -> list[dict]:
    """異常を1件ずつシグナルに書く。Returns: [{summary, signal_id?, deduped?, skipped?}]。"""
    if not alarms:
        return []
    results = []
    conn = get_connection(load_vec=False)
    try:
        for alarm in alarms:
            if _recently_handled(conn, alarm["summary"]):
                results.append({"summary": alarm["summary"], "skipped": "recently_handled"})
                continue
            written = signal_service.record_signal(
                SIGNAL_KIND,
                alarm["summary"],
                source=SIGNAL_SOURCE,
                detail=alarm["detail"],
                context={"harness": alarm["harness"], "check": alarm["kind"]},
                conn=conn,
            )
            conn.commit()
            results.append(
                {"summary": alarm["summary"], "signal_id": written["id"], "deduped": written["deduped"]}
            )
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return results
